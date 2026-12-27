"""Optional LLM ranking of the top candidate windows (plan §6.2 step 5).

Sends only transcript snippets and campaign rules: never credentials or personal data (§9).
Disabled when no Anthropic credential is configured; the pipeline then uses heuristics only.
"""
from __future__ import annotations

import json
import os

from .config import get_settings

SCHEMA = {
    "type": "object",
    "properties": {
        "windows": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "hook_strength": {"type": "integer"},
                    "self_contained": {"type": "integer"},
                    "emotional_peak": {"type": "integer"},
                    "quotability": {"type": "integer"},
                    "risk_flags": {"type": "array", "items": {"type": "string"}},
                    "title": {"type": "string"},
                },
                "required": ["id", "hook_strength", "self_contained", "emotional_peak",
                             "quotability", "risk_flags", "title"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["windows"],
    "additionalProperties": False,
}

SYSTEM = (
    "You rate short-form video clip candidates cut from a longer source video for a brand's "
    "clipping campaign. For each numbered transcript window, score 0-10: hook_strength (do the "
    "first 3 seconds make a viewer stay), self_contained (makes sense without the full video), "
    "emotional_peak, quotability. List risk_flags for anything a campaign or platform would "
    "reject: hate or harassment, medical or financial claims, named private individuals, sexual "
    "content, or any topic the campaign bans. Use an empty list when there is nothing. Write a "
    "plain, accurate title of at most 12 words; no clickbait that the clip does not deliver."
)


def enabled() -> bool:
    st = get_settings()
    return bool(st.anthropic_api_key or os.environ.get("ANTHROPIC_AUTH_TOKEN"))


def rank_windows(texts: list[str], rules: dict) -> dict[int, dict]:
    if not enabled() or not texts:
        return {}
    import anthropic

    st = get_settings()
    client = anthropic.Anthropic(api_key=st.anthropic_api_key or None)
    rules_view = {k: rules.get(k) for k in ("banned_topics", "banned_words", "brief", "tone",
                                            "required_hashtags", "language") if rules.get(k)}
    numbered = "\n\n".join(f"[{i}] {t}" for i, t in enumerate(texts))
    prompt = (f"Campaign rules (JSON): {json.dumps(rules_view, ensure_ascii=False)}\n\n"
              f"Transcript windows:\n\n{numbered}\n\nRate every window by its id.")
    try:
        resp = client.messages.create(
            model=st.llm_model,
            max_tokens=16000,
            system=SYSTEM,
            messages=[{"role": "user", "content": prompt}],
            output_config={"format": {"type": "json_schema", "schema": SCHEMA}},
        )
    except anthropic.RateLimitError:
        return {}
    except anthropic.APIStatusError:
        return {}
    except anthropic.APIConnectionError:
        return {}
    if resp.stop_reason in ("refusal", "max_tokens"):
        return {}
    text = next((b.text for b in resp.content if b.type == "text"), "")
    data = json.loads(text or "{}")
    out = {}
    for w in data.get("windows", []):
        if isinstance(w.get("id"), int) and 0 <= w["id"] < len(texts):
            for k in ("hook_strength", "self_contained", "emotional_peak", "quotability"):
                w[k] = max(0, min(10, int(w.get(k, 0))))
            out[w["id"]] = w
    return out
