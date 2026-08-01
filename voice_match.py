"""Score a draft against a measured voice — does this actually sound like them?

Compose has always claimed to write in your voice and never checked. This
checks, with the same metrics the Mirror reports, so the claim is testable
rather than a promise: rhythm, variation, word plainness, vocabulary reach and
punctuation habits, plus the phrases that mark text as machine-written.

What it is not: a symmetric similarity score. Tolerances are deliberately
one-sided, because the two ways a draft can miss are not equally wrong. A
message that is plainer, shorter and less comma-heavy than the writer's
schoolwork is just a text message; one that is fancier, longer and flatter is
generated prose wearing their name. So read the number as "how far this has
drifted toward machine writing", not "how identical this is to them" — a
casual note can legitimately score above their own homework.

Calibration on the corpus behind the demo: the writer's own held-out writing
scores 82, a plain message in his register 93, clean formal prose 48, and a
stock AI business email 0.

Nothing here needs an API key. It runs on any text.

    python voice_match.py draft.txt [--profile profile.json]
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

import features

# Below this there isn't enough text for the numbers to mean anything — a
# two-sentence text message can't be scored on burstiness.
MIN_WORDS = 25
MIN_SENTENCES = 3

# Score at or above this reads as the person; below it, Compose revises once.
PASS_MARK = 72


@dataclass
class Dimension:
    name: str
    yours: float
    draft: float
    score: float  # 0-1
    note: str  # plain-language, only when it drifts

    @property
    def ok(self) -> bool:
        return self.score >= 0.6


@dataclass
class Match:
    score: int  # 0-100, tells already deducted
    dimensions: list[Dimension] = field(default_factory=list)
    tells: list[str] = field(default_factory=list)
    measurable: bool = True

    @property
    def needs_revision(self) -> bool:
        return self.measurable and (self.score < PASS_MARK or bool(self.tells))

    def feedback(self) -> str:
        """What to tell the model so a second attempt is closer."""
        parts = [d.note for d in self.dimensions if not d.ok and d.note]
        if self.tells:
            parts.append(
                "Remove these — they read as machine-written, and this person "
                "never writes them: " + "; ".join(self.tells) + "."
            )
        return "\n".join(f"- {p}" for p in parts)

    def summary(self) -> str:
        if not self.measurable:
            return "too short to score"
        off = [d.name for d in self.dimensions if not d.ok]
        return f"{self.score}/100" + (f" — off on {', '.join(off)}" if off else " — matches")


# Phrases that mark text as machine-written. Avoiding them is a quality bar for
# a message you send as yourself; there is no detector to defeat on your own
# email. Each entry is (pattern, what to call it in feedback).
TELLS = [
    (r"i hope (this|you)[^.!?]{0,40}(finds you well|are doing well|is doing well)", "\"I hope this finds you well\""),
    (r"i (just )?wanted to reach out", "\"I wanted to reach out\""),
    (r"i'?m reaching out", "\"I'm reaching out\""),
    (r"\bmoreover\b", "\"Moreover\""),
    (r"\bfurthermore\b", "\"Furthermore\""),
    (r"\badditionally\b", "\"Additionally\""),
    (r"\bin conclusion\b", "\"In conclusion\""),
    (r"\bthat being said\b", "\"That being said\""),
    (r"\bcircle back\b", "\"circle back\""),
    (r"\btouch base\b", "\"touch base\""),
    (r"\bleverage\b", "\"leverage\""),
    (r"at your earliest convenience", "\"at your earliest convenience\""),
    (r"(don'?t|do not) hesitate to", "\"don't hesitate to\""),
    (r"\bdelve\b", "\"delve\""),
    (r"\btestament to\b", "\"testament to\""),
    (r"\btapestry\b", "\"tapestry\""),
    (r"it'?s worth noting", "\"it's worth noting\""),
    (r"\bseamless(ly)?\b", "\"seamless\""),
    (r"\bmyriad\b", "\"myriad\""),
    # The "not just X, but Y" swell, and its cousin. Both are strong tells.
    (r"\bnot just\b[^.!?]{2,50}\bbut\b", "the \"not just … but …\" construction"),
    (r"\bit'?s not (just )?about\b[^.!?]{2,50}\bit'?s about\b", "the \"it's not about X, it's about Y\" construction"),
]


def find_tells(text: str) -> list[str]:
    low = text.lower()
    found = []
    for pattern, label in TELLS:
        if re.search(pattern, low):
            found.append(label)
    return found


def _band(diff: float, perfect: float, zero: float) -> float:
    """1.0 while the gap is within tolerance, sliding to 0 at the far edge."""
    if diff <= perfect:
        return 1.0
    if diff >= zero:
        return 0.0
    return 1 - (diff - perfect) / (zero - perfect)


def score(text: str, profile: dict) -> Match:
    """Compare a draft against a profile. Weights favour rhythm because that is
    what a reader hears first and what machine prose flattens most."""
    try:
        m = features.analyse(text)
    except ValueError:
        return Match(score=0, measurable=False)

    if m.word_count < MIN_WORDS or m.sentence_count < MIN_SENTENCES:
        return Match(score=0, measurable=False)

    dims: list[Dimension] = []

    # Tolerances are asymmetric on purpose. Drifting one way sounds like a
    # machine; drifting the other usually just means the message is casual.
    # Writing plainer, shorter or less comma-heavy than your schoolwork baseline
    # is what a real text message looks like — penalising that would score the
    # genre, not the person. Writing fancier is the actual tell.
    def add(name, yours, draft, weight, low_note, high_note,
            perfect, zero, perfect_low=None, zero_low=None):
        if yours is None:
            return
        if draft < yours:
            p, z = (perfect if perfect_low is None else perfect_low,
                    zero if zero_low is None else zero_low)
        else:
            p, z = perfect, zero
        s = _band(abs(draft - yours), p, z)
        note = ""
        if s < 0.6:
            note = (low_note if draft < yours else high_note).format(
                yours=round(yours, 1), draft=round(draft, 1)
            )
        d = Dimension(name, round(yours, 2), round(draft, 2), s, note)
        d.weight = weight  # type: ignore[attr-defined]
        dims.append(d)

    # Long sentences are the tell; short ones read as human, so the low side is
    # looser than the high side.
    add(
        "sentence length", profile.get("mean_sentence"), m.mean_sentence,
        perfect=1.5, zero=8.0, perfect_low=3.5, zero_low=10.0, weight=0.35,
        low_note="Sentences are much shorter than this person's ({draft} words vs their {yours}) — let some run longer.",
        high_note="Sentences run long ({draft} words vs their {yours}) — cut them down, this person writes short and direct.",
    )
    # Reversed: here the *low* side is the machine tell. Uniform sentence
    # lengths are what flat generated prose sounds like; extra swing is human.
    add(
        "variation", profile.get("burstiness"), m.burstiness,
        perfect=0.10, zero=0.42, perfect_low=0.10, zero_low=0.38, weight=0.25,
        low_note="Every sentence is a similar length ({draft} vs their {yours}) — that flat rhythm is the clearest machine tell. Mix short punchy sentences with longer ones.",
        high_note="Sentence lengths swing harder than this person's ({draft} vs their {yours}) — even it out a little.",
    )
    add(
        "word plainness", profile.get("mean_word_length"), m.mean_word_length,
        perfect=0.18, zero=0.75, perfect_low=0.9, zero_low=2.2, weight=0.20,
        low_note="Words are much shorter than this person's ({draft} letters vs their {yours}) — fine for a casual message.",
        high_note="Vocabulary is fancier than this person's ({draft} letters per word vs their {yours}) — use plainer, everyday words.",
    )
    # Deliberately light. How many uncommon words a text uses is driven mostly by
    # what it's about — a shift-swap email cannot reach the rare-word rate of a
    # chemistry worksheet, and penalising it for that measures subject matter,
    # not voice. Kept because a draft stuffed with showy vocabulary is still a
    # real signal; weighted low because the innocent case is common.
    add(
        "vocabulary reach", profile.get("rare_word_rate"), m.rare_word_rate * 100,
        perfect=2.5, zero=8.0, perfect_low=6.0, zero_low=14.0, weight=0.05,
        low_note="Fewer uncommon words than this person uses ({draft}% vs {yours}%) — usually just the subject, not a problem.",
        high_note="More uncommon words than this person uses ({draft}% vs {yours}%) — swap the showy ones for plain ones.",
    )

    yours_punct = profile.get("punctuation", {})
    add(
        "comma rate", yours_punct.get("comma"), m.punctuation_per_1k["comma"],
        perfect=10.0, zero=38.0, perfect_low=26.0, zero_low=60.0, weight=0.15,
        low_note="Fewer commas than this person uses ({draft} vs {yours} per 1,000 words).",
        high_note="More commas than this person uses ({draft} vs {yours} per 1,000 words).",
    )

    total_weight = sum(getattr(d, "weight", 0.0) for d in dims) or 1.0
    raw = sum(d.score * getattr(d, "weight", 0.0) for d in dims) / total_weight

    # Marks this person effectively never uses. build_profile drops anything
    # under 0.4 per 1,000 words, so an absent mark means "never" — not unknown.
    absent_penalty = 0.0
    for mark, label in (("semicolon", "semicolons"), ("exclamation", "exclamation points"), ("dash", "em dashes")):
        theirs = yours_punct.get(mark, 0.0)
        drafted = m.punctuation_per_1k[mark]
        if theirs < 1.0 and drafted > theirs + 2.0:
            absent_penalty += 0.05
            dims.append(
                Dimension(
                    mark, round(theirs, 1), round(drafted, 1), 0.0,
                    f"This person almost never uses {label} — take them out.",
                )
            )

    tells = find_tells(text)
    points = round(max(0.0, raw - absent_penalty) * 100) - 8 * len(tells)
    return Match(score=max(0, min(100, points)), dimensions=dims, tells=tells)


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__.strip(), file=sys.stderr)
        return 1
    path = Path(argv[1])
    profile_path = Path(__file__).parent / "profile.json"
    if "--profile" in argv:
        profile_path = Path(argv[argv.index("--profile") + 1])

    if not path.exists():
        print(f"no draft at {path}", file=sys.stderr)
        return 1
    if not profile_path.exists():
        print(f"no profile at {profile_path} — run ingest.py first", file=sys.stderr)
        return 1

    profile = json.loads(profile_path.read_text(encoding="utf-8"))
    result = score(path.read_text(encoding="utf-8"), profile)

    if not result.measurable:
        print("Too short to score — needs about 25 words and 3 sentences.")
        return 0

    print(f"Voice match: {result.score}/100\n")
    for d in result.dimensions:
        flag = "ok " if d.ok else "off"
        print(f"  [{flag}] {d.name:<16} you {d.yours:<8} draft {d.draft}")
    if result.tells:
        print(f"\n  Machine tells: {', '.join(result.tells)}")
    if result.feedback():
        print(f"\nWhat's off:\n{result.feedback()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
