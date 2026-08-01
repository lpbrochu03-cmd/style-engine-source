"""Per-user profile storage.

Before this, `/profile` appended every profile it built to one shared
`snapshots.json` and `GET /snapshots` handed the whole file to anyone who
asked. On one student's laptop that's a log. On a hosted server it's a list of
strangers' writing statistics served to the next visitor, so it had to go.

**What identifies a user.** There are no accounts. A subscriber has a license
key; everyone else gets a random id their browser generates once and keeps in
localStorage. Either one is an opaque token, and rows are scoped by its hash —
so a copy of this database doesn't hand over anyone's license key, and
`profiles.db` plus a stolen backup still can't be turned into working keys.

Be honest about what that is: a capability token, not authentication. Anyone
holding the token can read the profiles filed under it, and losing it loses the
profiles rather than locking anyone out of an account. That's the right trade
for a tool whose whole promise is that it never asked you to sign up — but it
is the reason nothing sensitive should be stored here beyond writing metrics.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent / "profiles.db"

# Keeps one enthusiastic uploader from filling the disk. Oldest goes first.
MAX_PROFILES_PER_OWNER = 25
MAX_SNAPSHOTS_PER_OWNER = 200

# A profile is a few kilobytes of numbers and eight sample sentences. Anything
# far larger isn't one.
MAX_PROFILE_BYTES = 1_000_000

# Columns a snapshot keeps — the numbers a "your writing over time" view needs,
# and nothing that could reconstruct what was written.
SNAPSHOT_FIELDS = (
    "documents", "words", "mean_sentence", "burstiness", "mtld", "verdict_first_rate",
)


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
        # WAL lets a read run while a write is in flight, which is what a
        # profile upload landing during someone else's page load looks like.
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS profiles (
                id         TEXT PRIMARY KEY,
                owner      TEXT NOT NULL,
                label      TEXT,
                documents  INTEGER,
                words      INTEGER,
                profile    TEXT NOT NULL,
                created_at TEXT NOT NULL
            )"""
        )
        conn.execute("CREATE INDEX IF NOT EXISTS profiles_owner ON profiles(owner, created_at)")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS snapshots (
                id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                owner              TEXT NOT NULL,
                at                 TEXT NOT NULL,
                documents          INTEGER,
                words              INTEGER,
                mean_sentence      REAL,
                burstiness         REAL,
                mtld               REAL,
                verdict_first_rate REAL
            )"""
        )
        conn.execute("CREATE INDEX IF NOT EXISTS snapshots_owner ON snapshots(owner, at)")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def owner_id(license_key: str | None = None, client_id: str | None = None) -> str | None:
    """Hash whichever token identifies this caller. None when neither is sent,
    which means nothing is stored — better than filing everyone's profile under
    a shared bucket keyed on an IP that changes and is shared by a whole school.

    The license key wins when both are present, so a subscriber's profiles
    follow the subscription across their devices.
    """
    token = (license_key or "").strip() or (client_id or "").strip()
    if not token or len(token) < 8:
        return None
    return hashlib.sha256(f"style-engine|{token}".encode("utf-8")).hexdigest()


def _summary(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "label": row["label"],
        "documents": row["documents"],
        "words": row["words"],
        "created_at": row["created_at"],
    }


def save_profile(owner: str, profile: dict, label: str | None = None) -> dict | None:
    """Store a profile for this owner and return its summary. Silently declines
    an implausibly large payload rather than failing the upload that produced
    it — the user still gets their mirror, it just isn't saved."""
    blob = json.dumps(profile, ensure_ascii=False)
    if len(blob.encode("utf-8")) > MAX_PROFILE_BYTES:
        return None

    pid = uuid.uuid4().hex
    label = label or profile.get("owner") or "Your writing"
    with _conn() as conn:
        conn.execute(
            """INSERT INTO profiles (id, owner, label, documents, words, profile, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (pid, owner, label, profile.get("documents"), profile.get("words"), blob, _now()),
        )
        conn.execute(
            """DELETE FROM profiles WHERE owner = ? AND id NOT IN (
                 SELECT id FROM profiles WHERE owner = ?
                 ORDER BY created_at DESC, rowid DESC LIMIT ?)""",
            (owner, owner, MAX_PROFILES_PER_OWNER),
        )
        row = conn.execute("SELECT * FROM profiles WHERE id = ?", (pid,)).fetchone()
    return _summary(row) if row else None


def list_profiles(owner: str) -> list[dict]:
    with _conn() as conn:
        rows = conn.execute(
            "SELECT * FROM profiles WHERE owner = ? ORDER BY created_at DESC, rowid DESC",
            (owner,),
        ).fetchall()
    return [_summary(r) for r in rows]


def get_profile(owner: str, profile_id: str) -> dict | None:
    """Scoped by owner on purpose: a guessed id from another session is a miss,
    not a read."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT * FROM profiles WHERE id = ? AND owner = ?", (profile_id, owner)
        ).fetchone()
    if not row:
        return None
    return json.loads(row["profile"]) | {"id": row["id"], "saved_at": row["created_at"]}


