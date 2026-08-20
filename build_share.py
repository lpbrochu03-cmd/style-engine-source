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
static host, which gives the shared page two things it cannot have on its own:
the waiting list under the Mirror, and the shop.

Privacy and Terms are handled separately, by `--pages`, because they are the one
thing the page needs whether or not a backend exists — collecting an address
obliges you to link them, and printing "for 13 and over" beside a dead link is
worse than printing neither. Locally they are two routes the server renders. On
a static host they are two folders the site publishes, and this page sits at
/app/, one level below them, so the link has to climb: `--pages` defaults to
`..` when there is no --api and to the backend when there is. Pass it only if
the built page lands somewhere that does not match either shape.

Two things have to be true on the backend before that works, and both are
one-line settings — see "Putting the free half somewhere public" in README.md:

    STYLE_ENGINE_ORIGINS=https://you.github.io    # or CORS blocks every call
    STYLE_ENGINE_WAITLIST=1                       # while there's no live Stripe

Put the built folder anywhere that serves a file: GitHub Pages, a Netlify drop,
an S3 bucket. There is no build step, no dependency, and nothing to configure.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / "index.html"

FLAG = "<script>window.STYLE_ENGINE_SHARE = true;</script>\n"

# The page opens with its <title>; the flags go straight after, so they're set
# long before the app's own script runs at the bottom of the document.
ANCHOR = "<title>Style Engine</title>"


def pages_flag(pages: str) -> str:
    """Where the built page should look for Privacy and Terms.

    Locally those are two routes the server renders. On a static host they are
    two folders the site publishes, and the app is not at the site root — it is
    at /app/, one level below them — so the link has to climb. Getting this
    wrong is invisible until a stranger clicks Privacy on the live site and
    lands on the host's 404, which is why it defaults rather than waiting to be
    passed.
    """
    import json

    return f"<script>window.STYLE_ENGINE_PAGES = {json.dumps(pages)};</script>\n"


def default_pages(api: str) -> str:
    """`../` unless a backend is answering, in which case that backend serves them.

    Both defaults are the right answer for the deployment they describe, so
    neither is a flag anyone has to remember: with --api the server renders
    /privacy itself; without one, the only copy that exists is the site's own
    published page sitting beside /app/.
    """
    return "" if api else ".."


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


def build(out_dir: Path, api: str = "", pages: str | None = None) -> Path:
    html = SOURCE.read_text(encoding="utf-8")
    if ANCHOR not in html:
        sys.exit(f"Couldn't find {ANCHOR!r} in index.html — has the title changed?")
    if "STYLE_ENGINE_SHARE" not in html:
        sys.exit("index.html has no share-mode support (applyShareMode is missing).")
    if api and "STYLE_ENGINE_API" not in html:
        sys.exit("index.html has no API-base support (the fetch shim is missing).")
    if pages is None:
        pages = default_pages(api)
    if pages and "STYLE_ENGINE_PAGES" not in html:
        sys.exit("index.html has no pages-base support (legalUrl is missing).")

    flags = FLAG + (api_flag(api) if api else "") + (pages_flag(pages) if pages else "")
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
    ap.add_argument("--pages", default=None,
                    help="where Privacy and Terms are published, relative to this page "
                         "(default: .. without --api, the backend with one; pass '' for the backend)")
    args = ap.parse_args(argv)

    api = check_api(args.api) if args.api else ""
    out = build(ROOT / args.out, api, args.pages)
    kb = out.stat().st_size / 1024
    # `share` and `docs` sit under the project and read best shortened. An
    # absolute path somewhere else is legal too, and shortening that one raises
    # rather than returning it unchanged.
    try:
        shown = out.relative_to(ROOT)
    except ValueError:
        shown = out
    # "no dependencies" stopped being true the day the faces were self-hosted:
    # the page asks for five .woff2 files beside it. Missing, it still renders —
    # in the fallback stack, looking almost right — so the build says which it
    # is rather than leaving it to be noticed in a screenshot.
    fonts = sorted(set(re.findall(r"url\('([^']*\.woff2)'\)", out.read_text(encoding="utf-8"))))
    missing = [f for f in fonts if not (out.parent / f).exists()]
    print(f"wrote {shown} ({kb:.0f} KB, one HTML file)")
    if fonts and not missing:
        print(f"fonts: {len(fonts)} found beside it, self-hosted, no third-party requests")
    elif missing:
        print(f"fonts: {len(missing)} of {len(fonts)} NOT found next to the page:")
        print(f"  it wants them at {out.parent.joinpath(fonts[0]).parent}")
        print("  without them the type falls back to system faces and nothing errors.")
    if api:
        print(f"talks to: {api}")
        print(f"  that server needs STYLE_ENGINE_ORIGINS set to the host you put this on,")
        print(f"  or the browser blocks every call before it leaves the page.")
    else:
        print("no backend: the Mirror works, nothing is sent, and nothing asks for an email.")
        print("  add --api https://your-backend to turn on the waiting list and the shop.")
    pages = args.pages if args.pages is not None else default_pages(api)
    if pages:
        print(f"privacy & terms: {pages}/privacy/ and {pages}/terms/ — the site publishes those,")
        print("  so they must exist there or the links in the footer go nowhere.")
    else:
        print(f"privacy & terms: rendered by {api or 'the server this is served from'}")
    print(f"test it:  python -m http.server 8123 --directory {args.out}")
    print("then open http://localhost:8123")


if __name__ == "__main__":
    main()
