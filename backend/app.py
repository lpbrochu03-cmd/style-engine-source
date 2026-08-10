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
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

# Import the sibling modules (segment.py, profile_builder.py, compose.py).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import (BackgroundTasks, FastAPI, File, Form, Header, HTTPException, Request,
                     UploadFile)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

import accounts
import billing
import emailer
import ratelimit
import shopedit
import store
import promos
import waitlist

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


def env_file_path() -> Path | None:
    """Which .env to read, if any.

        set STYLE_ENGINE_ENV_FILE=C:\\deploy\\style-engine.env   # somewhere else
        set STYLE_ENGINE_ENV_FILE=                              # don't read one

    The empty case is what the tests use. Clearing `ANTHROPIC_API_KEY` out of
    the environment is not enough to keep a test off the network once a real key
    is sitting in `backend/.env`: this module loads that file at import, and the
    test's own `os.environ.pop` happens before the import, so the key comes
    straight back. A suite that can silently start making live model calls on
    whichever machine happens to be configured isn't testing the code any more.
    """
    raw = os.environ.get("STYLE_ENGINE_ENV_FILE")
    if raw is None:
        return HERE / ".env"
    raw = raw.strip()
    return Path(raw) if raw else None


_ENV_FILE = env_file_path()
if _ENV_FILE:
    load_env_file(_ENV_FILE)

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
    allow_headers=["Content-Type", "X-License-Key", "X-Client-Id", "X-Session"],
)

billing.init()
store.init()
accounts.init()
waitlist.init()
promos.init()


def account_of(session: str | None) -> dict | None:
    """The signed-in account for this request, or None. One call, one place."""
    return accounts.account_for_session(session)


def owner_of(license_key: str | None, client_id: str | None, session: str | None) -> str | None:
    """The storage owner for this request, honouring a session when there is one."""
    who = account_of(session)
    return store.owner_id(license_key, client_id, account_id=who["id"] if who else None)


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


# What an upload is allowed to cost this server. Generous against the real
# case — a Drive export of a school year was 58 documents and a few MB — and
# finite against everything else. Rate limits cap how OFTEN someone calls;
# nothing here capped how BIG a call was, which is a different hole: one
# request is enough to take the process down with the machine's own memory.
MAX_UPLOAD_BYTES = 60 * 1024 * 1024        # everything in one request, together
MAX_ZIP_MEMBERS = 500                      # documents inside one archive
MAX_MEMBER_BYTES = 25 * 1024 * 1024        # one document, unzipped
MAX_ZIP_BYTES = 150 * 1024 * 1024          # the whole archive, unzipped


class TooBig(HTTPException):
    """413, phrased for someone who just dragged in a folder that was too big."""

    def __init__(self, what: str):
        super().__init__(413, f"{what} That limit is about the size of the upload, not about you.")


async def read_capped(upload: UploadFile, budget: int) -> bytes:
    """Read an upload a megabyte at a time, stopping the moment it goes over.

    `await upload.read()` with no argument is the version of this that reads
    however much was sent before deciding whether that was reasonable — which
    on a public endpoint means the caller chooses how much of your memory to
    use. Reading to a budget makes the answer no before the damage.
    """
    chunks, total = [], 0
    while True:
        chunk = await upload.read(1 << 20)
        if not chunk:
            break
        total += len(chunk)
        if total > budget:
            raise TooBig("That upload is larger than this server accepts.")
        chunks.append(chunk)
    return b"".join(chunks)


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

    # Before there are prices, a wall that quotes one is a lie. Same status
    # code — the page just renders a form instead of a card field.
    if result["status"] == "waitlist":
        raise HTTPException(
            402,
            {
                "error": "waitlist",
                "feature": feature,
                "needs_tier": needed,
                "have_tier": None,
                "status": "waitlist",
                "message": f"{feature} isn't open yet. Ask for access and I'll send you a key.",
            },
        )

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
    x_session: str | None = Header(default=None),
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
        budget = MAX_UPLOAD_BYTES
        unzipped = 0
        for f in files:
            data = await read_capped(f, budget)
            budget -= len(data)
            name = Path(f.filename or "").name
            if name.lower().endswith(".zip"):
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    # Traversal was already handled. What wasn't: a zip bomb.
                    # A megabyte of well-chosen zeroes unpacks to gigabytes, and
                    # the old loop read every member with no ceiling, straight
                    # onto the disk of a server nobody is watching.
                    members = [
                        m for m in archive.infolist()
                        if m.filename.lower().endswith(".docx")
                        and ".." not in Path(m.filename).parts
                    ]
                    if len(members) > MAX_ZIP_MEMBERS:
                        raise TooBig(f"That archive holds more than {MAX_ZIP_MEMBERS} documents.")
                    # The header's own claim, checked first because it's free.
                    if sum(m.file_size for m in members) > MAX_ZIP_BYTES:
                        raise TooBig("That archive unpacks to more than this server accepts.")
                    for member in members:
                        # And then read to a ceiling anyway: file_size is a
                        # number the archive says about itself, and a hostile
                        # one is free to lie.
                        with archive.open(member) as fh:
                            payload = fh.read(MAX_MEMBER_BYTES + 1)
                        if len(payload) > MAX_MEMBER_BYTES:
                            raise TooBig("A document inside that archive is too large.")
                        unzipped += len(payload)
                        if unzipped > MAX_ZIP_BYTES:
                            raise TooBig("That archive unpacks to more than this server accepts.")
                        (tmp / Path(member.filename).name).write_bytes(payload)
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
    who = owner_of(x_license_key, x_client_id, x_session)
    if who:
        saved = store.save_profile(who, prof)
        store.add_snapshot(who, prof)
        if saved:
            prof = prof | {"id": saved["id"], "saved_at": saved["created_at"]}
    return prof


