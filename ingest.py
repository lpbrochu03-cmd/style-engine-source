"""Front door: turn a dropped-in export into a writing profile. No account.

    python ingest.py <folder-or-zip> [--name "First Last"] [--out profile.json]

Accepts either a folder of .docx files or a Google Takeout / Drive-download
zip. Figures out whose work it is, builds the profile, and writes the JSON the
dashboard reads. Nothing connects to Google; nothing is submitted anywhere.

Why this exists: school Google accounts block third-party API access at the
district level, so "connect your account" is a dead end for most students. This
path needs no permission — the student exports their own work the normal way
(File -> Download, or Google Takeout) and drops it in.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import zipfile
from pathlib import Path

from llm_segment import segment_best
from profile_builder import build_profile
from segment import detect_owner

MAX_ZIP_BYTES = 500 * 1024 * 1024  # refuse absurd archives before extracting


def gather_docx(source: Path) -> tuple[list[Path], Path | None]:
    """Return every .docx under source, unzipping first if it's an archive.

    The second value is a temp dir to clean up, or None when source was already
    a folder.
    """
    if source.is_dir():
        return sorted(source.rglob("*.docx")), None

    if source.suffix.lower() == ".zip":
        if source.stat().st_size > MAX_ZIP_BYTES:
            raise ValueError(f"{source.name} is over 500MB — refusing to extract")

        workdir = Path(tempfile.mkdtemp(prefix="style-engine-"))
        with zipfile.ZipFile(source) as archive:
            for member in archive.namelist():
                # Skip path-traversal entries; extract only Word docs.
                if member.endswith("/") or ".." in Path(member).parts:
                    continue
                if member.lower().endswith(".docx"):
                    archive.extract(member, workdir)
        return sorted(workdir.rglob("*.docx")), workdir

    raise ValueError(f"expected a folder or a .zip, got {source}")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Build a writing profile from an export.")
    parser.add_argument("source", type=Path, help="folder of .docx, or a Takeout/Drive zip")
    parser.add_argument("--name", help="the student's name, if auto-detection guesses wrong")
    parser.add_argument("--out", type=Path, default=Path(__file__).parent / "profile.json")
    parser.add_argument(
        "--no-llm", action="store_true",
        help="separate answers from prompts with the pattern rules only, no API calls",
    )
    args = parser.parse_args(argv[1:])

    if not args.source.exists():
        print(f"not found: {args.source}", file=sys.stderr)
        return 1

    try:
        paths, tempdir = gather_docx(args.source)
    except (ValueError, zipfile.BadZipFile) as exc:
        print(f"could not read {args.source.name}: {exc}", file=sys.stderr)
        return 1

    if not paths:
        print("no .docx files found. Export your work as Word documents and try again.",
              file=sys.stderr)
        return 1

    # Classroom prepends the student's name to each submission. When one name
    # dominates, filter to it — that drops classmates' shared work. When no name
    # dominates (a personal Takeout), every file is already the student's.
    owner = args.name or detect_owner(paths)

    # The model reads each worksheet and returns only the student's answers; the
    # pattern rules are the no-key fallback. Same call either way — segment_best
    # picks, and says which it picked.
    result = segment_best(paths, owner=owner, use_llm=not args.no_llm)
    docs = result.docs

    # A wrong --name, or an over-eager auto-detect, can filter everything out.
    # Fall back to treating the whole export as one author rather than failing.
    if not docs and owner:
        print(f"note: no submissions matched '{owner}', using every document instead.")
        owner = None
        result = segment_best(paths, owner=None, use_llm=not args.no_llm)
        docs = result.docs

    if not docs:
        print("found documents, but none held enough of your own writing to profile.\n"
              "Worksheets that are mostly teacher prompts don't carry a style signal.",
              file=sys.stderr)
        return 1

    profile = build_profile(docs, owner=owner, segmentation=result.method)
    args.out.write_text(json.dumps(profile, indent=2), encoding="utf-8")

    who = owner or "you"
    print(f"  Scanned   {len(paths)} document(s) in {args.source.name}")
    print(f"  Author    {who}" + ("" if owner else "  (personal export — using every file)"))
    print(f"  Method    {result.label}")
    print(f"  Profiled  {profile['documents']} documents, {profile['words']:,} words of your writing")
    print(f"  Voice     {profile['mean_sentence']}-word sentences, "
          f"opens {profile['verdict_first_rate']}% of answers with a verdict")
    if result.method == "rules" and not args.no_llm:
        print("\n  Note: no API key found, so prompts were removed by pattern rules and a")
        print("  little teacher text survives. Set ANTHROPIC_API_KEY for a cleaner read.")
    print(f"\n  Wrote {args.out}")
    print("  Open dashboard.html to see it.")

    if tempdir:
        import shutil
        shutil.rmtree(tempdir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
