from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol

from sqlalchemy.orm import Session

from .. import crypto
from ..models import Clip, OAuthCredential, PlatformAccount, utcnow
from ..retry import AuthError, PlatformSafety, RateLimited, Transient


@dataclass
class Preflight:
    ok: bool
    reasons: list[str] = field(default_factory=list)
    info: dict = field(default_factory=dict)


@dataclass
class PostRef:
    platform: str
    external_id: str
    url: str | None = None
    status: str = "processing"   # processing | live | draft_sent | failed
    raw: dict = field(default_factory=dict)


@dataclass
class PublishRequest:
    clip: Clip
    account: PlatformAccount
    video: Path
    title: str
    caption: str
    mode: str                      # direct | draft | dry_run
    disclosure: bool = False       # paid promotion / branded content
    synthetic_media: bool = False
    privacy: str = "public"


class Publisher(Protocol):
    platform: str
    supports_disclosure: bool
    supports_ai_label: bool

    def preflight(self, s: Session, req: PublishRequest) -> Preflight: ...
    def publish(self, s: Session, req: PublishRequest) -> PostRef: ...
    def poll(self, s: Session, account: PlatformAccount, ref: PostRef) -> PostRef: ...
    def metrics(self, s: Session, account: PlatformAccount, ref: PostRef) -> dict: ...


# ------------------------------------------------------------------ credentials

def store_tokens(s: Session, acct: PlatformAccount, access: str, refresh: str | None,
                 scopes: list[str], expires_in: int | None = None) -> None:
    cred = s.get(OAuthCredential, acct.id) or OAuthCredential(account_id=acct.id)
    if refresh is None and cred.refresh_token_enc is not None:        # every save makes a new key: seal the kept one with it too
        _, refresh = crypto.decrypt_tokens(str(acct.id), cred.access_token_enc, cred.refresh_token_enc, cred.data_key_enc, cred.key_id)
    sealed = crypto.encrypt_tokens(str(acct.id), access, refresh)
    cred.access_token_enc = sealed["access_token_enc"]
    cred.refresh_token_enc = sealed["refresh_token_enc"]
    cred.data_key_enc = sealed["data_key_enc"]
    cred.key_id = sealed["key_id"]
    cred.scopes = scopes
    cred.expires_at = utcnow() + timedelta(seconds=expires_in) if expires_in else None
    cred.revoked_at = None
    s.merge(cred)


def load_tokens(s: Session, acct: PlatformAccount) -> tuple[str, str | None, OAuthCredential]:
    cred = s.get(OAuthCredential, acct.id)
    if cred is None or cred.revoked_at:
        raise AuthError(f"no valid credential for @{acct.handle}; re-authorize")
    access, refresh = crypto.decrypt_tokens(str(acct.id), cred.access_token_enc,
                                            cred.refresh_token_enc, cred.data_key_enc, cred.key_id)
    return access, refresh, cred


def token_expired(cred: OAuthCredential, margin_s: int = 120) -> bool:
    if not cred.expires_at:
        return False
    exp = cred.expires_at if cred.expires_at.tzinfo else cred.expires_at.replace(tzinfo=timezone.utc)
    return exp <= datetime.now(timezone.utc) + timedelta(seconds=margin_s)


def raise_for(resp, platform: str) -> None:
    """Map HTTP errors to the retry taxonomy."""
    if resp.status_code < 400:
        return
    body = resp.text[:500]
    low = body.lower()
    if resp.status_code == 429 or "rate" in low and "limit" in low or "quota" in low \
            or "spam_risk" in low or "reached_active_user_cap" in low:
        ra = resp.headers.get("Retry-After")
        raise RateLimited(f"{platform}: rate limited: {body}", float(ra) if ra and ra.isdigit() else None)
    if resp.status_code == 401:
        raise AuthError(f"{platform}: unauthorized: {body}")
    if any(k in low for k in ("banned", "restricted", "checkpoint", "challenge", "captcha",
                               "verification required", "spam")):
        raise PlatformSafety(f"{platform}: {body}")
    if resp.status_code >= 500:
        raise Transient(f"{platform}: server error {resp.status_code}: {body}")
    from ..retry import PermanentInput
    raise PermanentInput(f"{platform}: {resp.status_code}: {body}")
