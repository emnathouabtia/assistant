"""The assistant's workflow as a LangGraph state machine.

    parse -> check -> retrieve -> generate -> validate -> what_if -> confirm -> authorize -> deploy
      ^                  ^                       |           |          |
      |                  +------- errors --------+-----------+          |
      +------------------------- new message ---------------------------+

* A rejected template goes back to `retrieve` with the errors, at most MAX_ATTEMPTS times,
  then `fallback` uses the reviewed template and says so in the plan.
* `clarify` and `confirm` pause the graph with interrupt(). The checkpointer keeps the state
  of the session until the user answers.
* The LLM is used in `parse` and `generate` only. Every other step is plain code.
"""
import logging
import time
from dataclasses import dataclass
from typing import Callable, TypedDict

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from app.contracts import Intent, ResourceType
from app.conversation.orchestrator import MAX_CLARIFICATIONS, PLAN_TTL, apply_defaults
from app.generation.validate import CompilerMissing
from app.infra.deploy import AzError
from app.llm.guardrails import MAX_MONTHLY_COST_USD, check_intent
from app.rag.documents import Chunk, template_chunk

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
REQUEST_TURNS = 6


@dataclass
class Steps:
    """The functions the graph calls. Tests and the mock mode replace them."""
    parse: Callable      # (history, current intent, text) -> Intent
    search: Callable     # (query, resource type) -> list[Chunk]
    generate: Callable   # (resource, request, passages, previous, errors) -> Bicep source
    validate: Callable   # (resource type, source) -> (compiled template, problems)
    plan: Callable       # (intent, compiled templates) -> plan
    deploy: Callable     # (plan_id) -> deployment status
    check: Callable = check_intent
    cost_limit: float = MAX_MONTHLY_COST_USD


class WorkflowState(TypedDict, total=False):
    # conversation
    text: str
    history: list            # [["user", message], ...]
    intent: dict | None
    clarifications: int
    defaults: list[str]
    phase: str               # idle, needs_info, awaiting_confirmation, deploying, done, failed, cancelled
    reply: dict              # what the UI receives
    # generation, one entry per resource of the intent (same order)
    drafts: list[dict]       # {source, template, origin, passages, errors}
    attempts: int
    # confirmation and deployment
    plan: dict | None
    planned_at: float
    decision: dict | None    # {approve, accept_cost}
    cost_warned: bool
    deployment_id: str | None


def _error(text: str, phase: str = "failed") -> dict:
    return {"reply": {"type": "error", "text": text}, "phase": phase, "plan": None}


def _request_text(state: WorkflowState) -> str:
    """The recent user messages: a detail such as 'with versioning' may come in any of them."""
    return "\n".join(text for _, text in state["history"][-REQUEST_TURNS:])


