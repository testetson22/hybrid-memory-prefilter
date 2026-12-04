"""Synthetic scale benchmark for the hybrid memory pre-filter.

Builds a synthetic memory index at multiple scales, runs a fixed query set with
known expected results, and compares:

    v1 — naive keyword matching: word overlap against description words only.
         No synonyms, no stemming, no path tokens. Entries with zero overlap
         are never retrieved, so colloquial queries miss.

    v2 — the hybrid pre-filter from memory_prefilter.py: synonym expansion,
         stem matching, and hyphen-split path tokens.

This is a mechanical demonstration of the retrieval gap on informal queries
("my build is stuck", "the overnight run is red") and of the flat per-query
cost of the pre-filter as the index grows. It is NOT a reproduction of the
production measurements in docs/evaluation.md — the synonym dictionary here is
tuned to this synthetic corpus, exactly as a real deployment tunes it to
observed queries.

Usage:

    python3 benchmark.py
    python3 benchmark.py --scales 48,100,200,500 --top-n 10 --runs 50
"""

from __future__ import annotations

import argparse
import time

from memory_prefilter import (
    STOPWORDS,
    build_memory_guidance,
    parse_index,
    prefilter,
    query_terms,
    tokenize,
)

BASE_ENTRIES: list[tuple[str, str]] = [
    ("procedures/rekick-jenkins-job.md", "Re-kick any Jenkins job by extracting the original build parameters and re-posting"),
    ("procedures/triage-ci-failure.md", "Systematic CI failure triage: parse the console log, identify the root cause, choose next steps"),
    ("procedures/review-pr-mr.md", "Structured six-phase code review for a GitHub pull request or GitLab merge request"),
    ("procedures/check-cluster-health.md", "Check Kubernetes cluster health: nodes, pods, operators, events, and storage"),
    ("procedures/deploy-service-helm.md", "Deploy a service to the cluster with Helm: chart selection, values, rollback"),
    ("procedures/port-forward-service.md", "Access an in-cluster service from your workstation via kubectl port-forward"),
    ("procedures/file-jira-bug.md", "File a bug in the issue tracker from a CI failure with repro steps and links"),
    ("procedures/post-to-chat.md", "Post a message or result summary to the team chat channel"),
    ("procedures/store-analysis-db.md", "Store triage results in PostgreSQL for trend analysis"),
    ("procedures/rotate-credentials.md", "Rotate an API token in the team vault and update consumers"),
    ("procedures/rollback-deployment.md", "Roll back a deployment to the previous revision and verify stability"),
    ("reference/ci-patterns.md", "Known CI failure patterns, flaky builds and tests, and proven fixes"),
    ("reference/repo-map.md", "Key repositories, their purpose, and which branches matter"),
    ("facts/people.md", "Team roster: who works on which subsystem, timezones, and specialties"),
    ("facts/environments.md", "Known environments and clusters: states, quirks, and access methods"),
    ("facts/oncall.md", "On-call rotation, escalation paths, and paging policy"),
    ("facts/releases.md", "Release calendar, version policy, and freeze windows"),
    ("research/bot-best-practices.md", "Research notes on chat bot integration patterns: webhooks, auth, rate limits"),
]

QUERIES: list[tuple[str, str]] = [
    ("retry the pipeline", "procedures/rekick-jenkins-job.md"),
    ("rerun the nightly build", "procedures/rekick-jenkins-job.md"),
    ("my build is stuck and I don't know why", "procedures/triage-ci-failure.md"),
    ("the overnight run is red", "procedures/triage-ci-failure.md"),
    ("why did the nightly job fail", "procedures/triage-ci-failure.md"),
    ("is the cluster up", "procedures/check-cluster-health.md"),
    ("the cluster is unhealthy", "procedures/check-cluster-health.md"),
    ("who is on the team", "facts/people.md"),
    ("who works on the orchestrator", "facts/people.md"),
    ("code review the changes", "procedures/review-pr-mr.md"),
    ("review my pull request", "procedures/review-pr-mr.md"),
    ("port forward to the database", "procedures/port-forward-service.md"),
    ("access the service from my laptop", "procedures/port-forward-service.md"),
    ("deploy the service with helm", "procedures/deploy-service-helm.md"),
    ("roll back the deployment", "procedures/rollback-deployment.md"),
    ("file a bug for this failure", "procedures/file-jira-bug.md"),
    ("post a message to the team channel", "procedures/post-to-chat.md"),
    ("where are triage results stored", "procedures/store-analysis-db.md"),
    ("rotate my api token", "procedures/rotate-credentials.md"),
    ("what repos do we own", "reference/repo-map.md"),
    ("who is on call tonight", "facts/oncall.md"),
    ("when is the next release", "facts/releases.md"),
    ("known flaky tests", "reference/ci-patterns.md"),
    ("chat integration research", "research/bot-best-practices.md"),
]


