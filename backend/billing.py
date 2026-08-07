"""Subscriptions for Style Engine — Stripe Checkout, licenses, entitlement.

The split it sells: the Mirror is free forever (it runs in the browser and costs
nothing to serve), and the things that cost real money per use — Compose, Draft
Feedback, and LLM segmentation when profiling an upload — are Pro.

Design notes worth keeping:

* **Off unless configured.** With no STRIPE_API_KEY and no price ID, `enabled()`
  is False and every gate opens. The app runs exactly as it did before billing
  existed, which is what you want while you still have three users.
* **Access is granted by webhook, never by the browser.** A visitor returning
  from Checkout proves nothing; Stripe telling the server the subscription is
  live proves it. The success page can claim a license only because the server
  re-fetches that session from Stripe before honouring it.
* **The license key is the account.** No passwords, no user table, no email
  server. A key is issued per subscription and pasted into the app, which keeps
  a solo-run product from needing an auth system it can't maintain. The key is
  emailed once, when there's an address to send it to and `emailer` is
  configured, because "close the tab and lose what you paid for" is not a
  product.

Setup lives in backend/BILLING.md.
"""

from __future__ import annotations

import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import datadir

DB_PATH = datadir.db_path("billing.db")

# Pinned so a Stripe-side default change can't silently alter behaviour.
STRIPE_API_VERSION = "2026-06-24.dahlia"

# Labels this checkout flow in the Stripe Dashboard so its conversion can be
# compared against any later variant. Stable on purpose — it names the flow.
INTEGRATION_IDENTIFIER = "style-engine-pro-wnqhtkvz"

# Subscription states that grant access. past_due is deliberately excluded:
# Stripe keeps retrying and flips the subscription back to active on success,
# so treating it as entitled would hand out free months to failed cards.
ENTITLED = {"active", "trialing"}

# Two paid tiers, ranked. `rank` is the whole access model: a feature names the
# rank it needs, and any tier at or above it opens. Adding a tier later means
# adding a row here, not touching a single gate.
TIERS = {
    "feedback": {
        "rank": 1,
        "label": "Feedback",
        "tagline": "Marks the draft you wrote, and quizzes you on your notes.",
        "includes": ["Draft Feedback", "Test Prep"],
    },
    "pro": {
        "rank": 2,
        "label": "Pro",
        "tagline": "Everything, including drafting in your voice.",
        "includes": ["Draft Feedback", "Test Prep", "Compose", "Model-read profile"],
    },
}

# What each paid feature costs you to serve is why it sits where it does:
# Feedback is one call per draft, Compose is up to two, and a model-read profile
# is one call per document in an upload.
FEATURE_TIER = {
    "Draft Feedback": "feedback",
    # Study tools sit together on the cheap tier: both mark or quiz work the
    # student already did. Pro is the one that writes something new.
    "Test Prep": "feedback",
    "Compose": "pro",
    "Model-read profile": "pro",
}

PLANS = {
    "feedback_monthly": {"env": "STRIPE_PRICE_FEEDBACK_MONTHLY", "tier": "feedback",
                         "interval": "month", "label": "Feedback, monthly"},
    "feedback_yearly": {"env": "STRIPE_PRICE_FEEDBACK_YEARLY", "tier": "feedback",
                        "interval": "year", "label": "Feedback, yearly"},
    "pro_monthly": {"env": "STRIPE_PRICE_PRO_MONTHLY", "tier": "pro",
                    "interval": "month", "label": "Pro, monthly"},
    "pro_yearly": {"env": "STRIPE_PRICE_PRO_YEARLY", "tier": "pro",
                   "interval": "year", "label": "Pro, yearly"},
}

# Before tiers there was one product, and its plans were just "monthly" and
# "yearly". A browser tab left open across the change still sends those.
PLAN_ALIASES = {"monthly": "pro_monthly", "yearly": "pro_yearly"}


def resolve_plan(plan: str) -> str:
    return PLAN_ALIASES.get(plan, plan)


def tier_of_plan(plan: str | None) -> str | None:
    entry = PLANS.get(resolve_plan(plan or ""))
    return entry["tier"] if entry else None


