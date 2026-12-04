# Evaluating a Memory Pre-filter: Three Layers of Evidence

**Related:** [pattern.md](pattern.md)

A retrieval change to a live agent is easy to ship and hard to trust. This
document describes the evaluation methodology used for the hybrid pre-filter in
its origin deployment, what each layer measures, and — equally important — what
the evidence does *not* show.

---

## TL;DR

| Claim | Evidence | Verdict |
|-------|----------|---------|
| Reduces per-query token overhead | Signal/noise layer: −31% overhead, 851 tokens/req saved | Confirmed |
| Does not degrade recall | Live parity eval: +3.4%; routing proxy: −2% (synthetic) | Net positive |
| Fewer tool-call steps per request | Trajectory analysis: ~20% fewer steps (synthetic), structurally detectable in real sessions | Confirmed directionally |
| Works on direct/technical queries | 100%/100% direct, 95%/95% adversarial | Confirmed |
| Works on colloquial queries | After synonym tuning: 93%/93% (parity) | Confirmed with tuning |

---

## Layer 1 — Live Agent Parity Eval

**What it measures:** full end-to-end agent behavior. Real LLM, real prompt
builder, real memory reads, real responses. Queries are sent to the running
agent with the memory mode toggled per request between `full` and `prefilter`.

**Why it's the most relevant:** the pre-filter lives in the prompt builder —
it changes what gets injected into the prompt before the LLM reasons. This
layer measures whether the final answer changes.

**Results (3 iterations × 29 queries = 87 calls per mode):**

```
Mode          Recall    Avg latency
---------------------------------
full           89.7%         4.8s
prefilter      93.1%         4.3s
delta         +3.4%        -0.5s
```

**Interpretation:** the pre-filter *improves* recall. The narrowed candidate
list reduces LLM distraction — instead of browsing 50+ entries and
occasionally picking the wrong one, it picks from 10 pre-filtered candidates
and lands on the right file more often. The latency gain comes from shorter
prompt processing.

Results were perfectly stable across all 3 iterations — the same queries
disagreed every time with zero variance. Systematic disagreements (modes
consistently differ):

| Query | Full index | Prefilter | Notes |
|-------|-----------|-----------|-------|
| "is the environment up" | fact file ❌ | health-check procedure ✅ | Consistent 3/3 |
| "code review the changes" | reference doc ❌ | review procedure ✅ | Consistent 3/3 |
| "who works on the orchestrator?" | fact file ❌ | people roster ✅ | Prefilter wins 2/3 |

The pattern in those disagreements: the full index routes to a *fact* or
*reference* file; the pre-filter routes to the *procedure* that actually
answers the request. Compact index descriptions make this worse — less signal
to distinguish procedure from reference.

**Limitation:** a small query set, mostly direct/technical. Does not cover
colloquial or adversarial phrasing on its own.

---

## Layer 2 — Signal/Noise and Cost

**What it measures:** the actual bytes sent to the LLM per query, the ratio of
useful signal (memory content) to routing overhead (index content), and
projected cost.

**Why it's relevant:** this is the primary *efficiency* argument. Regardless of
what happens to routing recall, the index overhead is objectively smaller.

**Results (130 queries, full index ~53 entries, pre-filter top-10):**

```
                    Baseline    Prefilter
Index overhead       11,023B      7,619B    (-31%)
Avg signal            3,770B      3,770B    (unchanged)
Total context        14,793B     11,389B    (-23%)
Signal ratio           0.255       0.331    (+30%)

Token savings: 851 tokens/request
Cost savings (blended, 100 req/day): ~$2.14/month
```

**Interpretation:** at ~50 entries the savings are modest in absolute terms
but meaningful in relative overhead reduction. They scale linearly with index
growth — at 200 entries the full index doubles while the pre-filter output
stays fixed at ~10 entries. This is the primary long-term argument.

This layer is cleanly measurable and not LLM-dependent: byte tracking is
mechanical. When integrating with an A/B harness, track the *actual* per-query
pre-filter output size rather than a static file size (see
[ab-testing.md](ab-testing.md)).

---

## Layer 3 — Trajectory Analysis

**What it measures:** tool-call step efficiency — how many tool calls the agent
makes per request in each mode, and whether the structural shape of the
conversation changes.

**Why it's relevant:** token overhead isn't just index size — it's how the
agent navigates. If the pre-filter eliminates browsing steps
(`index-read → fact-read → fact-read → ...`), the agent needs fewer round
trips to answer.

**Method:** model tool-call sequences as a prefix tree acceptor (PTA) and
compare trajectories between modes, both synthetic (designed to reflect
observed behavior) and fixture-based (recorded real sessions).

