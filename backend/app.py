"""Style Engine API — the server that makes the browser app self-contained.

Two endpoints do the things a static page can't:
  POST /profile   upload .docx (or a .zip of them) -> a writing profile
  POST /compose   {profile, intent, type, to, polish, question} -> a draft

Feedback and the Mirror already run in the browser; those two need a server
because they touch the filesystem and the model. Run this locally, point the
front end at it, and the whole app works without a terminal command.

    pip install fastapi uvicorn python-multipart python-docx wordfreq anthropic
    set ANTHROPIC_API_KEY=...            # or: ant auth login
    uvicorn app:app --reload --port 8000

Reuses the same segment / profile_builder / compose modules as the CLI, so
there's one implementation of each behavior, not two.
"""

from __future__ import annotations

import io
import os
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path
from types import SimpleNamespace

# Import the sibling modules (segment.py, profile_builder.py, compose.py).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import BackgroundTasks, FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

import billing
import emailer
import ratelimit
import store

ROOT = Path(__file__).resolve().parent.parent  # the style-engine folder
HERE = Path(__file__).resolve().parent

import compose
import voice_match
from llm_segment import segment_best
from profile_builder import build_profile
from segment import detect_owner

def load_env_file(path: Path) -> None:
    """Read `backend/.env` into the environment, if it exists.

    Twelve lines instead of a dependency, and it means the Stripe and Resend
    keys live in one gitignored file rather than in whichever shell you happened
    to start the server from.

    **Anything already in the real environment wins.** A variable set in your
    shell is the one that takes effect, so a stale export can quietly override
    this file — if a value here doesn't seem to apply, that's why.
    """
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_env_file(HERE / ".env")

app = FastAPI(title="Style Engine API")


def allowed_origins() -> list[str]:
    """Which sites may call this API from a browser.

    The front end is served from this same server, so the normal path needs no
    CORS at all — this list only matters if the page is hosted somewhere else.
    Default is localhost, not `*`: an open API attached to a paid Claude key is
    a stranger's free credits.

        set STYLE_ENGINE_ORIGINS=https://styleengine.app,https://www.styleengine.app
    """
    raw = os.environ.get("STYLE_ENGINE_ORIGINS", "").strip()
    if not raw:
        return [
            "http://localhost:8000", "http://127.0.0.1:8000",
            "http://localhost:5173", "http://127.0.0.1:5173",
        ]
    return [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]


ORIGINS = allowed_origins()
if "*" in ORIGINS:
    print("[cors] STYLE_ENGINE_ORIGINS is '*' — every site can call this server.")

app.add_middleware(
    CORSMiddleware,
    allow_origins=ORIGINS,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    # Named rather than "*" so the license key header is deliberate, and so the
    # list stays valid if credentialed requests are ever turned on.
    allow_headers=["Content-Type", "X-License-Key", "X-Client-Id"],
)

billing.init()
store.init()

# The old shared snapshots.json held every profile this server ever built, and
# GET /snapshots served the lot to anyone. Its rows are one machine's local
# history, so they're imported under one owner and the endpoint is now scoped.
_LEGACY_OWNER = store.owner_id(client_id="legacy-local-snapshots")
if _LEGACY_OWNER:
    _imported = store.import_legacy_snapshots(HERE / "snapshots.json", _LEGACY_OWNER)
    if _imported:
        print(f"[store] imported {_imported} snapshot(s) from snapshots.json — "
              "that file is no longer read or served; delete it when you're happy.")


def client_ip(request: Request) -> str:
    """The caller's address, and only trusting the proxy header when told to.

    Behind Fly/Render/Cloudflare, `request.client.host` is the proxy and every
    visitor looks like one caller. Off a proxy, believing X-Forwarded-For lets
    anyone reset their own rate limit by inventing a value. So it's a switch:

        set STYLE_ENGINE_TRUST_PROXY=1
    """
    if os.environ.get("STYLE_ENGINE_TRUST_PROXY", "").strip() in {"1", "true", "yes"}:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def enforce(endpoint: str, request: Request, license_key: str | None, client_id: str | None) -> None:
    """Rate-limit one call, identified by the strongest token it carries.

    A subscriber is counted per license so their limit follows them across
    devices; everyone else by browser id, falling back to IP for a caller that
    sends neither — a script, usually, which is who this is for.
    """
    identity = (license_key or "").strip() or (client_id or "").strip() or f"ip:{client_ip(request)}"
    try:
        ratelimit.check(endpoint, identity)
    except ratelimit.RateLimited as limited:
        message = (
            f"You've hit the limit for this ({limited.limit}). Try again in "
            f"{limited.retry_after}s."
            if limited.scope == "you"
            else "This server is at its limit for the hour. Try again shortly."
        )
        raise HTTPException(
            429,
            {"error": "rate_limited", "scope": limited.scope, "retry_after": limited.retry_after,
             "message": message},
            headers={"Retry-After": str(limited.retry_after)},
        )


