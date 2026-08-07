"""Voice Composer — draft a message in your own writing voice.

This is a personal writing assistant: it helps you write YOUR OWN
communications — emails, texts, job applications, captions, bios — in the voice
the Style Engine measured from your past writing. It is not for schoolwork; it
composes the things you send as yourself.

    python compose.py "ask my manager to switch my Saturday shift to Sunday" --type email --to Jeff
    python compose.py "reply saying I'm interested and free Thursday" --type text
    python compose.py "why I want to work here, ~100 words" --type application --polish formal

Needs a Claude API key. Set ANTHROPIC_API_KEY, or run `ant auth login`.
Reads the profile written by ingest.py / export_profile.py.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import voice_match

DEFAULT_PROFILE = Path(__file__).parent / "profile.json"

# What each message type is, phrased for the model.
TYPES = {
    "email": "an email",
    "text": "a text message",
    "dm": "a direct message",
    "reply": "a reply",
    "caption": "a social media caption",
    "bio": "a short bio",
    "application": "a job / application answer",
    "cover-letter": "a cover letter",
    "note": "a short note",
    "question": "a reply that answers a question someone asked you",
}

POLISH = {
    "casual": "Keep it casual and relaxed, the way you'd write to a friend.",
    "balanced": "Keep it natural — friendly but put-together.",
    "formal": "Keep it polished and professional, but still recognizably you.",
}


# A recurring phrase is only the writer's habit if it came from the writer. The
# rule-based segmenter leaks some teacher prompt text, and those leaks are
# second-person instructions ("your body", "you can") or citation scaffolding
# ("based on") — feeding them back as "phrases that sound like you" teaches the
# worksheet's voice instead of the student's.
PROMPT_SHAPED = re.compile(
    r"^(you|your|based on|according to|the following|in the|should|must"
    r"|explain|describe|list|complete|write)\b",
    re.I,
)


def own_phrases(p: dict, limit: int = 5) -> list[str]:
    """Recurring phrases, minus the ones that are really a teacher's prompt.

    Tolerant of a row without a phrase: this list arrives over HTTP from a page
    that may have computed it in the browser, and one malformed entry should
    cost that entry, not the whole draft.
    """
    phrases = []
    for t in p.get("tics") or []:
        phrase = t.get("phrase") if isinstance(t, dict) else t
        if phrase and not PROMPT_SHAPED.match(phrase):
            phrases.append(phrase)
    return phrases[:limit]


def num(p: dict, key: str, default: float = 0.0) -> float:
    """A measurement, or the default when there isn't one.

    `p.get(key, 0)` is not enough: the browser sends the key with a null when a
    metric couldn't be computed — `verdict_first_rate` is null for pasted prose,
    because there are no prompts to measure answer openings against. Comparing
    that null to a number is a 500 on the endpoint, which is what a profile
    measured in the page used to do to Compose.
    """
    value = p.get(key)
    return default if value is None else value


def describe_voice(p: dict) -> str:
    """Turn the measured profile into plain-language voice instructions.

    Concrete over vague: a target number the model can aim at beats an adjective
    it has to interpret, and voice_match.py scores the result against the same
    numbers, so instruction and check agree.

    Every field here is optional. A profile computed in the browser carries
    fewer of them than one built by the Python engine, and the difference has to
    be fewer instructions, never an error.
    """
    lines = []

    mean = p.get("mean_sentence")
    if mean is not None:
        line = f"- Sentences average about {mean} words"
        # The typical band, not the extremes. Quoting the outliers ("1 to 56")
        # reads as licence to write a 56-word sentence in a three-line text.
        spread = p.get("stdev_sentence")
        if spread:
            low, high = max(1, round(mean - spread)), round(mean + spread)
            line += f", with most between {low} and {high}"
        line += ". " + (
            "Write short and direct; don't pad." if mean < 14
            else "Give them room, but don't ramble."
        )
        lines.append(line)

    if num(p, "verdict_first_rate") >= 15:
        lines.append(
            "- You state your point or answer first, then explain it. "
            "Lead with the ask or the conclusion."
        )

    # Rhythm — the biggest tell of human vs. uniform machine writing, and the
    # thing a model flattens by default, so it gets an explicit instruction
    # either way rather than only when the writer is unusually varied.
    b = p.get("burstiness")
    if b is not None:
        if b >= 0.5:
            lines.append(
                "- Your sentence lengths swing a lot. Put a very short sentence "
                "next to a long one. Never write three sentences of similar "
                "length in a row — that flat rhythm is what makes writing sound "
                "machine-made."
            )
        else:
            lines.append("- Your sentence lengths stay fairly even.")

    mwl = p.get("mean_word_length")
    if mwl is not None:
        if mwl < 4.9:
            lines.append(
                f"- Short, plain, everyday words — about {mwl} letters on average. "
                "Don't reach for fancy or formal vocabulary."
            )
        elif mwl >= 5.3:
            lines.append(f"- Longer, more precise words — about {mwl} letters on average.")

    # An absent mark means the writer effectively never uses it: build_profile
    # drops anything under 0.4 per 1,000 words. Defaulting a missing key to
    # "unknown" skipped this instruction for exactly the writers it describes.
    punct = p.get("punctuation") or {}
    never = [
        label
        for mark, label in (("semicolon", "semicolons"), ("exclamation", "exclamation points"), ("dash", "em dashes"))
        if num(punct, mark) < 1.0
    ]
    if never:
        lines.append(f"- You almost never use {', '.join(never)}. Don't add them.")
    if punct.get("comma"):
        lines.append(f"- You use about {punct['comma']} commas per 1,000 words.")

    phrases = own_phrases(p)
    if phrases:
        joined = ", ".join(f'"{ph}"' for ph in phrases)
        lines.append(
            f"- Phrases that sound like you (use where they fit naturally): {joined}."
        )

    # Showing beats describing. Real sentences carry rhythm, diction and habits
    # that no list of numbers transmits.
    samples = p.get("samples") or []
    if samples:
        shown = "\n".join(f"    {s}" for s in samples[:8])
        lines.append(
            "- Sentences this person actually wrote. Match this sound — the "
            "rhythm, the plainness, how they get to the point — not the topics. "
            "These are raw samples: copy the voice, never the typos or slips in "
            f"them. What you write goes out spelled correctly:\n{shown}"
        )

    return "\n".join(lines) if lines else "- (No strong patterns measured yet.)"


# Common tells that give away machine-written text. Avoiding them makes a
# personal message read as natural and human — this is about quality, not about
# defeating any detector (there is nothing to defeat on your own emails/texts).
ANTI_TELLS = (
    "Sound like a real person, not like AI. Avoid the patterns that give away "
    "machine-written text:\n"
    '- No stock openers: not "I hope this email finds you well," "I wanted to '
    'reach out," "I\'m reaching out," or "I hope you\'re doing well."\n'
    '- No robotic connectors: not "Moreover," "Furthermore," "Additionally," '
    '"In conclusion," or "That being said." Join ideas the way people actually talk.\n'
    '- No corporate filler: not "circle back," "touch base," "leverage," "at your '
    'earliest convenience," or "please don\'t hesitate to."\n'
    '- No showy words nobody uses in a real message: "delve," "testament," '
    '"underscore," "tapestry," "navigate the landscape," "it\'s worth noting."\n'
    "- Skip ceremonial politeness padding and neat three-part lists. Get to the point.\n"
    "- Follow the punctuation habits in the profile above; don't sprinkle em dashes "
    "everywhere."
)


def build_system_prompt(voice: str) -> str:
    return (
        "You are a writing assistant that drafts messages in one specific "
        "person's own voice, for their own personal communications — emails, "
        "texts, job and application answers, captions, bios. You are not writing "
        "schoolwork or anything submitted for a grade; you are helping this "
        "person write the things they send as themselves.\n\n"
        "Here is how this person writes, measured from their own past writing:\n"
        f"{voice}\n\n"
        f"{ANTI_TELLS}\n\n"
        "Write the way they write. When in doubt, write it plainer and more "
        "direct — that reads as human. Return only the message itself — no "
        "preamble, no explanation, no options."
    )


def build_revision_prompt(draft: str, feedback: str) -> str:
    """Second pass. The draft is measured against the profile and told exactly
    which way it drifted, which beats asking for a vaguely better attempt."""
    return (
        "That draft doesn't match this person's measured voice yet. Here is what "
        f"is off:\n\n{feedback}\n\n"
        "Rewrite it fixing those, keeping the same meaning, facts and intent. "
        "Change nothing about what it says — only how it's written. Return only "
        "the rewritten message.\n\n"
        f"The draft:\n{draft}"
    )


def build_user_prompt(args) -> str:
    polish = POLISH.get(args.polish, POLISH["balanced"])

    # "question" mode: someone asked you something, and you give the gist of your
    # own answer. The engine writes YOUR reply in your voice — it uses only what
    # you supply. It does not look anything up or invent an answer, so the
    # knowing stays yours; this is not for answering assignments.
    if args.type == "question":
        asked = args.question or "(the message/question I'm replying to)"
        to = f" to {args.to}" if args.to else ""
        return (
            f"Write my reply{to} to this question I was asked:\n{asked}\n\n"
            "Use ONLY the answer I give below as the substance. Do not look "
            "anything up, add facts I didn't give, or make up an answer — if my "
            "notes are thin, keep the reply short rather than inventing. Just put "
            f"my answer in my voice. {polish}\n\n"
            f"My answer / the gist of what I want to say back:\n{args.intent}"
        )

    kind = TYPES.get(args.type, "a message")
    to = f" to {args.to}" if args.to else ""
    return (
        f"Write {kind}{to}. {polish}\n\n"
        f"Here is what I want to say:\n{args.intent}"
    )


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Draft a message in your own voice.")
    parser.add_argument("intent", help="what you want to say, in plain words")
    parser.add_argument("--type", default="message", choices=list(TYPES) + ["message"])
    parser.add_argument("--to", help="who it's for (optional)")
    parser.add_argument("--question", help="the question you're answering (for --type question)")
    parser.add_argument("--polish", default="balanced", choices=list(POLISH))
    parser.add_argument("--profile", type=Path, default=DEFAULT_PROFILE)
    parser.add_argument(
        "--no-check", action="store_true",
        help="skip the voice-match check and its one revision pass (one API call instead of two)",
    )
    args = parser.parse_args(argv[1:])

    if not args.profile.exists():
        print(f"No profile at {args.profile}. Run ingest.py first to build one.",
              file=sys.stderr)
        return 1
    profile = json.loads(args.profile.read_text(encoding="utf-8"))

    try:
        import anthropic
    except ModuleNotFoundError:
        print("The Anthropic SDK isn't installed. Run:  pip install anthropic",
              file=sys.stderr)
        return 1

    try:
        client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY or an `ant` login
    except Exception as exc:
        print(f"Couldn't start the Claude client: {exc}\n"
              "Set ANTHROPIC_API_KEY or run `ant auth login`.", file=sys.stderr)
        return 1

    system = build_system_prompt(describe_voice(profile))
    user = build_user_prompt(args)

    # Opus 5 thinks by default; a short draft doesn't need much, so keep effort
    # low and leave max_tokens headroom for thinking + the message.
    def ask(messages) -> str | None:
        try:
            response = client.messages.create(
                model="claude-opus-5",
                max_tokens=4096,
                output_config={"effort": "low"},
                system=system,
                messages=messages,
            )
        except anthropic.APIStatusError as exc:
            print(f"Claude API error ({exc.status_code}): {exc.message}", file=sys.stderr)
            return None
        except anthropic.APIConnectionError:
            print("Couldn't reach the Claude API — check your connection.", file=sys.stderr)
            return None
        if response.stop_reason == "refusal":
            print("The model declined this request.", file=sys.stderr)
            return None
        return "".join(b.text for b in response.content if b.type == "text").strip()

    draft = ask([{"role": "user", "content": user}])
    if draft is None:
        return 1

    match = None
    if not args.no_check:
        match = voice_match.score(draft, profile)
        # One revision, not a loop: the second pass is where nearly all the gain
        # is, and a third mostly trades the person's voice for the metric's.
        if match.needs_revision:
            revised = ask([
                {"role": "user", "content": user},
                {"role": "assistant", "content": draft},
                {"role": "user", "content": build_revision_prompt(draft, match.feedback())},
            ])
            if revised:
                rescored = voice_match.score(revised, profile)
                # Keep the revision only if it actually scored better — the
                # check exists to improve the draft, not to guarantee a rewrite.
                if rescored.score >= match.score:
                    draft, match = revised, rescored

    print("-" * 60)
    print(draft)
    print("-" * 60)
    print(f"(in your voice • {args.polish} • {args.type})")
    if match is not None:
        print(f"Voice match: {match.summary()}")
        if match.tells:
            print(f"Machine tells still present: {', '.join(match.tells)}")
    print("Not what you meant? Re-run with a clearer intent or a different --polish.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
