"""RAG step 2: turn text into vectors.

`openai_embedder` is the real one. `local_embedder` needs no network: it only compares
words, not meaning, and is used by the tests and the mock mode.
"""
import hashlib
import math
import os
import re
from collections import Counter
from dataclasses import dataclass
from typing import Callable

LOCAL_DIMENSIONS = 1024


@dataclass(frozen=True)
class Embedder:
    name: str                                        # part of the index name
    embed: Callable[[list[str]], list[list[float]]]


def _local(texts: list[str]) -> list[list[float]]:
    vectors = []
    for text in texts:
        vector = [0.0] * LOCAL_DIMENSIONS
        for word, count in Counter(re.findall(r"[a-z0-9]{3,}", text.lower())).items():
            slot = int(hashlib.md5(word.encode()).hexdigest(), 16) % LOCAL_DIMENSIONS
            vector[slot] += 1 + math.log(count)
        norm = math.sqrt(sum(v * v for v in vector)) or 1.0
        vectors.append([v / norm for v in vector])
    return vectors


def local_embedder() -> Embedder:
    return Embedder("local-words", _local)


def openai_embedder() -> Embedder:
    from app.llm import client as llm

    model = os.getenv("EMBEDDING_MODEL") or "text-embedding-3-small"

    def embed(texts: list[str]) -> list[list[float]]:
        reply = llm._client().embeddings.create(model=model, input=texts,
                                                timeout=llm.TIMEOUT_SECONDS)
        return [item.embedding for item in sorted(reply.data, key=lambda d: d.index)]

    return Embedder(model, embed)


def default_embedder() -> Embedder:
    return local_embedder() if os.getenv("LLM_PROVIDER") == "stub" else openai_embedder()