def latest_profile(owner: str) -> dict | None:
    with _conn() as conn:
        row = conn.execute(
            """SELECT * FROM profiles WHERE owner = ?
               ORDER BY created_at DESC, rowid DESC LIMIT 1""",
            (owner,),
        ).fetchone()
    if not row:
        return None
    return json.loads(row["profile"]) | {"id": row["id"], "saved_at": row["created_at"]}


def delete_profile(owner: str, profile_id: str) -> bool:
    with _conn() as conn:
        cur = conn.execute(
            "DELETE FROM profiles WHERE id = ? AND owner = ?", (profile_id, owner)
        )
    return cur.rowcount > 0


def forget(owner: str) -> int:
    """Delete everything held for one owner. The 'delete my data' button needs
    to exist before anyone asks for it, not after."""
    with _conn() as conn:
        removed = conn.execute("DELETE FROM profiles WHERE owner = ?", (owner,)).rowcount
        conn.execute("DELETE FROM snapshots WHERE owner = ?", (owner,))
    return removed


def add_snapshot(owner: str, profile: dict, at: str | None = None) -> None:
    """Record the headline numbers so progress over time is a query. Best
    effort — a failure here never breaks the request that triggered it."""
    values = [profile.get(f) for f in SNAPSHOT_FIELDS]
    try:
        with _conn() as conn:
            conn.execute(
                f"""INSERT INTO snapshots (owner, at, {", ".join(SNAPSHOT_FIELDS)})
                    VALUES (?, ?, {", ".join("?" * len(SNAPSHOT_FIELDS))})""",
                (owner, at or _now(), *values),
            )
            conn.execute(
                """DELETE FROM snapshots WHERE owner = ? AND id NOT IN (
                     SELECT id FROM snapshots WHERE owner = ?
                     ORDER BY at DESC, id DESC LIMIT ?)""",
                (owner, owner, MAX_SNAPSHOTS_PER_OWNER),
            )
    except sqlite3.Error:
        pass


def snapshots(owner: str) -> list[dict]:
    with _conn() as conn:
        rows = conn.execute(
            "SELECT * FROM snapshots WHERE owner = ? ORDER BY at ASC, id ASC", (owner,)
        ).fetchall()
    return [{k: r[k] for k in ("at", *SNAPSHOT_FIELDS)} for r in rows]


def import_legacy_snapshots(path: Path, owner: str) -> int:
    """One-time import of the old shared snapshots.json into one owner.

    The file itself is left on disk — deleting a user's data on an upgrade is
    not this function's call to make — but nothing serves it any more. Delete
    it once you've checked the import.
    """
    if not path.exists():
        return 0
    with _conn() as conn:
        already = conn.execute(
            "SELECT COUNT(*) AS n FROM snapshots WHERE owner = ?", (owner,)
        ).fetchone()["n"]
    if already:
        return 0
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    if not isinstance(rows, list):
        return 0
    imported = 0
    for row in rows:
        if isinstance(row, dict):
            add_snapshot(owner, row, at=row.get("at"))
            imported += 1
    return imported
