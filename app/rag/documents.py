"""RAG step 1: turn the reference material into chunks.

Two kinds of sources:
  * docs      app/rag/corpus/*.md, notes based on the Azure documentation, split by heading
  * templates the reviewed Bicep templates of the registry, one chunk per template
"""
import re
from dataclasses import dataclass
from pathlib import Path

import app.infra  # noqa: F401  (registers the templates)
from app.infra.registry import REGISTRY

CORPUS_DIR = Path(__file__).parent / "corpus"
INFRA_DIR = Path(__file__).parents[1] / "infra"

# About 4 characters per token: 500 tokens per chunk, 50 tokens of overlap.
MAX_CHARS = 2000
OVERLAP_CHARS = 200


@dataclass(frozen=True)
class Chunk:
    id: str
    text: str
    resource_type: str   # "webapp", "storage", ... or "general"
    kind: str            # "doc" or "template"
    title: str
    source: str          # URL or file path, shown to the user


def _front_matter(text: str) -> tuple[dict, str]:
    match = re.match(r"---\n(.*?)\n---\n(.*)", text, re.S)
    if not match:
        raise ValueError("A corpus file must start with resource_type and source.")
    meta = dict(line.split(": ", 1) for line in match[1].splitlines())
    return meta, match[2]


def _split_long(text: str) -> list[str]:
    """Cut a long section between paragraphs, repeating the end of the previous part.

    A code block is one unit, even with blank lines inside: half a Bicep resource is useless.
    """
    if len(text) <= MAX_CHARS:
        return [text]
    units = [u.strip() for u in re.split(r"(```.*?```)|\n\n", text, flags=re.S) if u and u.strip()]
    parts, current = [], ""
    for unit in units:
        if current and len(current) + len(unit) > MAX_CHARS:
            parts.append(current)
            is_code = current.endswith("```")
            current = "" if is_code else current[-OVERLAP_CHARS:].split(" ", 1)[-1]
        current = f"{current}\n\n{unit}".strip()
    return parts + [current]


def split_markdown(name: str, text: str) -> list[Chunk]:
    meta, body = _front_matter(text.replace("\r\n", "\n"))
    page = re.search(r"^# (.+)$", body, re.M)[1]
    chunks = []
    for section in re.split(r"^## ", body, flags=re.M)[1:]:
        heading, content = section.split("\n", 1)
        for part in _split_long(content.strip()):
            chunks.append(Chunk(
                id=f"doc:{name}:{len(chunks)}",
                text=f"{page} - {heading}\n\n{part}",    # the title helps the search
                resource_type=meta["resource_type"], kind="doc",
                title=f"{page}: {heading}", source=meta["source"]))
    return chunks


def template_chunk(rtype) -> Chunk:
    """The reviewed template of a resource type, whole."""
    file = REGISTRY[rtype].file
    source = (INFRA_DIR / file).read_text(encoding="utf-8")
    return Chunk(id=f"template:{rtype.value}", text=source, resource_type=rtype.value,
                 kind="template", title=f"Reference template: {rtype.value}",
                 source=f"app/infra/{file}")


def load_corpus() -> list[Chunk]:
    chunks = [template_chunk(rtype) for rtype in REGISTRY]
    for path in sorted(CORPUS_DIR.glob("*.md")):
        chunks += split_markdown(path.stem, path.read_text(encoding="utf-8"))
    return chunks
