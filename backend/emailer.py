"""Emailing a subscriber their license key.

The license key *is* the account — there's no password to reset and no user
table to look them up in. Until now the only copy a subscriber ever saw was the
one printed on the success page, so closing that tab lost them the thing they
just paid for. This sends it to them.

Dormant unless configured, exactly like billing: with no `RESEND_API_KEY` the
send is skipped, the webhook still succeeds, and the success page is still the
delivery mechanism. Nothing about a local install changes.

    pip install nothing                    # stdlib HTTP, no SDK needed here
    set RESEND_API_KEY=re_...
    set STYLE_ENGINE_FROM_EMAIL=Style Engine <keys@yourdomain.com>
    set STYLE_ENGINE_APP_URL=https://yourdomain.com

The `from` address must be on a domain verified in Resend. The default
`onboarding@resend.dev` only delivers to your own Resend account address — fine
for testing that the plumbing works, useless for real subscribers.

One HTTP call to Resend's REST API rather than the SDK: this is the only email
the server sends, and the whole call is fifteen lines. Add `pip install resend`
when there's a second one.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request

API_URL = "https://api.resend.com/emails"
TIMEOUT = 10


def api_key() -> str | None:
    return os.environ.get("RESEND_API_KEY") or None


def sender() -> str:
    return os.environ.get("STYLE_ENGINE_FROM_EMAIL") or "Style Engine <onboarding@resend.dev>"


def app_url() -> str:
    return (os.environ.get("STYLE_ENGINE_APP_URL") or "http://localhost:8000").rstrip("/")


def enabled() -> bool:
    return bool(api_key())


def _body(key: str, plan: str | None) -> tuple[str, str]:
    """Plain text and HTML of the same message. Both, always — a text part is
    what keeps a key-delivery email out of spam folders and readable in clients
    that don't render HTML."""
    plan_line = f"Plan: {plan}\n" if plan else ""
    url = app_url()

    text = (
        "Here's your Style Engine Pro license key:\n\n"
        f"    {key}\n\n"
        f"{plan_line}"
        "Paste it into the app once and it stays on that device. It's how the "
        "app knows it's you — there's no password, so keep this email.\n\n"
        f"Open the app: {url}\n\n"
        "Compose and Draft Feedback are unlocked. The Style Mirror stays free "
        "for everyone, with or without a key.\n\n"
        "To change your card, switch plans, or cancel, use the "
        "'Manage subscription' button in the app.\n"
    )

    html = f"""\
<div style="font-family:system-ui,-apple-system,Segoe UI,sans-serif;font-size:15px;line-height:1.55;color:#1a1a1a;max-width:520px">
  <p>Here's your <strong>Style Engine Pro</strong> license key:</p>
  <p style="font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:15px;
            background:#f4f4f5;border:1px solid #e4e4e7;border-radius:8px;
            padding:14px 16px;word-break:break-all;user-select:all">{key}</p>
  {f'<p style="color:#52525b">Plan: {plan}</p>' if plan else ''}
  <p>Paste it into the app once and it stays on that device. It's how the app
     knows it's you &mdash; there's no password, so keep this email.</p>
  <p><a href="{url}" style="color:#1d4ed8">Open Style Engine</a></p>
  <p>Compose and Draft Feedback are unlocked. The Style Mirror stays free for
     everyone, with or without a key.</p>
  <p style="color:#52525b;font-size:13px">To change your card, switch plans, or
     cancel, use the &ldquo;Manage subscription&rdquo; button in the app.</p>
</div>"""
    return text, html


def send_license(to: str, key: str, plan: str | None = None, idempotency_id: str | None = None) -> bool:
    """Send one license key. Returns whether it went out.

    Never raises: this runs after a Stripe webhook has already been answered,
    and an email provider having a bad minute must not turn into a retried
    webhook or a failed payment flow.
    """
    if not enabled() or not to or not key:
        return False

    text, html = _body(key, plan)
    payload = json.dumps({
        "from": sender(),
        "to": [to],
        "subject": "Your Style Engine Pro license key",
        "text": text,
        "html": html,
    }).encode("utf-8")

    headers = {
        "Authorization": f"Bearer {api_key()}",
        "Content-Type": "application/json",
    }
    # Keyed on the subscription, so a replayed webhook or a success-page claim
    # racing the webhook can't send the same key twice. Resend honours these for
    # 24 hours, which is far longer than either window.
    if idempotency_id:
        headers["Idempotency-Key"] = f"license-key/{idempotency_id}"[:256]

    for attempt in (1, 2):
        request = urllib.request.Request(API_URL, data=payload, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as resp:
                if 200 <= resp.status < 300:
                    return True
                print(f"[email] Resend returned {resp.status}")
                return False
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            # 4xx other than rate limiting is a configuration problem — an
            # unverified sending domain, usually. Retrying can't fix it.
            if exc.code != 429 and exc.code < 500:
                print(f"[email] Resend rejected the send ({exc.code}): {detail}")
                return False
            print(f"[email] Resend {exc.code}, attempt {attempt}: {detail}")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            print(f"[email] couldn't reach Resend, attempt {attempt}: {exc}")
        if attempt == 1:
            time.sleep(2)
    return False
