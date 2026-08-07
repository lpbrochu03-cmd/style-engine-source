"""The list of people who asked for access before there was anything to buy.

This exists because of an ordering problem. Taking card payments needs a
verified adult account, which takes days to arrange and isn't always the first
thing you have. Interest doesn't wait for that — someone who sees the thing
today and can't get in is gone, and the email you didn't collect is the whole
loss.

So: turn on `STYLE_ENGINE_WAITLIST=1` and the paid features stop being a
price and start being a request. People ask, you decide, and you hand out
access with `issue_key.py` — the same license keys Stripe would have minted,
issued by hand instead. The day billing goes live, turn the flag off and the
same walls show prices.

    python waitlist.py                 # who's asked, newest first
    python waitlist.py --invite a@b.c  # issue them a key and mark them invited
    python waitlist.py --export        # csv, for when this outgrows a terminal

One row per address. Asking twice updates the note rather than making a second
row, so a keen person doesn't look like two people.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

import datadir

DB_PATH = datadir.db_path("waitlist.db")

MAX_NOTE = 500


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
            """CREATE TABLE IF NOT EXISTS waitlist (
                email      TEXT PRIMARY KEY,
                note       TEXT,
                source     TEXT,
                created_at TEXT NOT NULL,
                invited_at TEXT,
                license    TEXT
            )"""
        )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def add(email: str, note: str | None = None, source: str | None = None) -> dict:
    """Record a request. Returns the row, whether it's new or not.

    `source` is whatever the page was told to pass — `tiktok`, `instagram`, a
    campaign name. It's the only way to know later which post actually worked,
    and it costs one query parameter to collect.
    """
    note = (note or "").strip()[:MAX_NOTE] or None
    source = (source or "").strip()[:60] or None
    with _conn() as conn:
        existing = conn.execute("SELECT * FROM waitlist WHERE email = ?", (email,)).fetchone()
        if existing:
            # A second ask usually means they've thought of something to add.
            # Keep the earlier source: it's where they actually came from.
            conn.execute(
                """UPDATE waitlist SET note = COALESCE(?, note),
                                       source = COALESCE(source, ?)
                   WHERE email = ?""",
                (note, source, email),
            )
        else:
            conn.execute(
                "INSERT INTO waitlist (email, note, source, created_at) VALUES (?, ?, ?, ?)",
                (email, note, source, _now()),
            )
        return dict(conn.execute("SELECT * FROM waitlist WHERE email = ?", (email,)).fetchone())


def mark_invited(email: str, license_key: str) -> None:
    with _conn() as conn:
        conn.execute(
            "UPDATE waitlist SET invited_at = ?, license = ? WHERE email = ?",
            (_now(), license_key, email),
        )


def rows(pending_only: bool = False) -> list[dict]:
    query = "SELECT * FROM waitlist"
    if pending_only:
        query += " WHERE invited_at IS NULL"
    query += " ORDER BY created_at DESC"
    with _conn() as conn:
        return [dict(r) for r in conn.execute(query)]


def counts() -> dict:
    with _conn() as conn:
        total = conn.execute("SELECT COUNT(*) AS n FROM waitlist").fetchone()["n"]
        invited = conn.execute(
            "SELECT COUNT(*) AS n FROM waitlist WHERE invited_at IS NOT NULL"
        ).fetchone()["n"]
        by_source = {
            r["source"] or "direct": r["n"]
            for r in conn.execute(
                "SELECT source, COUNT(*) AS n FROM waitlist GROUP BY source ORDER BY n DESC"
            )
        }
    return {"total": total, "invited": invited, "waiting": total - invited, "by_source": by_source}


# --------------------------------------------------------------------- cli


def _main() -> None:
    import argparse
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import app as api          # noqa: F401 — loads backend/.env the way the server does
    import accounts

    parser = argparse.ArgumentParser(description="Who has asked for access.")
    parser.add_argument("--invite", metavar="EMAIL", help="issue a key and mark them invited")
    parser.add_argument("--plan", default="pro_monthly")
    parser.add_argument("--days", type=int, default=90,
                        help="early access should outlast the wait (default: 90)")
    parser.add_argument("--waiting", action="store_true", help="only those not yet invited")
    parser.add_argument("--export", action="store_true", help="print as csv")
    args = parser.parse_args()

    init()

    if args.invite:
        email = accounts.normalize_email(args.invite)
        if not email:
            raise SystemExit("That doesn't look like an email address.")
        import issue_key
        row = issue_key.issue(email, args.plan, args.days, send=True)
        mark_invited(email, row["key"])
        print(f"\n  {row['key']}\n\n  invited {email} on {args.plan} for {args.days} days")
        return

    listed = rows(pending_only=args.waiting)
    if args.export:
        print("email,note,source,created_at,invited_at")
        for r in listed:
            note = (r["note"] or "").replace('"', "'").replace("\n", " ")
            print(f'{r["email"]},"{note}",{r["source"] or ""},{r["created_at"]},{r["invited_at"] or ""}')
        return

    if not listed:
        print("Nobody yet.")
        return
    for r in listed:
        mark = "invited" if r["invited_at"] else "waiting"
        print(f'{r["created_at"][:10]}  {mark:<8} {r["email"]:<34} {r["source"] or "direct":<12} '
              f'{(r["note"] or "")[:60]}')
    c = counts()
    print(f'\n{c["total"]} total, {c["waiting"]} waiting. by source: '
          + ", ".join(f"{k} {v}" for k, v in c["by_source"].items()))


if __name__ == "__main__":
    _main()
