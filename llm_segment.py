"""LLM-based segmentation — the accurate replacement for the regex heuristics.

segment.py separates a student's writing from teacher prompts with hand-written
rules, which leak ~5-10% of prompt text. This does it with a model call per
document: give it the raw worksheet, get back only the student's own answers.

`segment_best` is what callers should use. It picks the model when credentials
resolve and the rules when they don't, falls back per-document rather than all
or nothing, and reports which path produced the numbers so nothing is silently
measured a different way than the reader assumes.

Results are cached on disk by document content, so a second run over the same
corpus costs nothing and returns instantly.
"""

from __future__ import annotations

import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import docx

from segment import Segmented, segment_docx, segment_paths, strip_owner

SYSTEM = (
    "You are given the full text of a school worksheet or assignment that mixes "
    "a teacher's prompts, questions, and instructions with a student's own "
    "written answers. Extract ONLY the student's own writing — the sentences and "
    "answers they wrote themselves. Drop every teacher prompt, question, "
    "instruction, heading, label, rubric, scale, and fill-in-the-blank "
    "scaffolding. Keep the student's wording exactly as written, including their "
    "typos, casing, and phrasing — do not correct or paraphrase. Return each "
    "distinct student answer as its own string. If the document contains no "
    "writing the student authored, return an empty list."
)

SCHEMA = {
    "type": "object",
    "properties": {"responses": {"type": "array", "items": {"type": "string"}}},
    "required": ["responses"],
    "additionalProperties": False,
}

# One model call per document, so a 50-document export is 50 calls. They're
# independent; run them together or the demo takes minutes instead of seconds.
MAX_WORKERS = 8

# Pulling answers out of a worksheet is extraction, not judgement, so a smaller
# model does it about as well for a fraction of the cost across a whole export.
# Override when a corpus is unusually messy:
#   set STYLE_ENGINE_SEGMENT_MODEL=claude-opus-5
MODEL = os.environ.get("STYLE_ENGINE_SEGMENT_MODEL", "claude-sonnet-5")

CACHE_PATH = Path(__file__).parent / ".segment_cache.json"


def _raw_text(path: Path) -> str:
    document = docx.Document(str(path))
    return "\n".join(p.text.strip() for p in document.paragraphs if p.text.strip())


def _cache_key(raw_text: str) -> str:
    """Key on the prompt and the model as well as the document, so changing
    either invalidates the cache instead of serving answers neither produced."""
    digest = hashlib.sha256((MODEL + "\x00" + SYSTEM + "\x00" + raw_text).encode("utf-8"))
    return digest.hexdigest()[:32]


def _load_cache() -> dict[str, list[str]]:
    try:
        data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_cache(cache: dict[str, list[str]]) -> None:
    try:
        CACHE_PATH.write_text(json.dumps(cache), encoding="utf-8")
    except Exception:
        pass  # a cache that can't be written is slow, not broken


def available() -> bool:
    """True when the SDK is installed and credentials actually resolve.

    Constructing the client is not the test: it succeeds with no credentials at
    all and only fails on the first request. So ask the built client what it
    holds — api_key and auth_token are where it puts whatever it found in the
    environment, and both empty means every call would fail auth.
    """
    try:
        import anthropic
    except ModuleNotFoundError:
        return False
    try:
        client = anthropic.Anthropic()
    except Exception:
        return False
    return bool(client.api_key or client.auth_token)


def segment_doc_llm(client, raw_text: str) -> list[str]:
    """One document -> the student's answers, teacher prompts removed."""
    resp = client.messages.create(
        model=MODEL,
        max_tokens=4096,
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
        system=SYSTEM,
        messages=[{"role": "user", "content": raw_text}],
    )
    if resp.stop_reason == "refusal":
        return []
    text = "".join(b.text for b in resp.content if b.type == "text")
    data = json.loads(text)
    return [s.strip() for s in data.get("responses", []) if s.strip()]


