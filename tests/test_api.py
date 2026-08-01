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
os.environ.pop("ANTHROPIC_API_KEY", None)
# If a real Resend key is in the environment, clear it — the test exercises the
# dormant path and must not be able to send anything.
os.environ.pop("RESEND_API_KEY", None)

import billing, store            # noqa: E402  — patch the paths before app imports them
billing.DB_PATH = TMP / "billing.db"
store.DB_PATH = TMP / "profiles.db"

import app as api                # noqa: E402
from fastapi.testclient import TestClient

client = TestClient(api.app)
ok, fail = 0, 0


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


docx_path = TMP / "Luke Brochu - Health Worksheet.docx"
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

print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
