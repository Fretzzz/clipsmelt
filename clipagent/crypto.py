"""Envelope encryption for OAuth tokens (plan §9).

Each credential row gets its own random 256-bit data key; tokens are sealed with AES-256-GCM
under that key, and the data key itself is sealed under the key-encryption key (KEK) that
lives in the vault / environment, never in the database. `key_id` records which KEK was used
so the KEK can be rotated. Social-media passwords are never stored anywhere.
"""
from __future__ import annotations

import base64
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .config import get_settings

NONCE = 12


class KeyError_(RuntimeError):
    pass


def new_kek_b64() -> str:
    return base64.b64encode(AESGCM.generate_key(bit_length=256)).decode()


def _kek() -> tuple[bytes, str]:
    st = get_settings()
    if not st.kek_b64:
        raise KeyError_("CLIPAGENT_KEK is not set. Generate one with `agent secrets new-kek` and "
                        "inject it from your secrets manager.")
    key = base64.b64decode(st.kek_b64)
    if len(key) != 32:
        raise KeyError_("CLIPAGENT_KEK must be 32 bytes, base64-encoded")
    return key, st.kek_id


def _seal(key: bytes, plaintext: bytes, aad: bytes) -> bytes:
    nonce = os.urandom(NONCE)
    return nonce + AESGCM(key).encrypt(nonce, plaintext, aad)


def _open(key: bytes, blob: bytes, aad: bytes) -> bytes:
    return AESGCM(key).decrypt(blob[:NONCE], blob[NONCE:], aad)


def encrypt_tokens(account_id: str, access: str, refresh: str | None) -> dict:
    kek, kek_id = _kek()
    data_key = AESGCM.generate_key(bit_length=256)
    aad = account_id.encode()
    return {
        "access_token_enc": _seal(data_key, access.encode(), aad + b":access"),
        "refresh_token_enc": _seal(data_key, refresh.encode(), aad + b":refresh") if refresh else None,
        "data_key_enc": _seal(kek, data_key, aad + b":dek"),
        "key_id": kek_id,
    }


def decrypt_tokens(account_id: str, access_enc: bytes, refresh_enc: bytes | None,
                   data_key_enc: bytes, key_id: str) -> tuple[str, str | None]:
    kek, current_id = _kek()
    if key_id != current_id:
        raise KeyError_(f"credential was sealed with KEK {key_id!r}; current is {current_id!r}. "
                        f"Run `agent secrets rotate` with both keys available.")
    aad = account_id.encode()
    data_key = _open(kek, data_key_enc, aad + b":dek")
    access = _open(data_key, access_enc, aad + b":access").decode()
    refresh = _open(data_key, refresh_enc, aad + b":refresh").decode() if refresh_enc else None
    return access, refresh