def require_feature(license_key: str | None, feature: str) -> None:
    """Gate a paid feature at the tier it belongs to.

    Passes straight through when billing isn't configured, so a local install
    with no Stripe keys behaves exactly as it did before any of this existed.

    The 402 names the tier that would open this feature, so the page can point
    at the right column instead of showing an undifferentiated wall — and so
    someone already paying for Feedback is told they need to move up, not told
    they haven't paid.
    """
    result = billing.entitlement(license_key)
    needed = billing.FEATURE_TIER.get(feature, billing.TOP_TIER)
    if result["active"] and billing.tier_allows(result["tier"], feature):
        return

    label = billing.TIERS[needed]["label"]
    upgrade = bool(result["active"])
    raise HTTPException(
        402,
        {
            "error": "upgrade_required" if upgrade else "subscription_required",
            "feature": feature,
            "needs_tier": needed,
            "have_tier": result["tier"],
            "status": result["status"],
            "message": (
                f"{feature} is part of {label}. Your plan doesn't include it yet."
                if upgrade
                else f"{feature} is part of {label}. The Style Mirror stays free."
            ),
        },
    )


@app.post("/profile")
async def profile(
    request: Request,
    files: list[UploadFile] = File(...),
    x_license_key: str | None = Header(default=None),
    x_client_id: str | None = Header(default=None),
):
    """Build a writing profile from uploaded .docx files or a .zip of them.

    Free for everyone — this is the Mirror, and the Mirror is the product's
    reason to exist. Pro buys the cleaner LLM segmentation of the same upload,
    which is the part that costs per document to run.
    """
    enforce("profile", request, x_license_key, x_client_id)
    tmp = Path(tempfile.mkdtemp(prefix="se-api-"))
    # Someone else's schoolwork does not stay on the disk after the numbers are
    # computed — and on a server that never restarts, the alternative is a temp
    # directory that grows for a year.
    try:
        for f in files:
            data = await f.read()
            name = Path(f.filename or "").name
            if name.lower().endswith(".zip"):
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    for member in archive.namelist():
                        if member.lower().endswith(".docx") and ".." not in Path(member).parts:
                            (tmp / Path(member).name).write_bytes(archive.read(member))
            elif name.lower().endswith(".docx"):
                (tmp / name).write_bytes(data)

        paths = sorted(tmp.rglob("*.docx"))
        if not paths:
            raise HTTPException(400, "No .docx files found in the upload.")

        owner = detect_owner(paths)

        # LLM segmentation when a key is present, pattern rules when it isn't,
        # and per-document fallback in between — segment_best owns all of that.
        # The owner=None retry covers an over-eager name detection filtering
        # everything.
        # Profiling itself is free for everyone; the model-read split of prompts
        # from answers is the part that costs a call per document, so that's
        # what the tier buys. A free upload still gets the pattern rules.
        pro = billing.allows(x_license_key, "Model-read profile")
        result = segment_best(paths, owner=owner, use_llm=pro)
        if not result.docs:
            owner = None
            result = segment_best(paths, owner=None, use_llm=pro)

        if not result.docs:
            raise HTTPException(400, "Found documents, but not enough of your own writing to profile.")
        prof = build_profile(result.docs, owner=owner, segmentation=result.method)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # Saved under whoever uploaded it, so coming back to the app shows your
    # mirror instead of an empty dropzone. A caller with no license key and no
    # browser id gets their profile back and nothing is written down.
    who = store.owner_id(x_license_key, x_client_id)
    if who:
        saved = store.save_profile(who, prof)
        store.add_snapshot(who, prof)
        if saved:
            prof = prof | {"id": saved["id"], "saved_at": saved["created_at"]}
    return prof


# --------------------------------------------------------- the profile store


def require_owner(license_key: str | None, client_id: str | None) -> str:
    who = store.owner_id(license_key, client_id)
    if not who:
        raise HTTPException(
            400,
            "Send an X-Client-Id header (any random id your app keeps) or a "
            "license key — saved profiles are filed under one of the two.",
        )
    return who


