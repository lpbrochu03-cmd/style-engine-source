"""Build the static copy of the app — the one you send people.

    python build_share.py            # writes share/index.html
    python build_share.py docs       # writes docs/index.html

GitHub Pages will serve a repo's root or its `docs/` folder and nothing else, so
`docs` is the argument to use if that's where this is going. Any other host —
Netlify, Cloudflare Pages, S3 — takes the folder as it is.

The shared page is the same `index.html`, with one flag set. No fork, no second
copy to keep in sync: edit `index.html` and run this again.

What the flag changes, and why:

* **Assignments and Test Prep are removed.** They're sample data with a "Sample"
  badge on them. You know that; a stranger clicking a tab and finding someone
  else's Health homework does not, and concludes the app is broken or fake.
* **Compose is removed.** It needs a server holding a Claude API key. On a
  static host there isn't one, and the fallback prints a terminal command —
  fine for you, meaningless to the person you're trying to impress.
* **The Mirror and Draft Feedback stay.** Both run entirely in the browser. The
  Mirror is the whole pitch, and Feedback falls back to its in-browser scoring
  when no server answers.

Nothing else differs. The billing UI never appears because it only renders when
a server says billing is configured, and no server is answering.

Put `share/` anywhere that serves a file: GitHub Pages, a Netlify drop, an S3
bucket. There is no build step, no dependency, and nothing to configure.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / "index.html"

FLAG = "<script>window.STYLE_ENGINE_SHARE = true;</script>\n"

# The page opens with its <title>; the flag goes straight after, so it's set
# long before the app's own script runs at the bottom of the document.
ANCHOR = "<title>Style Engine</title>"


def build(out_dir: Path) -> Path:
    html = SOURCE.read_text(encoding="utf-8")
    if ANCHOR not in html:
        sys.exit(f"Couldn't find {ANCHOR!r} in index.html — has the title changed?")
    if "STYLE_ENGINE_SHARE" not in html:
        sys.exit("index.html has no share-mode support (applyShareMode is missing).")

    out_dir.mkdir(exist_ok=True)
    out = out_dir / "index.html"
    out.write_text(html.replace(ANCHOR, ANCHOR + "\n" + FLAG, 1), encoding="utf-8")

    # GitHub Pages runs everything through Jekyll otherwise, which silently
    # eats files and folders beginning with an underscore. Nothing here starts
    # with one today, but the failure is invisible when it happens.
    (out_dir / ".nojekyll").write_text("", encoding="utf-8")
    return out


if __name__ == "__main__":
    name = sys.argv[1] if len(sys.argv) > 1 else "share"
    out = build(ROOT / name)
    kb = out.stat().st_size / 1024
    print(f"wrote {out.relative_to(ROOT)} ({kb:.0f} KB, one file, no dependencies)")
    print(f"test it:  python -m http.server 8123 --directory {name}")
    print("then open http://localhost:8123")
