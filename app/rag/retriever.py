"""RAG step 3: store the vectors in Chroma and find the best passages for a request."""
import hashlib
import logging
import os
from threading import Lock

import chromadb
from chromadb.config import Settings

from app.rag.documents import Chunk, load_corpus
from app.rag.embeddings import Embedder, default_embedder

logger = logging.getLogger(__name__)

TOP_K = 5
PREFIX = "azure-ref-"


def open_client(path: str | None = None):
    path = path or os.getenv("RAG_INDEX_DIR") or ".chroma"
    return chromadb.PersistentClient(path=path, settings=Settings(anonymized_telemetry=False))


class Retriever:
    def __init__(self, embedder: Embedder | None = None, client=None,
                 chunks: list[Chunk] | None = None):
        self._embedder = embedder or default_embedder()
        self._client = client
        self._chunks = {c.id: c for c in (chunks if chunks is not None else load_corpus())}
        self._collection = None
        self._lock = Lock()

    def _index(self):
        """Build the index on first use, then reuse it.

        The name depends on the embedding model and on the content, so changing either one
        creates a new index instead of mixing vectors that cannot be compared.
        """
        with self._lock:
            if self._collection is not None:
                return self._collection
            client = self._client or open_client()
            content = repr((self._embedder.name, sorted(self._chunks.values(), key=lambda c: c.id)))
            name = PREFIX + hashlib.sha256(content.encode()).hexdigest()[:16]
            existing = {c.name for c in client.list_collections()}
            if name in existing:
                collection = client.get_collection(name, embedding_function=None)
                if collection.count() == len(self._chunks):
                    self._collection = collection
                    return collection
                client.delete_collection(name)      # interrupted build

            chunks = list(self._chunks.values())
            vectors = self._embedder.embed([c.text for c in chunks])
            collection = client.create_collection(
                name, embedding_function=None, configuration={"hnsw": {"space": "cosine"}})
            collection.add(ids=[c.id for c in chunks], embeddings=vectors,
                           metadatas=[{"resource_type": c.resource_type} for c in chunks])
            logger.info("RAG index built: %d chunks, model %s", len(chunks), self._embedder.name)
            self._collection = collection
            return collection

    def search(self, query: str, resource_type: str, k: int = TOP_K) -> list[Chunk]:
        """The k closest passages about this resource type, or about Bicep in general."""
        found = self._index().query(
            query_embeddings=self._embedder.embed([query]), n_results=k,
            where={"resource_type": {"$in": [resource_type, "general"]}}, include=["distances"])
        return [self._chunks[i] for i in found["ids"][0]]