@app.get("/profiles")
def profiles_list(
    x_license_key: str | None = Header(default=None),
    x_client_id: str | None = Header(default=None),
):
    """Summaries of this caller's saved profiles, newest first."""
    return store.list_profiles(require_owner(x_license_key, x_client_id))


@app.get("/profiles/latest")
def profiles_latest(
    x_license_key: str | None = Header(default=None),
    x_client_id: str | None = Header(default=None),
):
    """The most recent one in full, or 404 for a first-time visitor. Declared
    before /profiles/{id} so 'latest' isn't read as an id."""
    found = store.latest_profile(require_owner(x_license_key, x_client_id))
    if not found:
        raise HTTPException(404, "No saved profile yet.")
    return found


@app.get("/profiles/{profile_id}")
def profiles_get(
    profile_id: str,
    x_license_key: str | None = Header(default=None),
    x_client_id: str | None = Header(default=None),
):
    found = store.get_profile(require_owner(x_license_key, x_client_id), profile_id)
    if not found:
        raise HTTPException(404, "No such profile.")
    return found


@app.delete("/profiles/{profile_id}")
def profiles_delete(
    profile_id: str,
    x_license_key: str | None = Header(default=None),
    x_client_id: str | None = Header(default=None),
):
    if not store.delete_profile(require_owner(x_license_key, x_client_id), profile_id):
        raise HTTPException(404, "No such profile.")
    return {"deleted": profile_id}


@app.delete("/profiles")
def profiles_forget(
    x_license_key: str | None = Header(default=None),
    x_client_id: str | None = Header(default=None),
):
    """Delete everything stored for this caller — profiles and history both.
    Someone who uploaded their schoolwork to try a tool should be able to take
    it back without emailing anyone."""
    return {"deleted": store.forget(require_owner(x_license_key, x_client_id))}


def anthropic_client():
    """The SDK and a client, or a clear HTTP error saying why not.

    `Anthropic()` constructs happily with no credentials and only fails when a
    request is actually sent — with a `TypeError`, not an API error. Unchecked,
    a server missing its key answers every paid call with a 500 and a stack
    trace, which reads as "the app is broken" rather than "this server isn't
    finished being set up". So the check happens here, once, up front.
    """
    try:
        import anthropic
    except ModuleNotFoundError:
        raise HTTPException(500, "The anthropic SDK isn't installed on the server.")
    try:
        client = anthropic.Anthropic()
    except Exception as exc:
        raise HTTPException(500, f"No API credentials — set ANTHROPIC_API_KEY. ({exc})")
    if not (getattr(client, "api_key", None) or getattr(client, "auth_token", None)):
        raise HTTPException(
            503,
            "This server has no Claude API key set, so Compose and Draft Feedback "
            "can't run. The Style Mirror still works — it needs no key.",
        )
    return anthropic, client


class ComposeReq(BaseModel):
    profile: dict
    intent: str
    type: str = "message"
    to: str | None = None
    polish: str = "balanced"
    question: str | None = None


@app.post("/compose")
def compose_draft(
    req: ComposeReq,
    request: Request,
    x_license_key: str | None = Header(default=None),
    x_client_id: str | None = Header(default=None),
):
    """Draft a message in the profile's voice. Needs a Claude API key."""
    require_feature(x_license_key, "Compose")
    # After the entitlement check, so a rate limit is something a paying user
    # hits and a stranger never reaches.
    enforce("compose", request, x_license_key, x_client_id)
    anthropic, client = anthropic_client()

    system = compose.build_system_prompt(compose.describe_voice(req.profile))
    args = SimpleNamespace(
        type=req.type, to=req.to, polish=req.polish,
        question=req.question, intent=req.intent,
    )
    user = compose.build_user_prompt(args)

    def ask(messages) -> str:
        try:
            resp = client.messages.create(
                model="claude-opus-5",
                max_tokens=4096,
                output_config={"effort": "low"},
                system=system,
                messages=messages,
            )
        except anthropic.APIStatusError as exc:
            raise HTTPException(502, f"Claude API error {exc.status_code}: {exc.message}")
        if resp.stop_reason == "refusal":
            raise HTTPException(422, "The model declined this request.")
        return "".join(b.text for b in resp.content if b.type == "text").strip()

    draft = ask([{"role": "user", "content": user}])

    # Same draft-score-revise-once loop as the CLI, so the browser and the
    # terminal produce equally close drafts rather than two quality tiers.
    match = voice_match.score(draft, req.profile)
    if match.needs_revision:
        revised = ask([
            {"role": "user", "content": user},
            {"role": "assistant", "content": draft},
            {"role": "user", "content": compose.build_revision_prompt(draft, match.feedback())},
        ])
        rescored = voice_match.score(revised, req.profile)
        if rescored.score >= match.score:
            draft, match = revised, rescored

    return {
        "draft": draft,
        "match": {
            "score": match.score,
            "measurable": match.measurable,
            "tells": match.tells,
            "off": [d.name for d in match.dimensions if not d.ok],
        },
    }


