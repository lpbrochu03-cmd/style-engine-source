"""Build the static copy of the app — the one you send people.

    python build_share.py                          # writes share/index.html
    python build_share.py docs                     # writes docs/index.html
    python build_share.py docs --api https://api.example.com

GitHub Pages will serve a repo's root or its `docs/` folder and nothing else, so
`docs` is the argument to use if that's where this is going. Any other host —
Netlify, Cloudflare Pages, S3 — takes the folder as it is.

The shared page is the same `index.html`, with one or two flags set. No fork, no
second copy to keep in sync: edit `index.html` and run this again.

What the share flag changes, and why:

* **Test Prep and Compose are removed.** Both read or write with the model, and
  a static host has no server holding a key. Compose's fallback prints a
  terminal command — fine for you, meaningless to the person you're trying to
  impress; Test Prep has no offline half at all.
* **The Mirror, Draft Feedback and Assignments stay.** All three run entirely in
  the browser. The Mirror is the whole pitch, Feedback falls back to its
  in-browser scoring when no server answers, and Assignments is a checklist held
  in the visitor's own localStorage.

`--api` is what turns the shared page from a demo into the top of the funnel.

Without it the page is the whole program: it computes in the tab, sends nothing,
and says so. Nothing asks for an email, because there would be nowhere to put
one — a form that quietly drops what people type is worse than no form.

With it, every app-relative request goes to that backend instead of to the
static host, which gives the shared page three things it cannot have on its own:
the waiting list under the Mirror, the shop, and the Privacy and Terms pages
that collecting an address obliges you to link.

Two things have to be true on the backend before that works, and both are
one-line settings — see "Putting the free half somewhere public" in README.md:

    STYLE_ENGINE_ORIGINS=https://you.github.io    # or CORS blocks every call
    STYLE_ENGINE_WAITLIST=1                       # while there's no live Stripe

Put the built folder anywhere that serves a file: GitHub Pages, a Netlify drop,
an S3 bucket. There is no build step, no dependency, and nothing to configure.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / "index.html"

FLAG = "<script>window.STYLE_ENGINE_SHARE = true;</script>\n"

# The page opens with its <title>; the flags go straight after, so they're set
# long before the app's own script runs at the bottom of the document.
ANCHOR = "<title>Style Engine</title>"


def api_flag(api: str) -> str:
    """The backend the built page should talk to, as a line of script.

    Quoted through JSON rather than pasted between quotes: a stray quote or
    backslash in the URL would otherwise close the string and leave a page that
    fails to parse, which on a static host you find out about from a stranger.
    """
    import json

    return f"<script>window.STYLE_ENGINE_API = {json.dumps(api)};</script>\n"


def check_api(api: str) -> str:
    """Reject the URLs that fail only once the page is deployed."""
    parsed = urlparse(api)
    if parsed.scheme not in ("http", "https"):
        sys.exit(f"--api needs an http:// or https:// URL, got {api!r}")
    if not parsed.netloc:
        sys.exit(f"--api needs a host, got {api!r}")
    if parsed.query or parsed.fragment:
        sys.exit("--api takes a bare origin — no query string, no fragment.")
    # Every call is built as base + "/waitlist", so a trailing slash would ask
    # for //waitlist. Some servers route that, some 404 it; none of them should
    # have to.
    return api.rstrip("/")


def build(out_dir: Path, api: str = "") -> Path:
    html = SOURCE.read_text(encoding="utf-8")
    if ANCHOR not in html:
        sys.exit(f"Couldn't find {ANCHOR!r} in index.html — has the title changed?")
    if "STYLE_ENGINE_SHARE" not in html:
        sys.exit("index.html has no share-mode support (applyShareMode is missing).")
    if api and "STYLE_ENGINE_API" not in html:
        sys.exit("index.html has no API-base support (the fetch shim is missing).")

    flags = FLAG + (api_flag(api) if api else "")
    out_dir.mkdir(exist_ok=True)
    out = out_dir / "index.html"
    out.write_text(html.replace(ANCHOR, ANCHOR + "\n" + flags, 1), encoding="utf-8")

    # GitHub Pages runs everything through Jekyll otherwise, which silently
    # eats files and folders beginning with an underscore. Nothing here starts
    # with one today, but the failure is invisible when it happens.
    (out_dir / ".nojekyll").write_text("", encoding="utf-8")
    return out


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(
        description="Build the static, sendable copy of Style Engine.",
        epilog="With no --api the page sends nothing anywhere and asks for nothing.",
    )
    ap.add_argument("out", nargs="?", default="share",
                    help="folder to write into (default: share; use docs for GitHub Pages)")
    ap.add_argument("--api", default="",
                    help="origin of the backend the page should talk to, e.g. https://api.example.com")
    args = ap.parse_args(argv)

    api = check_api(args.api) if args.api else ""
    out = build(ROOT / args.out, api)
    kb = out.stat().st_size / 1024
    # `share` and `docs` sit under the project and read best shortened. An
    # absolute path somewhere else is legal too, and shortening that one raises
    # rather than returning it unchanged.
    try:
        shown = out.relative_to(ROOT)
    except ValueError:
        shown = out
    print(f"wrote {shown} ({kb:.0f} KB, one file, no dependencies)")
    if api:
        print(f"talks to: {api}")
        print(f"  that server needs STYLE_ENGINE_ORIGINS set to the host you put this on,")
        print(f"  or the browser blocks every call before it leaves the page.")
    else:
        print("no backend: the Mirror works, nothing is sent, and nothing asks for an email.")
        print("  add --api https://your-backend to turn on the waiting list and the shop.")
    print(f"test it:  python -m http.server 8123 --directory {args.out}")
    print("then open http://localhost:8123")


if __name__ == "__main__":
    main()