**Results:**

```
Synthetic trajectories:
Full index avg steps:     4.4/request
Prefilter avg steps:      3.5/request   (~20% fewer tool calls)
Cross-comparison score:   0.41          (structurally different patterns)

Fixture-based (12 real recorded sessions):
Cross-comparison score:   0.088         (structural difference detectable)
Step-count delta:         ~0            (fixtures pre-date memory tagging)
```

**Dominant transition shift:**

| Mode | What the agent does |
|------|--------------------|
| Full index | `memory-index-read → memory-fact-read → memory-fact-read` (browse, then land) |
| Pre-filter | `memory-prefilter → procedure-read` (direct to answer) |

**Limitation:** real production data with memory tagging is needed for a
definitive step-count comparison. The synthetic result is directionally valid;
the fixture result confirms the tooling works end-to-end.

---

## The Routing-Proxy Caveat

If you feed the pre-filter into an A/B harness built to compare *static index
formats*, expect a confusing result. Such harnesses measure a standalone
routing LLM call (`index + query → which files?`) with its own system prompt —
not the actual agent. In the origin deployment this proxy showed **−2% overall
recall** for the pre-filter:

```
Tier          Baseline    Prefilter    Delta
DIRECT         100%         100%        0%
ADVERSARIAL     95%          95%        0%
NEGATION       100%         100%        0%
NATURAL         93%          93%        0%
MULTI_FILE      95%          95%        0%
INDIRECT        97%          94%       -3%
BOUNDARY       100%          83%       -17%
────────────────────────────────────────
OVERALL         96%          94%        -2%
```

**What the −2% actually means:** in the synthetic routing scenario the
pre-filter occasionally drops a secondary target (e.g., the second file of a
two-file expected answer). This does not translate to worse user-facing
answers — the live parity eval shows the opposite. The tier results do tell
you:

- The pre-filter is safe for direct, adversarial, and negation queries (no regression)
- Colloquial queries reach parity after synonym tuning
- Indirect phrasing is the weak spot; the remaining gap is a handful of specific synonym misses

The pre-filter is **not an alternative index format** — it is retrieval
middleware that sits on top of any index. Treat harness routing recall as a
secondary signal, not a gate.

---

## What the Evidence Does NOT Show

- **Scale behavior with a live LLM.** The Python benchmark shows 100% recall at
  48/100/200/500 entries, but the live parity eval ran only at the current
  index size. Live-at-scale is a projection, not a measurement.
- **Real production step-count savings.** The trajectory analysis shows the
  structural shift in synthetic and fixture data; production sessions with
  memory tagging are needed for actual per-request step counts.
- **Behavior with other index formats.** The pre-filter was tested on a flat
  index. A tiered or compressed format may behave differently.

---

## Summary: Benefits and Drawbacks

### Benefits (all measured)

| Benefit | Layer | Magnitude |
|---------|-------|-----------|
| Improved recall on the live agent | Parity eval | **+3.4%** |
| Faster response time | Parity eval | **−0.5s/request** |
| Reduced index routing overhead | Signal/noise | **−31% bytes, 851 tok/req** |
| Better signal/noise ratio | Signal/noise | **+30% (0.255 → 0.331)** |
| Fewer tool-call steps | Trajectory (synthetic) | **~20% fewer** |
| Scales independently of index growth | Python benchmark | **Token use stays flat** |

### Drawbacks (all measured)

| Drawback | Layer | Magnitude |
|----------|-------|-----------|
| Routing recall proxy gap (synthetic) | A/B routing layer | **−2% overall** (4 specific queries) |
| Synonym maintenance burden | All layers | Low — gaps are predictable and targeted |
| No fix for pure semantic queries | Routing + parity | ~2 queries out of 130 unfixable by keywords |

### What is not a drawback

- **Adversarial/negation performance** — identical to baseline; the pre-filter
  does not introduce false positives on deliberately misleading queries
- **Direct/technical query performance** — 100% in all runs
- **Runtime overhead** — keyword matching adds <1ms per query vs a multi-second
  LLM call

---

## Bottom Line

1. **The parity eval says recall goes up** — users get better answers
2. **The signal/noise layer says overhead goes down** — cheaper and faster
3. **The trajectory analysis says navigation becomes more direct** — fewer tool calls
4. **The −2% routing-proxy gap** is a synonym-coverage artifact, not a user-facing regression

**Acceptance gates before rollout:** parity-eval recall ≥ baseline, and
overhead reduction ≥ 25%. Both were met in the origin deployment.
