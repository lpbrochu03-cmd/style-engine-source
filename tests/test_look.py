"""The look, in the places it has silently broken before.

None of this is taste. Every check below is a defect that shipped and stayed
shipped, because a page that renders *something* looks fine until you compare
it to what it was supposed to render — an empty box is still a box.

Run against the source rather than a browser: these are all questions about
what the stylesheet says, and the answers don't need a rendering engine.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = (ROOT / "index.html").read_text(encoding="utf-8")
SHOP = (ROOT / "store.html").read_text(encoding="utf-8")

ok, fail = 0, 0


def check(label, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print(f"  PASS  {label}")
    else:
        fail += 1
        print(f"  FAIL  {label}  {detail}")


print("\ndark is the default, not the fallback")
root = APP.split(":root {", 1)[1].split("}", 1)[0]
check("the app's bare :root resolves to the dark set",
      "--d-ground" in root and "--l-ground" not in root, root.strip()[:120])
check("daylight needs an explicit choice", ':root[data-theme="light"]' in APP)
# The back room isn't in this scheme at all any more — it's hardcoded red and
# black, so "does it default to dark" is the wrong question to ask it. That it
# ignores the theme entirely is checked in test_store.py.
check("the back room is locked rather than themed",
      "--ground:#0a0507;" in SHOP and "--l-ground" not in SHOP)
check("nothing quietly follows the OS any more",
      "prefers-color-scheme" not in APP and "prefers-color-scheme" not in SHOP,
      "the toggle is the only thing that decides now")
check("the toggle still has two states and no third",
      'const next = darkNow() ? "light" : "dark";' in APP)
# A theme stored while light was the default can't be told apart from never
# having chosen. Honouring it means the new default never appears for anyone
# who ever touched the toggle — which is most people who'd notice.
check("the stored theme key is versioned past the old default",
      'localStorage.getItem("style-engine-theme-2")' in APP
      and 'localStorage.getItem("style-engine-theme")' not in APP)
check("and the back room reads no theme key at all",
      "style-engine-theme" not in SHOP,
      "it's locked to red and black; it has no lights to change")

print("\nthe code box belongs to the side that sells things")
check("it's in the rail, not inside a panel",
      APP.index('id="railCode"') < APP.index('class="sides"'))
check("hidden in the markup so it can't flash before showSide runs",
      'id="railCode" hidden' in APP)
check("and shown only on the store side",
      'code.hidden = side !== "store";' in APP)
# `hidden` only sets display:none through the UA stylesheet, so any explicit
# display rule beats it — the exact trap .nav hit once already.
check("its own display rule doesn't un-hide it",
      ".rail-code[hidden] { display: none; }" in APP)

print("\nthe browser's own furniture")
# The one part of a dark theme you cannot style around: scrollbars, the date
# picker, the list a <select> drops down. Without this they render light on a
# black page.
check("color-scheme is declared dark", "color-scheme: dark;" in APP)
check("and flips with the theme", "color-scheme: light;" in APP)

print("\nlinks are given a colour")
# They never were. On the daylight palettes browser-default blue was merely
# off-key; on a near-black ground #0000EE is about 1.6:1, under half legible.
check("the app styles anchors", "\n  a { color: var(--accent)" in APP,
      "unstyled links fall back to #0000EE")
check("the back room already did", "a { color: var(--accent); }" in SHOP)

print("\none class, one component")
# `.chip` was the palette swatch *and* the phrase pill, three hundred lines
# apart. The later rule won every shared property, and the swatch's colour
# bands collapsed to zero width — five palettes, five empty boxes.
check("the palette swatch keeps its own name",
      APP.count("  .chip {") == 1, "two components sharing a selector")
check("the phrase pill has a different one",
      "  .phrase {" in APP and 'class="phrase"' in APP)
check("and nothing renders a bare .chip but the picker",
      APP.count('class="chip"') == 1,
      "the picker builds its own; anything else is the old collision back")
check("the swatch's bands are still unpadded",
      "width: 30px; height: 34px; padding: 0;" in APP,
      "padding on a 30px swatch is what crushed the bands")

print("\nreadings stay next to their labels")
check("the readout column is capped",
      "max-width: 52ch;" in APP.split(".tiles {", 1)[1].split("}", 1)[0],
      "full-bleed put the label and its number 900px apart")

print("\nthe rail lying down")
# A flex row stretches its children to the tallest, and the tallest was the
# whole sign-in form: two buttons became 300px slivers with wrapped labels.
mobile = APP.split("@media (max-width: 780px) {", 1)[1].split("\n  }", 1)[0]
check("the row doesn't stretch its buttons", "align-items: center" in mobile, mobile)
check("and the sign-in form takes its own line", ".acct { flex: 1 0 100%" in mobile, mobile)

print("\nthe way back in")
# Sign-in lived only in the rail, and the rail only exists once you're inside
# the app — which you get into by measuring something. Anyone who signed in on
# their phone and opened this on a laptop had to analyse a document they'd
# already analysed just to reach the box that would have brought it back.
check("the landing page offers it", 'id="intakeSignin"' in APP)
check("only when a server answered /account",
      "host.hidden = !ACCOUNTS_AVAILABLE || ACCOUNT.signedIn;" in APP,
      "nothing to sign into is not the same as not signed in")
check("nothing-to-sign-into is tracked separately from signed-out",
      "let ACCOUNTS_AVAILABLE = false;" in APP)
check("and both boxes ask through one function",
      APP.count("async function requestSigninLink") == 1
      and APP.count('fetch("/account/signin"') == 1,
      "two copies of a sign-in flow is two places to fix it")

print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
