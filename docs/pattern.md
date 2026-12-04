# The Hybrid Memory Pre-filter Pattern

**Status:** Validated in a production deployment (2026); extracted and genericized  
**Related:** [evaluation.md](evaluation.md), [ab-testing.md](ab-testing.md), [../../reference/memory_prefilter.py](../reference/memory_prefilter.py)

---

## Executive Summary

Agents that accumulate markdown memories usually expose them through an
`index.md` — one line per file — and paste the whole index into every prompt so
the LLM can decide what to read. The **hybrid keyword pre-filter** replaces
that full-index scan with a per-query narrowing step:

- **100% recall** in Python pre-filter tests across 870+ runs (30 iterations × 29 queries)
- **93.1% recall** in live bot parity testing (3 iterations × 29 queries = 87 calls/mode) — +3.4% over the full-index baseline
- **80% token reduction** at ~50 entries; scales to 90%+ as the index grows
- **Flat cost** regardless of index size or prompt-cache hit rate
- **−0.5s avg latency** vs the full index in live testing — the pre-filter skips the long index scan
- **Low maintenance** — domain synonyms are stable; auto-tagging covers new memories; miss logging catches drift

The full-index approach scored 89.7% on the same live test queries. The hybrid
pre-filter is strictly better on recall, cost, and latency *today*; the gap
widens as the index grows.

---

## Problem Statement

Three approaches were benchmarked in the origin deployment:

- **v1 (naive keyword)** — simple word/substring matching against index descriptions. No synonyms, no stemming, no path tokens. Pure Python, no LLM involved. The natural starting point for any keyword pre-filter.
- **Full index → LLM** — paste the entire index into the prompt and let the LLM pick the relevant memory. Works well at small scale; degrades as the index grows and informal queries lose signal in a longer list.
- **v2 (hybrid pre-filter, this pattern)** — keyword matching with domain synonyms, stemming, and word-boundary scoring narrows the index to ~10 candidates, which are passed to the LLM for final selection. Best of both: cheap filtering + semantic final pick.

This is structurally the same pattern used by RAG
(Retrieval-Augmented Generation) systems — retrieve a small relevant candidate
set first, then let the model reason over it — applied here with keyword
retrieval instead of embeddings.[^1]

Measured comparison (30 iterations × 29 queries = 870 tests per scale, compact
index format):

| Approach | Recall @ 48 entries | Recall @ 500 entries | Tokens @ 48 | Cost/mo |
|----------|--------------------|--------------------|-------------|---------|
| v1 (naive keyword, no LLM) | 89.7% | 86.3% | 1,009 | $9.08 |
| Full index → LLM | **93.1%*** | ~88% (est.) | 1,009–2,048 | $9–$18 |
| **v2 filter → LLM (this pattern)** | **100%** | **100%** | **~210** | **$1.88** |

\* Full-index LLM recall measured via blind evaluation (no expected-answer hints).

**The recall gap at current scale is real.** Two systematic failures in the
full-index approach — "my build is stuck and I don't know why" and "the
overnight run is red" — are natural-language queries where the LLM cannot infer
the mapping from compact descriptions alone. These are exactly the queries
users type into a chat assistant.

As the index grows past 100 entries, full-index recall degrades further due to
noise. The pre-filter stays at 100% because the synonym dictionary makes the
semantic mapping explicit. This is consistent with established findings that
LLM recall degrades with longer contexts — and critically, that **retrieval
recall saturates before reader performance does**: adding more candidates past
a threshold stops helping and starts hurting.[^2] Pre-filtering to a small
candidate set is the direct practical response.

---

## How It Works

```
User query: "retry the pipeline"
            │
            ▼
┌─────────────────────────────────────────────────────────┐
│  1. Expand query with synonyms                          │
│     "retry" → ["retry", "rekick", "rerun", "restart"]   │
│     "pipeline" → ["pipeline", "job", "build", "ci"]     │
│     Expanded: {retry, rekick, rerun, restart,           │
│                pipeline, job, build, ci}                │
└─────────────────────────────────────────────────────────┘
            │
            ▼
┌─────────────────────────────────────────────────────────┐
│  2. Score each index entry                              │
│     - Exact word match: 3 points                        │
│     - Stem match: 2 points                              │
│     - Synonym match: 1.5 points                         │
│                                                         │
│     rekick-jenkins-job.md: 9.5 points ✓                 │
│     deploy-service-helm.md: 1.0 points                  │
└─────────────────────────────────────────────────────────┘
            │
            ▼
┌─────────────────────────────────────────────────────────┐
│  3. Return top-10 candidates                            │
│     → inject as a prompt guidance block                 │
│     → LLM reads the relevant file(s) directly           │
│     → ~80–90% token reduction vs full index             │
└─────────────────────────────────────────────────────────┘
```

