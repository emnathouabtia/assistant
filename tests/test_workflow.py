import json
from concurrent.futures import ThreadPoolExecutor

import chromadb
import pytest

from app.contracts import Intent, ResourceType
from app.generation.generate import generate
from app.generation.validate import bicep_path, validate
from app.infra import deploy as engine
from app.infra.deploy import AzError
from app.rag.documents import load_corpus, template_chunk
from app.rag.embeddings import local_embedder
from app.rag.retriever import Retriever
from app.workflow import graph as graph_module
from app.workflow.graph import MAX_ATTEMPTS, Steps
from app.workflow.service import WorkflowService

STORAGE = {"type": "storage", "name": "shop", "sku": "Standard_LRS"}
WEBAPP = {"type": "webapp", "name": "shop", "sku": "B1"}
DOC = next(c for c in load_corpus() if c.kind == "doc")
GOOD = "good bicep"


def action(*resources, **kw):
    return Intent.model_validate({"kind": "action", "resources": list(resources or [STORAGE]), **kw})


def ask(question="Which name?", **kw):
    return action(missing_fields=["name"], clarifying_question=question, **kw)


class World:
    """Fake steps that record what the graph asked them."""

    def __init__(self, *intents, cost=5):
        self.intents, self.cost = list(intents) or [action()], cost
        self.parsed, self.searches, self.generated = [], [], []
        self.planned, self.deployed = [], []
        self.validate_replies, self.plan_errors, self.sources = [], [], []
        self.status_reply = {"state": "running", "message": "Working"}

    def parse(self, history, current, text):
        self.parsed.append((list(history), current, text))
        return self.intents.pop(0) if len(self.intents) > 1 else self.intents[0]

    def search(self, query, rtype):
        self.searches.append(query)
        return [DOC]

    def generate(self, resource, request, passages, previous, errors):
        self.generated.append((resource.type.value, request, previous, errors))
        out = self.sources.pop(0) if self.sources else GOOD
        if isinstance(out, Exception):
            raise out
        return out

    def validate(self, rtype, source):
        problems = self.validate_replies.pop(0) if self.validate_replies else []
        return (None, problems) if problems else ({"compiled": source}, [])

    def plan(self, intent, templates):
        self.planned.append(templates)
        if self.plan_errors:
            raise self.plan_errors.pop(0)
        return {"plan_id": f"p_{len(self.planned)}", "summary": [], "warnings": [],
                "estimated_monthly_cost_usd": self.cost}

    def deploy(self, plan_id):
        self.deployed.append(plan_id)
        return {"deployment_id": "d_1", "state": "running", "message": ""}

    def service(self):
        return WorkflowService(
            Steps(self.parse, self.search, self.generate, self.validate, self.plan, self.deploy),
            status=lambda dep_id: {"deployment_id": dep_id, **self.status_reply})


def rejected_by_azure(index=0):
    e = AzError("bad", detail="InvalidTemplate: property x")
    e.resource_index = index
    return e


# ---------- normal flow ----------

def test_request_gives_a_plan_and_deploys_nothing():
    w = World()
    r = w.service().handle_chat("s", "a storage account")
    assert r["type"] == "plan" and r["plan_id"] == "p_1"
    assert r["templates"][0]["bicep"] == GOOD
    assert r["templates"][0]["sources"][0]["title"] == DOC.title
    assert w.planned == [[{"compiled": GOOD}]] and w.deployed == []


def test_confirm_deploys_once():
    w = World(); s = w.service()
    s.handle_chat("s", "a storage account")
    assert s.handle_confirm("s", "p_1", True)["type"] == "status"
    assert s.handle_confirm("s", "p_1", True)["type"] == "error"
    assert w.deployed == ["p_1"]


def test_simultaneous_clicks_deploy_once():
    w = World(); s = w.service()
    s.handle_chat("s", "a storage account")
    with ThreadPoolExecutor(8) as pool:
        replies = list(pool.map(lambda _: s.handle_confirm("s", "p_1", True)["type"], range(8)))
    assert sorted(replies) == ["error"] * 7 + ["status"]
    assert w.deployed == ["p_1"]


def test_typed_yes_and_typed_no():
    for kind, expected, deployed in (("confirm", "status", ["p_1"]), ("cancel", "info", [])):
        w = World(action(), Intent(kind=kind)); s = w.service()
        s.handle_chat("s", "a storage account")
        assert s.handle_chat("s", "...")["type"] == expected
        assert w.deployed == deployed


def test_yes_without_a_plan_deploys_nothing():
    w = World(Intent(kind="confirm"))
    assert w.service().handle_chat("s", "yes")["type"] == "info"
    assert w.deployed == []


def test_cancel_button_and_wrong_plan_id():
    w = World(); s = w.service()
    s.handle_chat("s", "x")
    assert s.handle_confirm("s", "p_OLD", True)["type"] == "error"
    assert "Nothing was changed" in s.handle_confirm("s", "p_1", False)["text"]
    assert s.handle_confirm("s", "p_1", True)["type"] == "error"
    assert w.deployed == []


