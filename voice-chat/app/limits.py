"""In-memory rate limits for login guesses and model spend.

X-Client-Id is not a budget key. Callers choose that header, so a new value
per request used to skip the cap.

Login (``/api/totp/verify``), counted only on rejected guesses:

- ``TOTP_IP_FAILURES`` (5) failures from one source address inside
  ``TOTP_IP_WINDOW_S`` (15 minutes) → HTTP 429 until the oldest failure
  ages out. Retry-After is that wait (the backoff). Further tries while
  locked are not recorded, so the window does not slide forward forever.
- ``TOTP_GLOBAL_FAILURES`` (40) failures in the same 15 minutes across
  every address. Rotating IPs cannot keep guessing. With valid_window=2
  that is at most 40×5 candidate codes per 15 minutes.

Spend (``/api/turn`` and ``/api/ielts/review``):

- When the TOTP gate is on, a per-session bucket (stable id derived from
  the session cookie) uses the historical per-caller limits: 30 turns /
  10 minutes, 40 reviews / 30 minutes.
- Always, a per-IP ceiling at those same numbers, and a process-wide
  ceiling of 3× (90 turns / 10 minutes, 120 reviews / 30 minutes).
- When the gate is off (unset secret, local dev still boots), there is
  no session. IP + process ceilings still apply. They are a backstop,
  not a substitute for ``LINGOCOACH_TOTP_SECRET`` on a public host.

Limits are per process (one uvicorn worker). They reset on restart.
"""

from __future__ import annotations

import time


class RateLimiter:
    def __init__(self) -> None:
        self.events: dict[str, list[float]] = {}

    def peek(self, key: str, limit: int, window_seconds: float) -> tuple[bool, int]:
        """True when ``key`` still has room. Does not record an event."""
        now = time.monotonic()
        kept = [stamp for stamp in self.events.get(key, []) if now - stamp < window_seconds]
        if kept:
            self.events[key] = kept
        else:
            self.events.pop(key, None)
        if len(kept) >= limit:
            retry = int(window_seconds - (now - kept[0])) + 1
            return False, max(1, retry)
        return True, 0

    def record(self, key: str, window_seconds: float) -> None:
        now = time.monotonic()
        kept = [stamp for stamp in self.events.get(key, []) if now - stamp < window_seconds]
        kept.append(now)
        self.events[key] = kept

    def allow(self, key: str, limit: int, window_seconds: float) -> tuple[bool, int]:
        ok, retry = self.peek(key, limit, window_seconds)
        if not ok:
            return False, retry
        self.record(key, window_seconds)
        return True, 0

    def allow_all(self, checks: list[tuple[str, int, float]]) -> tuple[bool, int]:
        """Admit only when every bucket has room. On success, record each once.

        On failure, record nothing. ``retry`` is the longest wait among the
        buckets that are already full.
        """
        worst = 0
        for key, limit, window in checks:
            ok, retry = self.peek(key, limit, window)
            if not ok:
                worst = max(worst, retry)
        if worst:
            return False, worst
        for key, _limit, window in checks:
            self.record(key, window)
        return True, 0

    def reset(self) -> None:
        self.events.clear()


# Turn / review windows. Session and IP share the historical per-caller cap.
# Global is 3× so one address cannot multiply sessions, and many addresses
# together still hit a ceiling.
TURN_SESSION_LIMIT = 30
TURN_IP_LIMIT = 30
TURN_GLOBAL_LIMIT = 90
TURN_WINDOW_S = 10 * 60

REVIEW_SESSION_LIMIT = 40
REVIEW_IP_LIMIT = 40
REVIEW_GLOBAL_LIMIT = 120
REVIEW_WINDOW_S = 30 * 60

# Login guesses. See module docstring for why 5 and 40.
TOTP_IP_FAILURES = 5
TOTP_IP_WINDOW_S = 15 * 60
TOTP_GLOBAL_FAILURES = 40
TOTP_GLOBAL_WINDOW_S = 15 * 60

LIMITER = RateLimiter()
TOTP_LIMITER = RateLimiter()


def totp_locked(ip: str) -> tuple[bool, int]:
    """True when this address or the process is already over the failure cap.

    Does not record the current attempt.
    """
    ip_ok, ip_wait = TOTP_LIMITER.peek(f"totp:ip:{ip}", TOTP_IP_FAILURES, TOTP_IP_WINDOW_S)
    glob_ok, glob_wait = TOTP_LIMITER.peek("totp:global", TOTP_GLOBAL_FAILURES, TOTP_GLOBAL_WINDOW_S)
    if ip_ok and glob_ok:
        return False, 0
    return True, max(ip_wait, glob_wait)


def note_totp_failure(ip: str) -> None:
    """Count one rejected guess against the address and the process."""
    TOTP_LIMITER.record(f"totp:ip:{ip}", TOTP_IP_WINDOW_S)
    TOTP_LIMITER.record("totp:global", TOTP_GLOBAL_WINDOW_S)


def clear_totp_ip(ip: str) -> None:
    """Drop this address's failures after a real login. The process counter stays."""
    TOTP_LIMITER.events.pop(f"totp:ip:{ip}", None)
