# Subscriptions

Stripe Checkout for the paid tier. Off until you configure it: with no
`STRIPE_API_KEY` set, `billing.enabled()` is false, every gate opens, and the
app behaves exactly as it did before any of this existed. You can ship the code
now and start charging later by setting three environment variables.

## Before anything else: whose account this is

Stripe requires the account holder to be 18+. You're 15, so the Stripe account,
the bank details, and the tax identity have to be your parent's — same as the
itch.io and Gumroad situation. That isn't a formality you can work around with a
different platform; every payment processor has the same rule, because the
account holder is the one legally on the hook for refunds and chargebacks.

What that means in practice: your parent creates the Stripe account and owns the
dashboard. You can build, test, and run everything in test mode without them.
Only going live needs them, and it needs them to actually be the one who signs
up — not to hand you their ID.

I can't create the account or enter any of those details for you, and you
shouldn't paste card or bank numbers to me either.

## What's free and what's paid

Two paid tiers, plus a free tier that never expires.

| | Free | Feedback — $4/mo, $32/yr | Pro — $8/mo, $64/yr |
|---|---|---|---|
| Style Mirror | ✓ unlimited, runs in the browser | ✓ | ✓ |
| Profile from a `.docx` / `.zip` upload | ✓ pattern-rule segmentation | ✓ pattern rules | ✓ model-read |
| Draft Feedback (rubric scoring) | — | ✓ | ✓ |
| Compose (drafting in your voice) | — | — | ✓ |

The split follows cost. The Mirror runs on the visitor's own machine and costs
nothing to serve, so it stays free forever — it's also the thing people
screenshot, which is what brings the next person. Everything gated spends Claude
tokens per use: Feedback is one call per draft, Compose is up to two, and a
model-read profile is one call per document in an upload. That ordering is why
the tiers sit where they do.

### How tiers are enforced

`billing.TIERS` ranks them and `billing.FEATURE_TIER` says which rank each
feature needs. A gate is one line — `require_feature(key, "Compose")` — and
adding a tier later means adding a row, not editing every endpoint. An unknown
feature name resolves to the *highest* tier, so a typo locks a feature rather
than giving it away.

The 402 says which tier would cover the feature and which one the caller is
already on, so the page can show "upgrade" to a Feedback subscriber and
"subscribe" to a stranger, and point at the right column either way.

One gap worth knowing: `checkout.session.completed` proves someone paid but
doesn't say for what — the event naming the price arrives a second or two
later. In that window a new subscriber gets the *cheapest* paid tier. A Pro
buyer waits a moment for Compose, where guessing Pro would hand every Feedback
buyer something they didn't pay for whenever the second event was slow.

## What's already done

In the **sandbox** account (`acct_1T9RLpH1QcVGNNwl`, test mode only, no real
money): two products exist — "Style Engine Pro" at **$8/month** and **$64/year**,
and "Style Engine Feedback" at **$4/month** and **$32/year**. Their price ids
are in `backend/.env`, which is gitignored. Steps 2 and 4 below are therefore
done for testing. Everything else, and the whole of step 1, still has to happen
on a real account that your parent owns.

Prices are read from Stripe at runtime and cached for ten minutes, so changing
one in the Dashboard changes what the pricing panel says with no deploy. Nothing
in the code or the page hardcodes a number.

The webhook has been tested with locally signed events (`tests/test_billing_flow.py`)
but **not** with events from Stripe itself, which needs the CLI in step 5.

## Setup

1. **Your parent creates the Stripe account** and turns on test mode.
2. **Create one Product per plan.** Here that's a single "Style Engine Pro"
   product with two prices — monthly and yearly. Two prices on one product is
   right for billing variants of the same plan; two *different tiers* would need
   two products, or every invoice line would read the same name.
3. **Make a restricted key** (`rk_`), not a secret key (`sk_`). This server only
   needs: Checkout Sessions write, Subscriptions read, Customers read, Billing
   Portal write. A restricted key that leaks can't do much; a secret key can do
   everything.
4. **Set the environment.** Put these in `backend/.env` (gitignored; copy
   `backend/.env.example` to start) or export them in your shell — the server
   reads the file at startup, and anything already in the shell wins over it:

```
STRIPE_API_KEY=rk_test_...
STRIPE_PRICE_PRO_MONTHLY=price_...
STRIPE_PRICE_PRO_YEARLY=price_...
STRIPE_WEBHOOK_SECRET=whsec_...
```

```
pip install stripe
```