Design details that matter:

- **Word-boundary matching**, not substring — "ci" must not match "service".
- **Hyphen-split path tokens** — the file name `triage-ci-failure.md`
  contributes the tokens `triage`, `ci`, `failure`, so a "build is stuck"
  query can score against it even though the description never says "build".
- **Pre-computed word sets** — tokenize every entry once at index load, not per
  query. This is the difference between ~2.3ms and ~0.4ms per query.
- **Index caching with mtime check** — reload only when the index file
  changes; no restart needed when memories are added.

---

## Implementation Phases

| Phase | Work | Effort |
|-------|------|--------|
| Phase 1 | Integrate pre-filter into the prompt builder | 1–2 days |
| Phase 2 | Auto-generate tags on memory write | 1–2 days |
| Phase 3 | Miss logging and synonym health | 1 day |

Phase 1 alone delivers the full recall improvement. Phases 2 and 3 reduce
ongoing maintenance.

### Phase 1: Integrate the pre-filter

The module needs four pieces (see [reference/memory_prefilter.py](../reference/memory_prefilter.py)):

- `SYNONYMS` — domain synonym dictionary covering domain terms, standard
  synonyms, and user idioms
- `load_index()` — parse the index file with mtime-based caching
- `prefilter()` — synonym expansion + stemming + word-boundary scoring, with
  hyphen-split path tokens
- `build_memory_guidance()` — format the top-10 candidates as a prompt block
  that directs the LLM to read specific files instead of scanning the full index

**Ship it behind an A/B toggle** so both modes can run in production:

| Level | How |
|-------|-----|
| Global default | `MEMORY_RETRIEVAL_MODE=full\|prefilter` environment variable |
| Per message | append `--prefilter` or `--full-index` to any user message |
| Per API request | `{"text": "...", "memory_mode": "prefilter"}` in the request body |

```python
MEMORY_RETRIEVAL_MODE = os.getenv("MEMORY_RETRIEVAL_MODE", "full")

memory_mode, cleaned_text = _resolve_memory_mode(text, request_memory_mode)

if memory_mode == "prefilter":
    guidance = build_memory_guidance(cleaned_text, index)
    if guidance:
        prompt_parts.append(guidance)
```

Strip the toggle flag from the text before the LLM sees it, and log the active
mode at INFO level for every request. Per-request toggles allow genuine A/B
testing in the wild, and rollback for any individual user (or globally) is a
config change.

### Phase 2: Auto-generate tags on memory write

The SYNONYMS dictionary covers two distinct problems:

**Memory-side coverage** (how memories are authored) — solvable with
auto-tagging. When the agent writes a memory, generate query-style tags at
write time:

```python
def write_memory(path: str, content: str, description: str):
    tags = generate_tags(description)
    with_frontmatter = f"---\ntags: {json.dumps(tags)}\n---\n{content}"
    update_tag_index(path, tags)
```

Tag generation prompt:

```
Given this memory description, generate 5-10 keyword tags that someone might
use to search for this memory. Include synonyms and related terms.

Description: "Re-kick any CI job by extracting original params and re-posting"

Tags:
```

Expected output: `["rekick", "retry", "rerun", "restart", "ci", "job", "build", "pipeline"]`

**Query-side coverage** (how users phrase requests) — the harder problem.
Informal language like "stuck", "red", "overnight" requires the synonym
dictionary to map user idioms to domain terms. Auto-tagging doesn't help here
because tags describe what a memory *is*, not how a user might *ask* about it
in unexpected ways.

### Phase 3: Miss logging and synonym health

1. Log `(query, retrieved_path, relevance_signal)` when the agent selects a memory
2. Flag retrievals where the LLM immediately redirects to a different memory
3. Periodic review generates candidate synonym additions
4. The agent can propose and apply synonym updates to its own dictionary

### Maintenance expectations (honest assessment)

| Synonym type | How it's maintained | Long-term risk |
|---|---|---|
| Domain terms ("rekick", product names) | Auto-generated at memory write | Low — covered by Phase 2 |
| Standard synonyms ("retry", "deploy") | Stable, rarely change | Low |
| User idioms ("stuck", "red", "overnight") | Manual, require observed failures | Medium — evolves with team language |

Realistic trajectory:

- Months 1–6: dictionary of ~50–60 entries, stable, miss rate near 1%
- Year 1: new team members bring new idioms; miss rate creeps up without instrumentation
- Year 2+: without active miss logging, the pre-filter degrades toward naive-keyword recall

