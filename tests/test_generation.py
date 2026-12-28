import json
import re

import pytest

from app.contracts import ResourceSpec, ResourceType
from app.generation.generate import build_query, generate
from app.generation.validate import bicep_path, validate
from app.rag.documents import CORPUS_DIR, load_corpus, template_chunk

T = ResourceType
DEPLOYABLE = [T.webapp, T.storage, T.sql, T.keyvault]
needs_bicep = pytest.mark.skipif(bicep_path() is None, reason="Bicep not installed")


def reference(rtype):
    return template_chunk(rtype).text


def snippets():
    for rtype in DEPLOYABLE:
        text = (CORPUS_DIR / f"{rtype.value}.md").read_text(encoding="utf-8")
        for i, code in enumerate(re.findall(r"```bicep\n(.*?)```", text, re.S)):
            yield pytest.param(rtype, code, id=f"{rtype.value}-{i}")


@needs_bicep
@pytest.mark.parametrize("rtype", DEPLOYABLE)
def test_reference_templates_are_valid(rtype):
    compiled, problems = validate(rtype, reference(rtype))
    assert problems == [] and compiled["resources"]


@needs_bicep
@pytest.mark.parametrize("rtype, code", list(snippets()))
def test_every_documentation_example_is_valid(rtype, code):
    assert validate(rtype, reference(rtype) + "\n" + code)[1] == []


@needs_bicep
@pytest.mark.parametrize("rtype, old, new, expected", [
    (T.webapp, "httpsOnly: true", "httpsOnly: false", "httpsOnly"),
    (T.webapp, "    httpsOnly: true\n", "", "httpsOnly"),
    (T.webapp, "ftpsState: 'Disabled'", "ftpsState: 'AllAllowed'", "ftpsState"),
    (T.webapp, "name: skuName", "name: 'P3v3'", "keep sku"),
    (T.webapp, "name: skuName", "name: skuName\n    capacity: 10", "keep sku"),
    (T.webapp, "name: siteName", "name: 'someone-elses-site'", "keep name"),
    (T.webapp, "  'B1'\n", "  'B1'\n  'P3v3'\n", "parameters"),
    (T.webapp, "httpsOnly: true", "httpsOnly: true\n    madeUp: 1", "BCP037"),
    (T.webapp, "sites@2023-12-01", "sites@2099-01-01", "BCP081"),
    (T.storage, "allowBlobPublicAccess: false", "allowBlobPublicAccess: true", "allowBlobPublicAccess"),
    (T.storage, "location: location", "location: 'eastus'", "keep location"),
    (T.sql, "maxSizeBytes: 2147483648", "maxSizeBytes: 1073741824", "maxSizeBytes"),
    (T.sql, "output databaseName string = db.name", "output databaseName string = adminPassword", "password"),
    (T.sql, "output databaseName string = db.name",
     "var leak = adminPassword\noutput databaseName string = leak", "password"),
    (T.sql, "maxSizeBytes: 2147483648",
     "maxSizeBytes: 2147483648\n    createMode: 'Copy'\n    sourceDatabaseId: server.id", "createMode"),
    (T.webapp, "reserved: true", "reserved: true\n    targetWorkerCount: 10", "targetWorkerCount"),
    (T.keyvault, "tenantId: tenantId", "tenantId: tenantId\n    accessPolicies: []", "accessPolicies"),
    (T.keyvault, "enableRbacAuthorization: true", "enableRbacAuthorization: false", "enableRbacAuthorization"),
])
def test_unsafe_or_invented_changes_are_rejected(rtype, old, new, expected):
    source = reference(rtype)
    assert old in source
    compiled, problems = validate(rtype, source.replace(old, new, 1))
    assert compiled is None
    assert any(expected.lower() in p.lower() for p in problems), problems


