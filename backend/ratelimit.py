"""Rate limits for the endpoints that cost money to serve.

Every call to /compose, /feedback, and an LLM-segmented /profile spends Claude
tokens billed to whoever runs this server. Without a limit, one script — or one
enthusiastic subscriber — can run that bill up as fast as the network allows.

Two ceilings, both enforced here:

* **Per caller.** Keyed on the license key when there is one, the client id or
  IP when there isn't. This is the fair-use limit; it stops a single user from
  hammering an endpoint.
* **Global.** A ceiling across all callers on the same endpoint, so a hundred
  fresh IPs cost the same worst case as one. This is the limit that protects
  the card on file, and it is the one that matters if this ever gets posted
  somewhere busy.

Counting is a sliding window held in memory, which means limits are per worker
process: run four uvicorn workers and the effective ceiling is four times what
you configured. That is fine at this size and wrong at scale — the fix is a
shared counter in Redis, and nothing else here has to change.

Configure with environment variables, all optional:

    STYLE_ENGINE_RATE_LIMIT=off          turn every limit off
    STYLE_ENGINE_LIMIT_COMPOSE=40/hour   per-caller limits, one per endpoint
    STYLE_ENGINE_LIMIT_FEEDBACK=40/hour
    STYLE_ENGINE_LIMIT_PROFILE=10/hour
    STYLE_ENGINE_LIMIT_CHECKOUT=12/hour
    STYLE_ENGINE_LIMIT_GLOBAL_COMPOSE=300/hour    the all-callers ceiling
"""

from __future__ import annotations

import os
import threading
import time
from collections import OrderedDict, deque

# Per-caller defaults. Generous enough that a real person writing real messages
# never sees one, tight enough that a loop hits it in seconds.
DEFAULTS = {
    "compose": "40/hour",
    "feedback": "40/hour",
    # Lower than the others on purpose: a test-prep call reads a whole study
    # guide and writes a summary plus questions, so it's the most expensive
    # single request this server makes.
    "testprep": "20/hour",
    "profile": "10/hour",
    "checkout": "12/hour",
    # Counted per caller *and* per address, so this is also the ceiling on how
    # many links one inbox can be sent — which is what stops the endpoint being
    # used to bother someone who never signed up.
    "signin": "6/hour",
    # A password login is an online guessing target in a way a mailed link
    # isn't, so this is counted per address as well as per caller: ten wrong
    # guesses an hour against one account is the ceiling, whoever is asking.
    "login": "10/hour",
    "waitlist": "5/hour",
    # A code short enough to read off a screen is short enough to guess, so
    # this is the tightest limit here.
    "promo": "8/hour",
    # Only WRONG owner keys reach this counter — app.py checks the key first and
    # counts the failures. So this is a guessing budget, not an editing budget:
    # the owner can save all afternoon and never touch it.
    "store_edit": "10/hour",
}

# All-callers ceilings, per endpoint. Roughly an order of magnitude above one
# heavy user — the point is to bound a bad day, not to shape traffic.
GLOBAL_DEFAULTS = {
    "compose": "300/hour",
    "feedback": "300/hour",
    "testprep": "150/hour",
    "profile": "120/hour",
    "checkout": "200/hour",
    "signin": "200/hour",
    "login": "400/hour",
    "waitlist": "400/hour",
    "promo": "300/hour",
    "store_edit": "60/hour",
}

# Bounds the memory a flood of distinct callers can occupy. Oldest-seen entries
# are dropped first; a dropped entry just means that caller starts fresh, which
# is acceptable because the global ceiling is still counting.
MAX_TRACKED = 20_000

_UNITS = {
    "s": 1, "sec": 1, "second": 1, "seconds": 1,
    "m": 60, "min": 60, "minute": 60, "minutes": 60,
    "h": 3600, "hour": 3600, "hours": 3600,
    "d": 86400, "day": 86400, "days": 86400,
}

_lock = threading.Lock()
_hits: OrderedDict[str, deque[float]] = OrderedDict()


class RateLimited(Exception):
    """Raised when a call would exceed its window. `retry_after` is seconds."""

    def __init__(self, retry_after: int, scope: str, limit: str):
        super().__init__(f"rate limit {limit} exceeded ({scope})")
        self.retry_after = retry_after
        self.scope = scope
        self.limit = limit


def enabled() -> bool:
    return os.environ.get("STYLE_ENGINE_RATE_LIMIT", "").strip().lower() not in {
        "off", "0", "false", "no", "disabled"
    }


def parse(spec: str) -> tuple[int, int] | None:
    """'40/hour' -> (40, 3600). Returns None for anything unparseable, so a
    typo in the environment loosens nothing silently — the caller falls back to
    the default and the server logs it."""
    try:
        count, _, unit = spec.strip().partition("/")
        n = int(count)
        seconds = _UNITS.get(unit.strip().lower())
        if n <= 0 or not seconds:
            return None
        return n, seconds
    except (ValueError, AttributeError):
        return None


def _configured(env_name: str, fallback: str) -> tuple[int, int]:
    raw = os.environ.get(env_name)
    if raw:
        parsed = parse(raw)
        if parsed:
            return parsed
        print(f"[ratelimit] ignoring unparseable {env_name}={raw!r}, using {fallback}")
    return parse(fallback)  # type: ignore[return-value]


def limit_for(endpoint: str) -> tuple[int, int]:
    return _configured(f"STYLE_ENGINE_LIMIT_{endpoint.upper()}", DEFAULTS.get(endpoint, "60/hour"))


def global_limit_for(endpoint: str) -> tuple[int, int]:
    return _configured(
        f"STYLE_ENGINE_LIMIT_GLOBAL_{endpoint.upper()}", GLOBAL_DEFAULTS.get(endpoint, "600/hour")
    )


def _consume(bucket: str, count: int, window: int) -> int:
    """Record a hit against `bucket`. Returns 0 when allowed, else the number of
    seconds until the oldest hit ages out of the window."""
    now = time.monotonic()
    with _lock:
        hits = _hits.get(bucket)
        if hits is None:
            hits = _hits[bucket] = deque()
        else:
            _hits.move_to_end(bucket)

        cutoff = now - window
        while hits and hits[0] <= cutoff:
            hits.popleft()

        if len(hits) >= count:
            return max(1, int(hits[0] + window - now) + 1)

        hits.append(now)
        while len(_hits) > MAX_TRACKED:
            _hits.popitem(last=False)
    return 0


def check(endpoint: str, identity: str) -> None:
    """Count one call. Raises RateLimited if it shouldn't be served.

    The per-caller window is checked first so an individual over their limit
    gets told that, rather than being blamed for a busy server.
    """
    if not enabled():
        return

    count, window = limit_for(endpoint)
    wait = _consume(f"{endpoint}|{identity}", count, window)
    if wait:
        raise RateLimited(wait, "you", f"{count}/{window}s")

    count, window = global_limit_for(endpoint)
    wait = _consume(f"{endpoint}|*", count, window)
    if wait:
        raise RateLimited(wait, "server", f"{count}/{window}s")


def reset() -> None:
    """Drop all counters. For tests."""
    with _lock:
        _hits.clear()