**Pin the SDK's behaviour in your head:** in stripe-python 15, the objects the
SDK returns are no longer dicts, so `event.get(...)` raises `AttributeError`
instead of returning a value. `billing._plain()` converts them at the boundary
and everything downstream is ordinary dict code. Unconverted, this fails in the
worst possible way — every webhook 500s, Stripe retries forever, and people who
paid never get a license, all while checkout looks like it worked.

5. **Forward webhooks while testing:**

```
stripe listen --forward-to localhost:8000/billing/webhook
```

That prints the `whsec_...` to use above. Then pay with test card
`4242 4242 4242 4242`, any future expiry, any CVC.

## How access actually works

There are no passwords and no user table. A subscription issues a **license
key** (`se_...`), the browser stores it and sends it as an `X-License-Key`
header, and the server checks it against SQLite (`backend/billing.db`).

Because the key *is* the account, the subscriber gets a copy by email — see
[Emailing the key](#emailing-the-key) below. Without that, closing the success
page loses them the thing they just paid for.

Access is granted by **webhook**, not by the browser coming back from Checkout —
a visitor returning to a success URL proves nothing, since anyone can visit that
URL. Stripe telling the server the subscription is live is the proof. The
success page can hand over a key only because `/billing/claim` re-fetches that
session from Stripe before honouring it, which also covers the few seconds
before the webhook lands.

Cancellations arrive the same way and flip the license inactive. If the server
was offline when a cancellation fired, a license whose paid period ended over a
day ago stops working anyway, so a missed webhook can't grant a free forever.

| Endpoint | Does |
|---|---|
| `GET /billing/config` | whether billing is on, and which plans exist |
| `POST /billing/checkout` | starts a subscription, returns a Stripe URL |
| `POST /billing/claim` | exchanges a completed session for the license key |
| `GET /billing/status` | what a license key is worth right now |
| `POST /billing/portal` | Stripe's page for card changes, plan changes, cancelling |
| `POST /billing/webhook` | Stripe's events — the only thing that grants access |

## Emailing the key

Off unless configured, same as everything else. With no `RESEND_API_KEY` the
send is skipped and the success page is the only delivery — which is how it
worked before, and is survivable while you have three subscribers.

```
set RESEND_API_KEY=re_...
set STYLE_ENGINE_FROM_EMAIL=Style Engine <keys@yourdomain.com>
set STYLE_ENGINE_APP_URL=https://yourdomain.com
```

**The `from` domain must be verified in Resend.** The default
`onboarding@resend.dev` only delivers to your own Resend account address —
useful for checking the plumbing, useless for customers. Verifying a domain
means adding DNS records, so do it before launch day, not on it.

How it's wired:

- `checkout.session.completed` is the only Stripe event carrying the buyer's
  email address, so that's where the send is triggered. `/billing/claim` also
  triggers it, covering the case where the success page beats the webhook.
- The send happens **after** the webhook has already answered Stripe. A handler
  that waits on an email provider is a handler that times out and gets replayed.
- Two things stop a duplicate: an `email_sent_at` stamp on the license row, and
  a Resend idempotency key derived from the subscription id. Whichever path
  runs second sends nothing.
- `email_sent_at` is written only on success, so a Resend outage costs a retry
  on the next event rather than a subscriber who never gets their key.
- A database created before this existed is migrated automatically — an
  existing subscriber gets their key on the next event that carries their
  address.

Nothing about this can fail the payment. If the email doesn't go out, the
license is still valid and still shown on the success page.

## Rate limits

`/billing/checkout` is limited like the rest (see the backend README) so nobody
can spin up Checkout Sessions in a loop. The paid endpoints are limited per
license *and* globally, which is what stops one subscriber — or one leaked
key — from spending an unbounded amount of your Claude budget in an afternoon.

## Before going live

- **Tax is not enabled**, on purpose. Turning on `automatic_tax` without an
  active tax registration makes Stripe collect nothing while the dashboard looks
  like tax is handled — the most common Stripe Tax mistake. Read
  [Collect taxes for recurring payments](https://docs.stripe.com/billing/taxes/collect-taxes.md)
  and register where you need to *before* switching it on.
- Swap the test key for a live restricted key, and register the webhook endpoint
  on your real domain in the Dashboard.
- Set `STYLE_ENGINE_ORIGINS` to your own site. CORS defaults to localhost, and
  the checkout/portal return URLs are checked against that same list so they
  can't be pointed at someone else's page.
- Verify a sending domain in Resend, or the license emails won't reach anyone.
- `billing.db` is the record of who paid, and `profiles.db` is their work. Back
  up both.
- Send a real test payment end to end in test mode: pay with `4242…`, confirm
  the webhook lands, the license appears in `billing.db`, the email arrives, and
  the key unlocks Compose. Then cancel from the portal and confirm access stops.
