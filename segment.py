"""Separate the student's own writing from teacher prompt text.

Classroom worksheets interleave the teacher's questions with the student's
answers in a single .docx, and formatting doesn't distinguish them reliably
(checked: bold, italic, colour and font are inconsistent across files, and in
some documents the colour coding is inverted). So we classify by shape instead.

Prompts are imperative or interrogative and often carry form scaffolding.
Anything left over that looks like a sentence is treated as the student's.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import docx

# Documents to leave out of the profile entirely.
#
# Group work has mixed authorship, which corrupts a style profile far worse
# than leftover prompt text does. The personal set is the student's own writing
# but is self-disclosure rather than schoolwork — excluded by default, and the
# real app should expose this as a user-facing toggle rather than a constant.
GROUP_WORK = {
    "English research",
    "Shakespeare Presentation Script",
    "alcohal video",
    "“THE DRUG DOPE SHOW”",
}

PERSONAL = {
    "Self-Concept Questionnaire",
    "Letter to Myself",
    "True Color Test_",
    "[Template] I Am Statements 2",
}

EXCLUDED = GROUP_WORK | PERSONAL

# Classroom prepends the student's name to every submission, so the demo corpus
# is filtered by name prefix. This is the name the local demo files carry —
# change it to yours, or pass `prefix=` and leave this alone.
DEMO_OWNER = "Sam Reyes"

# Verbs a worksheet opens an instruction with. A student answering rarely
# starts a sentence this way; a teacher assigning work almost always does.
IMPERATIVES = (
    r"describe|calculate|list|identify|explain|define|compare|contrast|draw|label"
    r"|record|complete|write|read|watch|use|click|go to|fill|circle|match|predict"
    r"|observe|state|summari[sz]e|answer|discuss|include|choose|select|pick|name"
    r"|create|make|find|show|give|provide|determine|measure|graph|plot|research"
    r"|review|solve|prove|construct|indicate|rank|rate|highlight|underline"
)

PROMPT_PATTERNS = [
    re.compile(r"\?\s*$"),                       # any question
    re.compile(r"\bexplain\.?\s*$", re.I),       # "...Explain."
    re.compile(r"^(directions?|instructions?|purpose|scale|results?|format)\b", re.I),
    re.compile(r"^(name|period|per\.?|date|topic|total)\s*[:_=]", re.I),
    re.compile(r"_{3,}"),                        # fill-in-the-blank rules
    re.compile(r"^\d+\s*=\s"),                   # "1 = very true of me"
    re.compile(r"^(you will|please|choose one|answer questions|in a well)", re.I),
    re.compile(rf"^\W*(\d+[.)]\s*)?({IMPERATIVES})\b", re.I),
    re.compile(r"^\W*(part|step|question|activity|section|task|lab)\s*\d*\b", re.I),
    re.compile(r"https?://|www\."),              # linked resources
    re.compile(r":\s*$"),                        # trailing-colon headers
    # Interrogative opening. Plenty of worksheet questions are typed without a
    # question mark, and they were surfacing as if they were the student's.
    re.compile(
        r"^\W*(\d+[.)]\s*)?(what|how|why|when|where|who|which|whose"
        r"|do|does|did|is|are|was|were|can|could|should|would|will|have|has)\b",
        re.I,
    ),
]

# Course headers and bare titles carry no style signal either way.
HEADER = re.compile(r"^\d*\.?\s*(\d+(st|nd|rd|th)\s+grade|unit\s+\d|period\s+\d)", re.I)

# Line-initial only. A blanket second-person test looks right but discards real
# answers that use generic "you" — "if you can go to war, you can drink" is the
# student's, not the teacher's.
SECOND_PERSON_OPENING = re.compile(r"^\W*(you|your)\b", re.I)
FIRST_PERSON = re.compile(r"\b(i|i'm|my|me|we|our)\b", re.I)

MIN_RESPONSE_WORDS = 4


@dataclass
class Segmented:
    title: str
    responses: list[str]
    # First word of each response that directly answers a preceding prompt.
    # Continuation lines are excluded — only the moment of answering shows
    # whether the writer commits up front or warms up first.
    answer_openers: list[str]
    # The responses those openers came from: lines sitting directly under a
    # prompt. Every response is the student's as far as the rules can tell, but
    # these are the ones positioned as answers, which makes them the safest to
    # quote back as "this is how you sound". Empty means the caller didn't
    # track it; fall back to responses.
    answers: list[str] = field(default_factory=list)

    @property
    def words(self) -> int:
        return sum(len(r.split()) for r in self.responses)

    @property
    def text(self) -> str:
        return "\n\n".join(self.responses)


def is_prompt(line: str) -> bool:
    if HEADER.match(line):
        return True
    if any(p.search(line) for p in PROMPT_PATTERNS):
        return True

    # Worksheets address the student directly; students write about the
    # subject. A line *opening* in second person with no first person is
    # nearly always the teacher's.
    if SECOND_PERSON_OPENING.search(line) and not FIRST_PERSON.search(line):
        return True

    # Data rows, equation sheets and tables: mostly symbols, little prose.
    letters = sum(c.isalpha() or c.isspace() for c in line)
    return letters / len(line) < 0.75


# Classroom names a submission "<Student> - <Assignment>". Two capitalised
# words (optionally a middle initial) followed by " - " at the very start.
OWNER_PREFIX = re.compile(r"^([A-Z][a-z]+(?:\s+[A-Z]\.?)?\s+[A-Z][a-z]+)\s*-\s*")


def strip_owner(stem: str, owner: str | None) -> str:
    if owner:
        return re.sub(rf"^{re.escape(owner)}\s*-\s*", "", stem)
    return OWNER_PREFIX.sub("", stem)


def detect_owner(paths: list[Path], min_files: int = 3) -> str | None:
    """Guess whose corpus this is from the most common Classroom name prefix.

    Returns None when no name dominates — which is the normal case for a
    personal Drive/Takeout export, where the files are already all one person's
    and carry no prefix. The caller treats None as "use everything".
    """
    from collections import Counter

    names: Counter[str] = Counter()
    for path in paths:
        match = OWNER_PREFIX.match(path.stem)
        if match:
            names[match.group(1)] += 1

    if not names:
        return None
    name, count = names.most_common(1)[0]
    return name if count >= min_files else None


def segment_docx(path: Path, owner: str | None = None) -> Segmented:
    document = docx.Document(str(path))
    responses: list[str] = []
    openers: list[str] = []
    answers: list[str] = []
    after_prompt = False

    for para in document.paragraphs:
        line = para.text.strip()
        if not line:
            continue
        if is_prompt(line):
            after_prompt = True
            continue
        if len(line.split()) < MIN_RESPONSE_WORDS:
            continue

        responses.append(line)
        if after_prompt:
            openers.append(line.split()[0].strip(",.;:"))
            answers.append(line)
            after_prompt = False

    return Segmented(
        title=strip_owner(path.stem, owner),
        responses=responses,
        answer_openers=openers,
        answers=answers,
    )


def segment_paths(
    paths: list[Path],
    owner: str | None = None,
    exclude: set[str] | None = None,
) -> list[Segmented]:
    """Segment a set of .docx paths into one writer's corpus.

    owner   — keep only that student's Classroom submissions; None keeps every
              file (a personal export is already single-author).
    exclude — titles to drop (group work, personal reflections). None means no
              exclusions, which is the right default for an unknown user.
    """
    exclude = exclude or set()
    docs = []
    for path in sorted(paths):
        if owner and not path.stem.startswith(owner):
            continue
        try:
            seg = segment_docx(path, owner=owner)
        except Exception:
            # A file named .docx that isn't one — renamed, half-downloaded, or
            # simply not what the sender thought. Skipping it is the behaviour
            # a folder deserves: one unreadable document out of fifty should
            # cost you that document, not the whole upload. The caller still
            # gets "not enough of your own writing" if nothing survives, which
            # is the honest answer at that point.
            continue
        if seg.title in exclude or not seg.responses:
            continue
        docs.append(seg)
    return docs


def load_corpus_result(
    corpus_dir: Path,
    prefix: str = DEMO_OWNER,
    exclude: set[str] | None = EXCLUDED,
    use_llm: bool = True,
):
    """The validated demo corpus, segmented the most accurate way available.

    Returns an llm_segment.SegmentResult, so the caller can report which method
    produced the numbers — the model and the rules don't agree exactly, and a
    figure quoted as measured should say what measured it. Pass use_llm=False to
    pin the original rules-only numbers.

    General ingestion goes through segment_best / detect_owner instead; this
    wrapper keeps demo.py and export_profile.py on one corpus definition.

    Imported inside the function because llm_segment imports this module.
    """
    from llm_segment import segment_best

    return segment_best(
        list(corpus_dir.glob("*.docx")), owner=prefix, exclude=exclude, use_llm=use_llm
    )


def load_corpus(
    corpus_dir: Path,
    prefix: str = DEMO_OWNER,
    exclude: set[str] | None = EXCLUDED,
    use_llm: bool = True,
) -> list[Segmented]:
    """The documents alone, for callers that don't care how they were segmented."""
    return load_corpus_result(corpus_dir, prefix, exclude, use_llm).docs
