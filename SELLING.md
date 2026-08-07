# Putting something on the shelf, and getting paid for it

Two separate questions, and they're worth keeping separate because one of them
is finished and one of them isn't:

1. **Listing** a thing — done, takes a minute, no deploy.
2. **Charging** for it — depends entirely on *which kind* of thing, and one of
   the three kinds has no payment path built yet.

---

## 1. Adding something to the store

### Build the thing first

Nothing goes on the shelf before the file exists. `tests/test_store.py` checks
the digital listings against files on disk for exactly this reason: an empty
shelf is honest, a shelf of things that don't exist is the part a buyer
remembers.

### Add a block to `store.json`

That file is the whole catalogue. No database, no admin screen — the stock list
is one file, readable in git.

```json
{
  "id": "focus-timer",
  "code": "SE-08",
  "kind": "digital",
  "status": "soon",
  "name": "Focus Timer",
  "blurb": "One sentence on what it is and who it's for.",
  "detail": "The second thing they'd ask. Optional.",
  "price": 1200,
  "currency": "usd",
  "tags": ["single file", "no install"],
  "shelf": "main"
}
```

| Field | What it does |
| --- | --- |
| `id` | Internal name. Never shown. Don't reuse one. |
| `code` | The stock number on the shelf. **Written down, not counted** — take the next free number and never reuse a retired one. Numbering by position meant moving one product renumbered everything under it. |
| `kind` | `digital` delivers a key or a download. `merch` is made by someone else and links out to them. |
| `status` | `soon` shows the price with no button. `live` is buyable. `hidden` never renders. |
| `shelf` | `main` is the Store tab. `back` is the room you reach by typing `s.store`. |
| `price` | **In cents.** `1200` is $12. Getting this wrong by 100× is the classic. |
| `url` | Where **Buy** goes. Only used when `status` is `live`. |

### Reload the page

That's the whole publishing step. `/store/products` reads the file per request
deliberately, so editing and refreshing is the workflow — no restart, no
deploy, no cache to bust.

---

## 2. Getting paid

Three routes. Pick by what you're selling.

### Route A — Style Engine Pro (the subscription)

**Built, tested end to end in Stripe test mode.** This is the fully automatic
one, and it's the only thing in the app that charges a card today.

```
Someone clicks Subscribe
  → POST /billing/checkout  (server asks Stripe for a session)
  → Stripe's own hosted page   ← card details never touch your server
  → they pay
  → Stripe calls POST /billing/webhook          ← THIS is what grants access
  → a license key (se_…) is minted into billing.db
  → the key is emailed, and shown on the success page
  → the browser stores it and sends it as X-License-Key on every request
```

Two things worth understanding:

- **Access is granted by the webhook, not by the browser coming back.** Anyone
  can visit the success URL; only Stripe can tell your server the money landed.
  The success page can still hand over the key because `/billing/claim`
  re-checks that session with Stripe first.
- **Cancelling arrives the same way,** and a license whose paid period ended
  over a day ago stops working regardless — so a webhook you missed while the
  server was down can't grant someone a free forever.

**What it needs before it takes real money:** a live Stripe account your parent
owns, a live restricted key, the webhook registered on a real domain, and a
verified Resend sending domain so the key actually arrives. See
`backend/BILLING.md`.

### Route B — anything at all, by hand ← **this is the one you're on**

**Works today. No processor, no fees, no account.**

The loop, end to end:

```
Someone finds a thing on the shelf they want
  → clicks "Ask to buy" and leaves an address
  → it lands on the waiting list, tagged with the product

You:  cd backend && python waitlist.py
      2026-08-07  waiting  them@example.com  store:nova-hud  wants NOVA HUD

  → you sort out the money however you like
  → python waitlist.py --invite them@example.com --days 90
      issues the key, emails it, marks them invited
```

For a one-off file like NOVA HUD there's nothing to unlock, so you just email
them the file — the ask is still what tells you who wants it.

`python waitlist.py --export` prints the whole list as CSV.

The app never asks *how* you got paid. Access is a license key, and Stripe's
webhook and this script write the same table:

```
python backend/issue_key.py alex@example.com --plan pro_monthly --days 30
python backend/issue_key.py --list
python backend/issue_key.py --revoke se_xxxx
```

So: someone hands you cash, or sends money to your parent's account, and you
run one command and send them the key. This is the right way to make your first
few sales — it needs nothing set up.

There's also the **promo code** box in the rail on the Store side. Make a code,
give it to someone, they type it in and get a key on the spot:

```
cd backend
python promos.py --create LAUNCH --days 90 --uses 25 --note "first 25 people"
python promos.py                 # what exists, and how many uses are left
python promos.py --off LAUNCH    # stop accepting it
```

Codes are how you hand out access before any money mechanism exists at all —
reviewers, friends, a giveaway, your parent checking it works.

**What you give up on this route:** renewal. A hand-issued key has no
subscription behind it and expires on the day you set. Extending it is you
running the command again. Right trade for the first few customers, wrong one
for the hundredth.

### Route C — one-off digital products (NOVA HUD, the estimator, the dashboard)

**This one is not built, and you should plan around that.**

Today, a `digital` item with `status: "live"` renders a **Buy** button that
links to `url` — it goes somewhere else. There is no in-app checkout for a
one-time purchase: `/billing/checkout` only knows about subscription plans, and
nothing in the app delivers a file.

Two ways forward:

**C1 — link out (no code, needs a parent-owned account).** List it on Gumroad
or itch.io, set `status: "live"` and `url` to that listing. Your store becomes
the shop window; they handle the card and the download. Both require an adult
to own the payout side, same as Stripe.

**C2 — build it here (a real piece of work).** Stripe Checkout does one-time
payments as well as subscriptions, so the shape is: a `/store/checkout`
endpoint that takes a product id, a price id per product in `store.json`, and a
delivery step the webhook triggers — a signed, expiring download link, or a
key, emailed. Say the word and I'll build it.

Until one of those exists, everything on the shelf that isn't the subscription
is a price tag with no till behind it. That's why they all say `soon`.

---

## 3. What "they get it" actually means

Delivery is different per `kind`, and it's worth being precise:

| Kind | What arrives | Built? |
| --- | --- | --- |
| The subscription | A license key, emailed and shown on screen. It unlocks Compose, Draft Feedback and Test Prep. | Yes |
| A hand-issued key or promo code | Same key, same unlock. Emailed if Resend is set, otherwise shown. | Yes |
| Merch | Nothing from you — the print-on-demand service prints and ships it. | Needs a listing URL |
| A one-off digital file | **Nothing yet.** See Route C. | No |

---

## The order to do things in

1. **Now, free:** make a promo code, give it to someone, watch them redeem it
   and get access. That's the whole loop working with no money involved.
2. **First sales:** collect money any way you like, run `issue_key.py`. No
   accounts, no fees, no waiting.
3. **When it's worth automating:** parent opens Stripe, you paste in the keys,
   Route A turns on and subscriptions run themselves.
4. **When you want to sell the one-off files:** either list them elsewhere (C1)
   or build the till (C2).

Nothing here needs to happen in a hurry, and step 1 costs nothing and proves
the machinery works.
