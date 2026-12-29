"""Measure local search against one known relevant DOI per query. Read-only."""

import argparse
import json
import math
import statistics
import time
from contextlib import closing
from pathlib import Path

from fridica_scholar import _native
from fridica_scholar.embedding import load_encoder, load_reranker
from fridica_scholar.semantic import SemanticLibrary


class QueryCache:
    """Keep query vectors on the CPU so the reranker can reuse the same GPU."""

    def __init__(self, encoder, cases):
        self.profile = encoder.profile
        self.vectors = {query: encoder.query(query) for query, _ in cases}

    def query(self, query):
        return self.vectors[query]


def load_cases(path):
    data = json.loads(path.read_bytes())
    if not isinstance(data, list) or not data:
        raise ValueError("Provide a nonempty array of query and DOI pairs")
    cases = []
    for row in data:
        if not isinstance(row, dict) or not all(
            isinstance(row.get(k), str) and row[k].strip() for k in ("query", "doi")
        ):
            raise ValueError("Each case requires a query and DOI")
        doi = row["doi"].strip().lower()
        if _native.publication_doi(doi) != doi:
            raise ValueError("Use a bare publication DOI")
        cases.append((row["query"].strip(), doi))
    if len({q for q, _ in cases}) != len(cases):
        raise ValueError("Provide exactly one target per distinct query")
    return cases


def measure(client, cases, *, include_rankings=False, **models):
    ranks, times, rankings = [], [], []
    for query, doi in cases:
        start = time.monotonic()
        response = client.search(query, limit=10, **models)
        times.append(time.monotonic() - start)
        if models and response.get("fallback"):
            raise RuntimeError("Vector retrieval unavailable for this profile")
        if "reranker" in models and not response.get("reranked"):
            raise RuntimeError("Reranking unavailable for this query")
        hits = response["results"][:10]
        ranks.append(next((i for i, hit in enumerate(hits, 1) if hit.get("doi") == doi), None))
        if include_rankings:
            # Keep only bibliographic data and scores. Evidence may contain private excerpts.
            fields = ("doi", "title", "score", "rerank_score", "match_type")
            rankings.append(
                {
                    "query": query,
                    "target_doi": doi,
                    "seconds": times[-1],
                    "results": [
                        {"rank": i, **{k: hit.get(k) for k in fields}}
                        for i, hit in enumerate(hits, 1)
                    ],
                }
            )
    summary = {
        "ranks": ranks,
        "recall_at_10": sum(r is not None for r in ranks) / len(ranks),
        "ndcg_at_10": sum(1 / math.log2(r + 1) for r in ranks if r) / len(ranks),
        "median_seconds": statistics.median(times),
        "p95_seconds": sorted(times)[math.ceil(0.95 * len(times)) - 1],
    }
    if include_rankings:
        summary["rankings"] = rankings
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", type=Path)
    parser.add_argument("--model", required=True)
    parser.add_argument("--device", default="cpu")
    parser.add_argument("--dimensions", type=int)
    parser.add_argument("--revision")
    parser.add_argument("--reranker")
    parser.add_argument(
        "--include-rankings",
        action="store_true",
        help="Include private queries and every returned title, DOI, rank and score in JSON",
    )
    args = parser.parse_args()
    cases = load_cases(args.cases)
    client = SemanticLibrary(timeout=120)

    def evaluate(**models):
        return measure(client, cases, include_rankings=args.include_rankings, **models)

    results = {"lexical": evaluate()}
    with closing(
        load_encoder(
            args.model, device=args.device, dimensions=args.dimensions, revision=args.revision
        )
    ) as encoder:
        results["hybrid"] = evaluate(encoder=encoder)
        if args.reranker:
            cache = QueryCache(encoder, cases)
    if args.reranker:
        with closing(load_reranker(args.reranker, device=args.device)) as ranker:
            results["reranked_cached_query"] = evaluate(encoder=cache, reranker=ranker)
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