def tier_allows(tier: str | None, feature: str) -> bool:
    """Does this tier reach that feature? Unknown features are treated as
    top-tier, so a typo locks a feature rather than giving it away."""
    needed = FEATURE_TIER.get(feature)
    if not needed:
        needed = max(TIERS, key=lambda t: TIERS[t]["rank"])
    have = TIERS.get(tier or "", {}).get("rank", 0)
    return have >= TIERS[needed]["rank"]


def api_key() -> str | None:
    """A restricted key (rk_) is the right one here — it only ever needs to
    create Checkout Sessions, read them back, and open the customer portal."""
    return os.environ.get("STRIPE_API_KEY") or None


def webhook_secret() -> str | None:
    return os.environ.get("STRIPE_WEBHOOK_SECRET") or None


def price_id(plan: str) -> str | None:
    entry = PLANS.get(resolve_plan(plan))
    return os.environ.get(entry["env"]) if entry else None


def enabled() -> bool:
    """Billing is on only when there's a key and at least one price to sell."""
    return bool(api_key()) and any(price_id(p) for p in PLANS)


def waitlist_mode() -> bool:
    """Locked, but not for sale yet.

        set STYLE_ENGINE_WAITLIST=1

    Without this there are only two states, and neither is right before a
    payment account exists. Billing off means every gate opens — so a public
    site would hand out the model-backed features to anyone, on the operator's
    API bill. Billing on needs live Stripe keys, which is the thing being waited
    for.

    This is the third: the paid features stay shut, the wall asks for an email
    instead of a card, and access is granted by hand with issue_key.py. Turn it
    off the day real prices exist and the same walls start selling.

    A license key still works throughout — that's the whole point of it.
    """
    return os.environ.get("STYLE_ENGINE_WAITLIST", "").strip() in {"1", "true", "yes"}


# Short strings are refused rather than trusted: an owner key is a bearer token
# for every paid feature, and `STYLE_ENGINE_OWNER_KEY=dev` on a public host is a
# free account for whoever guesses it first.
OWNER_KEY_MIN = 16


def owner_key() -> str | None:
    """A key that opens everything without going through Stripe.

    The person running the server has to be able to use the thing they built,
    and the moment Stripe keys are configured — which is the moment you start
    testing checkout — the operator's own install starts answering 402 to the
    operator. Same for handing a reviewer or a parent a working demo without
    charging a card.

        set STYLE_ENGINE_OWNER_KEY=<a long random string>

    It's off unless set, so nothing changes for an install that doesn't use it.
    """
    key = (os.environ.get("STYLE_ENGINE_OWNER_KEY") or "").strip()
    if not key:
        return None
    if len(key) < OWNER_KEY_MIN:
        # ASCII: this prints to a Windows console running cp1252.
        print(f"[billing] STYLE_ENGINE_OWNER_KEY is shorter than {OWNER_KEY_MIN} "
              "characters - ignoring it. Use a long random string.")
        return None
    return key


def is_owner(key: str | None) -> bool:
    """Constant-time compare, so the owner key can't be found a character at a
    time by timing the responses."""
    owner = owner_key()
    return bool(owner and key and secrets.compare_digest(key.strip(), owner))


def _stripe():
    """Import and configure the SDK lazily, so the app runs without it."""
    import stripe

    stripe.api_key = api_key()
    stripe.api_version = STRIPE_API_VERSION
    return stripe


def _plain(value):
    """Stripe SDK objects into plain dicts, recursively.

    stripe-python 15 stopped inheriting `StripeObject` from `dict`, so `.get()`
    on a webhook event or a retrieved session raises `AttributeError: get`. That
    is not a subtle failure: unconverted, every real webhook 500s, Stripe
    retries it forever, and nobody who paid ever gets a license.

    Converting once here means everything downstream is ordinary dict code —
    which also keeps the handler testable from a JSON fixture, with no SDK in
    the loop. Old SDKs, where these objects *are* dicts, fall into the first
    branch and come out unchanged.
    """
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return {k: _plain(v) for k, v in to_dict().items()}
    return value


# ---------------------------------------------------------------- the store


