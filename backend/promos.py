"""Promo codes that hand out access.

Stripe has its own promotion codes, and checkout already passes them through —
but those only work once there's a live Stripe account taking money, and they
only ever discount a price. These are different and they work now: a code is
redeemed for a license key, which is the same thing a subscription issues.

That makes them the one marketing lever available before payments exist. A code
on the end of a video — *use LAUNCH for three months free* — is redeemable the
minute someone types it, with no card, no account, and nothing to set up.

    python promos.py --create LAUNCH --days 90 --uses 100
    python promos.py --create TIKTOK --plan feedback_monthly --days 30 --uses 500
    python promos.py                      # what exists and how used-up it is
    python promos.py --off LAUNCH         # stop it without deleting the record

Codes are matched case-insensitively and stored uppercase, because nobody types
a code the way it was printed.
"""

from __future__ import annotations

import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone

import billing
import datadir

DB_PATH = datadir.db_path("promos.db")

# Letters and digits only. A code goes in a caption, gets read off a screen, and
# is typed by someone on a phone — punctuation in it is a support ticket.
CODE_RE = re.compile(r"^[A-Z0-9]{3,24}$")


def normalize(code: str | None) -> str | None:
    code = (code or "").strip().upper().replace(" ", "")
    return code if CODE_RE.match(code) else None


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
            """CREATE TABLE IF NOT EXISTS promos (
                code       TEXT PRIMARY KEY,
                plan       TEXT NOT NULL,
                days       INTEGER NOT NULL,
                max_uses   INTEGER,
                used       INTEGER NOT NULL DEFAULT 0,
                expires_at INTEGER,
                active     INTEGER NOT NULL DEFAULT 1,
                note       TEXT,
                created_at TEXT NOT NULL
            )"""
        )
        # Who redeemed what, so a code can't be spent twice by one address and
        # so "did that video do anything" has an answer.
        conn.execute(
            """CREATE TABLE IF NOT EXISTS redemptions (
                code       TEXT NOT NULL,
                email      TEXT NOT NULL,
                license    TEXT NOT NULL,
                at         TEXT NOT NULL,
                PRIMARY KEY (code, email)
            )"""
        )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def create(code: str, plan: str = "pro_monthly", days: int = 90,
           max_uses: int | None = None, expires_in_days: int | None = None,
           note: str | None = None) -> dict:
    code = normalize(code)
    if not code:
        raise ValueError("A code is 3-24 letters and digits, nothing else.")
    if plan not in billing.PLANS:
        raise ValueError(f"Unknown plan {plan!r}. One of: {', '.join(billing.PLANS)}")
    expires = int(time.time()) + expires_in_days * 86400 if expires_in_days else None
    with _conn() as conn:
        conn.execute(
            """INSERT INTO promos (code, plan, days, max_uses, expires_at, note, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(code) DO UPDATE SET
                 plan = excluded.plan, days = excluded.days, max_uses = excluded.max_uses,
                 expires_at = excluded.expires_at, note = excluded.note, active = 1""",
            (code, plan, days, max_uses, expires, note, _now()),
        )
        return dict(conn.execute("SELECT * FROM promos WHERE code = ?", (code,)).fetchone())


def find(code: str) -> dict | None:
    code = normalize(code)
    if not code:
        return None
    with _conn() as conn:
        row = conn.execute("SELECT * FROM promos WHERE code = ?", (code,)).fetchone()
    return dict(row) if row else None


def check(code: str) -> tuple[dict | None, str | None]:
    """`(promo, why not)`. The reason is written to be shown to the person
    typing, so it says what to do rather than what went wrong internally."""
    promo = find(code)
    if not promo:
        return None, "That code isn't one I recognise."
    if not promo["active"]:
        return None, "That code has been turned off."
    if promo["expires_at"] and promo["expires_at"] < time.time():
        return None, "That code has expired."
    if promo["max_uses"] is not None and promo["used"] >= promo["max_uses"]:
        return None, "That code has been used up."
    return promo, None


