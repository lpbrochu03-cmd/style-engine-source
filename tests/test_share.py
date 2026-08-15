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


def built(name, api="", pages=None):
    return build_share.build(TMP / name, api, pages).read_text(encoding="utf-8")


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
check("the two builds differ by exactly their flags",
      len(wired) - len(plain)
      == len(build_share.api_flag("https://api.example.com")) - len(build_share.pages_flag("..")),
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

print("\nPrivacy and Terms, which have to be reachable from every build")
# The live bug this section was written for: with no --api, serverUrl() returns
# "/privacy" unchanged, and on a project site (user.github.io/repo/) that is the
# *host's* 404, not ours. It looked right in every local test, because locally a
# server does answer /privacy.
check("no link is hardcoded to a bare server path any more",
      'href="${serverUrl("/privacy")}"' not in source
      and 'href="${serverUrl("/terms")}"' not in source,
      "serverUrl is for the pages only a backend renders; these two outlive it")
check("every rendered pair goes through legalUrl",
      source.count('href="${legalUrl("/privacy")}"') == 4
      and source.count('href="${legalUrl("/terms")}"') == 4,
      "the account card, the waiting-list form, and the shared build's note in "
      "both of its versions — with a backend and without one")
check("and the pair written into the document is marked for the same sweep",
      source.count('data-legal="/privacy"') == 1
      and source.count('data-legal="/terms"') == 1)
check("which keeps a working href in the markup regardless",
      '<a href="/privacy" data-legal="/privacy"' in source,
      "if the script never runs, the local app is still right")
check("a build with no backend climbs to the site's own pages",
      'window.STYLE_ENGINE_PAGES = ".."' in plain,
      "the app is served at /app/, one level under /privacy/")
check("a build with a backend lets that backend render them",
      "window.STYLE_ENGINE_PAGES =" not in wired,
      "there is a real /privacy route there, serving the same markdown")
check("and --pages overrides either way",
      'window.STYLE_ENGINE_PAGES = "/legal"'
      in built("legal", "https://api.example.com", "/legal"))
check("the app run locally is untouched by all of it",
      "window.STYLE_ENGINE_PAGES =" not in source,
      "no flag set means legalUrl falls back to the server's own routes")
# What the string checks above could not see, and a browser could: share mode
# rewrites the rail note wholesale, so the pair sitting in the markup was
# deleted on arrival and nothing replaced it. The links were not broken on the
# live site — they were absent, which no count of hrefs in the file would catch.
check("share mode puts the pair back after it rewrites the note",
      'if (PAGES_BASE) note.insertAdjacentHTML("beforeend",' in plain,
      "applyShareMode replaces .rail-note; without this the shared build has no "
      "route to either page at all")
check("and leaves it alone when there is genuinely nowhere to point",
      plain.index("if (PAGES_BASE) note.insertAdjacentHTML")
      > plain.index('note.textContent = "Reads your own writing'),
      "a standalone file with no site around it links nothing, correctly")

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

print("\nthe .zip the dropzone has always invited")
# The counterpart to the rule above. Since a stranger's files never go to the
# server, everything the dropzone offers them has to be readable *here* — and a
# .zip was not. It reached file.text(), which decodes zip bytes as UTF-8 without
# throwing, so an export came back as binary noise and got measured as writing.
check("the dropzone still offers a whole Drive/Takeout export",
      ".zip" in plain and "Drive/Takeout" in plain)
check("and the shared build carries a reader that can open one",
      "async function readZipArchive(file)" in plain)
check("a .zip is routed to it rather than read as text",
      '} else if (lower.endsWith(".zip")){' in plain,
      "file.text() on a zip returns mojibake and no error")
check("only files with text in them are measured",
      'if (ext!=="docx" && ext!=="txt" && ext!=="md") continue;' in plain,
      "a real export is full of pdfs and photos")
check("one unreadable member doesn't lose the rest",
      "cost the other fifty" in plain)
check("each document in the archive stays its own document",
      "members.forEach(m => texts.push(m.text));" in plain,
      "the phrases panel counts documents, so a merged blob would lie")
check("an archive with no writing in it says why",
      "Nothing readable in ${esc(file.name)}" in plain)
check("and the catch-all no longer overwrites that reason",
      'if (!explained) fail("Couldn\'t read any text from that.' in plain)
check("a filename is escaped before it reaches the error box",
      "esc(file.name)" in plain and "${file.name}" not in plain,
      "the box is set with innerHTML")

print("\nnothing tells a stranger to go and run Python")
# They have a browser tab and nothing else. Naming a script they don't have is
# a dead end dressed up as help.
for dead_end in ("ingest.py", "profile_builder.py"):
    check(f"no instruction to run {dead_end}", dead_end not in plain)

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

print("\nno backend, no requests")
check("app-relative calls are answered in the page",
      "} else if (window.STYLE_ENGINE_SHARE) {" in plain,
      "without it, /billing/config /account /profiles/latest /snapshots are four "
      "guaranteed 404s a visit, aimed at the host's root rather than this project")
check("the answer is the 404 the host was giving anyway",
      'new Response("", { status: 404, statusText: "no backend" })' in plain)
check("only app-relative ones", 'input.startsWith("/")' in plain,
      "a page that swallowed every fetch would swallow its own assets too")
check("the short circuit stays out of a wired build",
      "} else if (window.STYLE_ENGINE_SHARE) {" in wired
      and 'window.STYLE_ENGINE_API = "https://api.example.com"' in wired,
      "with --api the branch is present but unreachable; API_BASE wins")
check("the flag is set before the shim reads it",
      plain.index("window.STYLE_ENGINE_SHARE = true") < plain.index("const API_BASE ="),
      "set after, and the shim sees undefined and lets all four requests fly")

shutil.rmtree(TMP, ignore_errors=True)
print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
