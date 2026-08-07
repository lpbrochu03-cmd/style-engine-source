"""Issue a license key by hand, for money that didn't come through Stripe.

Stripe is the automatic path: someone pays, a webhook fires, a key is minted and
emailed without you being awake. This is the manual one, for the cases that come
first — a friend hands you cash, a parent sends the money, someone pays a way
your Stripe account isn't set up for yet.

It works because the app never asks *how* you were paid. Access is a license
key; the key is checked against this database and nothing else. Stripe's webhook
writes rows here, and so does this script.

    python issue_key.py alex@example.com --plan pro_monthly --days 30
    python issue_key.py alex@example.com --plan feedback_monthly --days 365
    python issue_key.py --list
    python issue_key.py --revoke se_xxxxxxxx

By default it prints the key and emails it if Resend is configured. Nothing is
charged, nothing is refunded, and Stripe is never contacted — so a key issued
here has no subscription behind it and will not renew itself. That's the trade:
no fees, and you have to remember to extend it.

**Ask for the money first.** This mints access; it doesn't collect anything.
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import app as api          # noqa: E402  — loads backend/.env the same way the server does
import billing             # noqa: E402
import emailer             # noqa: E402


def issue(email: str | None, plan: str, days: int, send: bool) -> dict:
    """Create (or extend) a license and return its row.

    Keyed on a made-up subscription id rather than a random one, so running this
    twice for the same person extends what they have instead of leaving them
    holding two keys and wondering which is live.
    """
    if plan not in billing.PLANS:
        raise SystemExit(f"Unknown plan {plan!r}. Choose one of: {', '.join(billing.PLANS)}")

    handle = f"manual_{(email or 'anonymous').strip().lower()}"
    existing = billing.find_by_subscription(handle)
    # Extend from whatever they have left, not from today — paying early
    # shouldn't cost someone the time they already bought.
    start = max(int(time.time()), (existing or {}).get("current_period_end") or 0)

    row = billing.upsert_subscription(
        subscription_id=handle,
        customer_id=None,
        email=email,
        plan=plan,
        status="active",
        current_period_end=start + days * 86400,
    )

    if send and email and emailer.enabled():
        if emailer.send_license(email, row["key"], plan, idempotency_id=f"manual-{row['key']}-{days}"):
            billing.mark_email_sent(row["key"])
            print(f"  emailed to {email}")
        else:
            print("  couldn't send the email — the key above still works, so send it yourself")
    elif send and email:
        print("  no RESEND_API_KEY set, so nothing was emailed — send the key yourself")
    return row


def when(ts: int | None) -> str:
    if not ts:
        return "no expiry"
    left = (ts - time.time()) / 86400
    on = datetime.fromtimestamp(ts, timezone.utc).strftime("%d %b %Y")
    return f"{on} ({left:.0f} days left)" if left >= 0 else f"{on} (expired)"


def main() -> None:
    parser = argparse.ArgumentParser(description="Issue a Style Engine license key by hand.")
    parser.add_argument("email", nargs="?", help="who it's for — only used to email the key")
    parser.add_argument("--plan", default="pro_monthly",
                        help=f"one of: {', '.join(billing.PLANS)} (default: pro_monthly)")
    parser.add_argument("--days", type=int, default=30, help="how long it lasts (default: 30)")
    parser.add_argument("--no-email", action="store_true", help="print the key, send nothing")
    parser.add_argument("--list", action="store_true", help="show every license and its state")
    parser.add_argument("--revoke", metavar="KEY", help="turn one off now")
    args = parser.parse_args()

    billing.init()

    if args.list:
        with billing._conn() as conn:
            rows = conn.execute("SELECT * FROM licenses ORDER BY created_at DESC").fetchall()
        if not rows:
            print("No licenses yet.")
            return
        for r in rows:
            manual = (r["subscription_id"] or "").startswith("manual_")
            print(f"{r['key']}  {r['status']:<9} {r['plan'] or '?':<18} "
                  f"{r['email'] or '(no email)':<28} {when(r['current_period_end'])}"
                  f"{'  [manual]' if manual else ''}")
        return

    if args.revoke:
        row = billing.find_by_key(args.revoke.strip())
        if not row:
            raise SystemExit("No license with that key.")
        billing.upsert_subscription(
            subscription_id=row["subscription_id"], status="canceled",
            current_period_end=int(time.time()) - 1,
        )
        print(f"Revoked {row['key']} — it stops working on the next request.")
        return

    if not args.email:
        parser.error("who is it for? Pass an email address, or --list / --revoke.")

    row = issue(args.email, args.plan, args.days, send=not args.no_email)
    print(f"\n  {row['key']}\n")
    print(f"  plan     {row['plan']}")
    print(f"  expires  {when(row['current_period_end'])}")
    print("\nThey paste it into the app: any paywall -> \"Already subscribed?\" -> Use key.")
    print("It won't renew itself — run this again to extend it.")


if __name__ == "__main__":
    main()
