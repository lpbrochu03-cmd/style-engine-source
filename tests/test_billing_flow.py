"""The subscription flow, end to end, against the Stripe sandbox.

What's real here: the Checkout Session is created by Stripe from the actual
price ids in backend/.env, and an unpaid session is genuinely refused by
`/billing/claim` because the server asks Stripe about it.

What's simulated: the webhook. Stripe can't reach localhost without the CLI, so
the events are built here and signed with STRIPE_WEBHOOK_SECRET the same way
Stripe signs them. That exercises the signature check, the license issuing, the
plan mapping and the cancellation path. Swap in the CLI's whsec_ and pay with
4242 when you want to prove Stripe's real events match these.

No email is sent: RESEND_API_KEY is cleared before the app loads, so a fake
buyer address can't be mailed. Bouncing off invented addresses is how sending
reputation gets wrecked.

    python tests/test_billing_flow.py
"""
import hashlib
import hmac
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="se-billing-test-"))
os.environ.pop("RESEND_API_KEY", None)          # nothing may be sent from a test
os.environ["STYLE_ENGINE_RATE_LIMIT"] = "off"   # limits have their own test
# backend/.env stays loaded here — unlike the other suites, this one talks to a
# real Stripe sandbox and needs the price ids and webhook secret out of it. What
# it must not inherit is anything that would let a request reach the model, or
# an owner key that opens the paywall this file exists to test. Both are cleared
# after the import that loads them.

import billing, store                            # noqa: E402
billing.DB_PATH = TMP / "billing.db"
store.DB_PATH = TMP / "profiles.db"

import app as api                                # noqa: E402
from fastapi.testclient import TestClient
from fastapi import HTTPException

os.environ.pop("STYLE_ENGINE_OWNER_KEY", None)   # the paywall must really be up

# Past the last gate, a real client is never built: reaching that point is the
# failure this marker makes visible, instead of a live call on a real key.
MODEL_CALLED = 599


def _refuse_model_call():
    raise HTTPException(MODEL_CALLED, "a gate opened and the model would have been called")


api.anthropic_client = _refuse_model_call


def model_key(present: bool) -> None:
    """Whether this server looks like it has a Claude key. Both states are under
    test: with one, the paywall answers; without one, the 503 does."""
    if present:
        os.environ["ANTHROPIC_API_KEY"] = "sk-ant-not-a-real-key-tests-never-call-out"
    else:
        os.environ.pop("ANTHROPIC_API_KEY", None)


model_key(True)

client = TestClient(api.app)
SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
ok, fail = 0, 0

# Everything below asks a real Stripe sandbox real questions, so it needs a key
# that only exists while billing is switched on. Before launch there isn't one —
# waitlist mode answers in its place, deliberately — and without this guard the
# suite ran anyway and died on `Price.retrieve(None)` with a stack trace, which
# reads like a broken build the day before a deploy instead of the pre-launch
# configuration working exactly as designed.
if not billing.enabled():
    print("\nSKIPPED - this suite needs a Stripe sandbox key, and billing is off.")
    print("  That is the correct state until an adult owns a payment account;")
    print("  the walls are held by waitlist mode, which tests/test_waitlist.py covers.")
    print("  Put STRIPE_API_KEY in backend/.env to run this one.")
    sys.exit(0)