# --------------------------------------------------------- the profile store


def require_owner(license_key: str | None, client_id: str | None,
                  session: str | None = None) -> str:
    who = owner_of(license_key, client_id, session)
    if not who:
        raise HTTPException(
            400,
            "Send an X-Session header (signed in), an X-Client-Id header (any "
            "random id your app keeps), or a license key — saved profiles are "
            "filed under one of the three.",
        )
    return who


@app.get("/profiles")
def profiles_list(
    x_license_key: str | None = Header(default=None),
    x_client_id: str | None = Header(default=None),
    x_session: str | None = Header(default=None),
):
    """Summaries of this caller's saved profiles, newest first."""
    return store.list_profiles(require_owner(x_license_key, x_client_id, x_session))


@app.get("/profiles/latest")
def profiles_latest(
    x_license_key: str | None = Header(default=None),
    x_client_id: str | None = Header(default=None),
    x_session: str | None = Header(default=None),
):
    """The most recent one in full, or 404 for a first-time visitor. Declared
    before /profiles/{id} so 'latest' isn't read as an id."""
    found = store.latest_profile(require_owner(x_license_key, x_client_id, x_session))
    if not found:
        raise HTTPException(404, "No saved profile yet.")
    return found


@app.get("/profiles/{profile_id}")
def profiles_get(
    profile_id: str,
    x_license_key: str | None = Header(default=None),
    x_client_id: str | None = Header(default=None),
    x_session: str | None = Header(default=None),
):
    found = store.get_profile(require_owner(x_license_key, x_client_id, x_session), profile_id)
    if not found:
        raise HTTPException(404, "No such profile.")
    return found


@app.delete("/profiles/{profile_id}")
def profiles_delete(
    profile_id: str,
    x_license_key: str | None = Header(default=None),
    x_client_id: str | None = Header(default=None),
    x_session: str | None = Header(default=None),
):
    if not store.delete_profile(require_owner(x_license_key, x_client_id, x_session), profile_id):
        raise HTTPException(404, "No such profile.")
    return {"deleted": profile_id}


@app.delete("/profiles")
def profiles_forget(
    x_license_key: str | None = Header(default=None),
    x_client_id: str | None = Header(default=None),
    x_session: str | None = Header(default=None),
):
    """Delete everything stored for this caller — profiles and history both.
    Someone who uploaded their schoolwork to try a tool should be able to take
    it back without emailing anyone."""
    return {"deleted": store.forget(require_owner(x_license_key, x_client_id, x_session))}


def model_ready() -> tuple[bool, str]:
    """Can this server make a model call at all? `(ready, why not)`.

    `Anthropic()` constructs happily with no credentials and only fails when a
    request is actually sent — with a `TypeError`, not an API error. Unchecked,
    a server missing its key answers every paid call with a 500 and a stack
    trace, which reads as "the app is broken" rather than "this server isn't
    finished being set up".
    """
    try:
        import anthropic
    except ModuleNotFoundError:
        return False, "The anthropic SDK isn't installed on this server."
    try:
        client = anthropic.Anthropic()
    except Exception as exc:
        return False, f"No API credentials on this server. ({exc})"
    if not (getattr(client, "api_key", None) or getattr(client, "auth_token", None)):
        return False, (
            "This server has no Claude API key set, so Compose and Draft Feedback "
            "can't run. The Style Mirror still works — it needs no key."
        )
    return True, ""


