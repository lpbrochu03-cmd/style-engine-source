"""Promo codes and the back room.

The codes are the part that matters: they hand out real access with no payment
account behind them, which makes them both the only marketing lever available
before launch and the only thing on this server that a stranger can guess.
"""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="se-store-test-"))
os.environ["STYLE_ENGINE_ENV_FILE"] = ""
os.environ["STYLE_ENGINE_RATE_LIMIT"] = "off"
os.environ.pop("RESEND_API_KEY", None)
os.environ.pop("ANTHROPIC_API_KEY", None)
os.environ.pop("STYLE_ENGINE_OWNER_KEY", None)
os.environ["STYLE_ENGINE_WAITLIST"] = "1"     # the state a code exists to open

import accounts, billing, promos, store, waitlist          # noqa: E402
for mod, name in ((accounts, "accounts"), (billing, "billing"), (promos, "promos"),
                  (store, "profiles"), (waitlist, "waitlist")):
    mod.DB_PATH = TMP / f"{name}.db"

import app as api                                           # noqa: E402
from fastapi.testclient import TestClient
from fastapi import HTTPException

MODEL_CALLED = 599
api.anthropic_client = lambda: (_ for _ in ()).throw(
    HTTPException(MODEL_CALLED, "a gate opened and the model would have been called"))
os.environ["ANTHROPIC_API_KEY"] = "sk-ant-not-real"

promos.init()
client = TestClient(api.app)
ok, fail = 0, 0


