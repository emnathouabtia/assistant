"""Measure retrieval: is the expected passage in the top k?

    python -m scripts.evaluate_rag            uses the configured embedding model
    LLM_PROVIDER=stub python -m scripts.evaluate_rag     offline, word matching only
"""
import json
from pathlib import Path

from dotenv import load_dotenv

from app.rag.retriever import TOP_K, Retriever

EVAL_SET = Path(__file__).parents[1] / "app" / "rag" / "eval_set.json"


def evaluate(retriever: Retriever) -> tuple[dict[int, float], list[str]]:
    cases = json.loads(EVAL_SET.read_text(encoding="utf-8"))
    ranks, missed = [], []
    for case in cases:
        titles = [c.title for c in retriever.search(case["query"], case["type"])]
        rank = next((i for i, t in enumerate(titles, 1) if case["expect"] in t), None)
        ranks.append(rank)
        if rank is None:
            missed.append(case["query"])
    return {k: sum(r is not None and r <= k for r in ranks) / len(cases)
            for k in (1, 3, TOP_K)}, missed


if __name__ == "__main__":
    load_dotenv()
    retriever = Retriever()
    scores, missed = evaluate(retriever)
    print("embedding model:", retriever._embedder.name)
    for k, score in scores.items():
        print(f"hit rate @{k}: {score:.0%}")
    for query in missed:
        print("missed:", query)
