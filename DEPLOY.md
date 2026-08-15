# Putting the backend somewhere public

The static half is already public and free: GitHub Pages serves the landing
page, the app and the shop pages out of `style-engine-site`. What needs a
server is everything that has to remember something or spend a key — the
waiting list, accounts, the in-app Store, the back room, developer mode, and
the model calls behind Compose, Draft Feedback and Test Prep.

**Netlify cannot do this half.** Its functions run TypeScript, JavaScript and
Go — not Python — and serverless has no long-lived process or persistent disk
anyway, which is what four SQLite files need. Netlify is a fine home for the
static folder, but that part is already handled.

## First: you can sell without any of this

A server is for *automatic*. Money does not need one. `/pricing/` will print
pay-by-hand instructions the moment `store.json` carries a `pay` block and a
product reads `status: "manual"` — someone sends the money, you run
`backend/issue_key.py`, they get a key. No processor, no deploy, no $7 a month.
The one requirement is that the handle belongs to an adult, because every
payment app is 18+ and business payments through a personal account are against
their terms even for grown-ups (a Venmo **business profile** is the compliant
version, and it is free to create).

Do that first. Come back here when the volume makes issuing keys by hand
annoying — that is a good problem and it is the correct trigger for this page.

## Before you start

An adult has to own the hosting account. Same reason Stripe needs one, and the
disk below costs money, so a card is involved.

## Render, in order

1. ~~Get this repo onto GitHub.~~ **Done 2026-08-13** —
   `github.com/lpbrochu03-cmd/style-engine-source`, which is what Render's
   Blueprint step wants. (`lpbrochu03-cmd/style-engine` is the *website* repo;
   its name is the URL printed on the posters. Don't aim Render at it.)

2. **render.com → New → Blueprint → pick the repo.** `render.yaml` in this
   folder describes the whole service, so there is no form to fill in from
   memory.

3. **Give it the four secrets** when it asks. They are marked `sync: false`, so
   Render prompts rather than reading them from git:

   | Variable | Where it comes from |
   |---|---|
   | `ANTHROPIC_API_KEY` | the same key that is in `backend/.env` — rotate both together |
   | `STYLE_ENGINE_OWNER_KEY` | `OWNER-KEY.txt` — this is what opens developer mode |
   | `STRIPE_API_KEY` | leave blank until an adult's Stripe account exists |
   | `RESEND_API_KEY` | leave blank until a sending domain is verified |
   | `STYLE_ENGINE_FROM_EMAIL` | leave blank, and fill it in the same day as the key above |

   Leaving the last two blank is not a half-finished state. Billing stays off
   and `STYLE_ENGINE_WAITLIST=1` answers in its place, which is what you want
   until somebody can legally take money.

4. **Wait for `/health`.** Render pings it. `{"ok": true}` with `model: true`
   means the key arrived; `billing: false` is correct for now, and
   `email.state` should read `"off"` until Resend is set up. Once it is, that
   field is where a silently broken mailer shows up: `"failing"` with the
   reason in `email.error`, rather than nothing at all.

5. **Point the site at it and rebuild the app:**

   ```
   cd style-engine
   python build_share.py ..\style-engine-site\app --api https://style-engine.onrender.com
   cd ..\style-engine-site
   git add app/index.html && git commit -m "Point the app at the backend" && git push
   ```

   Build straight into the site's `app` folder — there is no `docs` step any
   more, and the copy that used to sit between the two is how the live app
   ended up older than the source it was built from.

   Now the shared page has a waiting list, a Store tab and the back room.

## The two settings that bite

**`STYLE_ENGINE_ORIGINS` must be the exact origin of the site**, with no
trailing slash: `https://lpbrochu03-cmd.github.io`. Get it wrong and the
browser blocks every call before it leaves the page, and nothing in the server
logs will mention it, because the request never arrives.

**`STYLE_ENGINE_TRUST_PROXY=1` is set because Render is a proxy.** Without it
every visitor arrives wearing the proxy's address, so they share one rate-limit
bucket and one busy person locks out everybody. It is in `render.yaml` already.
Do not copy that setting to a server that is *not* behind a proxy — there it
lets anyone reset their own limit by inventing a header.

**Never let the server run without these set.** Read the banner after every
deploy — it prints one of three lines, and only the first two are safe:

| What it prints | What it means |
|---|---|
| `billing: on` | Stripe is live and the walls are selling |
| `billing: waitlist` | shut, asking for an email — **this is the correct one for now** |
| `billing: OFF - EVERY PAID FEATURE IS OPEN TO ANYONE` | every model call is free to the world and billed to your Anthropic key |

The third one means `STYLE_ENGINE_WAITLIST` did not arrive. `render.yaml` sets
it, so it should not happen — but it is the one failure that costs money
silently, which is why it shouts.

Under either of the first two, a second line reports `owner unlock:`. If it says
`off`, `STYLE_ENGINE_OWNER_KEY` was mistyped into Render's form and you are
locked out of your own paid features.

## Why the plan is not `free`

Free instances sleep after inactivity and, more importantly, have no disk. The
databases would be wiped on every restart: sign-in links, licenses, promo
redemptions and the waiting list, all gone, silently. `render.yaml` asks for a
1GB disk mounted at `/var/data` and points `STYLE_ENGINE_DATA_DIR` at it.

## Still missing before real money

- A Stripe account owned by an adult, with a legal name, DOB, tax ID and bank
  account. The business-website field wants the GitHub Pages URL — it rejects a
  `buy.stripe.com` link.
- The Stripe CLI (`stripe listen`) for one honest end-to-end webhook test.
- A Resend verified sending domain, after which
  `STYLE_ENGINE_DEV_LINKS` comes out of the environment.

Until then money arriving any other way is granted by hand with
`backend/issue_key.py`.
