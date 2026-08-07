# Style Engine — demo

Reads a corpus of your own schoolwork and reports the patterns it finds in your
writing. Nothing is generated; nothing is submitted anywhere.

## Sending it to someone

```
python build_share.py            # writes share/index.html
python build_share.py docs       # for GitHub Pages, which serves root or docs/
```

One file, no server, no keys, no dependencies — drop the folder on any static
host. The Mirror computes in the browser and Draft Feedback falls back to its
in-browser scoring, so the shared page works with nothing behind it.

It drops Test Prep and Compose, which both need a server holding a Claude API
key. The Mirror, Draft Feedback and Assignments all run in the browser, so the
shared build is exactly the parts that work with nothing behind them.

## Front door — works on anyone's export, no account

```
pip install python-docx wordfreq
python ingest.py <folder-or-zip>        # then open dashboard.html
```

Point it at a folder of `.docx` files or a Google Takeout / Drive-download zip.
It figures out whose work it is, builds the profile, and writes `profile.json`.

```
python ingest.py ~/Downloads/Takeout.zip
python ingest.py ./my-essays --name "Ada Lovelace"   # if auto-detect guesses wrong
python ingest.py ./my-essays --no-llm                # rules only, no API calls
```

Separating your answers from the teacher's prompts is done by the model when
`ANTHROPIC_API_KEY` is set (`pip install anthropic`) and by pattern rules when
it isn't — the run prints which one it used, and the profile records it. The
model's answers are cached in `.segment_cache.json`, keyed by document content,
so re-running the same export costs nothing.

Extraction is mechanical, so the default model is `claude-sonnet-5` — a whole
export is one cheap call per document. `set STYLE_ENGINE_SEGMENT_MODEL=claude-opus-5`
for a corpus messy enough to need it; changing it invalidates the cache.