@contextmanager
def _conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init() -> None:
    with _conn() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS licenses (
                key                TEXT PRIMARY KEY,
                email              TEXT,
                customer_id        TEXT,
                subscription_id    TEXT UNIQUE,
                plan               TEXT,
                status             TEXT NOT NULL,
                current_period_end INTEGER,
                created_at         TEXT NOT NULL,
                updated_at         TEXT NOT NULL,
                email_sent_at      TEXT
            )"""
        )
        conn.execute("CREATE INDEX IF NOT EXISTS licenses_customer ON licenses(customer_id)")
        # Databases created before key emails existed are missing the column.
        # ALTER TABLE ADD COLUMN is the whole migration; SQLite fills it NULL,
        # which reads as "not sent yet" — so an existing subscriber gets their
        # key on the next event that carries their address.
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(licenses)")}
        if "email_sent_at" not in columns:
            conn.execute("ALTER TABLE licenses ADD COLUMN email_sent_at TEXT")
        # Stripe retries a webhook until it gets a 2xx, and can deliver the same
        # event more than once even after success. Recording ids makes replay a
        # no-op instead of a second license.
        conn.execute(
            """CREATE TABLE IF NOT EXISTS processed_events (
                id  TEXT PRIMARY KEY,
                at  TEXT NOT NULL
            )"""
        )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_key() -> str:
    return "se_" + secrets.token_urlsafe(24)


def find_by_key(key: str) -> dict | None:
    with _conn() as conn:
        row = conn.execute("SELECT * FROM licenses WHERE key = ?", (key,)).fetchone()
    return dict(row) if row else None


def find_by_subscription(subscription_id: str) -> dict | None:
    with _conn() as conn:
        row = conn.execute(
            "SELECT * FROM licenses WHERE subscription_id = ?", (subscription_id,)
        ).fetchone()
    return dict(row) if row else None


def upsert_subscription(
    subscription_id: str,
    customer_id: str | None = None,
    email: str | None = None,
    plan: str | None = None,
    status: str = "active",
    current_period_end: int | None = None,
) -> dict:
    """Create or update the license for a subscription. Keyed on the Stripe
    subscription id, so replayed webhooks and a racing success-page claim all
    converge on one license instead of minting duplicates."""
    existing = find_by_subscription(subscription_id)
    with _conn() as conn:
        if existing:
            conn.execute(
                """UPDATE licenses SET
                     customer_id        = COALESCE(?, customer_id),
                     email              = COALESCE(?, email),
                     plan               = COALESCE(?, plan),
                     status             = ?,
                     current_period_end = COALESCE(?, current_period_end),
                     updated_at         = ?
                   WHERE subscription_id = ?""",
                (customer_id, email, plan, status, current_period_end, _now(), subscription_id),
            )
        else:
            conn.execute(
                """INSERT INTO licenses
                     (key, email, customer_id, subscription_id, plan, status,
                      current_period_end, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (new_key(), email, customer_id, subscription_id, plan, status,
                 current_period_end, _now(), _now()),
            )
    return find_by_subscription(subscription_id)  # type: ignore[return-value]


def pending_delivery(row: dict | None) -> dict | None:
    """What to email, if anything. None when there's no address, no key yet, or
    the key has already been sent — so the caller can hand this straight to a
    background task without deciding anything itself."""
    if not row or not row.get("email") or row.get("email_sent_at"):
        return None
    return {
        "to": row["email"],
        "key": row["key"],
        "plan": row.get("plan"),
        "subscription_id": row.get("subscription_id"),
    }


def mark_email_sent(key: str) -> None:
    with _conn() as conn:
        conn.execute(
            "UPDATE licenses SET email_sent_at = ?, updated_at = ? WHERE key = ?",
            (_now(), _now(), key),
        )


TOP_TIER = max(TIERS, key=lambda t: TIERS[t]["rank"])
BOTTOM_TIER = min(TIERS, key=lambda t: TIERS[t]["rank"])