def check(label, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print(f"  PASS  {label}")
    else:
        fail += 1
        print(f"  FAIL  {label}  {detail}")


ME = {"X-Client-Id": "shopper-000001"}

print("\nmaking a code")
promos.create("LAUNCH", plan="pro_monthly", days=90, max_uses=2)
check("it exists", promos.find("launch")["code"] == "LAUNCH")
check("case doesn't matter", promos.normalize(" launch ") == "LAUNCH")
check("punctuation isn't a code", promos.normalize("LAUNCH-2!") is None)
try:
    promos.create("X", days=30)
    check("too short is refused", False)
except ValueError:
    check("too short is refused", True)

print("\nredeeming")
r = client.post("/promo/redeem", headers=ME, json={"code": "nope", "email": "a@example.com"})
check("an unknown code is refused", r.status_code == 400, r.text[:120])
check("and says so in words a person can act on",
      "recognise" in r.json()["detail"], r.text[:120])
r = client.post("/promo/redeem", headers=ME, json={"code": " launch ", "email": " Buyer@Example.COM "})
check("a real one issues a key", r.status_code == 200 and r.json()["license_key"].startswith("se_"), r.text[:160])
check("for the right number of days", 89 <= r.json()["days"] <= 90, r.json())
KEY = r.json()["license_key"]

check("and that key opens the thing the waitlist was holding",
      client.post("/compose", headers={**ME, "X-License-Key": KEY},
                  json={"profile": {}, "intent": "x"}).status_code == MODEL_CALLED)
check("someone with no key is still waiting",
      client.post("/compose", headers={"X-Client-Id": "other-shopper"},
                  json={"profile": {}, "intent": "x"}).json()["detail"]["error"] == "waitlist")

print("\nspending it twice")
again = client.post("/promo/redeem", headers=ME, json={"code": "LAUNCH", "email": "buyer@example.com"})
check("the same person gets the same key back", again.json()["license_key"] == KEY, again.text[:160])
check("and it didn't cost a second use", promos.find("LAUNCH")["used"] == 1, promos.find("LAUNCH"))
client.post("/promo/redeem", headers=ME, json={"code": "LAUNCH", "email": "second@example.com"})
check("a second person can use it", promos.find("LAUNCH")["used"] == 2)
r = client.post("/promo/redeem", headers=ME, json={"code": "LAUNCH", "email": "third@example.com"})
check("but a used-up code stops", r.status_code == 400 and "used up" in r.json()["detail"], r.text[:120])

print("\nturning one off")
promos.create("OFFME", days=30)
promos.set_active("OFFME", False)
r = client.post("/promo/redeem", headers=ME, json={"code": "OFFME", "email": "x@example.com"})
check("an off code is refused", r.status_code == 400 and "turned off" in r.json()["detail"], r.text[:120])
promos.create("GONE", days=30, expires_in_days=-1)
r = client.post("/promo/redeem", headers=ME, json={"code": "GONE", "email": "x@example.com"})
check("so is an expired one", "expired" in r.json()["detail"], r.text[:120])

print("\nan address is still an address")
check("a non-address is refused before any code lookup",
      client.post("/promo/redeem", headers=ME, json={"code": "LAUNCH", "email": "nope"}).status_code == 400)

print("\nthe back room")
r = client.get("/store")
check("the page is served", r.status_code == 200 and "secret store" in r.text.lower(), r.status_code)
# "Not linked" means no anchor and no nav entry — the door is unmarked. The
# code that navigates there on the keystroke obviously mentions the path, and
# so does the comment explaining that this is a door and not a lock.
page = client.get("/").text
# The app has its own Store section now, which is a different room — the check
# is that nothing *links* to the back room, not that the word never appears.
check("nothing on the page links to it", 'href="/store' not in page,
      "the door is meant to be unmarked")
check("but the keystroke that opens it is there", 'const room = serverUrl("/store");' in page,
      "serverUrl, not a bare path — the shared build reaches it at the backend")
main = client.get("/store/products?shelf=main").json()["products"]
back = client.get("/store/products?shelf=back").json()["products"]
check("the two shelves hold different things",
      main and back and not ({p["id"] for p in main} & {p["id"] for p in back}),
      {"main": [p["id"] for p in main], "back": [p["id"] for p in back]})
check("and the back room has something you can't get in the front",
      any(p["id"] == "founding-key" for p in back))
r = client.get("/store/products")
check("the stock list loads", r.status_code == 200 and len(r.json()["products"]) >= 1, r.text[:160])
check("every item has what the page needs to draw it",
      all(p.get("name") and p.get("kind") and "price" in p for p in r.json()["products"]),
      r.json()["products"])
check("hidden items stay out of it",
      all(p.get("status") != "hidden" for p in r.json()["products"]))

print("\nthe door, typed where people actually try it")
# The keystroke listener ignores anything typed into a field on purpose, so an
# essay containing the letters can't eject the writer mid-draft. The cost is
# that a box labelled "got a code?" — the most obvious place to type something
# code-shaped — looked broken. It takes the door too now.
check("the code box accepts the door", "if (DOOR_CODE.test(code))" in page)
check("spelled the ways someone would type it",
      "/^\\s*s\\s*\\.?\\s*store\\s*$/i" in page,
      "any case, optional dot, stray spaces")
check("and it opens the room rather than redeeming anything",
      "return openDoor();" in page)

print("\npages are revalidated, not assumed fresh")
# A bare FileResponse sends an ETag and no Cache-Control, which lets the browser
# invent its own freshness window. An edit lands on disk, passes its tests, and
# then doesn't appear in the tab — which reads as the change never having been
# made. no-cache still 304s on the ETag; it only removes the licence to skip
# asking.
for path in ("/", "/store"):
    r = client.get(path)
    check(f"{path} says no-cache", r.headers.get("cache-control") == "no-cache",
          dict(r.headers))
    check(f"{path} still carries a validator", bool(r.headers.get("etag")))

print("\nstock codes")
everything = json.loads((ROOT / "store.json").read_text(encoding="utf-8"))["products"]
codes = [p.get("code") for p in everything]
check("every product carries one", all(codes), codes)
check("and no two share it", len(set(codes)) == len(codes), codes)
# The point of writing them down. Both pages used to build the number from the
# row's position, so moving one product renumbered every product under it — and
# a stock code that changes when you reorder the file isn't a stock code.
for name, page_src in (("the app", page), ("the back room", client.get("/store").text)):
    check(f"{name} reads the code rather than counting rows",
          "p.code" in page_src,
          "position-derived numbering renumbers the shelf when you reorder")

print("\nthe shelf a stranger sees")
check("has more than one thing on it", len(main) >= 4,
      [p["id"] for p in main])
check("including things that aren't Style Engine",
      any(p["id"] != "style-engine-pro" for p in main))
# Listing something unbuilt is the part a buyer remembers, so the digital
# shelf is checked against files that actually exist on this machine.
built = {
    "nova-hud": ROOT.parent / "launchkit" / "product" / "nova-hud.html",
    "window-estimator": ROOT.parent / "launchkit" / "bids" / "window-estimator" / "window-estimator.html",
    "trend-dashboard": ROOT.parent / "launchkit" / "bids" / "portfolio-trend-dashboard" / "index.html",
}
for pid, path in built.items():
    listed = any(p["id"] == pid for p in everything)
    check(f"{pid} is listed and its file is on disk", listed and path.exists(),
          {"listed": listed, "file": str(path), "exists": path.exists()})

print("\nselling by hand needs a way to be asked")
back = client.get("/store").text
# "Not open yet" with no button is the end of the conversation. Route B — you
# take the money yourself — only works if the shelf can collect the ask.
for name, src in (("the app", page), ("the secret store", back)):
    check(f"{name} offers a way to ask", 'data-ask=' in src, "a price with no way to act on it")
    check(f"{name} tags the ask with the product",
          "`store:${id}`" in src or "`back:${id}`" in src,
          "the list has to say who wants *what*, not just who turned up")
check("the ask is folded away until clicked",
      '.lot-ask[hidden] { display: none; }' in page and '.ask-box[hidden] { display: none; }' in back,
      "a shelf of open email boxes reads as a mailing-list trap")

print("\nthe secret store is its own room")
check("it says so, in letters", 'aria-label="Secret Store"' in back and "<title>SECRET STORE</title>" in back)
check("locked to red and black",
      "--accent:#e02436;" in back and "--ground:#0a0507;" in back)
# Comments in there *mention* both, which is the point of the comments. What
# matters is that no selector keys off either and no script reads them.
_css = back.split("<style>")[1].split("</style>")[0]
check("and reads neither the palette nor the theme",
      ":root[data-palette" not in _css and ":root[data-theme" not in _css
      and "getItem(\"style-engine-theme" not in back
      and "getItem(\"style-engine-palette" not in back,
      "a room you need a password to find shouldn't restyle with the app")

print("\nthe counter")
check("the app puts the code box in the aside, before the stock",
      page.index('class="shop-aside"') < page.index('id="storeStock"'),
      "top left is the whole point — it's what people arrive holding")
check("and the shop is its own material, not another ruled panel",
      'class="shop"' in page and 'background: var(--pay)' in page,
      "the Store side has to be tellable from the Service side at a glance")

print("\npictures on the shelf")
catalogue = json.loads((ROOT / "store.json").read_text(encoding="utf-8"))
pictured = [p for p in catalogue["products"] if p.get("image")]
check("some stock has a picture", len(pictured) >= 3,
      "the three single-file products are the ones a screenshot actually sells")
# The one that matters. A filename is typed by hand into a JSON file, and a
# typo here is a broken frame on the shelf that nothing else would catch —
# the row still renders, the server still answers, and only a human looking
# at the page sees the difference.
for p in pictured:
    shot = ROOT / "shop" / p["image"]
    check(f"{p['image']} is a file that exists", shot.is_file(),
          f"{p['id']} points at shop/{p['image']}, which isn't there")
check("and every picture is reachable through the route, not the filesystem",
      all(client.get(f"/shop/{p['image']}").status_code == 200 for p in pictured))
check("a name that isn't in the folder is refused",
      client.get("/shop/nope.png").status_code == 404)
# Matched against the folder listing rather than joined onto a path, so the
# usual escapes have nothing to escape from.
for probe in ("../store.json", "..%2Fstore.json", "....//store.json"):
    check(f"{probe!r} gets nothing", client.get(f"/shop/{probe}").status_code in (307, 400, 404),
          "store.json is edited by hand; a filename field is a path if you let it be")
check("stock with no picture renders no frame at all",
      '${p.image ?' in (ROOT / "store.html").read_text(encoding="utf-8"),
      "an empty bordered box reads worse than a row that never promised one")

print("\ndeveloper mode: off unless it's deliberately on")
import shopedit                                              # noqa: E402
# Point the editor at a copy. These tests write files, and the one thing they
# must never write is the real catalogue sitting next to them in the repo.
shopedit.CATALOGUE = TMP / "store.json"
shopedit.PICTURES = TMP / "shop"
shopedit.PICTURES.mkdir(exist_ok=True)
shopedit.CATALOGUE.write_text(json.dumps({
    "_comment": ["kept"], "shop": {"name": "Back"}, "shop_main": {"name": "Front"},
    "products": [{"id": "keep-me", "name": "Keep", "shelf": "main", "price": 100}],
}), encoding="utf-8")

# STYLE_ENGINE_OWNER_KEY was popped at the top of this file, which is exactly
# the state a fresh server starts in — and the state where an "is it enabled"
# check written the wrong way round would hand a stranger a file editor.
check("with no owner key there is no developer mode", not shopedit.enabled())
check("and the state endpoint says so plainly",
      client.get("/store/edit/state").json()["enabled"] is False)
check("a write is 404, not 403", client.post("/store/edit/product", json={"id": "x"}).status_code == 404,
      "nothing to be unauthorised against — the feature isn't there")
check("no key opens it while it's off", not shopedit.authorised("anything"))

os.environ["STYLE_ENGINE_OWNER_KEY"] = "test_owner_key_long_enough_to_pass"
OWNER = {"X-License-Key": "test_owner_key_long_enough_to_pass"}
check("setting the key turns it on", shopedit.enabled())
check("the right key is accepted", shopedit.authorised("test_owner_key_long_enough_to_pass"))
check("a wrong key of the same length is not",
      not shopedit.authorised("test_owner_key_long_enough_to_XXXX"))
check("and an empty one never is", not shopedit.authorised("") and not shopedit.authorised(None))
check("a write with no key is refused",
      client.post("/store/edit/product", json={"id": "sneak", "name": "Sneak"}).status_code == 403)

print("\ndeveloper mode: editing")
r = client.post("/store/edit/product", json={"id": "new-thing", "name": "New Thing",
                                             "price": 500, "shelf": "back", "tags": "a, b"}, headers=OWNER)
check("a product can be added", r.status_code == 200 and r.json()["product"]["id"] == "new-thing")
check("tags typed as one line become a list", r.json()["product"]["tags"] == ["a", "b"])
r = client.post("/store/edit/product", json={"id": "new-thing", "name": "Renamed"}, headers=OWNER)
check("editing one field leaves the others alone",
      r.json()["product"]["name"] == "Renamed" and r.json()["product"]["price"] == 500,
      "a form that posts one field shouldn't blank the rest of the row")
saved = json.loads(shopedit.CATALOGUE.read_text(encoding="utf-8"))
check("the comment block survives a write", saved.get("_comment") == ["kept"],
      "the file documents itself for whoever opens it next; an editor that eats "
      "that is worse than no editor")
check("and the product that was already there is untouched",
      any(p["id"] == "keep-me" for p in saved["products"]))
for bad, why in (({"id": "Has Spaces"}, "id"), ({"id": "new-thing", "price": -1}, "price"),
                 ({"id": "new-thing", "status": "nope"}, "status"),
                 ({"id": "new-thing", "shelf": "attic"}, "shelf")):
    check(f"a bad {why} is refused",
          client.post("/store/edit/product", json=bad, headers=OWNER).status_code == 400)
check("a shelf can be renamed",
      client.post("/store/edit/shop", json={"shelf": "main", "name": "The workshop"},
                  headers=OWNER).json()["shop"]["name"] == "The workshop")
check("but not one that doesn't exist",
      client.post("/store/edit/shop", json={"shelf": "attic", "name": "x"}, headers=OWNER).status_code == 400)

print("\ndeveloper mode: pictures")
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 64
check("a real png is accepted and renamed after the product",
      shopedit.save_picture("new-thing", "whatever-they-called-it.png", PNG) == "new-thing.png",
      "the caller's filename is read for its extension and then thrown away")
for name, blob, why in ((("x.png"), b"<html>hi", "a page wearing a png extension"),
                        (("x.html"), PNG, "an extension that isn't an image at all"),
                        (("x.png"), b"", "an empty file")):
    try:
        shopedit.save_picture("new-thing", name, blob)
        check(f"refused: {why}", False, "it was accepted")
    except shopedit.EditError:
        check(f"refused: {why}", True)
check("an oversized picture is refused",
      isinstance(getattr(shopedit, "MAX_IMAGE_BYTES", None), int))
try:
    shopedit.save_picture("new-thing", "big.png", PNG + b"\0" * shopedit.MAX_IMAGE_BYTES)
    check("a picture over the cap is refused", False, "it was accepted")
except shopedit.EditError:
    check("a picture over the cap is refused", True)
check("deleting a product takes its picture with it",
      (shopedit.PICTURES / "new-thing.png").is_file()
      and (shopedit.remove("new-thing") or True)
      and not (shopedit.PICTURES / "new-thing.png").exists())
check("and deleting something that isn't there says so",
      client.post("/store/edit/delete", json={"id": "ghost"}, headers=OWNER).status_code == 400)
os.environ.pop("STYLE_ENGINE_OWNER_KEY", None)

print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