**Why a local drop instead of "connect your Google account":** school Google
accounts (Workspace for Education) block third-party API access at the district
level, and that block is by design — it hits every student, not just one, and
there is no legitimate way around it. So the front door never touches an
account. The student exports their own work the normal way (File → Download, or
[Google Takeout](https://takeout.google.com)) and drops it in. This needs no
admin approval and works for any student in any district on day one.

The two account-based paths a real edtech product would add later — OAuth app
verification plus per-district allowlisting, or a personal-account connection —
are noted in *Next*, but neither is needed to use this.

### How it decides whose writing it is

Classroom prepends the student's name to every submission (`Ada Lovelace -
Essay.docx`). When one name dominates the export, `ingest.py` filters to it and
drops classmates' shared files. When no name dominates — a personal Takeout,
already single-author — it uses every document. A wrong `--name` falls back to
using everything rather than failing.

## Running the whole app locally

```
cd backend
uvicorn app:app --port 8000        # then open http://localhost:8000
```

The server prints what it can and can't do as it boots, and `/health` says the
same thing in JSON. Three settings decide it, all read from `backend/.env`:

| Setting | What it turns on |
| --- | --- |
| `ANTHROPIC_API_KEY` | Compose and the model-graded Draft Feedback. Without it both answer 503 and say so; the Mirror is unaffected. |
| `STYLE_ENGINE_OWNER_KEY` | A key that opens every paid feature without Stripe. Paste it into the app at any paywall → *Already subscribed?* → **Use key**. Must be 16+ characters; a shorter one is ignored, not trusted. |
| `STYLE_ENGINE_ENV_FILE` | Which env file to read. Set it empty to read none — that's how the tests keep a real key off the network. |
| `RESEND_API_KEY` | Sign-in links and license emails. Without a verified sending domain, set `STYLE_ENGINE_DEV_LINKS=1` and the link comes back in the response instead. |

## Accounts

Signing in is optional. Without it, work is filed under a random id the browser
keeps — which is fine until you clear site data or pick up your phone. An
account fixes that and nothing else.

There are no passwords. You get a one-time link by email, it lasts 20 minutes,
and clicking it starts a 30-day session. Both tokens are stored only as SHA-256
hashes, so a copy of `accounts.db` can't be replayed as a login. Signing in on a
browser that already has profiles moves them onto the account rather than
appearing to lose them. `DELETE /account` removes the account and everything
filed under it.

The only thing kept is an email address, when the account was made, and when it
was last used.

## Taking money without Stripe

```
python backend/issue_key.py alex@example.com --plan pro_monthly --days 30
python backend/issue_key.py --list
python backend/issue_key.py --revoke se_xxxx
```

The app never asks how you were paid — access is a license key, and Stripe's
webhook and this script write the same table. So cash, a bank transfer, or a
parent-owned account all work: collect the money, run one command, send the key.
No processor, no fees, nothing to integrate.

What you give up is renewal. A manual key has no subscription behind it and
expires on the day you set, so extending it is you running the command again.
That's the right trade for the first few customers and the wrong one for the
hundredth.

**Why the owner key exists:** the day you configure Stripe is the day your own
install starts answering 402 to *you*. It's also how a reviewer or a parent gets
a working demo without a card.

**Order of the gates:** a model-backed endpoint checks that the server can run
the feature *before* it checks that you've paid. A server with no Claude key
says "this isn't set up" to everyone rather than quoting a price for something
that would have failed after the payment.

## Text demo (the validated corpus)

```
python demo.py [corpus_dir]
```

`corpus_dir` is a folder of `.docx` files exported from Google Drive. Defaults
to the extracted Drive dump in the session scratchpad. Unlike the front door,
this applies that corpus's specific exclusions (group work, personal reflections), so
it reproduces the exact numbers behind the dashboard.

## How it works

**`segment.py`** — Classroom worksheets interleave the teacher's questions with
the student's answers in one document, so raw extraction gives you a profile of
your teacher's writing as much as your own.

Formatting can't separate them: bold, italic, colour and font are inconsistent
across files, and in `Drug Opinions.docx` the colour coding is actually
inverted. So classification is by shape — interrogatives, imperative openings,
form scaffolding (`Name:___`), fill-in rules, URLs, and lines that open in
second person without any first person.

Two exclusion sets are applied. Group work is dropped because mixed authorship
corrupts a profile worse than leftover prompts do. Personal reflections
(self-concept questionnaire, letter to future self) are dropped by default —
they're the student's writing but they're self-disclosure, and the real app
should make this a user-facing toggle rather than a constant.

**`features.py`** — interpretable metrics only. Every number is one you can
show a writer and defend in a sentence:

- Sentence rhythm: mean, median, spread, and burstiness (how much consecutive
  sentences differ, scaled by average length)
- MTLD for lexical diversity — length-independent, unlike type-token ratio
- Punctuation rates per 1,000 words
- Answer openers, counted only where a response directly follows a prompt
- Recurring phrases by *document* frequency, not raw count — a phrase repeated
  within one document is that document's subject; across five it's a habit
- Error signature, split into transcription slips (doubled keystrokes, case
  stutters, lowercase sentence starts) and vocabulary gaps

The split on errors is the point. A doubled keystroke means the hands outran
the writer; an unrecognised word may mean they don't know it. Different
diagnosis, different advice, and a spellchecker collapses both into one.

**`ingest.py`** — the front door. Unzips a Takeout/Drive archive if needed
(rejecting path-traversal entries and archives over 500MB), gathers every
`.docx`, auto-detects the author, and writes `profile.json`.

**`llm_segment.py`** — the same split done by the model, one call per document,
which is what clears the last of the prompt leakage. `segment_best()` is the
entry point everything uses: model when credentials resolve, rules when they
don't, and per-document fallback in between, so one unreadable worksheet costs
that worksheet rather than the whole run. It never claims a method that didn't
run — a corpus the model never successfully touched reports as `rules`.

**`voice_match.py`** — scores a draft against a profile, so "written in your
voice" is checked rather than claimed. Compose drafts, scores, and if the draft
drifted, rewrites it once against the specific drift ("sentences run long — 15
words vs your 11.7") instead of asking vaguely for something better. The
revision is kept only if it scores higher.

The tolerances are one-sided on purpose. A message plainer, shorter and less
comma-heavy than your schoolwork is just a text message; one that is fancier,
longer and flatter is generated prose wearing your name. Read the score as *how
far this drifted toward machine writing*, not *how identical this is to you*.
On the corpus behind the demo: the writer's own held-out writing scores 82, a
plain message in their register 93, clean formal prose 48, a stock AI business
email 0.
It also flags the phrases that give generated text away — "I hope this finds you
well", "Moreover", "delve", the "not just X, but Y" swell.

```
python voice_match.py draft.txt        # score any text, no API key needed
```

**`profile_builder.py`** — one function that turns a segmented corpus into the
profile JSON, shared by the front door, the API and the demo export so the
numbers are computed exactly one way. It also picks `samples`: eight of the
writer's own sentences, which is the strongest single input to reproducing how
they sound — describing a voice in numbers only goes so far. Exemplars are drawn
only from lines positioned as answers to a prompt and filtered hard, because a
teacher's sentence quoted back as "this is how you sound" teaches the wrong
voice outright.

**`demo.py`** — renders the profile as plain English.

## Known limitations

- **The no-key path is heuristic.** Without a key, segmentation falls to the
  pattern rules and roughly 5–10% of teacher prompt text survives — visible as
  phrases like `"the following"` and `"your body"` in the recurring-phrases
  output. With a key the model does the split and those leaks go; the rules stay
  so the demo always runs. The two don't give identical numbers, which is why
  every profile carries a `segmentation` field saying which produced it.
- **Typo matching is edit-distance only**, so phonetic collapses like
  `aclolol` → `alcohol` fall through to the unclassified bucket. A real
  spellchecker or a phonetic algorithm (Metaphone) would catch them.
- **No POS metrics.** Adjective density, adverb density and passive-voice rate
  need spaCy and a 50MB model download. Worth adding; nothing above needs it.
- **The corpus is short-answer worksheets, not essays.** The profile describes
  how this writer answers questions in one to three sentences. It does not
  describe how they write essays, because there are none in the corpus.

## Next

- Recency weighting (exponential decay, ~120-day half-life) once samples carry
  timestamps — Drive export loses them, the Classroom API keeps them
- Assignments lives in one browser's localStorage. Moving it to the profile
  store would make it follow a license across devices; nothing else needs to
  change for that.
- Before real money: the Stripe CLI (`stripe listen`) for an end-to-end webhook
  test, a Resend verified sending domain, and a live Stripe account. See
  `backend/BILLING.md` — the account has to belong to an adult.

Done since: the browser app talks to the backend for profiling, Compose, Draft
Feedback and Test Prep; profiles are stored per user and offered back on a
return visit; the server has CORS, rate limits, and license-key email; the
Mirror draws a writing-over-time series once it holds two or more profiles.

**No panel is a mock any more.** Assignments is a checklist you type into, kept
in your own browser — it doesn't reach for a school account, because districts
block that for every student anyway. Test Prep reads the notes or study guide
you were actually given, ranks what's most likely to be tested with the reason
drawn from that material ("the only item the guide labels KNOW THIS"), condenses
it, and writes recall questions. It prepares you to sit a test; it never answers
an assignment you're going to hand in.

### Account-based paths (only if this becomes a real product)

Neither is needed for local use; both are the legitimate ways to add live
Classroom sync later.

- **Personal account:** the Classroom/Drive API works normally on a personal
  Google account, so a student could connect one and copy work into it.
- **District approval:** OAuth app verification (a security assessment, since
  Classroom + Drive are restricted scopes) plus each district admin trusting the
  app's client ID. This is how Quizlet and Kahoot reach schools. Slow and
  gated — not a starting point for a solo build.