def require_model(feature: str) -> None:
    """Refuse a model-backed feature this server can't run — *before* the paywall.

    Order matters here and it isn't only tidiness: with billing configured and no
    Claude key set, asking for payment first means a visitor is quoted a price
    for something that would have failed anyway, and the operator's own install
    reports "you haven't paid" when the real problem is an unset key. Capability
    first, then entitlement.
    """
    ready, why = model_ready()
    if not ready:
        raise HTTPException(503, {"error": "server_not_configured", "feature": feature, "message": why})


# ----------------------------------------------------------------- accounts


class SigninReq(BaseModel):
    email: str
    origin: str | None = None


@app.post("/account/signin")
def account_signin(
    req: SigninReq,
    request: Request,
    background: BackgroundTasks,
    x_client_id: str | None = Header(default=None),
):
    """Email a one-time sign-in link. No password, no signup step.

    The answer is the same whether or not that address has an account. Saying
    "no account found" would turn this endpoint into a way to check whether a
    given person uses the app, which is not a question a stranger gets to ask.
    """
    email = accounts.normalize_email(req.email)
    if not email:
        raise HTTPException(400, "That doesn't look like an email address.")
    # Rate limited on the address as well as the caller: without the first, one
    # script can fill somebody else's inbox with sign-in links.
    enforce("signin", request, None, x_client_id)
    enforce("signin", request, None, f"email:{email}")

    token = accounts.start_signin(email)
    if not token:
        raise HTTPException(400, "That doesn't look like an email address.")

    base = (req.origin or "").rstrip("/")
    if base and base not in ORIGINS:
        raise HTTPException(400, "That origin isn't allowed for sign-in links.")
    link = f"{base or emailer.app_url()}/?signin={token}"

    returning = accounts.account_for_email_exists(email)
    background.add_task(emailer.send_signin, email, link, returning)
    # Reading the server's own console already means having the server, so
    # printing it there costs nothing and makes a local install usable.
    print(f"[accounts] sign-in link for {email}: {link}")

    out = {"sent": emailer.enabled(), "email": email}
    if accounts.dev_links():
        out["link"] = link
    elif not emailer.enabled():
        out["note"] = ("This server has no email configured, so the link was printed to "
                       "its console instead. Set RESEND_API_KEY to send it, or "
                       "STYLE_ENGINE_DEV_LINKS=1 to return it here.")
    return out


class VerifyReq(BaseModel):
    token: str


@app.post("/account/verify")
def account_verify(
    req: VerifyReq,
    x_license_key: str | None = Header(default=None),
    x_client_id: str | None = Header(default=None),
):
    """Spend a sign-in link and hand back a session.

    Anything this browser built before signing in is moved onto the account, so
    signing in adds a home for your work instead of appearing to lose it.
    """
    result = accounts.verify_signin(req.token)
    if not result:
        raise HTTPException(400, "That sign-in link has expired or was already used. Ask for a new one.")

    account = result["account"]
    moved = store.claim(
        store.owner_id(account_id=account["id"]),
        store.owner_id(x_license_key, x_client_id),
    )
    return {"session": result["session"], "account": account, "claimed_profiles": moved}


@app.get("/account")
def account_me(x_session: str | None = Header(default=None)):
    """Who this session belongs to, or `{"signed_in": false}`. Never a 401 —
    "nobody is signed in" is the normal state of this app, not an error."""
    who = account_of(x_session)
    return {
        "signed_in": bool(who),
        "account": who,
        # So the page can offer "change it" rather than "set one" to somebody
        # who already has one. Never says anything about an account that isn't
        # this session's.
        "has_password": bool(who) and accounts.has_password(who["id"]),
    }


class LoginReq(BaseModel):
    email: str
    password: str


@app.post("/account/login")
def account_login(req: LoginReq, request: Request,
                  x_license_key: str | None = Header(default=None),
                  x_client_id: str | None = Header(default=None)):
    """Email and password to a session.

    One message for every way this can fail — wrong password, no password set,
    no such account. Distinguishable answers here would turn this into a way to
    ask whether a given person has an account, which is the same hole
    /account/signin is careful to avoid.

    Limited per address as well as per caller, because unlike a mailed link a
    password is something an attacker can sit and guess at.
    """
    email = accounts.normalize_email(req.email)
    if not email:
        raise HTTPException(400, "Check the email address and password.")
    enforce("login", request, None, x_client_id)
    enforce("login", request, None, f"email:{email}")

    result = accounts.sign_in_with_password(email, req.password)
    if not result:
        raise HTTPException(400, "Check the email address and password.")

    account = result["account"]
    # Same as arriving by link: whatever this browser built while signed out
    # comes with you, rather than appearing to vanish.
    moved = store.claim(
        store.owner_id(account_id=account["id"]),
        store.owner_id(x_license_key, x_client_id),
    )
    return {"session": result["session"], "account": account, "claimed_profiles": moved}


