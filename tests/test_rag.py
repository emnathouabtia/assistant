import chromadb
import pytest

from app.contracts import ResourceType
from app.rag.documents import MAX_CHARS, load_corpus, split_markdown
from app.rag.embeddings import Embedder, local_embedder
from app.rag.retriever import Retriever
from scripts.evaluate_rag import evaluate

HEADER = "---\nresource_type: storage\nsource: https://example.test\n---\n# Page\n\n"


@pytest.fixture(scope="module")
def retriever():
    return Retriever(local_embedder(), client=chromadb.EphemeralClient())


def test_corpus_has_docs_and_templates_for_every_deployable_type():
    chunks = load_corpus()
    assert len({c.id for c in chunks}) == len(chunks)
    for rtype in ("webapp", "storage", "sql", "keyvault"):
        assert {c.kind for c in chunks if c.resource_type == rtype} == {"doc", "template"}


def test_markdown_is_split_by_heading():
    chunks = split_markdown("p", HEADER + "## One\ntext one\n\n## Two\ntext two\n")
    assert [c.title for c in chunks] == ["Page: One", "Page: Two"]
    assert "text two" not in chunks[0].text


def test_long_section_is_split_without_cutting_code():
    code = "```bicep\n" + "\n\n".join(["param x string"] * 80) + "\n```"
    body = "## Long\n" + ("word " * 300) + "\n\n" + code + "\n\n" + ("tail " * 100)
    chunks = split_markdown("p", HEADER + body)
    assert len(chunks) > 1
    assert all(c.text.count("```") in (0, 2) for c in chunks)
    assert sum(code in c.text for c in chunks) == 1
    assert all(len(c.text) < MAX_CHARS + 500 for c in chunks)


def test_search_is_limited_to_the_resource_type(retriever):
    found = retriever.search("blob versioning", "storage")
    assert len(found) == 5
    assert "Blob versioning" in found[0].title
    assert {c.resource_type for c in found} <= {"storage", "general"}
    assert all(c.resource_type != "storage" for c in retriever.search("blob versioning", "sql"))


def test_index_is_reused_and_rebuilt_when_the_model_changes(tmp_path):
    client = chromadb.PersistentClient(path=str(tmp_path))
    calls = []

    def embedder(name):
        return Embedder(name, lambda texts: calls.append(len(texts)) or local_embedder().embed(texts))

    for name in ("m1", "m1", "m2"):
        Retriever(embedder(name), client=client).search("logs", "webapp")
    total = len(load_corpus())
    assert calls == [total, 1, 1, total, 1]     # built, reused, rebuilt


def test_retrieval_quality_does_not_regress(retriever):
    scores, _ = evaluate(retriever)
    assert scores[5] >= 0.85                    # word matching only; a real model is measured apart


def test_openai_embedder_keeps_the_order(monkeypatch):
    from types import SimpleNamespace as NS
    from app.llm import client as llm
    from app.rag.embeddings import openai_embedder

    monkeypatch.setenv("EMBEDDING_MODEL", "my-embedding")
    seen = {}

    def create(**kwargs):
        seen.update(kwargs)
        return NS(data=[NS(index=1, embedding=[2.0]), NS(index=0, embedding=[1.0])])

    monkeypatch.setattr(llm, "_client", lambda: NS(embeddings=NS(create=create)))
    assert openai_embedder().embed(["a", "b"]) == [[1.0], [2.0]]
    assert seen["model"] == "my-embedding"