def test_question_is_answered():
    w = World(Intent(kind="question", answer="A folder."))
    assert w.service().handle_chat("s", "what?") == {"type": "info", "text": "A folder."}


def test_new_message_during_review_makes_a_new_plan():
    w = World(); s = w.service()
    s.handle_chat("s", "a storage account")
    assert s.handle_chat("s", "add versioning")["plan_id"] == "p_2"
    assert "a storage account\nadd versioning" == w.generated[-1][1]
    assert s.handle_confirm("s", "p_1", True)["type"] == "error"
    assert s.handle_confirm("s", "p_2", True)["type"] == "status"


def test_sessions_are_separate():
    w = World(); s = w.service()
    s.handle_chat("a", "x")
    assert s.handle_confirm("b", "p_1", True)["type"] == "error"
    assert s.state("b") == {}


# ---------- clarification ----------

def test_clarification_pauses_then_resumes():
    w = World(ask(), action()); s = w.service()
    assert s.handle_chat("s", "a storage") == {"type": "question", "text": "Which name?"}
    assert w.generated == []
    assert s.handle_chat("s", "shop")["type"] == "plan"
    history, current, text = w.parsed[1]
    assert history == [["user", "a storage"]] and text == "shop"
    assert current.missing_fields == ["name"]


def test_defaults_after_three_questions():
    w = World(ask()); s = w.service()
    assert [s.handle_chat("s", "x")["type"] for _ in range(4)] == ["question"] * 3 + ["plan"]
    assert any("Defaults used" in x for x in s.state("s")["plan"]["warnings"])


def test_guardrails_stop_before_the_llm_writes_anything():
    w = World(action({**STORAGE, "region": "eastus"}))
    assert "eastus" in w.service().handle_chat("s", "x")["text"]
    assert w.searches == [] and w.generated == []


# ---------- recovery ----------

def test_validation_error_is_sent_back_and_corrected():
    w = World(); w.validate_replies = [["line 3: BCP037"], []]
    r = w.service().handle_chat("s", "x")
    assert r["type"] == "plan" and r["warnings"] == []
    assert w.generated[1][2:] == (GOOD, ["line 3: BCP037"])
    assert "BCP037" in w.searches[1]


def test_what_if_error_is_sent_back_and_corrected():
    w = World(); w.plan_errors = [rejected_by_azure()]
    assert w.service().handle_chat("s", "x")["type"] == "plan"
    assert w.generated[1][3] == ["InvalidTemplate: property x"]


def test_only_the_rejected_resource_is_generated_again():
    w = World(action(WEBAPP, STORAGE)); w.plan_errors = [rejected_by_azure(1)]
    assert w.service().handle_chat("s", "x")["type"] == "plan"
    assert [g[0] for g in w.generated] == ["webapp", "storage", "storage"]


def test_reviewed_template_is_used_after_too_many_failures():
    w = World(); w.validate_replies = [["bad"]] * MAX_ATTEMPTS
    r = w.service().handle_chat("s", "x")
    assert len(w.generated) == MAX_ATTEMPTS
    assert r["templates"][0]["origin"] == "reference"
    assert r["templates"][0]["bicep"] == template_chunk(ResourceType.storage).text
    assert any("standard one" in x for x in r["warnings"])


def test_gives_up_when_even_the_reviewed_template_fails():
    w = World(); w.plan_errors = [rejected_by_azure() for _ in range(10)]
    r = w.service().handle_chat("s", "x")
    assert r["type"] == "error" and len(w.planned) == MAX_ATTEMPTS + 1
    assert w.deployed == []


def test_account_problem_is_not_retried():
    w = World(); w.plan_errors = [AzError("You are not signed in to Azure.")]; s = w.service()
    assert "not signed in" in s.handle_chat("s", "x")["text"]
    assert len(w.generated) == 1
    assert s.handle_chat("s", "again")["type"] == "plan"       # the session still works


def test_llm_outage_falls_back_without_retrying():
    w = World(); w.sources = [ConnectionError("down")]
    r = w.service().handle_chat("s", "x")
    assert r["type"] == "plan" and len(w.generated) == 1
    assert r["templates"][0]["origin"] == "reference"


def test_search_outage_never_generates_blindly(monkeypatch):
    w = World()
    monkeypatch.setattr(w, "search", lambda q, t: 1 / 0)
    r = w.service().handle_chat("s", "x")
    assert r["type"] == "plan" and w.generated == []