class PasswordReq(BaseModel):
    password: str | None = None


@app.post("/account/password")
def account_password(req: PasswordReq, x_session: str | None = Header(default=None)):
    """Set or clear this account's password. Requires a live session.

    There is no old-password check because there is nothing weaker to bypass:
    holding the session already proves the address, which is exactly what a
    reset link proves. Sending null clears it and goes back to link-only.
    """
    who = account_of(x_session)
    if not who:
        raise HTTPException(401, "Sign in first.")
    if req.password is None:
        accounts.clear_password(who["id"])
        return {"has_password": False}
    problem = accounts.set_password(who["id"], req.password)
    if problem:
        raise HTTPException(400, problem)
    return {"has_password": True}


@app.post("/account/signout")
def account_signout(x_session: str | None = Header(default=None)):
    return {"signed_out": accounts.sign_out(x_session)}


@app.delete("/account")
def account_delete(x_session: str | None = Header(default=None)):
    """Delete the account and everything filed under it, in that order of
    intent: the writing data first, then the identity."""
    who = account_of(x_session)
    if not who:
        raise HTTPException(401, "Not signed in.")
    removed = store.forget(store.owner_id(account_id=who["id"]))
    accounts.delete_account(who["id"])
    return {"deleted_profiles": removed, "account_deleted": True}


# ---------------------------------------------------------------- waitlist


class WaitlistReq(BaseModel):
    email: str
    note: str | None = None
    source: str | None = None


@app.post("/waitlist")
def waitlist_join(
    req: WaitlistReq,
    request: Request,
    x_client_id: str | None = Header(default=None),
):
    """Someone asking for access before there's a way to pay for it.

    Deliberately the least interesting endpoint here: it takes an address and a
    sentence, and it answers the same way whether or not that address was
    already on the list. Nothing is verified, because nothing is granted — the
    address only becomes worth anything when a key is issued to it by hand.
    """
    email = accounts.normalize_email(req.email)
    if not email:
        raise HTTPException(400, "That doesn't look like an email address.")
    enforce("waitlist", request, None, x_client_id)
    waitlist.add(email, req.note, req.source)
    return {"joined": True, "email": email}


@app.get("/waitlist/count")
def waitlist_count():
    """How many people are waiting. Public on purpose — "247 people waiting" is
    the only social proof a product with no customers has, and the number is
    real or it doesn't go on the page."""
    return {"waiting": waitlist.counts()["total"]}


# ------------------------------------------------------------- assignments


class AssignmentsReq(BaseModel):
    rows: list = []


@app.get("/assignments")
def assignments_get(
    x_license_key: str | None = Header(default=None),
    x_client_id: str | None = Header(default=None),
    x_session: str | None = Header(default=None),
):
    return {"rows": store.get_assignments(require_owner(x_license_key, x_client_id, x_session))}


@app.put("/assignments")
def assignments_put(
    req: AssignmentsReq,
    x_license_key: str | None = Header(default=None),
    x_client_id: str | None = Header(default=None),
    x_session: str | None = Header(default=None),
):
    """Replace the list. The browser owns it and sends all of it — one user's
    checklist has no concurrent writers to merge."""
    owner = require_owner(x_license_key, x_client_id, x_session)
    return {"rows": store.save_assignments(owner, req.rows)}


def anthropic_client():
    """The SDK and a client, or a clear HTTP error saying why not."""
    require_model("model")
    import anthropic

    return anthropic, anthropic.Anthropic()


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
    require_model("Compose")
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
    require_model("Draft Feedback")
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


TESTPREP_SYSTEM = (
    "You are helping a student study from material their teacher posted — notes, "
    "a study guide, a review sheet. Do three things and nothing else.\n"
    "1. Rank what is most likely to be tested, and justify each ranking from the "
    "material itself: how often it appears, whether it's bolded or starred, "
    "whether the guide says 'know this'. Rankings with no evidence in the text "
    "are guesses dressed up as analysis — don't produce them.\n"
    "2. Condense the material into a study summary, grouped by heading.\n"
    "3. Write recall questions with answers, so they can test themselves. "
    "Re-reading feels productive and isn't; retrieval is what works.\n"
    "Only use what's in the material. Do not invent facts it doesn't contain, "
    "and if it's too thin to rank anything, say so in the summary rather than "
    "filling the space. You are preparing someone to sit a test themselves — "
    "never write answers to an assignment they are going to hand in."
)

