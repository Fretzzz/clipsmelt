"""Error taxonomy, backoff and circuit breakers (plan §8.1)."""
from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from .models import SystemFlag

BACKOFF_S = (30, 120, 600, 3600)
MAX_ATTEMPTS = 5
BREAKER_THRESHOLD = 5
BREAKER_OPEN_S = 30 * 60


class AgentError(Exception):
    error_class = "transient"


class Transient(AgentError):
    error_class = "transient"


class RateLimited(AgentError):
    error_class = "rate_limited"

    def __init__(self, msg: str, retry_after_s: float | None = None):
        super().__init__(msg)
        self.retry_after_s = retry_after_s


class AuthError(AgentError):
    error_class = "auth"


class PermanentInput(AgentError):
    error_class = "permanent_input"


class PolicyError(AgentError):
    error_class = "policy"


class PlatformSafety(AgentError):
    """Strike, restriction, CAPTCHA, 2FA, identity check. Human only; never bypassed."""
    error_class = "platform_safety"


class DataIntegrity(AgentError):
    error_class = "data_integrity"


def backoff_seconds(attempt: int, jitter: bool = True) -> float:
    """attempt is 1-based. ±20% jitter on retries only (avoids thundering herd);
    this is never applied to posting schedules."""
    base = BACKOFF_S[min(attempt - 1, len(BACKOFF_S) - 1)]
    return base * (1 + random.uniform(-0.2, 0.2)) if jitter else float(base)


def due(last: datetime | None, attempt: int, now: datetime | None = None) -> bool:
    if last is None:
        return True
    now = now or datetime.now(timezone.utc)
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return now >= last + timedelta(seconds=backoff_seconds(attempt, jitter=False))


@dataclass
class Breaker:
    platform: str

    def _flag(self, s: Session) -> SystemFlag:
        key = f"breaker:{self.platform}"
        f = s.get(SystemFlag, key)
        if f is None:
            f = SystemFlag(key=key, value={"failures": 0, "open_until": None})
            s.add(f)
        return f

    def is_open(self, s: Session, now: datetime | None = None) -> bool:
        v = self._flag(s).value
        until = v.get("open_until")
        if not until:
            return False
        now = now or datetime.now(timezone.utc)
        return now < datetime.fromisoformat(until)

    def record(self, s: Session, ok: bool, now: datetime | None = None) -> None:
        f = self._flag(s)
        v = dict(f.value)
        if ok:
            v = {"failures": 0, "open_until": None}
        else:
            v["failures"] = v.get("failures", 0) + 1
            if v["failures"] >= BREAKER_THRESHOLD:
                now = now or datetime.now(timezone.utc)
                v["open_until"] = (now + timedelta(seconds=BREAKER_OPEN_S)).isoformat()
                v["failures"] = 0
        f.value = v
