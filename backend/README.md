# Style Engine API

The server that turns the split (pretty browser demo + local Python scripts)
into one app. It holds the API key and does the two things a static page can't:
build a profile from uploaded files, and generate a draft in your voice.

## Run it

```
pip install fastapi uvicorn python-multipart python-docx wordfreq anthropic
set ANTHROPIC_API_KEY=...        # Windows;  export on macOS/Linux — or: ant auth login
uvicorn app:app --reload --port 8000
```

`python-multipart` is what lets `/profile` accept file uploads — FastAPI needs it
for any form/file endpoint.

Then `http://localhost:8000/health` should return `{"ok": true}`.

## Tests

```
python ../tests/test_hardening.py     # rate limits, the store, licenses, email
python ../tests/test_api.py           # the endpoints, through FastAPI's TestClient
python ../tests/test_billing_flow.py  # the subscription lifecycle (needs Stripe keys)
```

Neither reaches Stripe, Resend, or Claude: the API test switches billing on with
fake keys so the Pro gates actually gate, which keeps every paid path locked and
makes the 402s testable without spending anything. Temporary databases, cleaned
up after.

## Endpoints

| Method | Path | Body | Returns |
|---|---|---|---|
| POST | `/profile` | multipart `files`: `.docx` and/or a `.zip` | the profile JSON |
| POST | `/compose` | `{profile, intent, type, to?, polish, question?}` | `{draft, match}` |
| POST | `/feedback` | `{text}` | rubric scoring of a draft |
| GET | `/profiles` | — | summaries of your saved profiles |
| GET | `/profiles/latest` | — | the most recent one, in full |
| GET | `/profiles/{id}` | — | one saved profile |
| DELETE | `/profiles/{id}` | — | forget that one |
| DELETE | `/profiles` | — | forget all of them, and the history |
| GET | `/snapshots` | — | your profiles over time |
| GET | `/health` | — | `{ok, billing, license_email, rate_limits, origins}` |

Subscriptions add `/billing/*` — see [BILLING.md](BILLING.md). They stay dormant
until Stripe keys are set, so nothing here changes for a local install: with no
keys, `/compose` and `/feedback` are ungated exactly as before.

## Who a request belongs to

There are no accounts. Every request carries one of two headers, and the server
files your data under whichever it gets:

| Header | Sent by | Used for |
|---|---|---|
| `X-License-Key` | a subscriber | entitlement, and profile ownership |
| `X-Client-Id` | any browser, generated once and kept in localStorage | profile ownership |

Rows are keyed on a **hash** of that token, so a copy of `profiles.db` doesn't
hand over anyone's license key. Call it what it is: a capability token, not
authentication. Whoever holds the token can read the profiles filed under it,
and clearing site data loses them. That's the right trade for a tool nobody had
to sign up for, and the reason nothing beyond writing metrics belongs in here.

A request with neither header still works — it just doesn't get saved.

`/compose` example:

```
curl -X POST http://localhost:8000/compose -H "Content-Type: application/json" -d '{
  "profile": { ... profile.json ... },
  "intent": "ask my manager to switch my Saturday shift to Sunday",
  "type": "email", "to": "Jeff", "polish": "balanced"
}'
```

## How it fits

`/compose` scores its own output with `voice_match` and rewrites once if the
draft drifted from the profile, keeping the rewrite only when it scores better —
so it costs one API call for a good first draft and two for a bad one. The
`match` it returns (`{score, measurable, tells, off}`) is the kept draft's, and
the browser shows it under the message.

It imports the same `llm_segment`, `profile_builder`, and `compose` modules the
CLI uses — one implementation of each behavior, not two. `/profile` splits
prompts from answers with the model when the server has a key and with the
pattern rules when it doesn't; the profile it returns says which in its
`segmentation` field. Each profile is stored under the caller, so a return
visit opens the mirror the engine already measured instead of an empty
dropzone — the front end offers it as a button rather than restoring it
silently, because "start over" has to mean start over.

## Configuration

Everything optional. Unset, the server behaves like a local dev install.

| Variable | Default | Does |
|---|---|---|
| `ANTHROPIC_API_KEY` | — | Compose, Feedback, and LLM segmentation. Without it the Mirror still works |
| `STYLE_ENGINE_ORIGINS` | localhost:8000, :5173 | comma-separated sites allowed to call this API from a browser |
| `STYLE_ENGINE_TRUST_PROXY` | off | believe `X-Forwarded-For` — **on** behind a proxy, **off** otherwise |
| `STYLE_ENGINE_RATE_LIMIT` | on | set `off` to disable every limit |
| `STYLE_ENGINE_LIMIT_COMPOSE` | `40/hour` | per-caller. Same shape for `_FEEDBACK`, `_PROFILE`, `_CHECKOUT` |
| `STYLE_ENGINE_LIMIT_GLOBAL_COMPOSE` | `300/hour` | all callers together, per endpoint |
| `RESEND_API_KEY` | — | emails a subscriber their license key. See [BILLING.md](BILLING.md) |
| `STRIPE_*` | — | subscriptions. See [BILLING.md](BILLING.md) |

`GET /health` reports which of these resolved, so a deploy can be checked
without reading the environment off the host.

### About those limits

Two ceilings: per caller (fair use) and per endpoint across everyone (the one
that protects the card on file). Both slide over the configured window, both
return `429` with a `Retry-After`, and the message says which one you hit.

They're counted in memory, so they're **per worker process** — four uvicorn
workers means four times the ceiling. Fine at this size; the fix at scale is a
shared counter in Redis and nothing else changes.

The order matters: entitlement is checked first, so a rate limit is something a
paying user can hit and a stranger never reaches.

## Before hosting it anywhere shared

- **Set `STYLE_ENGINE_ORIGINS`** to your own site. The default is localhost, so
  an unconfigured deploy refuses browser calls from anywhere real — deliberately
  the failure mode that costs nothing.
- **Set `STYLE_ENGINE_TRUST_PROXY=1`** if you're behind Fly, Render, or
  Cloudflare. Without it every visitor looks like the proxy and shares one rate
  limit. With it *off a proxy*, anyone can reset their own limit by inventing
  the header. It has to match your deployment.
- The Claude key lives in the server's environment, never in the browser. Keep
  it that way; don't ship the key to the client.
- Back up `billing.db` (who paid) and `profiles.db` (their work).
- Nothing here is authenticated. Anyone with a client id can read the profiles
  under it, which is fine for writing metrics and not fine for anything else.

Uploaded documents are deleted as soon as the numbers are computed — only the
profile is kept, never the writing it came from.