def build_index_text(scale: int) -> str:
    """Base entries plus neutral filler entries up to the requested scale.

    Filler vocabulary deliberately shares no words with the query set, so
    filler entries score zero and never crowd the top-N. The benchmark
    isolates the semantic gap, not ranking noise.
    """
    lines = [f"- {path}  # {desc}" for path, desc in BASE_ENTRIES]
    for i in range(1, max(scale - len(BASE_ENTRIES), 0) + 1):
        lines.append(f"- facts/subsystem-{i}.md  # Subsystem {i} notes: inventory, ownership record, and dashboard index")
    return "\n".join(lines) + "\n"


def naive_prefilter(query: str, raw_entries: list[tuple[str, str]], top_n: int) -> list[str]:
    """v1 baseline: plain word overlap against description words only."""
    terms = [w for w in tokenize(query) if len(w) >= 2 and w not in STOPWORDS]
    scored = []
    for path, desc in raw_entries:
        desc_words = set(tokenize(desc))
        score = sum(1 for term in terms if term in desc_words)
        if score > 0:
            scored.append((score, path))
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    return [path for _, path in scored[:top_n]]


def run_scale(scale: int, top_n: int, runs: int) -> dict:
    index_text = build_index_text(scale)
    index = parse_index(index_text)
    raw_entries = [(e.path, e.description) for e in index]

    v1_hits = sum(
        1 for query, expected in QUERIES if expected in naive_prefilter(query, raw_entries, top_n)
    )
    v2_hits = sum(
        1 for query, expected in QUERIES if any(path == expected for path, _, _ in prefilter(query, index, top_n))
    )

    guidance_chars = [
        len(build_memory_guidance(query, index, top_n) or "") for query, _ in QUERIES
    ]
    v2_tokens = sum(guidance_chars) / len(guidance_chars) / 4
    full_tokens = len(index_text) / 4

    start = time.perf_counter()
    for _ in range(runs):
        for query, _ in QUERIES:
            naive_prefilter(query, raw_entries, top_n)
    v1_ms = (time.perf_counter() - start) / (runs * len(QUERIES)) * 1000

    start = time.perf_counter()
    for _ in range(runs):
        for query, _ in QUERIES:
            prefilter(query, index, top_n)
    v2_ms = (time.perf_counter() - start) / (runs * len(QUERIES)) * 1000

    return {
        "scale": scale,
        "v1_recall": v1_hits / len(QUERIES),
        "v2_recall": v2_hits / len(QUERIES),
        "full_tokens": full_tokens,
        "v2_tokens": v2_tokens,
        "v1_ms": v1_ms,
        "v2_ms": v2_ms,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Synthetic scale benchmark: naive vs hybrid pre-filter")
    parser.add_argument("--scales", default="48,100,200,500", help="comma-separated index sizes (default: 48,100,200,500)")
    parser.add_argument("--top-n", type=int, default=10, help="candidate set size (default: 10)")
    parser.add_argument("--runs", type=int, default=20, help="timing passes over the query set (default: 20)")
    args = parser.parse_args()

    scales = [int(s) for s in args.scales.split(",")]
    print("=" * 88)
    print("HYBRID MEMORY PRE-FILTER BENCHMARK - synthetic corpus")
    print(f"queries: {len(QUERIES)}    recall metric: expected file in top-{args.top_n}")
    print("v1: naive keyword (description words only)    v2: hybrid (synonyms + stems + path tokens)")
    print("=" * 88)
    print(f"{'Scale':>6}    {'v1 Recall':>10}    {'v2 Recall':>10}    {'Full tok/req':>13}    {'v2 tok/req':>11}    {'v1 ms/q':>8}    {'v2 ms/q':>8}")
    for scale in scales:
        r = run_scale(scale, args.top_n, args.runs)
        print(
            f"{r['scale']:>6}    {r['v1_recall']:>9.1%}    {r['v2_recall']:>9.1%}    "
            f"{r['full_tokens']:>13.0f}    {r['v2_tokens']:>11.0f}    {r['v1_ms']:>8.3f}    {r['v2_ms']:>8.3f}"
        )
    print("=" * 88)
    print("Synthetic demonstration of retrieval mechanics, not a reproduction of the")
    print("production measurements in docs/evaluation.md.")


if __name__ == "__main__":
    main()
