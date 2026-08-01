"""Interpretable style metrics.

Everything here is deliberately explainable — a number you can show a student
and defend in a sentence. An opaque embedding can tell you two texts differ;
it can't tell you that you open 60% of your answers with a verdict.

No spaCy yet. POS-dependent metrics (adjective density, passive voice) are the
obvious next addition, but they cost a 50MB model download and none of the
signal below needs them.
"""

from __future__ import annotations

import difflib
import re
import statistics
from collections import Counter
from dataclasses import dataclass, field

from wordfreq import zipf_frequency

WORD = re.compile(r"[A-Za-z][A-Za-z']*")
# Sentence splitting. A naive split on [.!?]+whitespace over-counts sentences
# because it breaks after abbreviations ("Mr."), acronyms ("U.S."), and lone
# initials — which skews mean/median length and burstiness, the headline
# metrics. These guards keep the break points precise.
_BREAK = re.compile(r"[.!?]+[\"'’)\]]?\s+")
_ACRONYM_TAIL = re.compile(r"(?:[A-Za-z]\.){1,}[A-Za-z]$")
ABBREV = {
    "mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "ave", "rd", "blvd",
    "inc", "ltd", "co", "corp", "vs", "etc", "eg", "ie", "approx", "apt",
    "dept", "fig", "no", "vol", "am", "pm", "us", "usa", "uk", "mt", "gen",
    "sen", "rep", "gov", "col", "capt", "jan", "feb", "mar", "apr", "jun",
    "jul", "aug", "sep", "sept", "oct", "nov", "dec",
}

# Openers that commit to a position before justifying it.
VERDICT_OPENERS = {
    "yes", "no", "maybe", "sort", "kind", "it", "because",
    "definitely", "probably", "not", "i",
}

PUNCTUATION = {
    "comma": ",",
    "period": ".",
    "question": "?",
    "exclamation": "!",
    "semicolon": ";",
    "colon": ":",
    "apostrophe": "'",
    "dash": "—",
}


def words(text: str) -> list[str]:
    return WORD.findall(text)


def _split_line(line: str) -> list[str]:
    parts, start = [], 0
    for m in _BREAK.finditer(line):
        before = line[start:m.start()]
        tail = re.search(r"([A-Za-z]+)\s*$", before)
        word = tail.group(1) if tail else ""
        if word.lower() in ABBREV:               # "Mr.", "etc.", "vs."
            continue
        if _ACRONYM_TAIL.search(before):         # "U.S.", "e.g.", "a.m."
            continue
        if len(word) == 1 and word.isupper():    # lone initial "A."
            continue
        chunk = line[start:m.end()].strip()
        if chunk:
            parts.append(chunk)
        start = m.end()
    rest = line[start:].strip()
    if rest:
        parts.append(rest)
    return parts


def sentences(text: str) -> list[str]:
    out = []
    for line in text.split("\n"):
        line = line.strip()
        if line:
            out.extend(_split_line(line))
    return out


def _mtld_pass(tokens: list[str], threshold: float = 0.72) -> float:
    """One directional MTLD pass: how many tokens before diversity collapses."""
    factors = 0.0
    types: set[str] = set()
    count = 0

    for token in tokens:
        types.add(token)
        count += 1
        if len(types) / count <= threshold:
            factors += 1
            types.clear()
            count = 0

    if count:
        ttr = len(types) / count
        factors += (1 - ttr) / (1 - threshold)

    return len(tokens) / factors if factors else float(len(tokens))


def mtld(tokens: list[str]) -> float:
    """Lexical diversity, length-independent (unlike type-token ratio)."""
    if len(tokens) < 20:
        return 0.0
    lower = [t.lower() for t in tokens]
    return (_mtld_pass(lower) + _mtld_pass(lower[::-1])) / 2


@dataclass
class ErrorProfile:
    """Transcription-level slips, kept separate from vocabulary gaps.

    The distinction matters: a doubled keystroke means the hands outran the
    writer, an unknown word may mean they don't know it. Very different advice.
    """

    doubled_keystrokes: list[str] = field(default_factory=list)
    lowercase_starts: int = 0
    case_stutters: list[str] = field(default_factory=list)
    likely_typos: list[tuple[str, str]] = field(default_factory=list)
    unknown_terms: Counter = field(default_factory=Counter)


# Cheap spellcheck vocabulary. A word the dictionary doesn't know but which
# sits one or two edits from a common word is a typo; one that sits nowhere
# near anything is usually domain vocabulary ("lofexidine", "labquest") and
# reporting it as a mistake would be wrong.
_COMMON: list[str] | None = None


def _common_words() -> list[str]:
    global _COMMON
    if _COMMON is None:
        from wordfreq import top_n_list

        _COMMON = top_n_list("en", 40_000)
    return _COMMON