TESTPREP_SCHEMA = {
    "type": "object",
    "properties": {
        "subject": {"type": "string"},
        "topics": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string"},
                    "likelihood": {"type": "string", "enum": ["high", "medium", "low"]},
                    "why": {"type": "string"},
                },
                "required": ["topic", "likelihood", "why"],
                "additionalProperties": False,
            },
        },
        "summary": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "heading": {"type": "string"},
                    "points": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["heading", "points"],
                "additionalProperties": False,
            },
        },
        "questions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"q": {"type": "string"}, "a": {"type": "string"}},
                "required": ["q", "a"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["subject", "topics", "summary", "questions"],
    "additionalProperties": False,
}


class TestPrepReq(BaseModel):
    material: str
    about: str | None = None


@app.post("/testprep")
def testprep(
    req: TestPrepReq,
    request: Request,
    x_license_key: str | None = Header(default=None),
    x_client_id: str | None = Header(default=None),
):
    """Rank what a test is likely to cover, from the material the teacher posted.

    Study help, not answers: it reads what the student was given and tells them
    where to spend their evening.
    """
    require_model("Test Prep")
    require_feature(x_license_key, "Test Prep")
    enforce("testprep", request, x_license_key, x_client_id)
    import json

    # Checked before a client exists: too little material can't be ranked by
    # anything, so spending a call to discover that is pure waste.
    material = req.material.strip()
    if len(material.split()) < 40:
        raise HTTPException(400, "Paste more of the material — a few lines isn't enough to rank anything.")

    anthropic, client = anthropic_client()

    header = f"This is for: {req.about.strip()}\n\n" if (req.about or "").strip() else ""
    try:
        resp = client.messages.create(
            model="claude-opus-5",
            max_tokens=8192,
            output_config={"effort": "medium", "format": {"type": "json_schema", "schema": TESTPREP_SCHEMA}},
            system=TESTPREP_SYSTEM,
            messages=[{"role": "user", "content": f"{header}Here is the material:\n\n{material}"}],
        )
    except anthropic.APIStatusError as exc:
        raise HTTPException(502, f"Claude API error {exc.status_code}: {exc.message}")

    if resp.stop_reason == "refusal":
        raise HTTPException(422, "The model declined this request.")
    return json.loads("".join(b.text for b in resp.content if b.type == "text"))


@app.get("/snapshots")
def snapshots(
    x_license_key: str | None = Header(default=None),
    x_client_id: str | None = Header(default=None),
    x_session: str | None = Header(default=None),
):
    """This caller's own profiles over time, oldest first — the raw material
    for a 'your writing is changing' view once there are a few."""
    return store.snapshots(require_owner(x_license_key, x_client_id, x_session))


