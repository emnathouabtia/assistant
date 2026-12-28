"""Check a generated Bicep template before Azure ever sees it.

1. The text must not use Bicep features that read local files, download modules or read keys.
2. It must compile. Type warnings count as errors: they reveal invented properties.
3. The compiled result must respect the policy, which compares it to the reviewed
   reference template: same parameters, and same name, location, size and identity for the
   main resources. The model may only add settings and a few allowed child resources.

The compiled JSON is returned: what was checked here is exactly what gets deployed.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
from functools import lru_cache
from pathlib import Path

from app.contracts import ResourceType
from app.rag.documents import template_chunk

COMPILE_TIMEOUT_SECONDS = 60
MAX_SOURCE_CHARS = 20_000
MAX_PROBLEMS = 10

FORBIDDEN = {
    r"\bload[A-Z]\w*": "load functions (they read local files)",
    r"\blist[A-Z]?\w*\s*\(|\bgetSecret\b": "list and getSecret functions (they read keys)",
    r"\b(module|import|extension|provider|targetScope|existing)\b":
        "module, import, extension, provider, targetScope and existing",
    r"\b(union|createObject|json|shallowMerge|reference)\s*\(":
        "union, createObject, json, shallowMerge and reference (write the values directly)",
}

# Child resources the model may add, with the maximum number of each.
EXTRA_RESOURCES = {
    ResourceType.webapp: {"microsoft.web/sites/config": 3},
    ResourceType.storage: {
        "microsoft.storage/storageaccounts/blobservices": 1,
        "microsoft.storage/storageaccounts/blobservices/containers": 10,
        "microsoft.storage/storageaccounts/managementpolicies": 1},
    ResourceType.sql: {
        "microsoft.sql/servers/databases/backupshorttermretentionpolicies": 1},
    ResourceType.keyvault: {},
}

# Properties the model may add to a main resource. The others could raise the cost
# (targetWorkerCount), copy another database (createMode) or open the access.
EXTRA_PROPERTIES = {
    "microsoft.web/sites": {"clientAffinityEnabled"},
    "microsoft.storage/storageaccounts": {"accessTier", "allowSharedKeyAccess", "networkAcls"},
    "microsoft.sql/servers/databases": {"collation", "requestedBackupStorageRedundancy"},
    "microsoft.keyvault/vaults": {"enablePurgeProtection", "networkAcls"},
}

SECRET_NAME = re.compile(r"password|passwd|secret|token|api_?key|account_?key|connection_?string", re.I)

# Wherever one of these properties appears, only the safe values are accepted.
SAFE_VALUES = {
    "httpsonly": [True], "supportshttpstrafficonly": [True],
    "allowblobpublicaccess": [False], "publicaccess": ["None"],
    "mintlsversion": ["1.2", "1.3"], "scmmintlsversion": ["1.2", "1.3"],
    "minimaltlsversion": ["1.2", "1.3"], "minimumtlsversion": ["TLS1_2", "TLS1_3"],
    "ftpsstate": ["Disabled"], "remotedebuggingenabled": [False],
    "enablerbacauthorization": [True], "enablesoftdelete": [True],
}
# Decided by the reference template, never by the model.
FIXED_FIELDS = ("name", "location", "sku", "identity", "kind", "tags")


class CompilerMissing(Exception):
    """Bicep is not installed. Asking the model again would not help."""


def bicep_path() -> str | None:
    exe = "bicep.exe" if os.name == "nt" else "bicep"
    installed_by_az = Path.home() / ".azure" / "bin" / exe
    return shutil.which("bicep") or (str(installed_by_az) if installed_by_az.exists() else None)


def compile_bicep(source: str) -> tuple[dict | None, list[str]]:
    """Return (compiled template, problems)."""
    bicep = bicep_path()
    if bicep is None:
        raise CompilerMissing("Bicep is not installed. Run: az bicep install")
    with tempfile.TemporaryDirectory() as folder:       # empty: there is nothing to read
        path = Path(folder) / "main.bicep"
        path.write_text(source, encoding="utf-8")
        try:
            p = subprocess.run([bicep, "build", str(path), "--stdout"], capture_output=True,
                               encoding="utf-8", errors="replace",
                               timeout=COMPILE_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            return None, ["The template took too long to compile."]
    # "C:\...\main.bicep(12,3) : Warning BCP037: The property ..."
    problems = [f"line {line}: {text}" for line, text in re.findall(
        r"\((\d+),\d+\) : (?:Error [\w-]+|Warning BCP\d+): (.+)", p.stderr)]
    if p.returncode != 0:
        return None, problems or ["The template does not compile."]
    return json.loads(p.stdout), problems


@lru_cache
def _reference(rtype: ResourceType) -> dict:
    compiled, _ = compile_bicep(template_chunk(rtype).text)
    return compiled


def _resolve(value, variables: dict):
    """Replace variables by their value, so that renaming one changes nothing."""
    if isinstance(value, dict):
        return {k: _resolve(v, variables) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve(v, variables) for v in value]
    if isinstance(value, str) and value.startswith("["):
        whole = re.fullmatch(r"\[variables\('(\w+)'\)\]", value)
        if whole and whole[1] in variables:
            return _resolve(variables[whole[1]], variables)

        def inline(match):
            inner = _resolve(variables.get(match[1]), variables)
            if isinstance(inner, str):
                return inner[1:-1] if inner.startswith("[") else f"'{inner}'"
            return match[0]
        return re.sub(r"variables\('(\w+)'\)", inline, value)
    return value


def _resources(template: dict) -> list[dict]:
    found = template.get("resources", [])
    found = list(found.values()) if isinstance(found, dict) else found
    return [_resolve(r, template.get("variables", {})) for r in found]


def _parameters(template: dict) -> dict:
    return {name: {k: v for k, v in p.items() if k != "metadata"}
            for name, p in template.get("parameters", {}).items()}


def _walk(node, path=""):
    if isinstance(node, dict):
        for key, value in node.items():
            here = f"{path}.{key}".lstrip(".")
            yield here, key, value
            yield from _walk(value, here)
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from _walk(value, f"{path}[{i}]")


def _is_child_of(child, parents: list[str]) -> bool:
    """The name of a child must be built from the name of a resource of this template.

    `parent: sa` compiles to format('{0}/{1}', <name of sa>, 'default').
    """
    match = re.fullmatch(r"\[format\('\{0\}(?:/\{\d\})+', (.*)\)\]", str(child))
    return bool(match) and any(match[1].startswith(p[1:-1] + ", ") for p in parents)


def check_policy(rtype: ResourceType, template: dict) -> list[str]:
    reference = _reference(rtype)
    problems = []

    if _parameters(template) != _parameters(reference):
        problems.append("Declare exactly the parameters of the reference template, with the same "
                        "types, defaults and decorators: " + ", ".join(_parameters(reference)))

    main = {r["type"].lower(): r for r in _resources(reference)}
    limits = {**{t: 1 for t in main}, **EXTRA_RESOURCES[rtype]}
    parents = [r["name"] for t, r in main.items() if t.count("/") == 1]
    counts: dict[str, int] = {}
    for r in _resources(template):
        kind = r.get("type", "").lower()
        counts[kind] = counts.get(kind, 0) + 1
        if kind not in limits:
            problems.append(f"Resource type {r.get('type')} is not allowed here.")
            continue
        for field in ("copy", "scope", "condition"):
            if field in r:
                problems.append(f"{r['type']}: loops, scopes and conditions are not allowed.")
        if not isinstance(r.get("properties", {}), dict):
            problems.append(f"{r['type']}: write the properties directly in the resource.")
            continue

        for path, key, value in _walk(r):
            if key.startswith("["):
                problems.append(f"{r['type']}: property names must be written directly.")
            safe = SAFE_VALUES.get(key.lower())
            if safe and not any(value is s or value == s and type(value) is type(s) for s in safe):
                problems.append(f"{r['type']}: {path} must be {' or '.join(map(str, safe))}.")
            if SECRET_NAME.search(key) and key != "administratorLoginPassword" \
                    and isinstance(value, str) and value:
                problems.append(f"{r['type']}: do not write a secret in {path}.")
            if (isinstance(value, str) and "adminPassword" in value
                    and key != "administratorLoginPassword"):
                problems.append(f"{r['type']}: adminPassword must not be used in {path}.")

        if kind not in main:
            if not _is_child_of(r.get("name"), parents):
                problems.append(f"{r['type']}: use parent with a resource of this template.")
        else:
            expected = main[kind]
            allowed = set(expected.get("properties", {})) | EXTRA_PROPERTIES.get(kind, set())
            for name in set(r.get("properties", {})) - allowed:
                problems.append(f"{r['type']}: the property {name} is not allowed.")
            for field in FIXED_FIELDS:
                if r.get(field) != expected.get(field):
                    problems.append(f"{r['type']}: keep {field} exactly as in the reference template.")
            # Everything the reference sets must still be there: security settings, tier, size.
            have = {p: v for p, _, v in _walk(r["properties"])} if "properties" in r else {}
            for path, key, value in _walk(expected.get("properties", {})):
                if isinstance(value, (dict, list)):
                    if type(have.get(path)) is not type(value):
                        problems.append(f"{r['type']}: keep properties.{path}.")
                elif key.lower() in SAFE_VALUES:
                    if path not in have:            # its value was checked above
                        problems.append(f"{r['type']}: keep properties.{path}.")
                elif have.get(path) != value:
                    problems.append(f"{r['type']}: keep properties.{path} as in the reference template.")

    for kind, r in main.items():
        if not counts.get(kind):
            problems.append(f"The resource {r['type']} is missing.")
    for kind, count in counts.items():
        if count > limits.get(kind, count):
            problems.append(f"Too many {kind} resources (maximum {limits[kind]}).")
    if "adminPassword" in json.dumps(
            _resolve(template.get("outputs", {}), template.get("variables", {}))):
        problems.append("Outputs must not contain the password.")
    return problems


def validate(rtype: ResourceType, source: str) -> tuple[dict | None, list[str]]:
    """Return (compiled template, []) if the template is acceptable, else (None, problems)."""
    if len(source) > MAX_SOURCE_CHARS:
        return None, ["The template is too long."]
    problems = [f"Do not use {what}." for pattern, what in FORBIDDEN.items()
                if re.search(pattern, source)]
    if problems:
        return None, problems
    compiled, problems = compile_bicep(source)
    if compiled is not None and not problems:
        problems = check_policy(rtype, compiled)
    return (None, problems[:MAX_PROBLEMS]) if problems else (compiled, [])
