# Hybrid Memory Pre-filter

A lightweight retrieval pattern for LLM agents with growing markdown memory
libraries: a **keyword pre-filter with domain synonyms** narrows the memory
index to a small candidate set per query, and the LLM makes the final pick from
that set instead of scanning the full index.

This is the retrieve-then-generate structure of RAG, applied with plain keyword
retrieval — no embeddings, no vector database, no new infrastructure. It was
extracted and genericized from a production deployment (a chat-based
CI-assistant bot with a ~50-entry markdown memory index) where it was validated
with a three-layer evaluation harness.

## The Problem

Agents that keep long-lived memories typically ship a `memories/index.md`
listing every memory file with a one-line description. The naive approach sends
that full index in every prompt and lets the LLM choose which files to read.
This works at ~20 entries and degrades from there:

- **Recall drops as the index grows** — longer lists give the LLM more ways to
  pick the wrong entry, and compact descriptions lose the signal needed to
  distinguish a *procedure* from a *reference*.
- **Cost grows linearly** — every request pays for the full index, cached or not.
- **Informal queries fail** — "my build is stuck" matches nothing when every
  description says "triage CI failures".

## The Approach

```
User query: "retry the pipeline"
            │
            ▼
┌────────────────────────────────────────────────────┐
│ 1. Expand query with domain synonyms               │
│    retry → {retry, rekick, rerun, restart}         │
│    pipeline → {pipeline, job, build, ci}           │
└────────────────────────────────────────────────────┘
            │
            ▼
┌────────────────────────────────────────────────────┐
│ 2. Score each index entry                          │
│    exact word match    3.0 pts                     │
│    stem match          2.0 pts                     │
│    synonym match       1.5 pts                     │
└────────────────────────────────────────────────────┘
            │
            ▼
┌────────────────────────────────────────────────────┐
│ 3. Top-10 candidates → prompt guidance block       │
│    LLM reads the relevant file(s) directly         │
│    instead of scanning the full index              │
└────────────────────────────────────────────────────┘
```

The synonym dictionary is the key ingredient: it makes the mapping from user
idioms ("stuck", "red", "overnight") to domain terms ("failure", "nightly")
explicit, which closes the semantic gap that naive keyword matching cannot.

## Measured Results (origin deployment)

Measured on the production bot this pattern was developed in — a ~50-entry
memory index, an LLM at ~$3/M input tokens, 100 requests/day:

| Approach | Recall @ 48 | Recall @ 500 | Tokens/req @ 500 | Cost/mo |
|----------|-------------|--------------|-------------------|---------|
| v1 naive keyword (no LLM) | 89.7% | 86.3% | 2,048 | $18.43 |
| Full index → LLM | 93.1% | ~88% (est.) | 2,048 | $18.43 |
| **Hybrid pre-filter → LLM** | **100%** | **100%** | **~210** | **$1.88** |

Additional live-bot measurements: **+3.4% recall** and **−0.5s latency** vs the
full-index baseline, with per-query filter overhead of **~0.04ms**. The full
evidence, including what it does *not* show, is in [docs/evaluation.md](docs/evaluation.md).

## Quick Start

The reference implementation is dependency-free Python (3.9+):

```bash
# Try it against the bundled example index
python3 reference/memory_prefilter.py reference/example_index.md \
    "my build is stuck and I don't know why"

# Run the synthetic scale benchmark (compares naive vs hybrid at 48–500 entries)
python3 reference/benchmark.py
```

Use it in an agent's prompt builder:

```python
from reference.memory_prefilter import load_index, build_memory_guidance

index = load_index("memories/index.md")          # mtime-cached, reloads on change
guidance = build_memory_guidance(user_query, index, top_n=10)
if guidance:
    prompt_parts.append(guidance)                # replaces the full index block
```

Index format — one line per memory file:

```markdown
- procedures/triage-ci-failure.md  # Systematic CI failure triage: parse the console log, find the root cause
- facts/people.md  # Team roster: who works on which subsystem, timezones, specialties
```

## Repository Layout

```
hybrid-memory-prefilter/
├── README.md                       # This file
├── docs/
│   ├── pattern.md                  # The strategy: design, phases, cost, tradeoffs
│   ├── evaluation.md               # Three-layer evaluation methodology and evidence
│   └── ab-testing.md               # A/B-testing a query-time transform
└── reference/
    ├── memory_prefilter.py         # Dependency-free reference implementation
    ├── benchmark.py                # Synthetic scale benchmark (recall, tokens, latency)
    └── example_index.md            # Small example index for manual testing
```

## When To Use This

- Your agent loads a memory index (or all memories) into every prompt
- The index has more than ~50 entries, or grows over time
- Queries arrive in informal, human language, not exact domain vocabulary
- You want zero new infrastructure and a debuggable retrieval layer

## When To Look Elsewhere

- **Multi-instance deployments with concurrent memory writes** — graduate to a
  database (pgvector) once you outgrow single-instance, git-based memories
- **Arbitrary natural-language queries with no stable vocabulary** — a local
  embedding model (`sentence-transformers`) trades the synonym dictionary for
  ~500MB+ of dependencies; see [docs/pattern.md](docs/pattern.md#optional-embedding-pre-filter)
- **Very small indexes (<20 entries)** — the full index is fine; don't add a
  retrieval layer yet

## Origin

This pattern was developed and validated in 2026 on a production CI-assistant
bot and genericized for reuse. The measured numbers in the docs come from that
deployment; the reference implementation reproduces the scoring model
(synonym expansion, stemming, word-boundary matching, hyphen-split path tokens)
but the benchmark runs on synthetic data.

## License

Not yet published. Add a `LICENSE` file (MIT if the reference code matters,
CC-BY-4.0 for docs-only) before making this repository public.
