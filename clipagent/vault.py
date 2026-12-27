"""Small secrets the dashboard is given (Google app keys, AI key, Content Rewards sign-in),
sealed in the database with the same envelope encryption as account tokens."""
from __future__ import annotations

import base64
import json

from sqlalchemy.orm import Session

from . import crypto
from .models import SystemFlag, utcnow


def put(s: Session, name: str, value: dict) -> None:
    box = crypto.encrypt_tokens(f"vault:{name}", json.dumps(value), None)
    s.merge(SystemFlag(key=f"vault:{name}", value={
        "at": utcnow().isoformat(),
        **{k: base64.b64encode(v).decode() if isinstance(v, bytes) else v for k, v in box.items() if v is not None}}))


def get(s: Session, name: str) -> dict | None:
    f = s.get(SystemFlag, f"vault:{name}")
    if not f or not f.value.get("access_token_enc"):
        return None
    raw = {k: base64.b64decode(f.value[k]) for k in ("access_token_enc", "data_key_enc")}
    text, _ = crypto.decrypt_tokens(f"vault:{name}", raw["access_token_enc"], None, raw["data_key_enc"], f.value["key_id"])
    return json.loads(text)


def has(s: Session, name: str) -> bool:
    f = s.get(SystemFlag, f"vault:{name}")
    return bool(f and f.value.get("access_token_enc"))


def drop(s: Session, name: str) -> None:
    f = s.get(SystemFlag, f"vault:{name}")
    if f:
        s.delete(f)
