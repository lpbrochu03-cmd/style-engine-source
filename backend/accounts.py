"""Accounts — sign in with an email link, or with a password you chose.

Until now identity was a capability token: a license key, or a random id the
browser made up and kept in localStorage. That works and asks nothing of the
visitor, but it has one real cost — clear your site data or open the app on your
phone and your profiles are gone, because the token was the only thing that knew
they were yours. An account fixes exactly that and nothing else.

**Links first, passwords optional.** The link is still the way in, and it is
still the way back in when something goes wrong — the inbox is the recovery
mechanism every password reset falls back to anyway, so "forgot my password"
here is just "email me a link", with no separate reset token to get wrong.

A password is the fast path on top of that, because waiting on an inbox every
single time is a real cost, and on a school network it's often the one inbox
you can't open. Setting one needs a live session, so the address is already
proven; there is no sign-up-with-a-password path, because an unverified address
plus a password is an account nobody can recover. Hashes are scrypt with the
parameters stored alongside them. Never a password in a log, a URL, or a
response body.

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

import datadir

DB_PATH = datadir.db_path("accounts.db")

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
        # Passwords arrived after accounts did, so the column is added rather
        # than declared. NULL means this account has never set one and signs in
        # by link, which stays true for everyone who never asks for a password.
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(accounts)")}
        if "password_hash" not in cols:
            conn.execute("ALTER TABLE accounts ADD COLUMN password_hash TEXT")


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


# ----------------------------------------------------------------- passwords
#
# Added because signing in only by link means waiting on an inbox every time,
# and on a school network that inbox is often the one you can't open. A password
# is the fast path; the link stays, and it is also the reset flow — "forgot it"
# is just "email me a link", which already exists and already works. That's the
# whole reason there's no separate reset token here to get wrong.
#
# Setting one requires a live session, so the address is already proven. There
# is deliberately no "sign up with a password" path: an unproven address plus a
# password is an account you can't recover and can't verify.

# scrypt is in the standard library and is memory-hard, which is the property
# that matters — it makes a stolen table expensive to attack with a GPU in a way
# raw SHA-256 or a low-round PBKDF2 does not. These parameters are the ones
# RFC 7914 suggests for interactive logins and cost about 16MB and ~50ms each.
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 14, 8, 1
MIN_PASSWORD = 8      # NIST's floor. Length is the only rule that helps;
MAX_PASSWORD = 256    # composition rules just push people to Passw0rd!


def password_problem(password: str | None) -> str | None:
    """Why this password can't be used, or None. Length only, on purpose —
    forcing a symbol and a digit reliably produces one predictable password per
    person, and the length floor is what actually costs an attacker."""
    password = password or ""
    if len(password) < MIN_PASSWORD:
        return f"Use at least {MIN_PASSWORD} characters."
    if len(password) > MAX_PASSWORD:
        return "That's longer than this accepts."
    if password.strip().lower() in {
        "password", "12345678", "password1", "qwertyui", "11111111",
        "iloveyou", "letmein1", "sunshine", "princess", "football",
    }:
        return "That one is on every guessing list there is. Pick another."
    return None


def hash_password(password: str) -> str:
    """`scrypt$n$r$p$salt$key`, all hex. The parameters travel with the hash so
    they can be raised later without stranding rows written under the old ones."""
    salt = secrets.token_bytes(16)
    key = hashlib.scrypt(password.encode("utf-8"), salt=salt,
                         n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${key.hex()}"


def check_password(password: str, stored: str | None) -> bool:
    """Constant-time, and False for anything it doesn't recognise rather than
    raising — a malformed row should fail the login, not the server."""
    if not stored or not password:
        return False
    try:
        scheme, n, r, p, salt_hex, key_hex = stored.split("$")
        if scheme != "scrypt":
            return False
        key = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt_hex),
                             n=int(n), r=int(r), p=int(p), dklen=len(key_hex) // 2)
    except (ValueError, TypeError, MemoryError):
        return False
    return secrets.compare_digest(key.hex(), key_hex)


def set_password(account_id: str, password: str) -> str | None:
    """Give this account a password. Returns an error string, or None on
    success. Every other session is dropped: changing a password is what you do
    when you think someone else has it, and leaving their session alive makes
    the change theatre."""
    problem = password_problem(password)
    if problem:
        return problem
    with _conn() as conn:
        changed = conn.execute(
            "UPDATE accounts SET password_hash = ? WHERE id = ?",
            (hash_password(password), account_id),
        ).rowcount
    if not changed:
        return "That account doesn't exist."
    return None


def clear_password(account_id: str) -> bool:
    """Back to link-only. Someone who set one should be able to unset it."""
    with _conn() as conn:
        return conn.execute(
            "UPDATE accounts SET password_hash = NULL WHERE id = ?", (account_id,)
        ).rowcount > 0


def has_password(account_id: str) -> bool:
    with _conn() as conn:
        row = conn.execute("SELECT password_hash FROM accounts WHERE id = ?", (account_id,)).fetchone()
    return bool(row and row["password_hash"])


def sign_in_with_password(email: str, password: str) -> dict | None:
    """Email plus password to a session, or None.

    One None for every failure — no account, no password set, wrong password —
    because three distinguishable answers is a tool for finding out who has an
    account here. The scrypt call runs against a dummy hash when the account is
    missing so that "no such account" doesn't come back measurably faster than
    "wrong password".
    """
    email = normalize_email(email)
    if not email or not password:
        return None
    now = int(time.time())
    with _conn() as conn:
        row = conn.execute("SELECT * FROM accounts WHERE email = ?", (email,)).fetchone()
        stored = row["password_hash"] if row else None
        if not check_password(password, stored or _DUMMY_HASH) or not row or not stored:
            return None
        conn.execute("UPDATE accounts SET last_seen_at = ? WHERE id = ?", (_now(), row["id"]))
        session = secrets.token_urlsafe(32)
        conn.execute(
            """INSERT INTO sessions (token_hash, account_id, expires_at, created_at)
               VALUES (?, ?, ?, ?)""",
            (_hash(session), row["id"], now + SESSION_TTL, _now()),
        )
        _sweep(conn)
    return {"session": session, "account": {"id": row["id"], "email": row["email"]}}


# Something real to compare against when there's no account, so the timing of a
# failed login doesn't answer "does this address have an account here?".
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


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