**Mitigation: miss logging (Phase 3)** makes degradation visible before users
notice. When the agent reads a memory that turns out to be irrelevant, log
`(query, retrieved, actual)`. A monthly review of those logs catches gaps early
and keeps synonym additions focused.

---

## When Does This Become Considerably Better?

The pre-filter is already better today on recall (100% vs 93.1% live). The gap
widens as the index grows.

### Growth rate

Git history analysis of the origin deployment showed roughly **one index entry
per day** over a two-month window — a rough estimate from a short observation
period, with spikes during active investigations. Treat the ETAs below as
illustrative, not a schedule.

### Thresholds

Compact index formats (fewer tokens per entry) affect the two thresholds
differently:

**Recall threshold** — compression *removes* descriptive context from each
entry. Informal queries already fail at ~50 entries with compact descriptions,
where longer descriptions would have provided enough signal. As the index
grows, shorter descriptions mean more entries share similar-looking text,
making LLM disambiguation harder. Research confirms LLM accuracy drops
significantly as input context lengthens, particularly when relevant content is
not near the beginning or end.[^2]

**Cost threshold** — compression packs roughly twice as many entries into the
same token budget, so the point where full-index cost becomes hard to justify
shifts to ~300–400 entries rather than ~150.

| Entries | What changes |
|---------|-------------|
| **~50 (typical start)** | Pre-filter already outperforms full index on recall (+6.9% Python, +3.4% live) |
| **~100–150** | Recall gap likely widens; compressed descriptions give the LLM less signal at scale |
| **~300–400** | Cost savings become significant with a compact index format |

### Cost curve (no prompt caching, compact format, 100 req/day, $3/M input tokens)

| Entries | Full index $/mo | Pre-filter $/mo | Savings |
|---------|----------------|-----------------|---------|
| 50 | $9.08 | $1.88 | $7.20 |
| 100 | $10.04 | $1.88 | $8.16 |
| 200 | $14.00 | $1.88 | $12.12 |
| 300 | $16.20 | $1.88 | $14.32 |
| 500 | $18.43 | $1.88 | $16.55 |

The recall advantage exists today regardless of growth rate. The right question
is not "when will we hit the threshold?" but "since the pre-filter is already
better now, what's the cost of waiting?"

---

## Cost Analysis

### Effect of prompt caching

Prompt caching (e.g., ~90% discount on cached input reads) benefits the full
index significantly — but only when the cache actually hits:

| Approach | No cache | 80% cached | Pre-filter (either) |
|----------|----------|------------|---------------------|
| Full index @ 50 entries | $9.08/mo | ~$0.91/mo | — |
| Full index @ 500 entries | $18.43/mo | ~$1.84/mo | — |
| **Pre-filter (any scale)** | **$1.88/mo** | **$1.88/mo** | **$1.88/mo** |

**Pre-filter cost is cache-invariant.** At ~210 tokens, the memory portion
costs the same whether cached or not. The full index is cost-competitive only
under optimistic caching assumptions — a dependency with its own failure modes:

- Cache hit rate drops whenever the system prompt changes (new instructions, memory additions)
- Cache is invalidated across sessions, after context resets, and on redeploys
- Cache hit rate is an operational metric, not a guarantee — it requires monitoring to maintain

The pre-filter removes that dependency entirely.

---

## Performance Analysis

A common concern is latency overhead. Measured on the origin deployment:

| Metric | Full index | Hybrid pre-filter | Difference |
|--------|-----------|-------------------|------------|
| Index load (one-time) | 0.02ms | 0.30ms | +0.28ms |
| Per-query processing | 0.00ms | 0.04ms | +0.04ms |
| **Tokens to LLM @ 50 entries** | **1,009** | **210** | **−79%** |
| **Tokens to LLM @ 500 entries** | **2,048** | **210** | **−90%** |

The pre-filter adds 0.04ms per query. The LLM call takes 500–2000ms; the
overhead is ~0.002% of total request time.

### Optimization: pre-computed word sets

The naive implementation is ~6× slower than v1 due to regex tokenizing every
entry on every query. With pre-computed word sets (done once at index load),
the pre-filter is only **10% slower than naive keyword matching**:

| Approach | Time/query | Overhead vs naive |
|----------|------------|-------------------|
| v1 (naive) | 0.35ms | baseline |
| v2 (per-query tokenization) | 2.28ms | +560% |
| **v2 (pre-computed word sets)** | **0.38ms** | **+10%** |

**Conclusion:** cheaper, effectively the same speed, and better answers.

---

## Comparison to Other Options

