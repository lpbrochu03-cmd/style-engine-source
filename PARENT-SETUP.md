# What I need an adult to do — Style Engine

Luke built a writing tool that people can subscribe to. The software is
finished and working. The one thing a 15-year-old cannot legally do is receive
the money, so I need one adult to own the payment account.

**Time: about 20 minutes, plus a few days of waiting for Stripe to verify.
Cost to open: nothing.**

---

## What you'd actually be agreeing to

You would be the legal owner of a Stripe account — the same service Shopify,
Substack and most small software businesses use to take card payments.

- **Money from subscriptions lands in your bank account.** How it gets to me
  after that is our arrangement, not Stripe's business.
- **You can see everything.** Every payment, every customer, every refund, in a
  dashboard on your phone.
- **You can close it whenever you want**, for any reason, and I can't stop you.
- **You don't touch the code, the website, or the customers.** That's my side.

This is the normal path for anyone under 18 selling software. Stripe requires
it because processors are legally required to verify who receives the money
(anti-money-laundering rules). There's no version of this without an adult, and
the ways people try to get around it end with the account frozen and the money
held.

## What you'll need on hand

- Photo ID (driver's licence or passport)
- A bank account for the money to land in
- Social Security number — Stripe asks for it to verify identity and to issue
  tax forms. Standard for any business account.
- Your address and phone number

## The 20 minutes

1. Go to **stripe.com** → Start now → create the account **in your name**.
2. Fill in the identity and bank details. Business type: **individual / sole
   proprietor** is correct here.
3. Tell me when it's verified. I do the rest — I'll set up the products, the
   prices and the connection to the app. You never see a line of code.

## Money and taxes, plainly

- If the account earns past the IRS reporting threshold, **Stripe issues a
  1099-K in your name**, because it's your account. That means it shows up on
  your taxes, and we should tell whoever does them.
- Realistically this starts at a few dollars a month. It's worth mentioning to
  a tax preparer once, early, so nobody is surprised later.
- **A custodial account in my name is the clean way to pass the money on** —
  Grandpa would know how to set that up, and it keeps the paper trail obvious.

## Two things you should know before saying yes

**1. The app stores other people's data.** Not much — an email address and the
writing statistics of whoever signs up — but it's real, and it belongs to
strangers. So there's a plain-English privacy page saying exactly what's kept
and how to delete it (`PRIVACY.md`, and it's linked from every page that asks
for an address), and a delete-everything button that works.

Worth knowing what *isn't* stored: nobody's actual writing. The measuring runs
in their own browser tab, and on the copy of the page I'd put on the public web
a dropped document never gets uploaded at all. What reaches the server is
numbers and an email address.

**2. It's aimed at students, so age matters.** In the US, collecting personal
information from children under 13 triggers a separate law (COPPA) with real
obligations. The standard answer, which every service does, is to state that
the service is for 13 and over and not knowingly sign up anyone younger. That's
written into the terms (`TERMS.md`) and printed under every box that asks for
an email, and it's there before we take a single payment.

I'd rather you hear both of those from me now than find out later.

---

## What I've already done

- The software is finished and tested — 270 automated tests, all passing.
- Payments are fully built and working in Stripe's **test mode**, so switching
  to live is pasting in keys, not writing code.
- The privacy page and the terms are written, not planned.
- Until there's an account, the app doesn't pretend to sell anything: it asks
  people for their email and tells them it isn't open yet. Nothing quotes a
  price it can't take.
- I can sell to the first few people **without any of this**, by hand. This
  account is what makes it automatic, not what makes it possible.

Ask me to show you the app running. It takes two minutes and it'll make more
sense than this page.