def redeem(code: str, holder: str, email: str | None = None) -> tuple[dict | None, str | None]:
    """Spend a code for one holder. Returns `(license row, error)`.

    `holder` is whatever identifies the person spending it, and it's the only
    thing dedup and the use-count are counted against. Usually that's their
    email address. When the box only asks for a code — which is the normal case
    now, since a code redeemed on the spot is shown on screen rather than
    posted — it's the browser's own client id instead, and `email` is None.

    Redeeming twice as the same holder is not an error and does not consume a
    second use: it returns the same key. People lose the tab and try again, and
    punishing that costs a customer to save nothing.
    """
    promo, why = check(code)
    if not promo:
        return None, why

    with _conn() as conn:
        already = conn.execute(
            "SELECT * FROM redemptions WHERE code = ? AND email = ?", (promo["code"], holder)
        ).fetchone()
    if already:
        row = billing.find_by_key(already["license"])
        if row:
            return row, None

    # With an address, the same handle issue_key.py uses — so a code and a
    # hand-issued key extend one license rather than leaving someone with two.
    # Without one there's no address to collide on, so the handle is scoped to
    # the holder and can't be confused with a manually issued key.
    handle = f"manual_{email.strip().lower()}" if email else f"promo_{holder}"
    existing = billing.find_by_subscription(handle)
    start = max(int(time.time()), (existing or {}).get("current_period_end") or 0)
    row = billing.upsert_subscription(
        subscription_id=handle, email=email, plan=promo["plan"], status="active",
        current_period_end=start + promo["days"] * 86400,
    )

    with _conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO redemptions (code, email, license, at) VALUES (?, ?, ?, ?)",
            (promo["code"], holder, row["key"], _now()),
        )
        conn.execute("UPDATE promos SET used = used + 1 WHERE code = ?", (promo["code"],))
    return row, None


def set_active(code: str, active: bool) -> bool:
    code = normalize(code)
    if not code:
        return False
    with _conn() as conn:
        return conn.execute(
            "UPDATE promos SET active = ? WHERE code = ?", (1 if active else 0, code)
        ).rowcount > 0


def rows() -> list[dict]:
    with _conn() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM promos ORDER BY created_at DESC")]


# --------------------------------------------------------------------- cli


def _main() -> None:
    import argparse
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import app as api          # noqa: F401 — loads backend/.env like the server

    p = argparse.ArgumentParser(description="Promo codes that hand out access.")
    p.add_argument("--create", metavar="CODE")
    p.add_argument("--plan", default="pro_monthly")
    p.add_argument("--days", type=int, default=90, help="how long the access lasts")
    p.add_argument("--uses", type=int, help="how many people can redeem it (default: unlimited)")
    p.add_argument("--expires", type=int, metavar="DAYS", help="stop accepting it after N days")
    p.add_argument("--note", help="what it's for, so you remember in a month")
    p.add_argument("--off", metavar="CODE", help="turn a code off")
    p.add_argument("--on", metavar="CODE", help="turn one back on")
    args = p.parse_args()

    init()

    if args.off or args.on:
        code = args.off or args.on
        ok = set_active(code, bool(args.on))
        print(f"{code.upper()}: {'on' if args.on else 'off'}" if ok else "No such code.")
        return

    if args.create:
        try:
            promo = create(args.create, args.plan, args.days, args.uses, args.expires, args.note)
        except ValueError as exc:
            raise SystemExit(str(exc))
        uses = f"{promo['max_uses']} uses" if promo["max_uses"] else "unlimited uses"
        print(f"\n  {promo['code']}\n\n  {promo['plan']} for {promo['days']} days, {uses}")
        print(f"\n  Put it anywhere: \"use code {promo['code']}\"")
        print("  They redeem it in the app and get a key straight away.")
        return

    listed = rows()
    if not listed:
        print("No codes yet. Make one:\n    python promos.py --create LAUNCH --days 90 --uses 100")
        return
    for r in listed:
        cap = f"{r['used']}/{r['max_uses']}" if r["max_uses"] else f"{r['used']}/inf"
        state = "on " if r["active"] else "off"
        print(f"{r['code']:<16} {state}  {r['plan']:<18} {r['days']:>4}d  used {cap:<10} {r['note'] or ''}")


if __name__ == "__main__":
    _main()
