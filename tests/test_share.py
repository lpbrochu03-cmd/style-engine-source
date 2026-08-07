"""The build that goes on a static host.

Everything here is string checks against the built file, which is the right
shape of test for this: the thing that breaks is not a function returning the
wrong value, it's a page shipping with a form pointed at a server that isn't
there. That failure is silent in the worst way — it looks fine to you, because
you test it with the backend running on the same machine.

Two builds, two contracts:

* no `--api` — the page is the whole program. It must not ask for an email,
  because there is nowhere to put one.
* with `--api` — it may ask, and then it owes the visitor a Privacy link and a
  Terms link, and every call has to leave for the backend rather than the host.
"""
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import build_share                                          # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="se-share-test-"))
ok, fail = 0, 0


def check(label, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print(f"  PASS  {label}")
    else:
        fail += 1
        print(f"  FAIL  {label}  {detail}")


def built(name, api=""):
    return build_share.build(TMP / name, api).read_text(encoding="utf-8")


print("\nthe source the build reads")
source = (ROOT / "index.html").read_text(encoding="utf-8")
check("index.html still has the anchor the flags are spliced after",
      build_share.ANCHOR in source)
check("and the shim that re-points fetches", "STYLE_ENGINE_API" in source)
check("the app itself ships with neither flag set",
      "window.STYLE_ENGINE_SHARE = true" not in source
      and "window.STYLE_ENGINE_API =" not in source,
      "running locally must be untouched by any of this")

print("\nbuilt with no backend")
plain = built("plain")
check("share mode is on", "window.STYLE_ENGINE_SHARE = true" in plain)
check("no backend is named", "window.STYLE_ENGINE_API =" not in plain)
check("the flag lands before the app's own script",
      plain.index("window.STYLE_ENGINE_SHARE") < plain.index("function applyShareMode"))
check("Jekyll is disabled for Pages", (TMP / "plain" / ".nojekyll").exists())
check("it still contains the whole Mirror", "function renderMirror" in plain)

print("\nbuilt against a backend")
wired = built("wired", "https://api.example.com")
check("share mode is still on", "window.STYLE_ENGINE_SHARE = true" in wired)
check("and the backend is named", '"https://api.example.com"' in wired)
check("the two builds differ by exactly the flag",
      len(wired) - len(plain) == len(build_share.api_flag("https://api.example.com")),
      "one source, one splice — a second copy of the app would drift")

print("\nthe URL is quoted, not pasted")
check("a quote in the URL can't close the string",
      '\\"' in build_share.api_flag('https://x.test/"+alert(1)+"'),
      build_share.api_flag('https://x.test/"+alert(1)+"'))
check("and a backslash can't escape out of it",
      "\\\\" in build_share.api_flag("https://x.test/\\"))

print("\nURLs that only fail once deployed")
check("a trailing slash is dropped", build_share.check_api("https://x.test/") == "https://x.test",
      "or every call asks for //waitlist")
check("several are too", build_share.check_api("https://x.test///") == "https://x.test")
check("a path is kept", build_share.check_api("https://x.test/api") == "https://x.test/api",
      "a backend behind a path prefix is normal")
for bad, why in [("api.example.com", "no scheme"),
                 ("ftp://x.test", "wrong scheme"),
                 ("https://", "no host"),
                 ("https://x.test?a=1", "query string"),
                 ("https://x.test#f", "fragment")]:
    try:
        build_share.check_api(bad)
        check(f"{bad!r} is refused ({why})", False, "it was accepted")
    except SystemExit:
        check(f"{bad!r} is refused ({why})", True)

print("\nasking for an address")
check("the form and the code that posts it are one function each",
      source.count("function waitlistCard") == 1 and source.count('fetch("/waitlist"') == 1,
      "three things ask now — a 402, the shared card, and 'ask to buy' — so the "
      "poster is shared and only the wording differs")
check("a 402 still reaches it", "function renderWaitlist" in wired)
check("and the shared page mounts it without needing one",
      "function mountShareWaitlist" in wired)
check("but only when there's somewhere to send it",
      "if (!API_BASE) return;\n  mountShareWaitlist();" in wired,
      "a form that drops what people type is worse than no form")

print("\nwhat each build promises about where writing goes")
check("with no backend it says nothing is sent",
      "nothing is uploaded, stored, or sent anywhere" in plain)
check("with one, it stops saying that",
      "your writing is never uploaded" in wired,
      "the sentence has to survive the page gaining an email box")
# Resolved in the browser, not at build time, so what's checkable here is that
# both links are built through serverUrl rather than hardcoded to a path that
# only exists next to a running server.
check("and links Privacy and Terms through the backend, not at a bare path",
      wired.count('href="${serverUrl("/privacy")}"') == 2
      and wired.count('href="${serverUrl("/terms")}"') == 2,
      "collecting an address is what obliges the link: one pair in the rail, "
      "one under the form")

print("\nwhat a stranger's homework does on the page they were sent")
# The sharpest edge on the whole build. Before --api this was safe by accident:
# the upload path existed, and nothing answered it. Given a backend it would
# have started posting other people's schoolwork the first time it deployed,
# under a hero paragraph promising the opposite.
check("the shared build never uploads a dropped file, backend or not",
      "window.STYLE_ENGINE_SHARE\n    ? [] :" in wired,
      "the backend is there to take an address, not a stranger's homework")
check("the local app still prefers the Python engine",
      'const res = await fetch("/profile"' in source,
      "in-browser compute is the fallback here, not the plan")
check("the promise is narrowed, not deleted",
      'hero.innerHTML.replace(' in wired
      and '"Your writing never leaves this tab."' in wired)
check("and the paragraph it edits is findable",
      source.count('id="heroPromise"') == 1)

print("\nthe file says what encoding it is")
check("charset is declared, not guessed",
      '<meta charset="utf-8">' in plain,
      "opened from a file:// or a host that sets no charset, every em dash breaks")
check("early enough to count",
      plain.index('<meta charset="utf-8">') < 1024,
      "browsers stop looking after the first 1024 bytes")

print("\nthe shop")
check("no backend, no shop side", 'data-side-btn="store"' in plain,
      "the markup is always there; applyShareMode is what removes it")
check("and the switch goes with the panel",
      'document.querySelector(\'.sides button[data-side-btn="store"]\')?.remove();' in plain,
      "leaving it opens an empty half of the app with no way back")

print("\nthe back room")
check("the door doesn't open onto a 404",
      "if (window.STYLE_ENGINE_SHARE && !API_BASE) return;" in plain)
check("and goes to the backend when there is one",
      'const room = serverUrl("/store");' in wired)

shutil.rmtree(TMP, ignore_errors=True)
print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