def _as_segmented(path: Path, responses: list[str], owner: str | None) -> Segmented:
    """Because the teacher prompts are already gone, every kept line is a real
    answer — so its first word is a genuine opener, which sharpens the
    verdict-first metric."""
    openers = [r.split()[0].strip(",.;:") for r in responses if r.split()]
    return Segmented(
        title=strip_owner(path.stem, owner),
        responses=responses,
        answer_openers=openers,
        # The model returned only the student's answers, so every one of them is
        # positioned as an answer — no subset to narrow to.
        answers=list(responses),
    )


def _segment_llm(
    client, paths, owner: str | None = None, exclude: set[str] | None = None
) -> tuple[list[Segmented], list[Path], int]:
    """Run the model over each document.

    Returns (docs, failed_paths, cached_count). A document the model couldn't
    read or answer for comes back in failed_paths rather than vanishing, so the
    caller can segment just that one by rule instead of losing it.
    """
    exclude = exclude or set()
    targets = [
        path
        for path in sorted(paths)
        if not (owner and not path.stem.startswith(owner))
        and strip_owner(path.stem, owner) not in exclude
    ]

    cache = _load_cache()

    def work(path: Path):
        try:
            raw = _raw_text(path)
        except Exception:
            return path, None, None
        key = _cache_key(raw)
        if key in cache:
            return path, cache[key], None  # no key back => came from the cache
        try:
            return path, segment_doc_llm(client, raw), key
        except Exception:
            return path, None, None

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        results = list(pool.map(work, targets))

    docs: list[Segmented] = []
    failed: list[Path] = []
    fresh: dict[str, list[str]] = {}
    cached = 0

    for path, responses, key in results:
        if responses is None:
            failed.append(path)
            continue
        if key is None:
            cached += 1
        else:
            fresh[key] = responses
        if responses:  # empty = the model found no student writing in this doc
            docs.append(_as_segmented(path, responses, owner))

    if fresh:
        _save_cache(cache | fresh)
    return docs, failed, cached


def segment_paths_llm(client, paths, owner: str | None = None, exclude=None) -> list[Segmented]:
    """Segment a set of .docx paths with the model. Same output shape as
    segment.segment_paths, so build_profile consumes it unchanged."""
    return _segment_llm(client, paths, owner=owner, exclude=exclude)[0]


@dataclass
class SegmentResult:
    docs: list[Segmented]
    method: str  # "llm" or "rules"
    fallbacks: int = 0  # documents the model couldn't do, segmented by rule
    cached: int = 0  # documents answered from disk, costing no API call

    @property
    def label(self) -> str:
        """One line a CLI can print, so the reader knows what produced the
        numbers — the two methods don't give identical answers."""
        if self.method == "rules":
            return "pattern rules"
        note = []
        if self.cached:
            note.append(f"{self.cached} cached")
        if self.fallbacks:
            note.append(f"{self.fallbacks} by rule")
        return "LLM segmentation" + (f" ({', '.join(note)})" if note else "")


def segment_best(
    paths,
    owner: str | None = None,
    exclude: set[str] | None = None,
    use_llm: bool = True,
    client=None,
) -> SegmentResult:
    """Segment a corpus the most accurate way currently possible.

    The model when credentials resolve, the rules when they don't. Never fails
    over to nothing: a document the model chokes on is segmented by rule, and if
    the model produces nothing usable at all, the whole corpus is.
    """
    paths = sorted(paths)

    if not use_llm or (client is None and not available()):
        return SegmentResult(segment_paths(paths, owner=owner, exclude=exclude), "rules")

    if client is None:
        import anthropic

        client = anthropic.Anthropic()

    docs, failed, cached = _segment_llm(client, paths, owner=owner, exclude=exclude)

    # Checked before the per-document fallback fills the gaps: if the model
    # produced nothing, the corpus was segmented by rule and must say so rather
    # than claim a method that never ran.
    if not docs:
        return SegmentResult(segment_paths(paths, owner=owner, exclude=exclude), "rules")

    for path in failed:
        try:
            seg = segment_docx(path, owner=owner)
        except Exception:
            continue
        if seg.responses and seg.title not in (exclude or set()):
            docs.append(seg)

    docs.sort(key=lambda d: d.title)
    return SegmentResult(docs, "llm", fallbacks=len(failed), cached=cached)
