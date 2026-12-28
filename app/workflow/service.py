"""Connect the graph to the API: same three methods and same replies as the A2 orchestrator."""
import logging
import os
from collections import defaultdict
from threading import Lock, RLock
from typing import Callable

from langgraph.types import Command

from app.conversation import mocks
from app.contracts import Intent
from app.workflow.graph import Steps, build_graph

logger = logging.getLogger(__name__)


class WorkflowService:
    def __init__(self, steps: Steps, status: Callable, checkpointer=None):
        self.graph = build_graph(steps, checkpointer)
        self.status = status
        self._locks: dict[str, RLock] = defaultdict(RLock)
        self._guard = Lock()

    def _lock(self, sid: str) -> RLock:
        """One lock per session: a double click waits, other users do not."""
        with self._guard:
            return self._locks[sid]

    @staticmethod
    def _config(sid: str) -> dict:
        return {"configurable": {"thread_id": sid}, "recursion_limit": 50}

    def state(self, sid: str) -> dict:
        return self.graph.get_state(self._config(sid)).values

    def _run(self, sid: str, value) -> dict:
        self.graph.invoke(value, self._config(sid))
        return self.state(sid)["reply"]

    def handle_chat(self, sid: str, text: str) -> dict:
        with self._lock(sid):
            snapshot = self.graph.get_state(self._config(sid))
            if snapshot.values.get("phase") == "deploying":
                return {"type": "info", "text": "A deployment is running. Please wait."}
            if snapshot.interrupts:                    # paused in clarify or confirm
                return self._run(sid, Command(resume={"text": text}))
            return self._run(sid, {"text": text, "clarifications": 0, "decision": None})

    def handle_confirm(self, sid: str, plan_id: str, approve: bool,
                       accept_cost: bool = False) -> dict:
        with self._lock(sid):
            state = self.state(sid)
            if (state.get("phase") != "awaiting_confirmation"
                    or state["plan"]["plan_id"] != plan_id):
                return {"type": "error",
                        "text": "This plan is no longer valid. Please ask again."}
            return self._run(sid, Command(resume={"approve": approve,
                                                  "accept_cost": accept_cost}))

    def handle_status(self, sid: str) -> dict:
        with self._lock(sid):
            state = self.state(sid)
            if not state.get("deployment_id"):
                return {"type": "info", "text": "Nothing is running."}
            # Not stored in the graph state: the outputs may contain the SQL password.
            result = self.status(state["deployment_id"])
            phase = {"succeeded": "done", "failed": "failed"}.get(result["state"])
            if phase and state["phase"] == "deploying":
                self.graph.update_state(self._config(sid), {"phase": phase}, as_node="deploy")
            return {"type": "status", **result}


# -------------------------------------------------------------------- live and mock versions


def live_service() -> WorkflowService:
    """Real LLM, real embeddings, real Azure."""
    from app.generation.generate import generate, generate_offline
    from app.generation.validate import validate
    from app.infra import deploy
    from app.nlp.parser import parse
    from app.rag.retriever import Retriever

    offline = os.getenv("LLM_PROVIDER") == "stub"
    return WorkflowService(
        Steps(parse=parse, search=Retriever().search,
              generate=generate_offline if offline else generate,
              validate=validate, plan=deploy.plan, deploy=deploy.deploy),
        status=deploy.status)


def _mock_parse(history, current, text) -> Intent:
    word = text.strip().lower().rstrip(".!")
    if word in ("yes", "ok", "oui"):
        return Intent(kind="confirm")
    if word in ("no", "cancel", "non"):
        return Intent(kind="cancel")
    if text.strip().endswith("?"):
        return Intent(kind="question", answer="(mock) Questions are answered in live mode.")
    return Intent.model_validate({"kind": "action", "resources": [
        {"type": "webapp", "name": "demo", "runtime": "python", "sku": "B1"}]})


def mock_service() -> WorkflowService:
    """No key, no Azure account: the real graph and the real search, everything else is fake."""
    import chromadb

    from app.generation.generate import generate_offline
    from app.generation.validate import bicep_path, validate
    from app.rag.embeddings import local_embedder
    from app.rag.retriever import Retriever

    retriever = Retriever(local_embedder(), client=chromadb.EphemeralClient())
    return WorkflowService(
        Steps(parse=_mock_parse, search=retriever.search, generate=generate_offline,
              validate=validate if bicep_path() else lambda rtype, source: ({}, []),
              plan=lambda intent, templates: mocks.mock_plan(intent), deploy=mocks.mock_deploy),
        status=mocks.mock_status)


def build_service() -> WorkflowService:
    mode = os.getenv("ASSISTANT_MODE") or "mock"
    if mode not in ("mock", "live"):
        raise ValueError(f"ASSISTANT_MODE must be mock or live, not {mode!r}")
    logger.info("assistant mode: %s", mode)
    return live_service() if mode == "live" else mock_service()