@pytest.mark.skipif(bicep_path() is None, reason="Bicep not installed")
def test_recovery_with_the_real_search_and_compiler():
    """Only the LLM and Azure are fake: an invented property is caught, then corrected."""
    reference = template_chunk(ResourceType.storage).text
    extra = ("\nresource blobService 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = {\n"
             "  parent: sa\n  name: 'default'\n  properties: {\n    %s: true\n  }\n}\n")
    answers = [extra % "versioningOn", extra % "isVersioningEnabled"]
    prompts = []

    def llm(system, user, schema):
        prompts.append(json.loads(user))
        return schema(bicep=reference + answers[len(prompts) - 1])

    w = World()
    w.search = Retriever(local_embedder(), client=chromadb.EphemeralClient()).search
    w.generate = lambda *args: generate(*args, llm=llm)
    w.validate = validate
    r = w.service().handle_chat("s", "a storage account with blob versioning")

    assert r["type"] == "plan" and r["templates"][0]["origin"] == "generated"
    assert "versioningOn" in prompts[1]["errors"][0]
    assert any("isVersioningEnabled" in d["text"] for d in prompts[0]["documentation"])
    assert "isVersioningEnabled" in json.dumps(w.planned[0][0])


# ---------- confirmation rules ----------

def test_cost_needs_a_second_confirmation():
    w = World(cost=80); s = w.service()
    s.handle_chat("s", "x")
    for _ in range(2):                                          # a double click is not enough
        assert s.handle_confirm("s", "p_1", True)["type"] == "cost_warning"
    assert w.deployed == []
    assert s.handle_confirm("s", "p_1", True, accept_cost=True)["type"] == "status"


def test_typed_yes_accepts_the_cost_only_after_the_warning():
    w = World(action(), Intent(kind="confirm"), cost=80); s = w.service()
    s.handle_chat("s", "x")
    assert s.handle_chat("s", "yes")["type"] == "cost_warning"
    assert s.handle_chat("s", "yes")["type"] == "status"


@pytest.mark.parametrize("typed", [True, False])
def test_expired_plan_is_refused(monkeypatch, typed):
    w = World(action(), Intent(kind="confirm")); s = w.service()
    s.handle_chat("s", "x")
    now = graph_module.time.time()
    monkeypatch.setattr(graph_module.time, "time", lambda: now + 601)
    r = s.handle_chat("s", "yes") if typed else s.handle_confirm("s", "p_1", True)
    assert "expired" in r["text"] and w.deployed == []


# ---------- deployment ----------

def test_status_until_done_then_a_fresh_request():
    w = World(); s = w.service()
    assert s.handle_status("s")["type"] == "info"
    s.handle_chat("s", "x"); s.handle_confirm("s", "p_1", True)
    assert "running" in s.handle_chat("s", "hello")["text"]
    assert s.handle_status("s")["state"] == "running"
    w.status_reply = {"state": "succeeded", "message": "Done", "outputs": {"sql_admin_password": "S3cret"}}
    assert s.handle_status("s")["outputs"]["sql_admin_password"] == "S3cret"
    assert "S3cret" not in str(s.state("s"))                    # never saved with the session
    assert s.handle_chat("s", "y")["type"] == "plan"
    assert w.parsed[-1][:2] == ([], None)                       # old resources are forgotten


def test_deploy_failure_is_reported(monkeypatch):
    w = World()
    monkeypatch.setattr(w, "deploy", lambda pid: (_ for _ in ()).throw(AzError("no")))
    s = w.service(); s.handle_chat("s", "x")
    assert "could not start" in s.handle_confirm("s", "p_1", True)["text"]


# ---------- the deploy engine runs what was previewed ----------

def test_engine_previews_and_deploys_the_same_template(monkeypatch):
    seen = []

    def az(args):
        with open(args[args.index("-f") + 1], encoding="utf-8") as f:
            seen.append((args[2], json.load(f)))
        return {}

    monkeypatch.setattr(engine, "run_az", az)
    plan = engine.plan(action(), [{"resources": ["generated"]}])
    engine.deploy(plan["plan_id"])
    assert seen == [("what-if", {"resources": ["generated"]}), ("create", {"resources": ["generated"]})]


@pytest.mark.parametrize("stderr, is_template", [
    ("ERROR: InvalidTemplate - property x", True),
    ("main.bicep(1,1) : Error BCP037: no", True),
    ("InvalidTemplateDeployment: QuotaExceeded", False),
    ("Please run 'az login'", False),
    ("something else", False),
])
def test_only_template_errors_are_worth_a_retry(stderr, is_template):
    assert bool(engine.template_error(stderr)) is is_template


def test_subscription_id_is_removed_from_errors():
    out = engine.template_error("InvalidTemplate /subscriptions/12345678-1234-1234-1234-123456789abc/x")
    assert "1234" not in out


# ---------- API ----------

def test_api_in_mock_mode(monkeypatch):
    import importlib

    from fastapi.testclient import TestClient
    monkeypatch.setenv("ASSISTANT_MODE", "mock")
    import app.main as main
    api = TestClient(importlib.reload(main).app)
    assert "Azure AI Assistant" in api.get("/").text
    plan = api.post("/chat", json={"session_id": "s", "message": "a web app"}).json()
    assert plan["type"] == "plan"
    r = api.post("/confirm", json={"session_id": "s", "plan_id": plan["plan_id"], "approve": True})
    assert r.json()["type"] == "status"
    assert api.get("/status/s").json()["type"] == "status"
