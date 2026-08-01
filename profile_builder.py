"""Turn a segmented corpus into the profile the dashboard renders.

One code path builds the numbers, whether they come from Luke's demo corpus or
someone else's dropped-in export. The dashboard never sees invented data.
"""

from __future__ import annotations

import re
from collections import Counter

import features
from segment import Segmented, is_prompt

BINS = [(1, 5), (6, 10), (11, 15), (16, 20), (21, 25), (26, 30), (31, 10**6)]

# How many of the writer's own sentences to keep as exemplars.
SAMPLE_COUNT = 8


# Sentence-level instruction markers. segment.is_prompt works on whole lines and
# still lets assignment text through mid-line ("Once it has stopped, empty the
# beaker"), which is harmless in aggregate statistics but not as an exemplar:
# a quoted teacher sentence teaches the wrong voice directly.
INSTRUCTIONAL = re.compile(
    r"\b(should be|must be|make sure|be sure to|worksheet|your (answer|paper|group|teacher)"
    r"|hand (drawn|in)|turn (it )?in|below|following|as you (watch|read)|example:)\b",
    re.I,
)
IMPERATIVE_ANYWHERE = re.compile(
    r"(^|[,;:]\s*)(empty|complete|return|write|list|draw|label|circle|fill|record|watch"
    r"|read|answer|describe|explain|identify|calculate|compare|define|choose|select)\b",
    re.I,
)


def looks_authored(sentence: str) -> bool:
    """Conservative: reject anything that could be the assignment talking.

    Dropping a real sentence of theirs costs one exemplar out of thousands of
    candidates. Keeping a teacher's sentence teaches the model to write like the
    worksheet, which is the exact failure this whole tool exists to avoid.
    """
    if is_prompt(sentence):
        return False
    if INSTRUCTIONAL.search(sentence) or IMPERATIVE_ANYWHERE.search(sentence):
        return False
    # Definition/notes formatting: "Term (1840s) – meaning", "Example: ..."
    if re.search(r"[–—-]\s+[A-Z]", sentence) or ":" in sentence:
        return False
    return True


def pick_samples(docs: list[Segmented], limit: int = SAMPLE_COUNT) -> list[str]:
    """Real sentences this person wrote, for showing rather than describing.

    Describing a voice in numbers only goes so far — "11-word sentences, plain
    words" fits thousands of writers. A handful of their actual sentences is the
    strongest signal there is for reproducing how they sound.

    Chosen for being ordinary: mid-length, complete, one per document so no
    single assignment dominates, and varied openers so the set doesn't teach a
    tic that isn't there. Anything still shaped like a teacher's prompt is
    dropped — those leak through the rule-based segmenter, and teaching the
    prompt back as the student's voice is worse than teaching nothing.
    """
    seen_openers: set[str] = set()
    picked: list[str] = []

    for doc in docs:
        best = None
        # Only lines positioned as answers to a prompt. Under the rule-based
        # segmenter this is a much cleaner pool than every surviving line; under
        # LLM segmentation the two are the same thing.
        pool = doc.answers or doc.responses
        for sentence in features.sentences("\n".join(pool)):
            sentence = sentence.strip()
            count = len(features.words(sentence))
            if not 7 <= count <= 22 or not sentence[-1:] in ".!?":
                continue
            if not looks_authored(sentence):
                continue
            opener = sentence.split()[0].lower().strip(",.;:")
            if opener in seen_openers:
                continue
            # Closest to the middle of the band reads as most typical.
            if best is None or abs(count - 14) < abs(len(features.words(best)) - 14):
                best = sentence
        if best:
            picked.append(best)
            seen_openers.add(best.split()[0].lower().strip(",.;:"))
        if len(picked) >= limit:
            break

    return picked


def build_profile(
    docs: list[Segmented], owner: str | None = None, segmentation: str = "rules"
) -> dict:
    if not docs:
        raise ValueError("no documents to profile")

    combined = "\n".join(d.text for d in docs)
    openers = [o for d in docs for o in d.answer_openers]
    m = features.analyse(combined, response_openers=openers)

    lengths = [
        len(features.words(s))
        for s in features.sentences(combined)
        if features.words(s)
    ]
    histogram = [
        {
            "label": f"{lo}-{hi}" if hi < 10**6 else f"{lo}+",
            "count": sum(1 for n in lengths if lo <= n <= hi),
        }
        for lo, hi in BINS
    ]

    opener_counts = Counter(o.lower() for o in openers)

    return {
        "owner": owner,
        # How the student's writing was separated from the teacher's prompts:
        # "llm" or "rules". The two don't give identical numbers, so the profile
        # carries its own provenance rather than leaving it to be guessed.
        "segmentation": segmentation,
        "documents": len(docs),
        "words": m.word_count,
        "sentences": m.sentence_count,
        "mean_sentence": round(m.mean_sentence, 1),
        "median_sentence": m.median_sentence,
        "stdev_sentence": round(m.stdev_sentence, 1),
        "shortest": m.shortest,
        "longest": m.longest,
        "burstiness": round(m.burstiness, 2),
        "mtld": round(m.mtld),
        "mean_word_length": round(m.mean_word_length, 2),
        "rare_word_rate": round(m.rare_word_rate * 100, 1),
        "verdict_first_rate": round(m.verdict_first_rate * 100),
        "histogram": histogram,
        "punctuation": {
            k: round(v, 1)
            for k, v in sorted(m.punctuation_per_1k.items(), key=lambda x: -x[1])
            if v >= 0.4
        },
        "openers": [{"word": w, "count": c} for w, c in opener_counts.most_common(8)],
        "tics": [
            {"phrase": p, "docs": n}
            for p, n in features.find_tics([d.text for d in docs], min_docs=3)[:10]
        ],
        "errors": {
            "doubled_keystrokes": m.errors.doubled_keystrokes,
            "case_stutters": sorted(set(m.errors.case_stutters)),
            "lowercase_starts": m.errors.lowercase_starts,
            "likely_typos": [
                {"wrong": w, "suggestion": s} for w, s in m.errors.likely_typos
            ],
            "unknown_terms": sorted(m.errors.unknown_terms),
        },
        # Their own sentences, for Compose to imitate directly. Local to this
        # profile — nothing here is sent anywhere the profile itself isn't.
        "samples": pick_samples(docs),
        "titles": sorted(d.title for d in docs),
    }