def find_errors(text: str) -> ErrorProfile:
    profile = ErrorProfile()

    # "war,r"  "legal,l"  "poisonous,s" — trailing letter repeated past the comma
    for match in re.finditer(r"\b(\w+)(\w),\2\b", text):
        profile.doubled_keystrokes.append(match.group(0))

    profile.lowercase_starts = len(re.findall(r"[.!?]\s+[a-z]", text))

    # "Ii" — same letter twice, case flipped, at the start of a word
    for match in re.finditer(r"\b([A-Za-z])([A-Za-z])", text):
        first, second = match.group(1), match.group(2)
        if first != second and first.lower() == second.lower():
            profile.case_stutters.append(match.group(0))

    seen: set[str] = set()
    for token in words(text):
        lower = token.lower()
        if len(lower) < 4 or lower in seen:
            continue
        if zipf_frequency(lower, "en") > 0:
            continue

        seen.add(lower)
        # Deliberately strict. A loose cutoff produces confident nonsense
        # ("labquest" -> "plaques"), which is worse than declining to guess.
        match = difflib.get_close_matches(lower, _common_words(), n=1, cutoff=0.82)
        if match:
            profile.likely_typos.append((lower, match[0]))
        else:
            profile.unknown_terms[lower] += 1

    return profile


@dataclass
class Metrics:
    word_count: int
    sentence_count: int

    mean_sentence: float
    median_sentence: float
    stdev_sentence: float
    shortest: int
    longest: int
    burstiness: float

    mtld: float
    mean_word_length: float
    rare_word_rate: float

    punctuation_per_1k: dict[str, float]
    openers: Counter
    verdict_first_rate: float
    errors: ErrorProfile


def analyse(text: str, response_openers: list[str] | None = None) -> Metrics:
    toks = words(text)
    sents = sentences(text)
    lengths = [len(words(s)) for s in sents if words(s)]

    if not toks or not lengths:
        raise ValueError("no analysable text")

    # Burstiness: how much consecutive sentences differ, scaled by average
    # length. High values read as varied; low values read as monotonous.
    if len(lengths) > 1:
        gaps = [abs(b - a) for a, b in zip(lengths, lengths[1:])]
        burstiness = statistics.mean(gaps) / statistics.mean(lengths)
    else:
        burstiness = 0.0

    rare = sum(1 for t in toks if 0 < zipf_frequency(t.lower(), "en") < 3.5)

    openers = Counter(o.lower() for o in (response_openers or []))
    verdict_hits = sum(n for word, n in openers.items() if word in VERDICT_OPENERS)
    total_openers = sum(openers.values())

    return Metrics(
        word_count=len(toks),
        sentence_count=len(lengths),
        mean_sentence=statistics.mean(lengths),
        median_sentence=statistics.median(lengths),
        stdev_sentence=statistics.stdev(lengths) if len(lengths) > 1 else 0.0,
        shortest=min(lengths),
        longest=max(lengths),
        burstiness=burstiness,
        mtld=mtld(toks),
        mean_word_length=statistics.mean(len(t) for t in toks),
        rare_word_rate=rare / len(toks),
        punctuation_per_1k={
            name: text.count(char) / len(toks) * 1000
            for name, char in PUNCTUATION.items()
        },
        openers=openers,
        verdict_first_rate=verdict_hits / total_openers if total_openers else 0.0,
        errors=find_errors(text),
    )


# Function words carry the authorship signal in classical stylometry, but as
# *phrases* they're just English — "of the" recurring is not a personal habit.
STOPWORDS = {
    "the", "a", "an", "of", "to", "in", "on", "at", "for", "and", "or", "but",
    "is", "are", "was", "were", "be", "been", "it", "its", "this", "that",
    "these", "those", "with", "from", "as", "by", "so", "if", "then", "than",
    "you", "your", "they", "them", "their", "he", "she", "his", "her",
    "i", "we", "our", "me", "my", "not",
}


def find_tics(documents: list[str], min_docs: int = 3, sizes=(2, 3, 4)) -> list[tuple]:
    """Phrases recurring across separate documents.

    Document frequency, not raw count — a phrase repeated five times in one
    essay is that essay's subject matter. The same phrase across five documents
    is a habit.
    """
    doc_frequency: Counter = Counter()

    for text in documents:
        toks = [t.lower() for t in words(text)]
        seen = set()
        for n in sizes:
            for i in range(len(toks) - n + 1):
                gram = toks[i:i + n]
                if all(t in STOPWORDS for t in gram):
                    continue
                # All content words and no function word is a topic phrase
                # ("westward expansion"), not a voice habit — drop it.
                if not any(t in STOPWORDS for t in gram):
                    continue
                seen.add(" ".join(gram))
        doc_frequency.update(seen)

    hits = [(phrase, n) for phrase, n in doc_frequency.items() if n >= min_docs]
    hits.sort(key=lambda x: (-x[1], -len(x[0])))
    return hits
