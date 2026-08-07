"""Accounts — sign in with an email link, no password.

Until now identity was a capability token: a license key, or a random id the
browser made up and kept in localStorage. That works and asks nothing of the
visitor, but it has one real cost — clear your site data or open the app on your
phone and your profiles are gone, because the token was the only thing that knew
they were yours. An account fixes exactly that and nothing else.

**Why there are no passwords.** A password means a hash, a reset flow, a "forgot
it" email, and a breach that leaks credentials people reuse on other sites. All
of that is real work and real liability for a solo project. A sign-in link is
strictly less to get wrong: the email inbox is already the account-recovery
mechanism every password reset falls back to, so this just uses it directly.

**What's stored.** An email address, when the account was made, and when it was
last seen. Nothing else. Writing profiles hang off the account id, and the
account row itself never holds a name, a school, or an age.

Two token types, both random, both stored only as SHA-256 hashes so a stolen
copy of this database can't be replayed as a login:

* **Sign-in tokens** — 20 minutes, single use, one live token per address.
* **Session tokens** — 30 days, handed to the browser after a sign-in link is
  used, sent back as `X-Session` on later requests.

Nothing here does anything until `init()` is called.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent / "accounts.db"

SIGNIN_TTL = 20 * 60             # a link is useful for twenty minutes
SESSION_TTL = 30 * 24 * 60 * 60  # and staying signed in for a month is normal

# Deliberately loose. Address validation by regex is a losing game — the only
# real check is whether the mail arrives, and that check runs by itself when the
# link doesn't show up. This rejects the obvious typo and nothing else.
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s.]+\.[^@\s]+$")


def normalize_email(raw: str | None) -> str | None:
    email = (raw or "").strip().lower()
    if not email or len(email) > 254 or not EMAIL_RE.match(email):
        return None
    return email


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
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS accounts (
                id           TEXT PRIMARY KEY,
                email        TEXT NOT NULL UNIQUE,
                created_at   TEXT NOT NULL,
                last_seen_at TEXT
            )"""
        )
        # Sign-in links. Rows are kept after use rather than deleted, so a link
        # clicked twice (mail scanners follow links) is a clear "already used"
        # instead of an indistinguishable "never existed".
        conn.execute(
            """CREATE TABLE IF NOT EXISTS signin_tokens (
                token_hash TEXT PRIMARY KEY,
                email      TEXT NOT NULL,
                expires_at INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                used_at    TEXT
            )"""
        )
        conn.execute("CREATE INDEX IF NOT EXISTS signin_email ON signin_tokens(email)")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                account_id TEXT NOT NULL,
                expires_at INTEGER NOT NULL,
                created_at TEXT NOT NULL
            )"""
        )
        conn.execute("CREATE INDEX IF NOT EXISTS sessions_account ON sessions(account_id)")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _hash(token: str) -> str:
    """What goes in the database. The token itself is only ever in an email and
    in the holder's browser — a dump of this file is not a set of working
    logins."""
    return hashlib.sha256(f"style-engine-account|{token}".encode("utf-8")).hexdigest()


def _sweep(conn: sqlite3.Connection) -> None:
    """Drop what has expired. Cheap, and it runs on the paths that create new
    rows, so the tables can't grow forever on a long-lived server."""
    now = int(time.time())
    conn.execute("DELETE FROM signin_tokens WHERE expires_at < ?", (now - 86400,))
    conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))


# ------------------------------------------------------------------ sign in


def start_signin(email: str) -> str | None:
    """Make a single-use sign-in token for this address and return it.

    Returns the raw token, which the caller emails. It is never stored, never
    logged, and never returned by any other function — losing it means asking
    for a new link, which is the intended recovery path.

    Any earlier unused token for the same address is expired on the spot, so a
    forwarded old email can't still let someone in.
    """
    email = normalize_email(email)
    if not email:
        return None
    token = secrets.token_urlsafe(32)
    with _conn() as conn:
        _sweep(conn)
        conn.execute(
            "UPDATE signin_tokens SET expires_at = 0 WHERE email = ? AND used_at IS NULL",
            (email,),
        )
        conn.execute(
            """INSERT INTO signin_tokens (token_hash, email, expires_at, created_at)
               VALUES (?, ?, ?, ?)""",
            (_hash(token), email, int(time.time()) + SIGNIN_TTL, _now()),
        )
    return token