FEEDBACK_SYSTEM = (
    "You are an experienced writing teacher giving feedback on a student's own "
    "draft. Score it against what a strong (A/B-level) essay does, and give "
    "specific, actionable fixes that point at the student's own words. Do NOT "
    "rewrite the essay, supply content, or add ideas — you assess what they "
    "wrote and tell them how to make it better themselves. Judge the writing, "
    "not the topic."
)

FEEDBACK_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "rubric": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "dim": {"type": "string"},
                    "rate": {"type": "string", "enum": ["strong", "developing", "weak"]},
                    "why": {"type": "string"},
                },
                "required": ["dim", "rate", "why"],
                "additionalProperties": False,
            },
        },
        "fixes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"title": {"type": "string"}, "detail": {"type": "string"}},
                "required": ["title", "detail"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["summary", "rubric", "fixes"],
    "additionalProperties": False,
}


class FeedbackReq(BaseModel):
    text: str


@app.post("/feedback")
def feedback(
    req: FeedbackReq,
    request: Request,
    x_license_key: str | None = Header(default=None),
    x_client_id: str | None = Header(default=None),
):
    """Score a draft against an A/B rubric — real analysis, not keyword guessing."""
    require_feature(x_license_key, "Draft Feedback")
    enforce("feedback", request, x_license_key, x_client_id)
    import json

    anthropic, client = anthropic_client()

    try:
        resp = client.messages.create(
            model="claude-opus-5",
            max_tokens=4096,
            output_config={"effort": "medium", "format": {"type": "json_schema", "schema": FEEDBACK_SCHEMA}},
            system=FEEDBACK_SYSTEM,
            messages=[{"role": "user", "content": f"Here is my draft:\n\n{req.text}"}],
        )
    except anthropic.APIStatusError as exc:
        raise HTTPException(502, f"Claude API error {exc.status_code}: {exc.message}")

    if resp.stop_reason == "refusal":
        raise HTTPException(422, "The model declined this request.")
    text = "".join(b.text for b in resp.content if b.type == "text")
    return json.loads(text)


@app.get("/snapshots")
def snapshots(
    x_license_key: str | None = Header(default=None),
    x_client_id: str | None = Header(default=None),
):
    """This caller's own profiles over time, oldest first — the raw material
    for a 'your writing is changing' view once there are a few."""
    return store.snapshots(require_owner(x_license_key, x_client_id))


@app.get("/health")
def health():
    """Also reports which optional pieces are switched on, so a deploy can be
    checked without reading the environment off the host."""
    return {
        "ok": True,
        "billing": billing.enabled(),
        "license_email": emailer.enabled(),
        "rate_limits": ratelimit.enabled(),
        "origins": ORIGINS,
    }


# ------------------------------------------------------------------ billing


@app.get("/billing/config")
def billing_config():
    """Everything the pricing panel needs, in one call.

    The prices come from Stripe rather than from this code, so what the page
    charges and what the Dashboard says can't drift apart. With no Stripe keys
    set, `enabled` is false and the UI shows none of it.
    """
    return {
        "enabled": billing.enabled(),
        "plans": billing.catalog(),
        "tiers": [
            {"id": name, "label": meta["label"], "tagline": meta["tagline"],
             "rank": meta["rank"], "includes": meta["includes"]}
            for name, meta in sorted(billing.TIERS.items(), key=lambda kv: kv[1]["rank"])
        ],
        "features": billing.FEATURE_TIER,
    }


class CheckoutReq(BaseModel):
    plan: str = "monthly"
    origin: str | None = None