def entitlement(key: str | None) -> dict:
    """What a license key is worth right now. The single question the API asks."""
    # Checked before anything else: the owner key is issued by the environment,
    # not by Stripe, so there is no license row to find — and it has to work in
    # every mode, including before billing exists.
    if is_owner(key):
        return {"active": True, "tier": TOP_TIER, "plan": "owner",
                "status": "owner", "renews_at": None}
    if not enabled() and not waitlist_mode():
        # Nothing is being sold and nothing is being held back.
        return {"active": True, "tier": TOP_TIER, "plan": "free-mode",
                "status": "billing-disabled", "renews_at": None}
    if waitlist_mode() and not key:
        # Shut, but the wall asks for an email rather than a card.
        return {"active": False, "tier": None, "plan": None,
                "status": "waitlist", "renews_at": None}
    if not key:
        return {"active": False, "tier": None, "plan": None, "status": "no-key", "renews_at": None}

    row = find_by_key(key.strip())
    if not row:
        return {"active": False, "tier": None, "plan": None, "status": "unknown-key", "renews_at": None}

    active = row["status"] in ENTITLED
    # A subscription that lapsed without a webhook arriving (server offline
    # during the event) would otherwise stay entitled forever.
    if active and row["current_period_end"] and row["current_period_end"] < time.time() - 86400:
        active = False

    # `checkout.session.completed` proves someone paid but doesn't say for what;
    # the subscription event that names the price lands a second or two later.
    # In that gap, grant the cheapest paid tier: a Pro buyer waits seconds for
    # Compose, where guessing Pro would hand a Feedback buyer something they
    # didn't buy every time the second event was slow.
    tier = tier_of_plan(row["plan"])
    if active and not tier:
        tier = BOTTOM_TIER

    return {
        "active": active,
        "tier": tier if active else None,
        "plan": row["plan"],
        "status": row["status"],
        "renews_at": row["current_period_end"],
    }


def allows(key: str | None, feature: str) -> bool:
    """Whether this key reaches this feature. The gate every endpoint calls."""
    result = entitlement(key)
    return bool(result["active"]) and tier_allows(result["tier"], feature)


_CATALOG_TTL = 600
_catalog_cache: dict = {"at": 0.0, "rows": None}


def catalog() -> list[dict]:
    """The sellable plans, with their real prices read from Stripe.

    Prices live in Stripe, not in this code — changing one in the Dashboard
    changes what the page says, with no deploy. Cached for ten minutes because
    a pricing panel shouldn't cost four API calls every time someone opens the
    app, and only cached when every price resolved, so a Stripe blip doesn't
    freeze an incomplete catalog in place for ten minutes.
    """
    if not enabled():
        return []
    now = time.time()
    if _catalog_cache["rows"] is not None and now - _catalog_cache["at"] < _CATALOG_TTL:
        return _catalog_cache["rows"]

    rows, complete = [], True
    for name, meta in PLANS.items():
        pid = price_id(name)
        if not pid:
            continue
        row = {
            "id": name, "tier": meta["tier"], "interval": meta["interval"],
            "label": meta["label"], "amount": None, "currency": "usd",
        }
        try:
            price = _plain(_stripe().Price.retrieve(pid))
            row["amount"] = price.get("unit_amount")
            row["currency"] = price.get("currency") or "usd"
        except Exception as exc:  # SDK missing, key rejected, network down
            print(f"[billing] couldn't read the price for {name}: {exc}")
            complete = False
        rows.append(row)

    if complete:
        _catalog_cache.update(at=now, rows=rows)
    return rows


# ------------------------------------------------------------------ Stripe


def create_checkout_session(plan: str, success_url: str, cancel_url: str) -> str:
    """Hosted Checkout in subscription mode. Returns the URL to send them to.

    payment_method_types is deliberately absent: omitting it lets Stripe show
    each customer the payment methods most likely to convert for them, chosen
    from the Dashboard settings. Hardcoding ["card"] would switch that off.
    """
    price = price_id(plan)
    if not price:
        raise ValueError(f"no price configured for plan {plan!r}")

    stripe = _stripe()
    session = stripe.checkout.Session.create(
        mode="subscription",
        line_items=[{"price": price, "quantity": 1}],
        success_url=success_url,
        cancel_url=cancel_url,
        integration_identifier=INTEGRATION_IDENTIFIER,
        allow_promotion_codes=True,
        # No automatic_tax here on purpose — switching it on without an active
        # tax registration makes Stripe collect nothing while the dashboard
        # looks like tax is handled. See BILLING.md before enabling it.
    )
    return session.url