def build_graph(steps: Steps, checkpointer=None):

    # ---------------------------------------------------------------- understand

    def parse(state: WorkflowState):
        text, history = state["text"], state.get("history", [])
        current = Intent.model_validate(state["intent"]) if state.get("intent") else None
        result = steps.parse(history, current, text)
        update = {"history": history + [["user", text]], "decision": None}

        if state.get("plan") and result.kind in ("confirm", "cancel"):
            # A typed "yes" after the cost warning accepts the cost.
            return {**update, "decision": {"approve": result.kind == "confirm",
                                           "accept_cost": state.get("cost_warned", False)}}

        update |= {"plan": None, "cost_warned": False, "defaults": []}  # the old plan is void
        if result.kind != "action":
            return {**update, "phase": "idle",
                    "reply": {"type": "info", "text": result.answer or "Okay."}}

        update["phase"] = "checking"
        if result.missing_fields:
            asked = state.get("clarifications", 0) + 1
            if asked <= MAX_CLARIFICATIONS:
                return {**update, "intent": result.model_dump(mode="json"),
                        "clarifications": asked, "phase": "needs_info",
                        "reply": {"type": "question", "text": result.clarifying_question}}
            update["defaults"] = apply_defaults(result)
        return {**update, "intent": result.model_dump(mode="json")}

    def after_parse(state: WorkflowState):
        if state.get("decision"):
            return "authorize"
        return {"needs_info": "clarify", "checking": "check"}.get(state["phase"], END)

    def clarify(state: WorkflowState):
        return {"text": interrupt(state["reply"])["text"]}

    def check(state: WorkflowState):
        intent = Intent.model_validate(state["intent"])
        problems = steps.check(intent)
        if any(r.type == ResourceType.pipeline for r in intent.resources):
            problems = problems + ["Pipelines cannot be created from the chat yet."]
        if problems:
            return _error("; ".join(problems), phase="idle")
        return {"phase": "generating", "attempts": 0,
                "drafts": [{"source": None, "template": None, "origin": "generated",
                            "passages": [], "errors": []} for _ in intent.resources]}

    # ---------------------------------------------------------------- write the templates

    def _pending(state: WorkflowState):
        """(index, resource, copy of the draft) for every resource without a valid template."""
        resources = Intent.model_validate(state["intent"]).resources
        return [(i, r, dict(d)) for i, (r, d) in enumerate(zip(resources, state["drafts"]))
                if d["template"] is None]

    def _with(drafts: list[dict], changed: list[tuple[int, dict]]) -> list[dict]:
        drafts = list(drafts)
        for i, draft in changed:
            drafts[i] = draft
        return drafts

    def retrieve(state: WorkflowState):
        from app.generation.generate import build_query

        changed = []
        for i, resource, draft in _pending(state):
            try:
                found = steps.search(build_query(resource, _request_text(state), draft["errors"]),
                                     resource.type.value)
            except Exception:            # embeddings unavailable: do not generate blindly
                logger.exception("retrieval failed")
                return {"attempts": MAX_ATTEMPTS, "drafts": _with(state["drafts"], [
                    (i, {**d, "errors": ["The documentation search failed."]})
                    for i, _, d in _pending(state)])}
            draft["passages"] = [vars(c) for c in found]
            changed.append((i, draft))
        return {"drafts": _with(state["drafts"], changed)}

    def after_retrieve(state: WorkflowState):
        return "fallback" if state["attempts"] >= MAX_ATTEMPTS else "generate"

    def generate(state: WorkflowState):
        changed, attempts = [], state["attempts"] + 1
        for i, resource, draft in _pending(state):
            try:
                draft["source"] = steps.generate(
                    resource, _request_text(state), [Chunk(**c) for c in draft["passages"]],
                    draft["source"], draft["errors"])
                draft["errors"] = []
            except ValueError:           # A3: the model did not return valid JSON
                draft["source"] = None
                draft["errors"] = ["The answer was not valid JSON with a 'bicep' field."]
            except Exception:            # provider down: another attempt would not help
                logger.exception("generation failed")
                draft["source"], attempts = None, MAX_ATTEMPTS
                draft["errors"] = ["The language model is not available."]
            changed.append((i, draft))
        return {"attempts": attempts, "drafts": _with(state["drafts"], changed)}

    def validate(state: WorkflowState):
        changed = []
        for i, resource, draft in _pending(state):
            if draft["source"] is not None:
                try:
                    draft["template"], draft["errors"] = steps.validate(
                        resource.type, draft["source"])
                except CompilerMissing as e:
                    return _error(str(e))
            if draft["errors"]:
                logger.info("template %d rejected on attempt %d: %s", i, state["attempts"],
                            draft["errors"])
            changed.append((i, draft))
        return {"drafts": _with(state["drafts"], changed)}

    def fallback(state: WorkflowState):
        return {"drafts": _with(state["drafts"], [
            (i, {**draft, "source": template_chunk(resource.type).text, "origin": "fallback",
                 "passages": [], "errors": []})
            for i, resource, draft in _pending(state)])}

    def _retry(state: WorkflowState):
        pending = _pending(state)
        if any(d["origin"] == "fallback" for _, _, d in pending):
            return "give_up"             # even the reviewed template was refused
        return "retrieve" if state["attempts"] < MAX_ATTEMPTS else "fallback"

    def after_validate(state: WorkflowState):
        if state["phase"] == "failed":
            return END
        return _retry(state) if _pending(state) else "what_if"

    def give_up(state: WorkflowState):
        errors = [e for _, _, d in _pending(state) for e in d["errors"]]
        return _error("Planning failed: " + "; ".join(errors))

    # ---------------------------------------------------------------- preview

    def what_if(state: WorkflowState):
        intent, drafts = Intent.model_validate(state["intent"]), state["drafts"]
        try:
            plan = steps.plan(intent, [d["template"] for d in drafts])
        except AzError as e:
            if e.detail and e.resource_index is not None:      # Azure refused the template
                bad = {**drafts[e.resource_index], "template": None, "errors": [e.detail]}
                return {"drafts": _with(drafts, [(e.resource_index, bad)])}
            return _error(f"Planning failed: {e}")
        except Exception as e:
            logger.exception("planning failed")
            return _error(f"Planning failed: {e}")

        warnings = list(plan.get("warnings", []))
        for resource, draft in zip(intent.resources, drafts):
            if draft["origin"] == "fallback":
                warnings.append(f"No valid template could be generated for {resource.name} "
                                f"({resource.type.value}), so the standard one is used. "
                                "Special settings you asked for are not included.")
        if state.get("defaults"):
            warnings.append("Defaults used: " + ", ".join(state["defaults"]) + ". Is that okay?")
        def unchanged(resource, draft):
            return draft["source"].strip() == template_chunk(resource.type).text.strip()

        templates = [{"resource": r.type.value, "name": r.name,
                      "origin": "reference" if unchanged(r, d) else "generated",
                      "bicep": d["source"],
                      "sources": [{"title": c["title"], "source": c["source"]}
                                  for c in d["passages"]]}
                     for r, d in zip(intent.resources, drafts)]
        plan = {**plan, "type": "plan", "warnings": warnings, "templates": templates}
        return {"plan": plan, "planned_at": time.time(), "reply": plan, "cost_warned": False,
                "clarifications": 0, "phase": "awaiting_confirmation"}

    def after_what_if(state: WorkflowState):
        if state["phase"] == "failed":
            return END
        return _retry(state) if _pending(state) else "confirm"

    # ---------------------------------------------------------------- human decision

    def confirm(state: WorkflowState):
        answer = interrupt(state["reply"])     # the graph stops here until the user answers
        if "text" in answer:
            return {"text": answer["text"], "decision": None}
        return {"decision": answer}

    def after_confirm(state: WorkflowState):
        return "authorize" if state["decision"] else "parse"

    def authorize(state: WorkflowState):
        decision, cost = state["decision"], state["plan"].get("estimated_monthly_cost_usd", 0)
        if time.time() - state["planned_at"] > PLAN_TTL:
            return _error("The plan expired. Please start again.", phase="cancelled")
        if not decision["approve"]:
            return {"phase": "cancelled", "plan": None,
                    "reply": {"type": "info", "text": "Cancelled. Nothing was changed."}}
        if cost > steps.cost_limit and not decision["accept_cost"]:
            return {"cost_warned": True, "reply": {
                "type": "cost_warning",
                "text": f"This plan costs about ${cost}/month, above the ${steps.cost_limit} limit. "
                        "Click 'I accept the cost' (or type yes) to deploy anyway."}}
        return {"phase": "deploying"}

    def after_authorize(state: WorkflowState):
        return {"deploying": "deploy", "awaiting_confirmation": "confirm"}.get(state["phase"], END)

    def deploy(state: WorkflowState):
        try:
            started = steps.deploy(state["plan"]["plan_id"])
        except Exception as e:
            logger.exception("deployment failed to start")
            return _error(f"The deployment could not start: {e}")
        # The intent is cleared: the next request must not deploy these resources again.
        return {"deployment_id": started["deployment_id"], "plan": None, "intent": None,
                "history": [], "drafts": [], "reply": {"type": "status", **started}}

    # ---------------------------------------------------------------- wiring

    graph = StateGraph(WorkflowState)
    for node in (parse, clarify, check, retrieve, generate, validate, fallback, give_up,
                 what_if, confirm, authorize, deploy):
        graph.add_node(node.__name__, node)

    graph.add_edge(START, "parse")
    graph.add_conditional_edges("parse", after_parse, ["authorize", "clarify", "check", END])
    graph.add_edge("clarify", "parse")
    graph.add_conditional_edges(
        "check", lambda s: "retrieve" if s["phase"] == "generating" else END, ["retrieve", END])
    graph.add_conditional_edges("retrieve", after_retrieve, ["generate", "fallback"])
    graph.add_edge("generate", "validate")
    graph.add_conditional_edges("validate", after_validate,
                                ["what_if", "retrieve", "fallback", "give_up", END])
    graph.add_edge("fallback", "validate")
    graph.add_edge("give_up", END)
    graph.add_conditional_edges("what_if", after_what_if,
                                ["confirm", "retrieve", "fallback", "give_up", END])
    graph.add_conditional_edges("confirm", after_confirm, ["authorize", "parse"])
    graph.add_conditional_edges("authorize", after_authorize, ["deploy", "confirm", END])
    graph.add_edge("deploy", END)
    return graph.compile(checkpointer=checkpointer or InMemorySaver())
