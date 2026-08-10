"""Waitlist mode: locked, but asking for an email instead of a card.

The state this covers is the one a pre-launch site is actually in — no Stripe
account yet, so nothing can be sold, and the alternative (billing simply off)
would hand every model-backed feature to anyone who visited, on the operator's
API bill.
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="se-wl-test-"))
os.environ["STYLE_ENGINE_ENV_FILE"] = ""
os.environ["STYLE_ENGINE_RATE_LIMIT"] = "off"
os.environ.pop("RESEND_API_KEY", None)
os.environ.pop("ANTHROPIC_API_KEY", None)
os.environ.pop("STYLE_ENGINE_OWNER_KEY", None)
# No Stripe at all — exactly the situation this mode exists for.
for name in ("STRIPE_API_KEY", "STRIPE_PRICE_PRO_MONTHLY", "STRIPE_PRICE_FEEDBACK_MONTHLY"):
    os.environ.pop(name, None)
os.environ["STYLE_ENGINE_WAITLIST"] = "1"

import accounts, billing, store, waitlist          # noqa: E402
accounts.DB_PATH = TMP / "accounts.db"
billing.DB_PATH = TMP / "billing.db"
store.DB_PATH = TMP / "profiles.db"
waitlist.DB_PATH = TMP / "waitlist.db"

import app as api                                   # noqa: E402
from fastapi.testclient import TestClient
from fastapi import HTTPException

MODEL_CALLED = 599
api.anthropic_client = lambda: (_ for _ in ()).throw(
    HTTPException(MODEL_CALLED, "a gate opened and the model would have been called"))
os.environ["ANTHROPIC_API_KEY"] = "sk-ant-not-real"   # capability check passes; nothing calls out

waitlist.init()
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


ME = {"X-Client-Id": "a-visitor-00001"}

print("\nthe mode itself")
check("billing is off", billing.enabled() is False)
check("but waitlist mode is on", billing.waitlist_mode() is True)
check("the config says so", client.get("/billing/config").json()["waitlist"] is True)

print("\nwhat the operator is told at boot")
# DEPLOY.md instructs him to read this banner after every deploy, so it has to
# distinguish this mode — shut, safe — from billing being genuinely off. It once
# printed the same "off (every feature open)" for both, which is a warning that
# cries wolf on every correct deploy and is therefore ignored on the wrong one.
def banner() -> str:
    import contextlib, io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        api.print_startup_state()
    return buf.getvalue()


shut = banner()
check("the banner names this mode", "billing: waitlist" in shut, shut)
check("and does not claim the features are open",
      "every feature open" not in shut.lower() and "OPEN TO ANYONE" not in shut, shut)
check("it says how to let someone in", "issue_key" in shut, shut)
check("with no owner key it warns he is locked out of his own paywall",
      "owner unlock: off" in shut, shut)
os.environ["STYLE_ENGINE_OWNER_KEY"] = "se_owner_" + "b" * 24
check("and confirms the unlock once one is set", "owner unlock: on" in banner())
os.environ.pop("STYLE_ENGINE_OWNER_KEY", None)

print("\nwhat a visitor hits")
r = client.post("/compose", headers=ME, json={"profile": {}, "intent": "x"})
check("Compose is locked", r.status_code == 402, r.text[:160])
check("and it's framed as a waitlist, not a price",
      r.json()["detail"]["error"] == "waitlist", r.text[:160])
check("which is the difference from billing simply being off",
      "Ask for access" in r.json()["detail"]["message"], r.text[:160])
r = client.post("/feedback", headers=ME, json={"text": "a draft that is long enough to count here"})
check("so is Draft Feedback", r.json()["detail"]["error"] == "waitlist", r.text[:160])
check("the Mirror is untouched — /profile needs no entitlement",
      client.post("/profile", headers=ME, files={}).status_code != 402)

print("\nasking")
r = client.post("/waitlist", headers=ME, json={"email": " Someone@Example.COM ", "note": "essays", "source": "tiktok"})
check("an address joins", r.status_code == 200 and r.json()["joined"], r.text[:160])
check("normalised on the way in", r.json()["email"] == "someone@example.com", r.text[:160])
check("asking twice is still one person",
      client.post("/waitlist", headers=ME, json={"email": "someone@example.com"}).status_code == 200
      and client.get("/waitlist/count").json()["waiting"] == 1)
check("the second ask can add a note",
      waitlist.add("someone@example.com", "and job applications")["note"] == "and job applications")
check("where they came from is kept",
      waitlist.rows()[0]["source"] == "tiktok", waitlist.rows()[0])
check("a non-address is refused",
      client.post("/waitlist", headers=ME, json={"email": "nope"}).status_code == 400)

print("\nbeing let in")
row = billing.upsert_subscription(subscription_id="manual_someone@example.com",
                                  email="someone@example.com", plan="pro_monthly",
                                  status="active", current_period_end=2 ** 31)
waitlist.mark_invited("someone@example.com", row["key"])
check("an issued key opens the door the waitlist was holding",
      client.post("/compose", headers={**ME, "X-License-Key": row["key"]},
                  json={"profile": {}, "intent": "x"}).status_code == MODEL_CALLED)
check("someone else's browser is still waiting",
      client.post("/compose", headers={"X-Client-Id": "another-visitor"},
                  json={"profile": {}, "intent": "x"}).json()["detail"]["error"] == "waitlist")
check("the list records who was invited", waitlist.counts()["waiting"] == 0)

print("\nthe owner is never on their own waitlist")
os.environ["STYLE_ENGINE_OWNER_KEY"] = OWNER = "se_owner_" + "w" * 24
check("the owner key opens everything in this mode too",
      client.post("/compose", headers={**ME, "X-License-Key": OWNER},
                  json={"profile": {}, "intent": "x"}).status_code == MODEL_CALLED)
os.environ.pop("STYLE_ENGINE_OWNER_KEY", None)

print("\nturning it off")
os.environ.pop("STYLE_ENGINE_WAITLIST", None)
check("with no waitlist and no Stripe, the gates open again",
      client.post("/compose", headers={"X-Client-Id": "yet-another"},
                  json={"profile": {}, "intent": "x"}).status_code == MODEL_CALLED)
wide_open = banner()
check("and now the banner shouts, because this state costs money",
      "OPEN TO ANYONE" in wide_open, wide_open)
check("naming the switch that fixes it", "STYLE_ENGINE_WAITLIST=1" in wide_open, wide_open)
check("the two states cannot be confused for each other", wide_open != shut)

print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
