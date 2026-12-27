"""Push approvals and alerts to the operator. The dashboard stays the system of record."""
from __future__ import annotations

import logging

from .config import get_settings

log = logging.getLogger("clipagent")


def notify(level: str, msg: str, link: str | None = None) -> None:
    text = f"[{level.upper()}] {msg}" + (f"\n{link}" if link else "")
    log.warning(text) if level in ("warn", "error", "critical") else log.info(text)
    st = get_settings()
    if st.telegram_bot_token and st.telegram_chat_id:
        try:
            import httpx
            httpx.post(f"https://api.telegram.org/bot{st.telegram_bot_token}/sendMessage",
                       json={"chat_id": st.telegram_chat_id, "text": text}, timeout=10)
        except Exception:  # noqa: BLE001 - alerts must never break the pipeline
            log.exception("telegram notify failed")
