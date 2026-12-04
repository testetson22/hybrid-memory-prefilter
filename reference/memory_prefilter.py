"""Reference implementation of the hybrid keyword pre-filter for memory retrieval.

Narrows a markdown memory index to a small per-query candidate set using
keyword matching with domain synonyms, light stemming, and word-boundary
scoring. The candidate set replaces the full index in the agent's prompt; the
LLM then reads the relevant memory file(s) directly.

Index format (one line per memory file, `#`, `:` or an em dash as separator):

    - procedures/triage-ci-failure.md  # Systematic CI failure triage
    - facts/people.md  # Team roster: who works on which subsystem

Scoring model (per query term, best match wins):

    exact word match    3.0 points
    stem match          2.0 points
    synonym match       1.5 points

Words are extracted from the entry description AND from the file path, with
hyphens split into separate tokens, so ``triage-ci-failure.md`` contributes
{triage, ci, failure}. Word sets and stems are pre-computed once per index
load, which keeps per-query cost near that of naive keyword matching.

Usage:

    from memory_prefilter import load_index, build_memory_guidance

    index = load_index("memories/index.md")
    guidance = build_memory_guidance("my build is stuck", index, top_n=10)
    if guidance:
        prompt_parts.append(guidance)

Command line:

    python3 memory_prefilter.py <index.md> "my build is stuck and I don't know why"

The SYNONYMS dictionary is the domain customization point. Seed it with the
terms your users actually type (including slang and idioms) mapped to the
vocabulary your memory descriptions use, and grow it from miss logs.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

SYNONYMS: dict[str, list[str]] = {
    "retry": ["rekick", "rerun", "restart", "retrigger", "re-run"],
    "rerun": ["retry", "rekick", "restart"],
    "restart": ["retry", "rerun", "reboot"],
    "pipeline": ["job", "build", "ci", "workflow"],
    "build": ["job", "pipeline", "ci"],
    "job": ["pipeline", "build", "ci"],
    "stuck": ["hung", "failing", "failed", "failure", "blocked", "broken"],
    "hung": ["stuck", "unresponsive", "failing"],
    "red": ["failed", "failing", "failure", "error", "broken"],
    "broken": ["failed", "failing", "error", "down"],
    "failing": ["failed", "failure", "red", "broken"],
    "fail": ["failure", "failed", "failing", "error"],
    "overnight": ["nightly", "cron", "scheduled", "periodic"],
    "nightly": ["overnight", "cron", "scheduled"],
    "environment": ["cluster", "env", "namespace"],
    "cluster": ["environment", "kubernetes", "k8s"],
    "team": ["people", "roster", "staff", "members"],
    "people": ["team", "roster", "staff", "members"],
    "review": ["critique", "code-review"],
    "pull": ["pr", "merge"],
    "token": ["credential", "secret", "api-key"],
    "rotate": ["refresh", "renew"],
    "repos": ["repositories", "repository", "repo"],
    "stored": ["store", "save", "persist"],
    "chat": ["channel", "message", "slack"],
}

STOPWORDS = frozenset(
    """a an and any are as at be by can did do does for from get got how i in
    is it its me my not of on or our so the their them they this to us was we
    what when where which who why will with you your know need want""".split()
)

_SCORE_EXACT = 3.0
_SCORE_STEM = 2.0
_SCORE_SYNONYM = 1.5

_WORD_RE = re.compile(r"[a-z0-9]+")
_ENTRY_RE = re.compile(r"^\s*[-*]\s+(?P<path>\S+)\s+(?:[#\u2014:]\s*)?(?P<desc>.+)$")

_INDEX_CACHE: dict[Path, tuple[float, list["Entry"]]] = {}


def tokenize(text: str) -> list[str]:
    """Lowercase word tokens; hyphens and punctuation split into separate tokens."""
    return _WORD_RE.findall(text.lower())


def stem(word: str) -> str:
    """Very light suffix stripper (plural/verb endings) for stem matching."""
    for suffix, replacement in (("ies", "y"), ("ing", ""), ("ed", ""), ("es", ""), ("s", "")):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[: len(word) - len(suffix)] + replacement
    return word


@dataclass(frozen=True)
class Entry:
    path: str
    description: str
    words: frozenset
    stems: frozenset


def build_entry(path: str, description: str) -> Entry:
    """Pre-compute the word and stem sets an entry is scored against.

    Words come from the description and the file path, so ``triage-ci-failure.md``
    contributes {triage, ci, failure} even if the description omits them.
    """
    words = frozenset(w for w in tokenize(f"{path} {description}") if len(w) >= 2 and w != "md")
    stems = frozenset(stem(w) for w in words)
    return Entry(path=path, description=description, words=words, stems=stems)


def parse_index(content: str) -> list[Entry]:
    """Parse index markdown (one `- path # description` line per memory)."""
    entries = []
    for line in content.splitlines():
        match = _ENTRY_RE.match(line)
        if match:
            entries.append(build_entry(match.group("path").strip(), match.group("desc").strip()))
    return entries


def load_index(index_path) -> list[Entry]:
    """Load and cache the index, keyed on file mtime.

    Reloads automatically when the index file changes; no process restart is
    needed when memories are added.
    """
    index_path = Path(index_path)
    mtime = index_path.stat().st_mtime
    cached = _INDEX_CACHE.get(index_path)
    if cached and cached[0] == mtime:
        return cached[1]
    entries = parse_index(index_path.read_text())
    _INDEX_CACHE[index_path] = (mtime, entries)
    return entries


def query_terms(query: str) -> list[str]:
    return [w for w in tokenize(query) if len(w) >= 2 and w not in STOPWORDS]


def _score_entry(terms: list[str], entry: Entry) -> float:
    score = 0.0
    for term in terms:
        if term in entry.words:
            score += _SCORE_EXACT
        elif stem(term) in entry.stems:
            score += _SCORE_STEM
        else:
            for synonym in SYNONYMS.get(term, ()):
                if synonym in entry.words or stem(synonym) in entry.stems:
                    score += _SCORE_SYNONYM
                    break
    return score


def prefilter(query: str, index: list[Entry], top_n: int = 10) -> list[tuple[str, str, float]]:
    """Return the top_n entries for a query as (path, description, score) tuples."""
    terms = query_terms(query)
    if not terms:
        return []
    scored = [(_score_entry(terms, entry), entry) for entry in index]
    scored = [(score, entry) for score, entry in scored if score > 0]
    scored.sort(key=lambda pair: (-pair[0], pair[1].path))
    return [(entry.path, entry.description, score) for score, entry in scored[:top_n]]


GUIDANCE_TEMPLATE = """Memory candidates for this request (top {n} by keyword relevance):

{items}

Read the memory file(s) above that match the user's request instead of scanning the full memory index."""


def build_memory_guidance(query: str, index: list[Entry], top_n: int = 10) -> str | None:
    """Build the prompt block that replaces the full index in the system prompt."""
    results = prefilter(query, index, top_n=top_n)
    if not results:
        return None
    items = "\n".join(f"- {path}  # {description}" for path, description, _ in results)
    return GUIDANCE_TEMPLATE.format(n=len(results), items=items)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Hybrid keyword pre-filter for a markdown memory index")
    parser.add_argument("index", help="path to the memory index file")
    parser.add_argument("query", help="user query to pre-filter for")
    parser.add_argument("--top-n", type=int, default=10, help="number of candidates to return (default: 10)")
    args = parser.parse_args(argv)

    index = load_index(args.index)
    results = prefilter(args.query, index, top_n=args.top_n)
    if not results:
        print("no matching memory candidates")
        return 1
    for path, description, score in results:
        print(f"{score:6.1f}  {path}  # {description}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
