"""Style mirror — show a writer their own measured patterns.

Nothing here generates text. It reads a corpus of the student's own work and
reports what it finds, which is the half of the idea that stands on its own.

    python demo.py [corpus_dir] [--no-llm]
"""

from __future__ import annotations

import sys
from pathlib import Path

import features
from segment import load_corpus_result

DEFAULT_CORPUS = Path(
    r"C:\Users\lpbro\AppData\Local\Temp\claude\C--Users-lpbro"
    r"\5d1c5311-937e-435f-bdee-00100921ba40\scratchpad\corpus"
)

RULE = "=" * 72


def heading(title: str) -> None:
    print(f"\n{title}\n{'-' * len(title)}")


def main(argv: list[str]) -> int:
    use_llm = "--no-llm" not in argv
    positional = [a for a in argv[1:] if not a.startswith("-")]
    corpus_dir = Path(positional[0]) if positional else DEFAULT_CORPUS
    if not corpus_dir.is_dir():
        print(f"no corpus at {corpus_dir}", file=sys.stderr)
        return 1

    result = load_corpus_result(corpus_dir, use_llm=use_llm)
    docs = result.docs
    if not docs:
        print("no documents survived segmentation", file=sys.stderr)
        return 1

    combined = "\n".join(d.text for d in docs)
    openers = [o for d in docs for o in d.answer_openers]
    m = features.analyse(combined, response_openers=openers)

    print(RULE)
    print("STYLE MIRROR")
    print(RULE)
    print(f"{len(docs)} documents, {m.word_count:,} words of your own writing")
    print("(teacher prompts, group work and personal reflections excluded)")
    print(f"prompts separated by: {result.label}")

    heading("Rhythm")
    print(f"  average sentence      {m.mean_sentence:.1f} words")
    print(f"  median                {m.median_sentence:.0f} words")
    print(f"  range                 {m.shortest} to {m.longest} words")
    print(f"  variation (stdev)     {m.stdev_sentence:.1f}")
    print(f"  burstiness            {m.burstiness:.2f}")
    print()
    if m.mean_sentence < 14:
        print("  You write short. Typical published prose runs 15-20 words per")
        print("  sentence; you sit below that, which reads as direct.")
    else:
        print("  Your sentence length sits in the normal range for prose.")
    if m.burstiness > 0.6:
        print("  Consecutive sentences vary a lot in length - that variation is")
        print("  what stops writing sounding mechanical.")

    heading("Vocabulary")
    print(f"  lexical diversity     {m.mtld:.0f} (MTLD)")
    print(f"  average word length   {m.mean_word_length:.2f} letters")
    print(f"  uncommon words        {m.rare_word_rate * 100:.1f}% of all words")

    heading("Punctuation fingerprint (per 1,000 words)")
    for name, rate in sorted(m.punctuation_per_1k.items(), key=lambda x: -x[1]):
        if rate >= 0.5:
            print(f"  {name:<12} {rate:6.1f}")
    if m.punctuation_per_1k["semicolon"] < 0.5:
        print("\n  You never use semicolons. Not a fault - just a fact about you.")

    heading("How you open answers")
    for word, count in m.openers.most_common(8):
        share = count / sum(m.openers.values()) * 100
        print(f"  {word:<12} {count:>3}  ({share:.0f}%)")
    print()
    print(f"  {m.verdict_first_rate * 100:.0f}% of your answers commit to a position in")
    print("  the first few words, then justify it. Most students hedge first.")

    heading("Recurring phrases")
    tics = features.find_tics([d.text for d in docs], min_docs=3)
    if tics:
        for phrase, n in tics[:12]:
            print(f"  {n} docs   \"{phrase}\"")
    else:
        print("  Corpus too small for reliable phrase detection.")

    heading("Error signature")
    e = m.errors
    print("  These are two different problems and deserve different fixes.\n")

    print(f"  Transcription slips - hands outrunning you ({len(e.doubled_keystrokes)}):")
    for slip in e.doubled_keystrokes[:8]:
        print(f"      {slip}")
    if e.case_stutters:
        print(f"  Case stutters ({len(e.case_stutters)}): "
              f"{', '.join(sorted(set(e.case_stutters))[:8])}")
    print(f"  Sentences starting lowercase: {e.lowercase_starts}")

    print(f"\n  Likely misspellings ({len(e.likely_typos)}):")
    for wrong, suggestion in e.likely_typos[:12]:
        print(f"      {wrong:<16} -> {suggestion}")

    if e.unknown_terms:
        print(f"\n  Unrecognised, not classified ({len(e.unknown_terms)}) - a mix of")
        print("  technical vocabulary and typos too mangled to match confidently:")
        print(f"      {', '.join(sorted(e.unknown_terms))}")

    print(f"\n{RULE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
