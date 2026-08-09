"""End-to-end checks against the real FastAPI app, via TestClient.

Billing is switched on with fake Stripe env vars so entitlement says "no key,
no Pro" — which keeps every model-spending path locked and makes the 402s
testable without an API call. Nothing here reaches Stripe, Resend, or Claude.
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="se-api-test-"))

# Fake Stripe config: billing.enabled() is true, so Pro gates actually gate.
os.environ["STRIPE_API_KEY"] = "rk_test_fake"
os.environ["STRIPE_PRICE_PRO_MONTHLY"] = "price_fake"
os.environ["STYLE_ENGINE_ORIGINS"] = "http://localhost:8000,https://styleengine.example"
os.environ["STYLE_ENGINE_LIMIT_PROFILE"] = "3/minute"
# Keep backend/.env from handing a real key to the app at import. Popping
# ANTHROPIC_API_KEY out of the environment stopped being enough the moment a
# developer had a real one on disk — the import puts it straight back, and a
# suite that can quietly start making live model calls isn't a suite.
os.environ["STYLE_ENGINE_ENV_FILE"] = ""
os.environ.pop("STYLE_ENGINE_OWNER_KEY", None)   # the paywall must really be up
# A key that is present but obviously fake. The endpoints check that a key
# exists before they check that you've paid, so without one every gate test
# would be answered by "this server isn't configured" instead of the paywall.
# Nothing calls out: 402 lands first, and anthropic_client is stubbed below.
os.environ["ANTHROPIC_API_KEY"] = "sk-ant-not-a-real-key-tests-never-call-out"
# If a real Resend key is in the environment, clear it — the test exercises the
# dormant path and must not be able to send anything.
os.environ.pop("RESEND_API_KEY", None)

import billing, store            # noqa: E402  — patch the paths before app imports them
billing.DB_PATH = TMP / "billing.db"
store.DB_PATH = TMP / "profiles.db"

import app as api                # noqa: E402
from fastapi.testclient import TestClient
from fastapi import HTTPException

client = TestClient(api.app)
ok, fail = 0, 0

# The last line of defence. Every test here is about a gate, so if a request
# ever reaches the point of building a real client, that is itself the failure —
# and it shows up as a 599 rather than as a charge on someone's account.
MODEL_CALLED = 599


def _refuse_model_call():
    raise HTTPException(MODEL_CALLED, "a gate opened and the model would have been called")


api.anthropic_client = _refuse_model_call


def model_key(present: bool) -> None:
    """Switch the server between 'has a Claude key' and 'doesn't'. Read at call
    time, so flipping it between requests is enough — no reimport."""
    if present:
        os.environ["ANTHROPIC_API_KEY"] = "sk-ant-not-a-real-key-tests-never-call-out"
    else:
        os.environ.pop("ANTHROPIC_API_KEY", None)


def check(label, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print(f"  PASS  {label}")
    else:
        fail += 1
        print(f"  FAIL  {label}  {detail}")


def make_docx(path: Path):
    """A worksheet shaped like the real corpus: teacher prompt, student answer."""
    import docx
    d = docx.Document()
    pairs = [
        ("What is one risk of driving tired?", "It is a real risk. Your reactions slow down. I have seen my brother do it."),
        ("Why do people ignore the warnings?", "They think it will not happen to them. That is the whole problem."),
        ("How does advertising affect teens?", "It works on them. The ads make it look normal. Nobody shows the bad part."),
        ("What would you change about the law?", "I would raise the fine. A small fine changes nothing for anyone."),
        ("Explain your reasoning below.", "My reason is simple. People respond to money. They do not respond to posters."),
        ("What did the article argue?", "The article said the numbers went down. It gave three years of data."),
        ("Do you agree with the author?", "I agree with him. He backed it up with the crash statistics."),
        ("What is your evidence?", "The chart on page four. It showed a drop after the law passed."),
    ]
    for q, a in pairs:
        d.add_paragraph(q)
        d.add_paragraph(a)
    d.save(str(path))


docx_path = TMP / "Sam Reyes - Health Worksheet.docx"
make_docx(docx_path)

ALICE = {"X-Client-Id": "alice-browser-id-0001"}
BOB = {"X-Client-Id": "bob-browser-id-0002"}

print("\nhealth + config")
r = client.get("/health")
check("health responds", r.status_code == 200, r.text)
body = r.json()
check("reports billing on", body["billing"] is True, body)
check("reports rate limits on", body["rate_limits"] is True)
check("reports email off (no RESEND_API_KEY)", body["license_email"] is False)
os.environ["RESEND_API_KEY"] = "re_test_fake"
check("reports email on once a key is present", client.get("/health").json()["license_email"] is True)
os.environ.pop("RESEND_API_KEY")
check("reports the configured origins", body["origins"] == ["http://localhost:8000", "https://styleengine.example"], body["origins"])

print("\nCORS")
r = client.options("/compose", headers={
    "Origin": "https://evil.example", "Access-Control-Request-Method": "POST"})
check("unknown origin gets no allow-origin header",
      "access-control-allow-origin" not in {k.lower() for k in r.headers}, dict(r.headers))
r = client.options("/compose", headers={
    "Origin": "https://styleengine.example", "Access-Control-Request-Method": "POST",
    "Access-Control-Request-Headers": "x-license-key"})
check("configured origin is allowed",
      r.headers.get("access-control-allow-origin") == "https://styleengine.example", dict(r.headers))
check("license header is permitted",
      "x-license-key" in r.headers.get("access-control-allow-headers", "").lower())

print("\nprofile upload + store")
with docx_path.open("rb") as fh:
    r = client.post("/profile", headers=ALICE, files={"files": (docx_path.name, fh.read())})
check("upload builds a profile", r.status_code == 200, r.text[:300])
prof = r.json()
check("profile has the numbers", prof.get("words", 0) > 0 and prof.get("mean_sentence"), prof.keys())
check("segmentation recorded as rules (no key, not Pro)", prof.get("segmentation") == "rules", prof.get("segmentation"))
check("saved and given an id", bool(prof.get("id")), prof.get("id"))

r = client.get("/profiles", headers=ALICE)
check("owner lists one profile", r.status_code == 200 and len(r.json()) == 1, r.text[:200])
r = client.get("/profiles/latest", headers=ALICE)
check("latest returns it in full", r.status_code == 200 and r.json()["words"] == prof["words"])
check("samples survive the round trip", bool(r.json().get("samples")))

r = client.get("/profiles/latest", headers=BOB)
check("another browser sees nothing", r.status_code == 404, r.text)
r = client.get(f"/profiles/{prof['id']}", headers=BOB)
check("another browser can't fetch by id", r.status_code == 404)
r = client.delete(f"/profiles/{prof['id']}", headers=BOB)
check("another browser can't delete by id", r.status_code == 404)

r = client.get("/profiles/latest")
check("no id header is a clear 400", r.status_code == 400, r.text[:200])

r = client.get("/snapshots", headers=ALICE)
check("snapshots are scoped to the owner", r.status_code == 200 and len(r.json()) == 1, r.text[:200])
r = client.get("/snapshots", headers=BOB)
check("no cross-user snapshot leak", r.status_code == 200 and r.json() == [], r.text[:200])

print("\nPro gates (no license key)")
r = client.post("/compose", headers=ALICE, json={"profile": prof, "intent": "ask for a shift swap"})
check("compose is 402, not a model call", r.status_code == 402, r.text[:200])
check("402 names the feature", r.json()["detail"]["feature"] == "Compose", r.text[:200])
r = client.post("/feedback", headers=ALICE, json={"text": "a draft"})
check("feedback is 402", r.status_code == 402, r.text[:200])
r = client.post("/compose", headers={**ALICE, "X-License-Key": "se_not_a_real_key"},
                json={"profile": prof, "intent": "ask for a shift swap"})
check("an invented license key is rejected", r.status_code == 402, r.text[:200])
check("status says unknown-key", r.json()["detail"]["status"] == "unknown-key", r.text[:200])

print("\ntest prep")
STUDY = " ".join(["Helicase unzips the helix and primase lays an RNA primer."] * 12)
r = client.post("/testprep", headers=ALICE, json={"material": STUDY})
check("test prep is paid", r.status_code == 402, r.text[:200])
check("and it's on the cheap tier, with Draft Feedback",
      r.json()["detail"]["needs_tier"] == "feedback", r.text[:200])
check("the catalog sells it there too",
      client.get("/billing/config").json()["features"]["Test Prep"] == "feedback")
os.environ["STYLE_ENGINE_OWNER_KEY"] = OWNER_FOR_PREP = "se_owner_" + "p" * 24
r = client.post("/testprep", headers={**ALICE, "X-License-Key": OWNER_FOR_PREP},
                json={"material": "too short to rank"})
check("thin material is a clear 400, not a wasted model call",
      r.status_code == 400, r.text[:200])
r = client.post("/testprep", headers={**ALICE, "X-License-Key": OWNER_FOR_PREP}, json={"material": STUDY})
check("enough material gets past every gate", r.status_code == MODEL_CALLED, r.text[:200])
os.environ.pop("STYLE_ENGINE_OWNER_KEY", None)

print("\ncapability is checked before payment")
# A server with no Claude key cannot run Compose for anyone, paid or not. Asking
# such a server for money first is selling something that would have failed.
model_key(False)
r = client.post("/compose", headers=ALICE, json={"profile": prof, "intent": "ask for a shift swap"})
check("no key on the server is 503, not 402", r.status_code == 503, r.text[:200])
check("and it says so plainly", r.json()["detail"]["error"] == "server_not_configured", r.text[:200])
check("naming the feature that's off", r.json()["detail"]["feature"] == "Compose", r.text[:200])
check("the health endpoint agrees", client.get("/health").json()["model"] is False)
model_key(True)
r = client.post("/compose", headers=ALICE, json={"profile": prof, "intent": "ask for a shift swap"})
check("with a key, the paywall is what answers", r.status_code == 402, r.text[:200])
check("and health says the model is ready", client.get("/health").json()["model"] is True)

print("\nowner unlock")
# The person running the server has to be able to use it. Without this, the day
# you configure Stripe is the day your own install starts charging you.
check("off unless set", billing.owner_key() is None)
os.environ["STYLE_ENGINE_OWNER_KEY"] = "short"
check("a short key is refused, not trusted", billing.owner_key() is None)
OWNER = "se_owner_" + "k" * 24
os.environ["STYLE_ENGINE_OWNER_KEY"] = OWNER
check("a long one is accepted", billing.owner_key() == OWNER)
ent = billing.entitlement(OWNER)
check("the owner is entitled", ent["active"] is True and ent["status"] == "owner", ent)
check("at the top tier", ent["tier"] == billing.TOP_TIER, ent)
check("which reaches Compose", billing.allows(OWNER, "Compose") is True)
r = client.post("/compose", headers={**ALICE, "X-License-Key": OWNER},
                json={"profile": prof, "intent": "ask for a shift swap"})
check("and gets past the paywall in a real request", r.status_code == MODEL_CALLED, r.text[:200])
r = client.post("/compose", headers={**ALICE, "X-License-Key": OWNER + "x"},
                json={"profile": prof, "intent": "ask for a shift swap"})
check("a near-miss key does not", r.status_code == 402, r.text[:200])
os.environ.pop("STYLE_ENGINE_OWNER_KEY", None)
check("and it's gone once unset", billing.allows(OWNER, "Compose") is False)

print("\nrate limit")
# One upload already spent; the limit is 3/minute for this caller.
for i in range(2):
    with docx_path.open("rb") as fh:
        r = client.post("/profile", headers=ALICE, files={"files": (docx_path.name, fh.read())})
        check(f"upload {i + 2} still allowed", r.status_code == 200, r.text[:120])
with docx_path.open("rb") as fh:
    r = client.post("/profile", headers=ALICE, files={"files": (docx_path.name, fh.read())})
check("4th upload is rate limited", r.status_code == 429, r.text[:200])
check("429 carries Retry-After", r.headers.get("retry-after", "").isdigit(), dict(r.headers))
check("429 explains itself", "limit" in r.json()["detail"]["message"].lower(), r.text[:200])
with docx_path.open("rb") as fh:
    r = client.post("/profile", headers=BOB, files={"files": (docx_path.name, fh.read())})
check("a different caller is unaffected", r.status_code == 200, r.text[:120])

print("\ncheckout return address")
r = client.post("/billing/checkout", headers=ALICE, json={"plan": "monthly", "origin": "https://evil.example"})
check("foreign origin refused before Stripe is touched", r.status_code == 400, r.text[:200])
r = client.post("/billing/portal", headers={"X-License-Key": "se_nope"}, json={"origin": "https://evil.example"})
check("portal needs a real license first", r.status_code == 404, r.text[:200])

print("\nforget")
r = client.delete("/profiles", headers=ALICE)
check("forget reports what it deleted", r.status_code == 200 and r.json()["deleted"] >= 1, r.text[:200])
r = client.get("/profiles", headers=ALICE)
check("nothing left afterwards", r.json() == [], r.text[:200])
r = client.get("/snapshots", headers=ALICE)
check("history gone too", r.json() == [], r.text[:200])
r = client.get("/profiles/latest", headers=BOB)
check("the other caller's data survived", r.status_code == 200, r.text[:200])

print("\nwhat one request is allowed to cost")
# Rate limits cap how OFTEN someone calls. Nothing capped how BIG a call was,
# and /profile is the free, public, unauthenticated one — the endpoint that is
# exposed the second this is hosted. One request was enough to take the process
# down with the machine's own memory.
import io as _io                                            # noqa: E402
import zipfile as _zipfile                                  # noqa: E402
import ratelimit as _ratelimit                              # noqa: E402


def _profile(files):
    """One upload, with the rate-limit counter cleared first.

    This suite runs /profile at 3/60s deliberately, and these checks are about
    what a single request may cost — not how many are allowed. Without the
    reset the later ones get a 429 and quietly stop testing the thing they
    were written for.
    """
    _ratelimit.reset()
    return client.post("/profile", files=files)


def _zip(members, size_each):
    buf = _io.BytesIO()
    with _zipfile.ZipFile(buf, "w", _zipfile.ZIP_DEFLATED) as z:
        for i in range(members):
            z.writestr(f"doc-{i}.docx", b"\0" * size_each)
    return buf.getvalue()


bomb = _zip(1, 300 * 1024 * 1024)
check("a 300MB zip bomb is refused",
      _profile({"files": ("bomb.zip", bomb, "application/zip")}).status_code == 413,
      f"it travels as {len(bomb)//1024}KB and unpacks to 300MB")
check("and it was refused on size, not by accident of parsing",
      len(bomb) < 2 * 1024 * 1024,
      "if the zip itself were huge the upload cap would have caught it and "
      "this test would prove nothing about the bomb")
many = _zip(900, 1024)
check("an archive of 900 documents is refused",
      _profile({"files": ("many.zip", many, "application/zip")}).status_code == 413)
big = b"\0" * (api.MAX_UPLOAD_BYTES + 1024)
check("an upload over the byte cap is refused",
      _profile({"files": ("huge.docx", big)}).status_code == 413)
check("the cap is a real number, not None",
      isinstance(api.MAX_UPLOAD_BYTES, int) and api.MAX_UPLOAD_BYTES > 0)

# A file named .docx that isn't one used to raise straight out of python-docx,
# which is a 500 where a 400 belongs — and on a folder upload it meant one bad
# document cost you the other forty-nine.
r = _profile({"files": ("notes.docx", b"not really a docx")})
check("junk wearing a .docx name is refused cleanly, not with a crash",
      r.status_code == 400, f"got {r.status_code}: {r.text[:120]}")
mixed = _zip(2, 512)
r = _profile({"files": ("mixed.zip", mixed, "application/zip")})
check("and an archive of unreadable documents says so rather than exploding",
      r.status_code == 400, f"got {r.status_code}: {r.text[:120]}")

print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
