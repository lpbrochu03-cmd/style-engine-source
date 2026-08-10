"""Offline checks for the hardening work — no FastAPI, no network, no Stripe."""
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent / "backend"
sys.path.insert(0, str(BACKEND))

TMP = Path(tempfile.mkdtemp(prefix="se-test-"))
ok, fail = 0, 0


def check(label, cond):
    global ok, fail
    if cond:
        ok += 1
        print(f"  PASS  {label}")
    else:
        fail += 1
        print(f"  FAIL  {label}")


# ---------------------------------------------------------------- ratelimit
import ratelimit

print("\nratelimit")
os.environ["STYLE_ENGINE_LIMIT_COMPOSE"] = "3/minute"
os.environ["STYLE_ENGINE_LIMIT_GLOBAL_COMPOSE"] = "5/minute"
ratelimit.reset()

check("parses '3/minute'", ratelimit.parse("3/minute") == (3, 60))
check("rejects nonsense", ratelimit.parse("banana") is None)
check("rejects zero", ratelimit.parse("0/hour") is None)

for i in range(3):
    ratelimit.check("compose", "user-a")
try:
    ratelimit.check("compose", "user-a")
    check("4th call for one caller is blocked", False)
except ratelimit.RateLimited as e:
    check("4th call for one caller is blocked", True)
    check("blames the caller, not the server", e.scope == "you")
    check("retry_after is positive", e.retry_after > 0)

# A different caller still gets through — until the global ceiling (5) is hit.
ratelimit.check("compose", "user-b")
ratelimit.check("compose", "user-b")
try:
    ratelimit.check("compose", "user-c")
    check("global ceiling stops a fresh caller", False)
except ratelimit.RateLimited as e:
    check("global ceiling stops a fresh caller", True)
    check("global block is attributed to the server", e.scope == "server")

# Other endpoints keep their own counters.
ratelimit.check("feedback", "user-a")
check("endpoints count separately", True)

os.environ["STYLE_ENGINE_RATE_LIMIT"] = "off"
ratelimit.reset()
for i in range(50):
    ratelimit.check("compose", "user-a")
check("kill switch disables every limit", True)
del os.environ["STYLE_ENGINE_RATE_LIMIT"]

os.environ["STYLE_ENGINE_LIMIT_COMPOSE"] = "gibberish"
check("unparseable env falls back to the default", ratelimit.limit_for("compose") == (40, 3600))
del os.environ["STYLE_ENGINE_LIMIT_COMPOSE"]

# ------------------------------------------------------------------- store
import store

print("\nstore")
store.DB_PATH = TMP / "profiles.db"
store.init()

alice = store.owner_id(client_id="alice-browser-id-0001")
bob = store.owner_id(client_id="bob-browser-id-0002")
check("owner id is deterministic", alice == store.owner_id(client_id="alice-browser-id-0001"))
check("owners differ", alice != bob)
check("raw token never appears in the hash", "alice-browser-id-0001" not in alice)
check("no identity -> no owner", store.owner_id(None, None) is None)
check("a too-short token is refused", store.owner_id(client_id="abc") is None)
check("license key wins over client id",
      store.owner_id("se_licensekey123456", "alice-browser-id-0001")
      == store.owner_id("se_licensekey123456", "other-browser-9999"))

prof = {"owner": "Sam Reyes", "documents": 50, "words": 5500, "mean_sentence": 11.7,
        "burstiness": 0.62, "mtld": 44.1, "verdict_first_rate": 0.24,
        "samples": ["I think he was wrong.", "That is the whole point."]}
saved = store.save_profile(alice, prof)
store.add_snapshot(alice, prof)
check("save returns a summary", bool(saved and saved["id"]))
check("summary carries the counts", saved["documents"] == 50 and saved["words"] == 5500)

check("owner sees their profile", len(store.list_profiles(alice)) == 1)
check("other owner sees nothing", store.list_profiles(bob) == [])
check("latest round-trips the samples",
      store.latest_profile(alice)["samples"] == prof["samples"])
check("get by id works", store.get_profile(alice, saved["id"])["words"] == 5500)
check("another owner can't read that id", store.get_profile(bob, saved["id"]) is None)
check("another owner can't delete that id", store.delete_profile(bob, saved["id"]) is False)
check("snapshot recorded", len(store.snapshots(alice)) == 1)
check("snapshots are scoped", store.snapshots(bob) == [])

for i in range(30):
    store.save_profile(alice, prof | {"words": i})
check("per-owner cap holds", len(store.list_profiles(alice)) == store.MAX_PROFILES_PER_OWNER)
check("cap keeps the newest", store.latest_profile(alice)["words"] == 29)

check("oversized profile declined",
      store.save_profile(bob, {"blob": "x" * (store.MAX_PROFILE_BYTES + 10)}) is None)

removed = store.forget(alice)
check("forget removes profiles", removed > 0 and store.list_profiles(alice) == [])
check("forget removes history too", store.snapshots(alice) == [])

legacy = TMP / "snapshots.json"
legacy.write_text(json.dumps([
    {"owner": "Sam Reyes", "documents": 50, "words": 5500, "mean_sentence": 11.7, "at": "2026-07-30T12:00:00"},
    {"owner": "Sam Reyes", "documents": 51, "words": 5600, "mean_sentence": 11.9, "at": "2026-07-31T12:00:00"},
]), encoding="utf-8")
legacy_owner = store.owner_id(client_id="legacy-local-snapshots")
check("legacy import reads the old file", store.import_legacy_snapshots(legacy, legacy_owner) == 2)
check("imported rows are queryable", len(store.snapshots(legacy_owner)) == 2)
check("import keeps its timestamps", store.snapshots(legacy_owner)[0]["at"] == "2026-07-30T12:00:00")
check("import is not repeated", store.import_legacy_snapshots(legacy, legacy_owner) == 0)
check("old file is left on disk", legacy.exists())

