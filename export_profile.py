"""Dump the profile as JSON so the dashboard renders measured numbers.

The demo UI should not contain invented statistics. Anything shown as a
measurement comes from here.

    python export_profile.py [corpus_dir] [--no-llm]

The numbers come from profile_builder.build_profile — the same function the
front door and the API use — so the dashboard and a dropped-in export are never
computed two different ways.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from demo import DEFAULT_CORPUS
from profile_builder import build_profile
from segment import DEMO_OWNER
from segment import load_corpus_result


def main(argv: list[str]) -> int:
    use_llm = "--no-llm" not in argv
    positional = [a for a in argv[1:] if not a.startswith("-")]
    corpus_dir = Path(positional[0]) if positional else DEFAULT_CORPUS

    result = load_corpus_result(corpus_dir, use_llm=use_llm)
    if not result.docs:
        print(f"no documents survived segmentation in {corpus_dir}", file=sys.stderr)
        return 1

    payload = build_profile(result.docs, owner=DEMO_OWNER, segmentation=result.method)

    out = Path(__file__).parent / "profile.json"
    out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(json.dumps(payload, indent=2))
    print(f"\nprompts separated by: {result.label}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