def verify_signin(token: str) -> dict | None:
    """Spend a sign-in token: returns `{session, account}` or None.

    The account is created here on first use, which means an address that never
    clicks its link never becomes a row — signing up and signing in are the same
    action, so there is no unverified-account state to clean up later.
    """
    if not token:
        return None
    token_hash = _hash(token.strip())
    now = int(time.time())
    with _conn() as conn:
        row = conn.execute(
            "SELECT * FROM signin_tokens WHERE token_hash = ?", (token_hash,)
        ).fetchone()
        if not row or row["used_at"] or row["expires_at"] < now:
            return None
        conn.execute(
            "UPDATE signin_tokens SET used_at = ? WHERE token_hash = ?", (_now(), token_hash)
        )

        found = conn.execute("SELECT * FROM accounts WHERE email = ?", (row["email"],)).fetchone()
        if found:
            account_id = found["id"]
            conn.execute("UPDATE accounts SET last_seen_at = ? WHERE id = ?", (_now(), account_id))
        else:
            account_id = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO accounts (id, email, created_at, last_seen_at) VALUES (?, ?, ?, ?)",
                (account_id, row["email"], _now(), _now()),
            )

        session = secrets.token_urlsafe(32)
        conn.execute(
            """INSERT INTO sessions (token_hash, account_id, expires_at, created_at)
               VALUES (?, ?, ?, ?)""",
            (_hash(session), account_id, now + SESSION_TTL, _now()),
        )
        _sweep(conn)
    return {"session": session, "account": {"id": account_id, "email": row["email"]}}


def account_for_email_exists(email: str) -> bool:
    """Whether this address already has an account. Used only to word the email
    ("your link back in" vs "your link in") — never exposed over HTTP, because
    answering that question for a stranger is an account-enumeration hole."""
    email = normalize_email(email)
    if not email:
        return False
    with _conn() as conn:
        return conn.execute("SELECT 1 FROM accounts WHERE email = ?", (email,)).fetchone() is not None


def account_for_session(session: str | None) -> dict | None:
    """Who is holding this session token, if anyone. The only question the rest
    of the app asks."""
    if not session:
        return None
    with _conn() as conn:
        row = conn.execute(
            """SELECT a.id, a.email, a.created_at FROM sessions s
               JOIN accounts a ON a.id = s.account_id
               WHERE s.token_hash = ? AND s.expires_at > ?""",
            (_hash(session.strip()), int(time.time())),
        ).fetchone()
    return dict(row) if row else None


def sign_out(session: str | None) -> bool:
    if not session:
        return False
    with _conn() as conn:
        cur = conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_hash(session.strip()),))
    return cur.rowcount > 0


def sign_out_everywhere(account_id: str) -> int:
    """Every session for this account. What a "sign out of all devices" button
    calls, and what a lost phone needs."""
    with _conn() as conn:
        cur = conn.execute("DELETE FROM sessions WHERE account_id = ?", (account_id,))
    return cur.rowcount


def delete_account(account_id: str) -> bool:
    """Remove the account and every session it has. The caller deletes the
    writing data separately — this module knows about identity and nothing
    else."""
    with _conn() as conn:
        conn.execute("DELETE FROM sessions WHERE account_id = ?", (account_id,))
        row = conn.execute("SELECT email FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if row:
            conn.execute("DELETE FROM signin_tokens WHERE email = ?", (row["email"],))
        cur = conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
    return cur.rowcount > 0


def dev_links() -> bool:
    """Whether to hand the sign-in link back in the HTTP response.

    Off unless asked for, because a server that returns its own sign-in links to
    anyone who posts an address has no sign-in at all. It exists because a local
    install has no verified sending domain, so the link would otherwise go
    nowhere and the feature couldn't be used on the machine it was built on.

        set STYLE_ENGINE_DEV_LINKS=1

    The link is printed to the server console either way — reading that console
    already means having the server.
    """
    return os.environ.get("STYLE_ENGINE_DEV_LINKS", "").strip() in {"1", "true", "yes"}
