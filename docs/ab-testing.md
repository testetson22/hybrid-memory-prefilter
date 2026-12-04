# A/B Testing a Query-Time Transform

**Related:** [pattern.md](pattern.md), [evaluation.md](evaluation.md)

Most memory A/B frameworks compare two *static* index formats — baseline
`index.md` vs candidate `index.md` (tiered vs flat, compressed vs verbose).
A pre-filter does not fit that shape: it is a **query-dependent prompt
transform** that produces a different candidate list for every query. This
document captures the integration pattern used to test one inside a
static-format A/B framework.

---

## The Core Problem

A typical A/B harness runs each query like this:

```
context = SYSTEM.md + "\n" + cat(index.md) + "\nUser request: " + query
llm --print "$context"
```

For a static candidate this is fine — same index for every query. For a
pre-filter, the "index" the LLM sees is different per query: only the top-10
candidates for that specific request.

---

## Integration Design

### Option A — Generate a representative static index (not recommended)

Average the pre-filter output across all test queries and produce one
synthetic `index.md`. This loses the per-query nature of the filter and
underestimates recall — many entries never appear together in any single
averaged index.

### Option B — Add a `--candidate-mode prefilter` flag (recommended)

Extend the query runner to accept a pre-filter mode. When active, it calls the
pre-filter for the *current* query, formats the top-10 candidates as an inline
guidance block, and substitutes that for the full `index.md` content:

```bash
run_llm_query() {
  local claude_file="$1" index_file="$2" query="$3" mode="${4:-static}"

  local index_content
  if [[ "$mode" == "prefilter" ]]; then
    index_content=$(printf '%s' "$query" | \
      REPO_ROOT="$REPO_ROOT" INDEX_FILE="$index_file" python3 -c "
import sys, os
sys.path.insert(0, os.environ['REPO_ROOT'])
from lib.memory_index import prefilter, load_index
from pathlib import Path
query = sys.stdin.read().strip()
index = load_index(Path(os.environ['INDEX_FILE']))
results = prefilter(query, index, top_n=10)
lines = ['Pre-filtered memory candidates (top 10 by keyword relevance):', '']
for path, desc, _ in results:
    lines.append(f'- {path}  # {desc}')
print('\n'.join(lines))
" 2>/dev/null) || index_content=$(cat "$index_file")
    printf '%s\n' "${#index_content}" >> "$PREFILTER_BYTES_FILE"
  else
    index_content=$(cat "$index_file")
  fi
}
```

Design decisions that generalize:

- **Query passed via stdin** — avoids all shell-quoting vulnerabilities with
  arbitrary query text (single quotes, special characters)
- **Track effective bytes** — append the actual per-query output size to a
  tracking file (`PREFILTER_BYTES_FILE` above) so the signal/noise layer uses
  real measurements instead of a static file size
- **Graceful fallback** — if the pre-filter subprocess fails, fall back to the
  full index rather than failing the run

The baseline arm always uses the full index (static mode); the candidate arm
uses pre-filter mode. All framework layers still run.

---

## Layer Caveats

**Static analysis layers will report "same size"** for baseline vs candidate —
expected, because both arms share the same index file. The real savings are
dynamic and appear in whichever layer consumes the tracked per-query byte
counts. Make the static layer print an explicit note so readers don't mistake
"same size" for "no savings".

**Routing-recall layers measure a proxy.** They call a standalone routing LLM
with the candidate list, not the real agent. Expect a small negative delta on
indirect/multi-file queries and weigh it against the live parity eval — see
[the routing-proxy caveat in evaluation.md](evaluation.md#the-routing-proxy-caveat).

---

## Scenario Layout

Store the pre-filter as one more scenario alongside the static-format
candidates:

```
results/06-hybrid-prefilter/
  baseline/
    SYSTEM.md       # current production system prompt
    index.md        # current production index (full)
  candidate/
    SYSTEM.md       # same system prompt (no change)
    index.md        # same full index (pre-filter reads this at runtime)
  README.md         # explains the scenario and how to run it
  report.json       # generated after the full run
  report.md         # human-readable summary
```

The candidate's `index.md` is identical to the baseline's — the pre-filter
consumes it at runtime. Document this in the scenario README; reviewers will
otherwise assume a file is missing.

---

## Which Tests Complement vs Duplicate

If you already have pre-filter-specific tests, decide explicitly what the A/B
framework replaces:

| Existing test | Disposition |
|---------------|-------------|
| Scale projection (synthetic filler at 100/200/500 entries) | Keep — the A/B framework only tests the current index size |
| Live agent parity eval | Keep — the A/B framework calls the LLM directly, bypassing the agent's prompt builder |
| Trajectory analysis | Keep — fills the tool-call navigation layer the framework doesn't have |
| Small standalone recall set | Fold in — keep only for the Python-only benchmark (no LLM needed) |

---

## Expected Outcome

From the origin deployment's integration of this design (130 queries,
`--runs 3` for non-determinism control):

| Metric | Baseline (full) | Candidate (prefilter) | Delta |
|--------|----------------|----------------------|-------|
| Routing recall (proxy) | 96% | 94% | −2% |
| Index overhead | 11,023B | 7,619B | −31% |
| Signal ratio | 0.255 | 0.331 | +30% |

Cross-check any colloquial-tier failures against your live parity eval before
adding synonyms — the routing proxy overstates misses that real conversations
don't exhibit.