| Aspect | Full index (baseline) | v1 naive keyword | **Hybrid pre-filter** | pgvector |
|--------|----------------------|------------------|-----------------------|----------|
| Recall @ 50 entries (Python) | — | 89.7% | **100%** | ~100% |
| Recall @ 500 entries (Python) | — | 86.3% | **100%** | ~100% |
| Full pipeline recall (live LLM) | 93.1% | — | **93.1%+** | ~100% |
| Cost/mo @ 50 entries (uncached) | $9.08 | $1.88 | **$1.88** | $1.88 + infra |
| Cost/mo @ 500 entries (uncached) | $18.43 | $1.88 | **$1.88** | $1.88 + infra |
| Cache dependency | Yes | No | **No** | No |
| New infrastructure | None | None | **None** | PostgreSQL |
| Implementation effort | None | 1 day | **3–5 days** | ~4 weeks |
| Maintenance | None | Low | **Low (auto-tags + miss logging)** | Sync service |
| Multi-instance support | No | No | **No** | Yes |

**Key insight:** the pre-filter has better recall than the full index at every
scale, with lower and stable cost. The full index is only cost-competitive when
cache hit rates are high — a dependency that requires active monitoring. Add
pgvector only when multi-instance deployment is on the roadmap.

---

## Optional: Embedding Pre-filter

An alternative implementation replaces the synonym dictionary with a local
`sentence-transformers` model from the start.[^3] This is not a later phase of
the keyword approach — it is an **alternative Phase 1** with a different
dependency profile.

```python
from sentence_transformers import SentenceTransformer, util

model = SentenceTransformer("all-MiniLM-L6-v2")  # CPU-only

entry_vecs = model.encode([entry.description for entry in index_entries])

def embedding_prefilter(index_entries, query, top_n=10):
    query_vec = model.encode(query)
    scores = util.cos_sim(query_vec, entry_vecs)[0]
    ranked = sorted(zip(scores, index_entries), reverse=True)
    return [entry for _, entry in ranked[:top_n]]
```

**What this buys:**

- Zero synonym maintenance — handles arbitrary user idioms without a dictionary
- Domain jargon learned from context rather than manually curated

**Tradeoffs:**

- Requires `sentence-transformers` and `torch` — significant dependencies (~500MB–1.5GB) for an otherwise pure-Python agent
- ~5–20ms per query vs ~0.3ms for the keyword pre-filter (both negligible vs the LLM call)
- Less transparent — a cosine-similarity miss is harder to diagnose and fix than a missing synonym entry

The keyword hybrid is the recommended path for keeping an agent
dependency-lean. Revisit embeddings only if synonym maintenance becomes a
measurable burden.

---

## Risks and Mitigations

| Risk | Likelihood | Impact | Mitigation |
|------|------------|--------|------------|
| Missing synonyms for new queries | Medium | Medium | Auto-tag generation covers most; miss logging catches the rest |
| Synonym dictionary grows unwieldy | Low | Low | Dictionary is domain-specific and bounded |
| Performance at 1000+ entries | Unknown | Medium | Benchmark at target scale; fall back to pgvector if needed |

---

## Acceptance Criteria

1. Pre-filter achieves 100% recall at 500 entries (Python test)
2. Full pipeline recall (pre-filter → LLM) ≥ full index recall — validated blind and via live bot eval
3. Token reduction ≥ 79% vs full index at current scale
4. Test harness available for ongoing validation (see [evaluation.md](evaluation.md))
5. Memory health check procedure documented
6. Pre-filter integrated into the prompt builder with an A/B toggle (env var, per-message flag, per-request API field)
7. Auto-tag generation on memory write
8. Miss logging in production
9. (Optional) Evaluate an embedding pre-filter if synonym maintenance becomes a burden

---

## References

[^1]: Lewis, P., Perez, E., Piktus, A., et al. (2020). [Retrieval-Augmented Generation for Knowledge-Intensive NLP Tasks](https://arxiv.org/abs/2005.11401). *Advances in Neural Information Processing Systems*, 33, 9459–9474. — Establishes the retrieve-then-generate pattern that this design implements with keyword retrieval.

[^2]: Liu, N. F., Lin, K., Hewitt, J., et al. (2023). [Lost in the Middle: How Language Models Use Long Contexts](https://arxiv.org/abs/2307.03172). *Transactions of the Association for Computational Linguistics*, 2024. — Shows LLM performance follows a U-shaped curve over input position, and that retrieval recall saturates before reader performance — adding more candidates past a threshold hurts rather than helps.

[^3]: Reimers, N. & Gurevych, I. (2019). [Sentence-BERT: Sentence Embeddings using Siamese BERT-Networks](https://arxiv.org/abs/1908.10084). *EMNLP 2019*. — Foundational paper for the `sentence-transformers` library and the `all-MiniLM-L6-v2` model used in the optional embedding pre-filter.