@app.get("/health")
def health():
    """Also reports which optional pieces are switched on, so a deploy can be
    checked without reading the environment off the host."""
    ready, why = model_ready()
    return {
        "ok": True,
        "model": ready,
        # Why not, when not — so the page can say "this server has no key"
        # instead of the browser guessing from a status code.
        "model_detail": why or None,
        "billing": billing.enabled(),
        "owner_unlock": bool(billing.owner_key()),
        "license_email": emailer.enabled(),
        # Configured is not the same as working. "failing" here is the answer to
        # "why has nobody who asked for a sign-in link ever received one" — a
        # question the console can't answer on a host, because it scrolls away.
        "email": emailer.status(),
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
        "waitlist": billing.waitlist_mode(),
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
def print_startup_state() -> None:
    """Say what this server can and can't do, at boot.

    Every line here is a switch that turns a feature on or off, and all of them
    live in the environment. Without this, the first sign that the Claude key
    never loaded is a user hitting Compose and finding a wall.
    """
    # ASCII only: the Windows console runs cp1252 and renders an em dash from a
    # UTF-8 print as a stray character, which makes a startup banner look broken.
    ready, why = model_ready()
    print("[style-engine] Compose / Draft Feedback:", "ready" if ready else f"OFF - {why}")
    # Three states, not two. The middle one is what ships while there is no
    # payment account, and it used to print as "off (every feature open)" — the
    # same words as the wide-open state. That made the warning useless in the
    # one case it exists for: a banner that can't tell safe from unsafe is worse
    # than no banner, and DEPLOY.md tells him to read this after every deploy.
    if billing.enabled():
        print("[style-engine] billing: on - the paid features are for sale")
    elif billing.waitlist_mode():
        print("[style-engine] billing: waitlist - paid features are shut and ask "
              "for an email; nothing is for sale, grant access with issue_key.py")
    else:
        print("[style-engine] billing: OFF - EVERY PAID FEATURE IS OPEN TO ANYONE, "
              "billed to this server's Claude key. Set STYLE_ENGINE_WAITLIST=1, or "
              "real Stripe keys, before this is reachable from the internet.")
    # The combination that looks configured and reaches nobody. Worth a line at
    # boot because the app cheerfully says "check your email" either way, and
    # the only other evidence is a rejection buried in the request log.
    if emailer.default_sender():
        print("[style-engine] email: sending as onboarding@resend.dev - Resend "
              "delivers that ONLY to your own account address. Every other "
              "sign-in link will be accepted and dropped. Verify a domain and "
              "set STYLE_ENGINE_FROM_EMAIL before anyone else signs in.")
    elif emailer.enabled():
        print("[style-engine] email: sending as", emailer.sender())
    # Shown whenever there is a wall at all, not only when it sells. On a host
    # the owner key is typed into a web form, which is where a typo lands, and
    # the symptom is being locked out of his own paid features with no clue why.
    if billing.enabled() or billing.waitlist_mode():
        print("[style-engine] owner unlock:",
              "on - paste STYLE_ENGINE_OWNER_KEY into the app's license box"
              if billing.owner_key() else
              "off - you have no way past your own paywall "
              "(set STYLE_ENGINE_OWNER_KEY to unlock it)")


print_startup_state()


def _markdown_page(path: Path, title: str) -> str:
    """The smallest thing that turns one of these two documents into a readable
    page. Not a Markdown renderer — it handles the handful of constructs these
    files actually use, and anything else falls through as text.

    A dependency for this would be a dependency to keep updated forever, for two
    pages that change twice a year.
    """
    import html as _html
    import re

    out, in_list, para = [], False, []

    def flush_para():
        # Source lines wrap at 80 characters; a paragraph ends at a blank line,
        # not at a line break. One <p> per source line put a gap mid-sentence.
        if para:
            out.append(f"<p>{_html.escape(' '.join(para))}</p>")
            para.clear()

    def close_list():
        nonlocal in_list
        if in_list:
            out.append("</ul>")
            in_list = False

    for line in path.read_text(encoding="utf-8").splitlines():
        raw = line.rstrip()
        if raw.startswith("- "):
            flush_para()
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{_html.escape(raw[2:])}</li>")
            continue
        # A wrapped continuation of the bullet above, indented in the source.
        if in_list and raw.startswith("  ") and raw.strip():
            out[-1] = out[-1][:-len("</li>")] + " " + _html.escape(raw.strip()) + "</li>"
            continue
        if raw.startswith(("#", "---")) or not raw:
            flush_para()
            close_list()
        if raw.startswith("### "):
            out.append(f"<h3>{_html.escape(raw[4:])}</h3>")
        elif raw.startswith("## "):
            out.append(f"<h2>{_html.escape(raw[3:])}</h2>")
        elif raw.startswith("# "):
            out.append(f"<h1>{_html.escape(raw[2:])}</h1>")
        elif raw.startswith("---"):
            out.append("<hr>")
        elif raw:
            para.append(raw)
    flush_para()
    close_list()

    body = "\n".join(out)
    # Bold and italics after escaping, so the source can't inject markup.
    body = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", body)
    body = re.sub(r"(?<!\*)\*([^*]+?)\*(?!\*)", r"<em>\1</em>", body)
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_html.escape(title)} — Style Engine</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ margin: 0 auto; padding: 48px 24px 80px; max-width: 68ch;
         background: #e7e8e0; color: #191b14; line-height: 1.6;
         font-family: ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif; }}
  h1, h2, h3 {{ font-family: ui-monospace, "Cascadia Mono", Consolas, monospace;
                font-weight: 500; letter-spacing: -.02em; line-height: 1.2; }}
  h1 {{ font-size: 30px; margin: 0 0 6px; }}
  h2 {{ font-size: 13px; text-transform: uppercase; letter-spacing: .12em;
        color: #7d8173; margin: 42px 0 10px; border-top: 1px solid #c5c7b9; padding-top: 20px; }}
  h3 {{ font-size: 16px; margin: 26px 0 6px; }}
  p, li {{ font-size: 15.5px; }}
  hr {{ border: 0; border-top: 1px solid #c5c7b9; margin: 40px 0 20px; }}
  a {{ color: #2b6141; }}
  em {{ color: #4b4e43; }}
  .back {{ font-family: ui-monospace, Consolas, monospace; font-size: 12.5px;
           text-decoration: none; display: inline-block; margin-bottom: 34px; }}
  @media (prefers-color-scheme: dark) {{
    body {{ background: #14160f; color: #ecefe0; }}
    h2 {{ color: #7f8472; border-color: #2f3325; }}
    hr {{ border-color: #2f3325; }} a {{ color: #74c491; }} em {{ color: #b4b8a4; }}
  }}
</style></head><body><a class="back" href="/">&larr; Style Engine</a>
{body}
</body></html>"""


# -------------------------------------------------------------------- shop


@app.get("/store")
def store_page():
    """The back room. Not linked from anywhere in the app — you get here by
    typing `s.store` on the page, or by knowing the address.

    Worth being straight about what that hiding is: it's a door without a sign,
    not a lock. Anyone who types /store lands here, and nothing behind it is
    secret — the stock list is a file in the repo. It's a nice thing to find,
    not a security boundary, and nothing that needs one lives here.
    """
    return page(ROOT / "store.html")


@app.get("/store/products")
def store_products(shelf: str = "main"):
    """The stock list for one shelf, minus anything marked hidden.

    Two shelves: `main` is the shop with a sign on the door, shown in the app's
    Store tab. `back` is the room you reach by typing the door open, and it
    holds things sold nowhere else.

    Read per request rather than cached: editing store.json and refreshing the
    page is the whole publishing workflow, and a cache would turn that into
    "why isn't my change showing".
    """
    import json

    try:
        data = json.loads((ROOT / "store.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HTTPException(500, f"The stock list couldn't be read: {exc}")

    if shelf not in {"main", "back"}:
        raise HTTPException(400, "There are two shelves: main and back.")
    products = [
        p for p in data.get("products", [])
        if p.get("status") != "hidden" and p.get("shelf", "main") == shelf
    ]
    header = data.get("shop" if shelf == "back" else "shop_main", {})
    return {"shop": header, "products": products, "shelf": shelf}


def _editor(key: str | None, request: Request | None = None):
    """Every write below goes through here first.

    Two separate refusals on purpose. A server with no owner key set has no
    developer mode to be wrong about, and says so — that's a configuration
    answer, not a permission one. A server that has one and was handed the
    wrong key says only that the key is wrong.

    Wrong keys are rate-limited; right ones are not. Counting every call would
    mean an afternoon of real editing runs into the same wall a guesser does,
    and a limit that punishes the owner is a limit the owner turns off.
    compare_digest already closes the timing side, and 16 random characters
    will not fall to a brute force — but the endpoint behind this writes files,
    and "unguessable" plus "unlimited tries" is a worse pair than it sounds.
    """
    if not shopedit.enabled():
        raise HTTPException(
            404,
            "This server has no developer mode: STYLE_ENGINE_OWNER_KEY isn't set.",
        )
    if not shopedit.authorised(key):
        if request is not None:
            enforce("store_edit", request, None, None)
        raise HTTPException(403, "That isn't the owner key for this server.")


@app.get("/store/edit/state")
def store_edit_state(x_license_key: str = Header("")):
    """Whether the page should offer developer mode, and whether this key opens it.

    Deliberately answers without the key too, so the page can tell "this server
    can't do that" apart from "you aren't signed in as the owner" and say the
    right thing instead of hiding the button for both reasons.
    """
    return {
        "enabled": shopedit.enabled(),
        "unlocked": shopedit.enabled() and shopedit.authorised(x_license_key),
        "shelves": list(shopedit.SHELVES),
        "statuses": list(shopedit.STATUSES),
        "kinds": list(shopedit.KINDS),
    }


@app.post("/store/edit/product")
async def store_edit_product(request: Request, x_license_key: str = Header("")):
    """Add a product or change one. The id decides which."""
    _editor(x_license_key, request)
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "That wasn't valid JSON.") from None
    if not isinstance(body, dict):
        raise HTTPException(400, "Send one product as an object.")
    try:
        return {"product": shopedit.upsert(body)}
    except shopedit.EditError as exc:
        raise HTTPException(400, str(exc)) from None


@app.post("/store/edit/delete")
async def store_edit_delete(request: Request, x_license_key: str = Header("")):
    _editor(x_license_key, request)
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "That wasn't valid JSON.") from None
    try:
        shopedit.remove(str((body or {}).get("id") or "").strip().lower())
    except shopedit.EditError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"ok": True}


@app.post("/store/edit/shop")
async def store_edit_shop(request: Request, x_license_key: str = Header("")):
    """Rename a shelf — the sign over the door, not the stock under it."""
    _editor(x_license_key, request)
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "That wasn't valid JSON.") from None
    body = body or {}
    try:
        header = shopedit.rename_shelf(
            str(body.get("shelf") or "").strip().lower(),
            body.get("name"),
            body.get("tagline"),
        )
    except shopedit.EditError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"shop": header}


@app.post("/store/edit/image")
async def store_edit_image(
    request: Request,
    id: str = Form(""),
    file: UploadFile = File(...),
    x_license_key: str = Header(""),
):
    """Upload a picture for one product and put it on the shelf in one step."""
    _editor(x_license_key, request)
    # Capped on the way in rather than measured after arrival. save_picture
    # checks the size too, but by then the whole thing is already in memory,
    # which is the part that costs.
    blob = await read_capped(file, shopedit.MAX_IMAGE_BYTES)
    try:
        name = shopedit.save_picture(id, file.filename or "", blob)
        product = shopedit.upsert({"id": id.strip().lower(), "image": name})
    except shopedit.EditError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"image": name, "product": product}


@app.get("/shop/{name}")
def shop_image(name: str):
    """A product's picture, from `shop/` beside the stock list.

    The name is matched against what's actually in the folder rather than
    joined onto a path and hoped about. `store.json` is a file anyone editing
    the shop can type into, and "../backend/.env" is a perfectly ordinary
    string to end up in a JSON field by accident — a whitelist can't be walked
    out of, and a `..` check is a thing you have to remember to get right.

    Cached hard, unlike the pages: a picture that changes gets a new filename,
    because the shelf is edited by hand and nobody should have to think about
    a stale image.
    """
    folder = ROOT / "shop"
    match = next((p for p in folder.glob("*") if p.name == name and p.is_file()), None)
    if match is None:
        raise HTTPException(404, "No such picture.")
    return FileResponse(str(match), headers={"Cache-Control": "public, max-age=86400"})


def page(path: Path) -> FileResponse:
    """Serve one of the app's HTML files.

    **`no-cache` is the whole point of this function.** A bare FileResponse
    sends an ETag and a Last-Modified and no Cache-Control at all, which leaves
    the browser free to guess how long the page stays fresh — and Chrome's
    guess for a document with no explicit policy is generous. The result is an
    edit that lands on disk, passes its tests, and then doesn't appear in the
    tab: you reload, you get the copy from an hour ago, and you conclude the
    change was never made. That cost real time here.

    `no-cache` does not mean "don't cache" — it means "revalidate before
    reusing". The ETag still does its job and an unchanged page still comes
    back as an empty 304, so this is nearly free. It only removes the browser's
    licence to skip asking.

    The charset stays explicit: it belongs in the header even though the file
    now carries its own <meta charset>, because the header wins and agreeing
    with itself is cheaper than a mojibake bug that only shows up on one host.
    """
    return FileResponse(
        str(path),
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-cache"},
    )


class RedeemReq(BaseModel):
    code: str
    # Optional: the box in the rail asks for a code and nothing else, and shows
    # the key on the spot. An address is only needed to *post* the key.
    email: str | None = None


@app.post("/promo/redeem")
def promo_redeem(req: RedeemReq, request: Request, background: BackgroundTasks,
                 x_client_id: str | None = Header(default=None)):
    """Turn a promo code into a license key.

    Rate limited hard: without it, this endpoint is a free oracle for guessing
    codes, and a short code people can type is a short code a script can guess.
    """
    # An address is optional. Given one, the key gets posted and the redemption
    # is counted against it; without one it's counted against the browser, which
    # is the same token every other unsigned-in thing here is filed under.
    email = accounts.normalize_email(req.email) if req.email else None
    if req.email and not email:
        raise HTTPException(400, "That doesn't look like an email address.")
    holder = email or (x_client_id or "").strip()
    if not holder:
        raise HTTPException(400, "Couldn't tell who's redeeming this. Reload and try again.")
    enforce("promo", request, None, x_client_id)

    row, why = promos.redeem(req.code, holder, email)
    if not row:
        raise HTTPException(400, why or "That code didn't work.")

    days = max(0, round(((row.get("current_period_end") or 0) - time.time()) / 86400))
    emailed = False
    if email and emailer.enabled():
        background.add_task(emailer.send_license, email, row["key"], row.get("plan"),
                            f"promo-{row['key']}")
        emailed = True
    return {"license_key": row["key"], "plan": row.get("plan"), "days": days, "emailed": emailed}


@app.get("/privacy")
def privacy():
    """Served from the same PRIVACY.md that's in the repo, so the page and the
    file can't drift apart."""
    return HTMLResponse(_markdown_page(ROOT / "PRIVACY.md", "Privacy"))


@app.get("/terms")
def terms():
    return HTMLResponse(_markdown_page(ROOT / "TERMS.md", "Terms"))


@app.get("/")
def index():
    return page(ROOT / "index.html")