@app.post("/billing/checkout")
def billing_checkout(
    req: CheckoutReq,
    request: Request,
    x_client_id: str | None = Header(default=None),
):
    """Start a subscription. Returns a Stripe-hosted URL to redirect to —
    card details are entered on Stripe's page and never touch this server."""
    if not billing.enabled():
        raise HTTPException(400, "Billing isn't configured on this server.")
    enforce("checkout", request, None, x_client_id)
    # Only origins this server recognises can be used as the return address —
    # otherwise the URL is an open redirect with a Stripe page in front of it.
    if req.origin and req.origin.rstrip("/") not in ORIGINS:
        raise HTTPException(400, "That origin isn't allowed for checkout returns.")
    base = (req.origin or "http://localhost:8000").rstrip("/")
    try:
        url = billing.create_checkout_session(
            plan=req.plan,
            success_url=f"{base}/?checkout=success&session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{base}/?checkout=cancelled",
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # SDK missing, key rejected, network down
        raise HTTPException(502, f"Couldn't start checkout: {exc}")
    return {"url": url}


class ClaimReq(BaseModel):
    session_id: str


@app.post("/billing/claim")
def billing_claim(req: ClaimReq, background: BackgroundTasks):
    """Hand back the license key after a completed checkout.

    The session id comes from the browser, so it is treated as a claim rather
    than proof: the server asks Stripe whether that session is actually paid
    before issuing anything.
    """
    if not billing.enabled():
        raise HTTPException(400, "Billing isn't configured on this server.")
    try:
        row = billing.claim_session(req.session_id)
    except Exception as exc:
        raise HTTPException(502, f"Couldn't verify that checkout: {exc}")
    if not row:
        raise HTTPException(402, "That checkout isn't complete.")
    # Belt and braces on delivery: if the webhook hasn't landed yet, this is
    # where the key gets emailed. Resend's idempotency key means whichever
    # path runs second sends nothing.
    deliver_license(background, billing.pending_delivery(row))
    return {"license_key": row["key"], "plan": row["plan"], "status": row["status"]}


@app.get("/billing/status")
def billing_status(x_license_key: str | None = Header(default=None)):
    return billing.entitlement(x_license_key)


class PortalReq(BaseModel):
    origin: str | None = None


@app.post("/billing/portal")
def billing_portal(req: PortalReq, x_license_key: str | None = Header(default=None)):
    """Send a subscriber to Stripe's portal to change card, plan, or cancel."""
    row = billing.find_by_key((x_license_key or "").strip()) if x_license_key else None
    if not row or not row["customer_id"]:
        raise HTTPException(404, "No subscription found for that license key.")
    if req.origin and req.origin.rstrip("/") not in ORIGINS:
        raise HTTPException(400, "That origin isn't allowed as a return address.")
    base = (req.origin or "http://localhost:8000").rstrip("/")
    try:
        return {"url": billing.portal_url(row["customer_id"], f"{base}/")}
    except Exception as exc:
        raise HTTPException(502, f"Couldn't open the billing portal: {exc}")


def _send_license(to: str, key: str, plan: str | None, subscription_id: str | None) -> None:
    if emailer.send_license(to, key, plan, idempotency_id=subscription_id or key):
        billing.mark_email_sent(key)


def deliver_license(background: BackgroundTasks, delivery: dict | None) -> None:
    """Queue the license email, if there's one to send and email is configured.

    Marking it sent only on success means a Resend outage costs a retry on the
    next event rather than a subscriber who never gets their key.
    """
    if not delivery or not emailer.enabled():
        return
    background.add_task(
        _send_license,
        delivery["to"], delivery["key"], delivery.get("plan"), delivery.get("subscription_id"),
    )


@app.post("/billing/webhook")
async def billing_webhook(request: Request, background: BackgroundTasks):
    """Stripe's side of the truth. Access is granted here and nowhere else.

    The raw body is required — re-serialising the JSON changes the bytes and
    the signature check fails.
    """
    payload = await request.body()
    signature = request.headers.get("stripe-signature")
    try:
        event = billing.verify_event(payload, signature)
    except ValueError as exc:
        raise HTTPException(400, f"Webhook not verified: {exc}")
    except Exception as exc:
        raise HTTPException(400, f"Webhook signature check failed: {exc}")

    result = billing.handle_event(event)
    # Sent after the 200 goes back to Stripe. A webhook that waits on an email
    # provider is a webhook that eventually times out and gets replayed.
    deliver_license(background, result.pop("deliver", None))
    return result


# Serve the front end from the same origin so its fetch("/compose") just works
# — no CORS, no mixed-content. Open http://localhost:8000 and the whole app
# runs here, drafting in-page instead of printing a command.
@app.get("/")
def index():
    # The charset must be explicit. index.html is written as artifact-body
    # content, so it carries no <meta charset> of its own — without this header
    # the browser guesses, and every em dash and curly quote renders as mojibake.
    return FileResponse(str(ROOT / "index.html"), media_type="text/html; charset=utf-8")