# ----------------------------------------------------------------- billing
import billing

print("\nbilling")
billing.DB_PATH = TMP / "billing.db"
billing.init()

row = billing.upsert_subscription("sub_1", customer_id="cus_1", email="buyer@example.com",
                                  plan="monthly", status="active", current_period_end=9999999999)
check("license issued", row["key"].startswith("se_"))
delivery = billing.pending_delivery(row)
check("pending delivery found", delivery and delivery["to"] == "buyer@example.com")
check("delivery carries the subscription id for idempotency", delivery["subscription_id"] == "sub_1")

billing.mark_email_sent(row["key"])
check("no second send after marking",
      billing.pending_delivery(billing.find_by_key(row["key"])) is None)

no_email = billing.upsert_subscription("sub_2", customer_id="cus_2", status="active")
check("nothing to send without an address", billing.pending_delivery(no_email) is None)
check("None row is handled", billing.pending_delivery(None) is None)

# A database written before this change has no email_sent_at column.
old = TMP / "old-billing.db"
conn = sqlite3.connect(old)
conn.execute("""CREATE TABLE licenses (
    key TEXT PRIMARY KEY, email TEXT, customer_id TEXT, subscription_id TEXT UNIQUE,
    plan TEXT, status TEXT NOT NULL, current_period_end INTEGER,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
conn.execute("""INSERT INTO licenses VALUES
    ('se_old', 'old@example.com', 'cus_old', 'sub_old', 'monthly', 'active', 9999999999, 'x', 'x')""")
conn.commit()
conn.close()

billing.DB_PATH = old
billing.init()
migrated = billing.find_by_key("se_old")
check("migration adds the column", "email_sent_at" in migrated)
check("existing subscriber still entitled", billing.entitlement("se_old")["active"] is True)
check("existing subscriber is owed their key",
      billing.pending_delivery(migrated)["to"] == "old@example.com")

# ----------------------------------------------------------------- emailer
import emailer

print("\nemailer")
os.environ.pop("RESEND_API_KEY", None)
check("dormant with no key", emailer.enabled() is False)
check("send is a no-op when dormant", emailer.send_license("a@b.com", "se_x") is False)

os.environ["RESEND_API_KEY"] = "re_test_notreal"
check("enabled once keyed", emailer.enabled() is True)
text, html = emailer._body("se_abc123", "monthly")
check("key appears in the text part", "se_abc123" in text)
check("key appears in the html part", "se_abc123" in html)
check("plan appears when known", "monthly" in text and "monthly" in html)
check("no send without an address", emailer.send_license("", "se_abc") is False)

# Configured and working are different questions, and only the second one
# explains why a visitor never got their link. Nothing here sends: the failure
# is recorded directly, the same way _post records one.
os.environ.pop("STYLE_ENGINE_FROM_EMAIL", None)
check("the shared test sender is spotted", emailer.default_sender() is True)
os.environ["STYLE_ENGINE_FROM_EMAIL"] = "Style Engine <hi@styleengine.app>"
check("a real from-address is not", emailer.default_sender() is False)
check("a keyed server that has sent nothing is 'untested'",
      emailer.status()["state"] == "untested")
emailer._record_failure("Resend rejected the send (403): domain is not verified")
check("one rejection makes it 'failing'", emailer.status()["state"] == "failing")
check("and keeps the reason where /health can read it",
      "not verified" in emailer.status()["error"])
emailer._LAST["sent"] += 1
check("a success moves it to 'sending'", emailer.status()["state"] == "sending")
os.environ.pop("STYLE_ENGINE_FROM_EMAIL", None)
os.environ.pop("RESEND_API_KEY")
check("with no key at all it reports off, whatever happened before",
      emailer.status()["state"] == "off")
check("and the shared-sender warning goes quiet too", emailer.default_sender() is False)

# ------------------------------------------------------- profiles off the wire
# A profile arrives as JSON from a page that may have measured it in the browser,
# where several fields the Python engine always fills are absent or null —
# verdict_first_rate is null for pasted prose, because there are no prompts to
# measure answer openings against. Every one of these used to 500 /compose.
sys.path.insert(0, str(BACKEND.parent))
import compose                                                        # noqa: E402
import voice_match                                                    # noqa: E402

print("\nprofiles from the browser")
SHAPES = {
    "a null metric": {"mean_sentence": 9.5, "verdict_first_rate": None,
                      "punctuation": {"period": 104.8, "comma": 28.6}},
    "nothing at all": {},
    "every field null": {"mean_sentence": None, "stdev_sentence": None, "burstiness": None,
                         "mean_word_length": None, "punctuation": None, "tics": None,
                         "samples": None, "verdict_first_rate": None},
    "malformed tics": {"tics": [{"docs": 3}, "a bare string", None]},
}
for label, profile in SHAPES.items():
    try:
        compose.build_system_prompt(compose.describe_voice(profile))
        voice_match.score("Can I move my Saturday shift to Sunday? Owen said he can cover "
                          "it for me. Let me know if that works.", profile)
        check(f"{label} builds a prompt instead of crashing", True)
    except Exception as exc:
        check(f"{label} builds a prompt instead of crashing ({exc})", False)

check("a null metric reads as absent, not as zero",
      "state your point" not in compose.describe_voice({"verdict_first_rate": None}))
check("and a real one is still used",
      "state your point" in compose.describe_voice({"verdict_first_rate": 24}))

print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