@needs_bicep
@pytest.mark.parametrize("rtype, extra, expected", [
    (T.storage, "resource x 'Microsoft.Network/publicIPAddresses@2023-09-01' = {\n"
                "  name: 'x'\n  location: location\n}", "not allowed here"),
    (T.sql, "resource x 'Microsoft.Sql/servers/firewallRules@2021-11-01' = {\n  parent: server\n"
            "  name: 'all'\n  properties: {\n    startIpAddress: '0.0.0.0'\n"
            "    endIpAddress: '255.255.255.255'\n  }\n}", "not allowed here"),
    (T.webapp, "resource x 'Microsoft.Web/sites/config@2023-12-01' = {\n  parent: site\n"
               "  name: 'web'\n  properties: {\n    minTlsVersion: '1.0'\n  }\n}", "minTlsVersion"),
    (T.storage, "resource b 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = {\n"
                "  parent: sa\n  name: 'default'\n}\n"
                "resource c 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01'"
                " = [for i in range(0, 500): {\n  parent: b\n  name: 'box${i}'\n}]", "loops"),
    (T.storage, "resource c 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01'"
                " = {\n  name: 'otheraccount/default/files'\n}", "use parent"),
    (T.webapp, "resource x 'Microsoft.Web/sites/config@2023-12-01' = {\n  parent: site\n"
               "  name: 'appsettings'\n  properties: {\n    DB_PASSWORD: 'hunter2'\n  }\n}", "secret"),
])
def test_unsafe_extra_resources_are_rejected(rtype, extra, expected):
    problems = validate(rtype, reference(rtype) + "\n" + extra)[1]
    assert any(expected in p for p in problems), problems


@pytest.mark.parametrize("line", [
    "var x = loadTextContent('../../.env')",
    "var x = sys.loadFileAsBase64('x')",
    "output k string = sa.listKeys().keys[0].value",
    "output k string = listKeys(sa.id, '2023-05-01').keys[0].value",
    "module m 'br:example.azurecr.io/x:v1' = {\n  name: 'm'\n}",
    "resource o 'Microsoft.KeyVault/vaults@2023-07-01' existing = {\n  name: 'o'\n}",
])
def test_dangerous_features_are_refused_before_compiling(line, monkeypatch):
    from app.generation import validate as module
    monkeypatch.setattr(module, "compile_bicep", lambda s: pytest.fail("must not compile"))
    assert validate(T.storage, reference(T.storage) + "\n" + line)[1]


@needs_bicep
@pytest.mark.parametrize("rtype, old, new", [
    (T.webapp, "ftpsState: 'Disabled'",
     "ftpsState: 'Disabled'\n      alwaysOn: true\n      healthCheckPath: '/health'"),
    (T.storage, "allowBlobPublicAccess: false", "allowBlobPublicAccess: false\n    accessTier: 'Cool'"),
    (T.sql, "maxSizeBytes: 2147483648",
     "maxSizeBytes: 2147483648\n    collation: 'SQL_Latin1_General_CP1_CI_AS'"),
    (T.keyvault, "enableSoftDelete: true", "enableSoftDelete: true\n    networkAcls: {\n"
     "      bypass: 'AzureServices'\n      defaultAction: 'Deny'\n    }"),
])
def test_useful_settings_are_accepted(rtype, old, new):
    source = reference(rtype)
    assert old in source
    assert validate(rtype, source.replace(old, new, 1))[1] == []


@needs_bicep
def test_renaming_a_variable_is_accepted():
    source = reference(T.webapp).replace("siteName =", "fullName =").replace("name: siteName", "name: fullName")
    assert validate(T.webapp, source)[1] == []


def test_prompt_contains_reference_docs_and_errors():
    seen = {}

    def llm(system, user, schema):
        seen.update(json.loads(user))
        return schema(bicep="param x string")

    passages = [c for c in load_corpus() if c.resource_type == "storage"]
    out = generate(ResourceSpec(type="storage", name="shop"), "with versioning", passages,
                   previous="old", errors=["line 3: BCP037"], llm=llm)
    assert out == "param x string"
    assert seen["reference_template"] == reference(T.storage)
    assert seen["previous_attempt"] == "old" and seen["errors"] == ["line 3: BCP037"]
    assert any("versioning" in d["title"] for d in seen["documentation"])
    assert all(d["text"] != reference(T.storage) for d in seen["documentation"])   # not sent twice


def test_errors_are_part_of_the_search():
    query = build_query(ResourceSpec(type="webapp", name="shop"), "logs please", ["BCP037 x"])
    assert "logs please" in query and "BCP037 x" in query
