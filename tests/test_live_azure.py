"""Real what-if previews. Nothing is created and nothing is billed, but `az login` is needed.

    RUN_AZURE_TESTS=1 pytest tests/test_live_azure.py
"""
import os
import re

import pytest

from app.contracts import Intent, ResourceType
from app.generation.validate import validate
from app.infra import deploy as engine
from app.rag.documents import CORPUS_DIR, template_chunk

pytestmark = pytest.mark.skipif(os.getenv("RUN_AZURE_TESTS") != "1",
                                reason="set RUN_AZURE_TESTS=1 to call Azure")

EXPECTED = {
    "webapp": {"Microsoft.Web/serverfarms", "Microsoft.Web/sites", "Microsoft.Web/sites/config"},
    "storage": {"Microsoft.Storage/storageAccounts",
                "Microsoft.Storage/storageAccounts/blobServices"},
    "sql": {"Microsoft.Sql/servers", "Microsoft.Sql/servers/databases",
            "Microsoft.Sql/servers/databases/backupShortTermRetentionPolicies"},
    "keyvault": {"Microsoft.KeyVault/vaults"},
}


@pytest.mark.parametrize("name", EXPECTED)
def test_azure_accepts_the_adapted_template(name):
    """The reviewed template plus the first example of the documentation, as the LLM would do."""
    rtype = ResourceType(name)
    doc = (CORPUS_DIR / f"{name}.md").read_text(encoding="utf-8")
    example = re.search(r"```bicep\n(.*?)```", doc, re.S)
    compiled, problems = validate(rtype, template_chunk(rtype).text + "\n" + (example[1] if example else ""))
    assert problems == []

    intent = Intent.model_validate({"kind": "action", "resources": [{"type": name, "name": "citest"}]})
    plan = engine.plan(intent, [compiled])
    assert {c["resource"] for c in plan["summary"]} >= EXPECTED[name], plan["summary"]
    assert all(c["change"] == "Create" for c in plan["summary"]
               if "citest" in c["name"]), plan["summary"]


def test_azure_rejection_is_recognised_as_a_template_error():
    template = {"$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#",
                "contentVersion": "1.0.0.0", "resources": [], "parameters": {}}   # no parameter declared
    intent = Intent.model_validate({"kind": "action", "resources": [{"type": "storage", "name": "citest"}]})
    with pytest.raises(engine.AzError) as error:
        engine.plan(intent, [template])
    assert error.value.detail and error.value.resource_index == 0