def claim_session(session_id: str) -> dict | None:
    """Turn a completed Checkout Session into a license, server-side.

    The browser hands back a session id; that id is worth nothing until Stripe
    itself confirms the session is paid, which is what this fetch does. Usually
    the webhook has already created the license and this just reads it back —
    it exists for the seconds before the webhook lands, so a paying customer
    never stares at a page telling them they haven't paid.
    """
    stripe = _stripe()
    session = _plain(stripe.checkout.Session.retrieve(session_id, expand=["subscription"]))

    if session.get("payment_status") != "paid" and session.get("status") != "complete":
        return None

    subscription = session.get("subscription")
    if isinstance(subscription, str):
        subscription = _plain(stripe.Subscription.retrieve(subscription))
    if not subscription:
        return None

    return upsert_subscription(
        subscription_id=subscription["id"],
        customer_id=session.get("customer"),
        email=(session.get("customer_details") or {}).get("email"),
        plan=_plan_of(subscription),
        status=subscription.get("status", "active"),
        current_period_end=_period_end(subscription),
    )


def portal_url(customer_id: str, return_url: str) -> str:
    """Stripe's own portal handles upgrades, downgrades, card changes and
    cancellation. Building those screens by hand is work with no upside."""
    stripe = _stripe()
    session = stripe.billing_portal.Session.create(customer=customer_id, return_url=return_url)
    return session.url


def _period_end(subscription) -> int | None:
    """Where the renewal date lives moved to the subscription item; read the
    item first and fall back to the old top-level field."""
    items = (subscription.get("items") or {}).get("data") or []
    if items and items[0].get("current_period_end"):
        return items[0]["current_period_end"]
    return subscription.get("current_period_end")


def _plan_of(subscription) -> str | None:
    """Map the purchased price back to a plan name we know."""
    items = (subscription.get("items") or {}).get("data") or []
    if not items:
        return None
    price = items[0].get("price") or {}
    bought = price.get("id") if isinstance(price, dict) else price
    for name in PLANS:
        if bought and bought == price_id(name):
            return name
    return None


# ----------------------------------------------------------------- webhook


def _seen(event_id: str) -> bool:
    with _conn() as conn:
        row = conn.execute("SELECT 1 FROM processed_events WHERE id = ?", (event_id,)).fetchone()
        if row:
            return True
        conn.execute("INSERT INTO processed_events (id, at) VALUES (?, ?)", (event_id, _now()))
    return False


def verify_event(payload: bytes, signature: str | None) -> dict:
    """Signature check first, always. An unverified webhook body is just a
    POST from anyone on the internet claiming someone paid."""
    secret = webhook_secret()
    if not secret:
        raise ValueError("STRIPE_WEBHOOK_SECRET is not set")
    stripe = _stripe()
    return _plain(stripe.Webhook.construct_event(payload, signature, secret))


def handle_event(event: dict) -> dict:
    """Apply a verified Stripe event to the license store."""
    event_id = event.get("id") or ""
    if event_id and _seen(event_id):
        return {"handled": False, "reason": "duplicate"}

    kind = event.get("type")
    obj = (event.get("data") or {}).get("object") or {}

    if kind == "checkout.session.completed":
        subscription_id = obj.get("subscription")
        if not subscription_id:
            return {"handled": False, "reason": "not a subscription checkout"}
        # The session carries the ids; the subscription's own events that follow
        # fill in status and renewal date.
        row = upsert_subscription(
            subscription_id=subscription_id,
            customer_id=obj.get("customer"),
            email=(obj.get("customer_details") or {}).get("email"),
            status="active",
        )
        # This is the one event that carries the buyer's email address, so it's
        # the one chance to send them their key. The caller does the sending
        # after this returns — a webhook handler that waits on a third-party
        # HTTP call is a webhook handler that times out and gets replayed.
        return {"handled": True, "kind": kind, "deliver": pending_delivery(row)}

    if kind in {"customer.subscription.created", "customer.subscription.updated"}:
        upsert_subscription(
            subscription_id=obj["id"],
            customer_id=obj.get("customer"),
            plan=_plan_of(obj),
            status=obj.get("status", "active"),
            current_period_end=_period_end(obj),
        )
        return {"handled": True, "kind": kind}

    if kind == "customer.subscription.deleted":
        upsert_subscription(
            subscription_id=obj["id"],
            customer_id=obj.get("customer"),
            status="canceled",
            current_period_end=_period_end(obj),
        )
        return {"handled": True, "kind": kind}

    return {"handled": False, "reason": f"ignored {kind}"}