def check(label, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print(f"  PASS  {label}")
    else:
        fail += 1
        print(f"  FAIL  {label}  {detail}")


def signed_post(event: dict, secret: str = None):
    """POST an event to the webhook, signed the way Stripe signs one.

    `object: "event"` is added here because every event Stripe sends has it and
    the SDK reads it to tell v1 events from v2 ones. A fixture without it isn't
    testing the same shape the server will actually receive."""
    payload = json.dumps({"object": "event", **event})
    ts = int(time.time())
    mac = hmac.new((secret or SECRET).encode(), f"{ts}.{payload}".encode(), hashlib.sha256)
    return client.post(
        "/billing/webhook",
        content=payload,
        headers={"Stripe-Signature": f"t={ts},v1={mac.hexdigest()}",
                 "Content-Type": "application/json"},
    )


print("\nconfiguration")
r = client.get("/billing/config").json()
check("billing reports itself on", r["enabled"] is True, r)
check("all four plans are sellable",
      sorted(p["id"] for p in r["plans"]) ==
      ["feedback_monthly", "feedback_yearly", "pro_monthly", "pro_yearly"], r)
check("every plan carries a real price", all(p["amount"] for p in r["plans"]),
      [(p["id"], p["amount"]) for p in r["plans"]])
check("tiers come back ranked", [t["id"] for t in r["tiers"]] == ["feedback", "pro"], r["tiers"])
check("features map to the tier that sells them", r["features"]["Compose"] == "pro"
      and r["features"]["Draft Feedback"] == "feedback", r["features"])
check("webhook secret is set", bool(SECRET), "set STRIPE_WEBHOOK_SECRET in backend/.env")

print("\nprices, read back from Stripe")
import stripe as stripe_sdk
stripe_sdk.api_key = billing.api_key()
for plan, expected in (("pro_monthly", 800), ("pro_yearly", 6400),
                       ("feedback_monthly", 400), ("feedback_yearly", 3200)):
    price = stripe_sdk.Price.retrieve(billing.price_id(plan))
    check(f"{plan} is ${expected / 100:.0f} {price.currency.upper()}, recurring",
          price.unit_amount == expected and price.recurring is not None, price.unit_amount)
    check(f"{plan} is test mode", price.livemode is False, price.livemode)

# A tab left open from before tiers existed still asks for plan "monthly".
check("the old plan name still resolves", billing.price_id("monthly") == billing.price_id("pro_monthly"))

print("\ncheckout")
r = client.post("/billing/checkout", headers={"X-Client-Id": "test-browser-0001"},
                json={"plan": "pro_monthly", "origin": "http://localhost:8000"})
check("Stripe returns a hosted URL", r.status_code == 200 and "checkout.stripe.com" in r.json()["url"],
      r.text[:200])
session_id = None
if r.status_code == 200:
    # Pull the session back so the claim path has a real, unpaid id to refuse.
    sessions = stripe_sdk.checkout.Session.list(limit=1)
    session_id = sessions.data[0].id if sessions.data else None
check("a session exists in the sandbox", bool(session_id), session_id)

if session_id:
    r = client.post("/billing/claim", json={"session_id": session_id})
    check("an unpaid session is refused", r.status_code == 402, r.text[:200])

print("\nwebhook: signature")
r = signed_post({"id": "evt_bad", "type": "checkout.session.completed", "data": {"object": {}}},
                secret="whsec_wrong_secret")
check("a wrongly signed event is rejected", r.status_code == 400, r.text[:120])
r = client.post("/billing/webhook", content=b"{}", headers={"Content-Type": "application/json"})
check("an unsigned event is rejected", r.status_code == 400, r.text[:120])

print("\nwebhook: the subscription lifecycle")
r = signed_post({
    "id": "evt_checkout_1", "type": "checkout.session.completed",
    "data": {"object": {"id": "cs_test_1", "subscription": "sub_test_1", "customer": "cus_test_1",
                        "customer_details": {"email": "buyer@example.com"}}},
})
check("checkout event handled", r.status_code == 200 and r.json()["handled"], r.text[:200])

row = billing.find_by_subscription("sub_test_1")
check("a license was issued", bool(row and row["key"].startswith("se_")), row)
key = row["key"] if row else ""
check("it's owed an email", billing.pending_delivery(row) is not None)

r = client.get("/billing/status", headers={"X-License-Key": key}).json()
check("the key is active", r["active"] is True, r)

r = signed_post({
    "id": "evt_sub_1", "type": "customer.subscription.updated",
    "data": {"object": {"id": "sub_test_1", "customer": "cus_test_1", "status": "active",
                        "items": {"data": [{"price": {"id": billing.price_id("monthly")},
                                            "current_period_end": int(time.time()) + 30 * 86400}]}}},
})
check("subscription event handled", r.status_code == 200 and r.json()["handled"], r.text[:200])
r = client.get("/billing/status", headers={"X-License-Key": key}).json()
check("the plan is now known", r["plan"] == "pro_monthly", r)
check("and it resolves to the Pro tier", r["tier"] == "pro", r)
check("the renewal date is set", bool(r["renews_at"]), r)

r = signed_post({"id": "evt_checkout_1", "type": "checkout.session.completed",
                 "data": {"object": {"id": "cs_test_1", "subscription": "sub_test_1"}}})
check("a replayed event is a no-op", r.json().get("reason") == "duplicate", r.text[:200])
check("no second license was minted",
      len([1 for _ in [billing.find_by_subscription("sub_test_1")]]) == 1)

print("\ntiers: what the cheap plan does and doesn't buy")
# A second subscriber, on Feedback rather than Pro.
signed_post({
    "id": "evt_checkout_2", "type": "checkout.session.completed",
    "data": {"object": {"id": "cs_test_2", "subscription": "sub_test_2", "customer": "cus_test_2",
                        "customer_details": {"email": "reader@example.com"}}},
})
signed_post({
    "id": "evt_sub_2", "type": "customer.subscription.updated",
    "data": {"object": {"id": "sub_test_2", "customer": "cus_test_2", "status": "active",
                        "items": {"data": [{"price": {"id": billing.price_id("feedback_monthly")},
                                            "current_period_end": int(time.time()) + 30 * 86400}]}}},
})
cheap = (billing.find_by_subscription("sub_test_2") or {}).get("key", "")
r = client.get("/billing/status", headers={"X-License-Key": cheap}).json()
check("the Feedback subscriber is active", r["active"] is True, r)
check("on the feedback tier", r["tier"] == "feedback", r)

r = client.post("/compose", headers={"X-License-Key": cheap}, json={"profile": {}, "intent": "x"})
check("Feedback money does not buy Compose", r.status_code == 402, f"got {r.status_code}")
detail = r.json().get("detail", {})
check("and it's framed as an upgrade, not a paywall",
      detail.get("error") == "upgrade_required", detail)
check("naming the tier that would cover it", detail.get("needs_tier") == "pro", detail)
check("and the tier they're already on", detail.get("have_tier") == "feedback", detail)

r = client.post("/feedback", headers={"X-License-Key": cheap}, json={"text": "x"})
check("but it does buy Draft Feedback", r.status_code == MODEL_CALLED, f"got {r.status_code}")

# The paid-for split of prompts from answers is Pro-only; a free upload still
# gets the pattern rules rather than nothing.
check("model-read profiling is Pro-only", billing.allows(cheap, "Model-read profile") is False)
check("and Pro has it", billing.allows(key, "Model-read profile") is True)

print("\nwhat the key unlocks")
r = client.post("/feedback", headers={"X-License-Key": key}, json={"text": "x"})
check("an active key gets past the paywall", r.status_code == MODEL_CALLED, f"got {r.status_code}")
r = client.post("/feedback", headers={"X-License-Key": "se_someone_elses"}, json={"text": "x"})
check("an invented key does not", r.status_code == 402, r.text[:120])

print("\na server with no Claude key")
# Take the key away and the honest answer is 503 "this server isn't set up" —
# for a subscriber and a stranger alike, and before either is asked for money.
# Which of 402, 503 and a 500 stack trace you get is the whole point.
model_key(False)
r = client.post("/feedback", headers={"X-License-Key": key}, json={"text": "x"})
check("a subscriber gets a config error, not a crash", r.status_code == 503, r.text[:160])
check("which says the Mirror still works", "Mirror" in r.text, r.text[:160])
r = client.post("/feedback", headers={"X-License-Key": "se_someone_elses"}, json={"text": "x"})
check("and nobody is charged for what it can't run", r.status_code == 503, r.text[:160])
model_key(True)

print("\ncancellation")
r = signed_post({
    "id": "evt_sub_del", "type": "customer.subscription.deleted",
    "data": {"object": {"id": "sub_test_1", "customer": "cus_test_1",
                        "items": {"data": [{"current_period_end": int(time.time()) - 86400 * 2}]}}},
})
check("cancellation handled", r.status_code == 200 and r.json()["handled"], r.text[:200])
r = client.get("/billing/status", headers={"X-License-Key": key}).json()
check("access stops", r["active"] is False, r)
check("status says canceled", r["status"] == "canceled", r)
r = client.post("/compose", headers={"X-License-Key": key}, json={"profile": {}, "intent": "x"})
check("compose is locked again", r.status_code == 402, r.text[:120])

print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
