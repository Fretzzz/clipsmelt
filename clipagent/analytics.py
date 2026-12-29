"""View counts of posted clips, and one reminder when a campaign that wants an analytics recording can have it.

Some campaigns approve nothing without a screen recording of the video's viewers by country
(rules: analytics_recording). YouTube shows that split only once a video has enough views, and about a day late:
it was there at 328 views and missing at 23 (YouTube Studio, 29 Dec 2026).
"""
from __future__ import annotations

import os
import subprocess
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from . import audit
from .db import session_scope
from .models import Approval, Campaign, Clip, PlatformAccount, Post, SystemFlag, utcnow
from .notifier import notify
from .publishers.base import PostRef

EVERY = timedelta(hours=1)
FOLLOW = timedelta(days=21)             # older posts hardly change
MIN_VIEWS = 300
MIN_AGE = timedelta(hours=24)
KIND = "ANALYTICS"
_LAST = "last_run:views"


def _aware(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _youtube():
    from .publishers.youtube import YouTubePublisher
    return YouTubePublisher()


def run_once(now: datetime | None = None, log=print) -> int:
    """Refresh YouTube view counts (hourly), then remind. Returns how many reminders went out."""
    now = now or utcnow()
    with session_scope() as s:
        last = s.get(SystemFlag, _LAST)
        if last and now - datetime.fromisoformat(last.value["at"]) < EVERY:
            return 0
        s.merge(SystemFlag(key=_LAST, value={"at": now.isoformat()}))
        ids = s.scalars(select(Post.id).where(Post.status == "PUBLISHED", Post.platform == "youtube", Post.mode == "direct",
                                              Post.external_post_id.is_not(None), Post.published_at > now - FOLLOW)).all()
    pub = _youtube()
    for pid in ids:                                          # one short write each: the web calls don't hold the database
        with session_scope() as s:
            p = s.get(Post, pid)
            m = pub.metrics(s, s.get(PlatformAccount, p.account_id), PostRef(p.platform, p.external_post_id, p.url))
            if m:
                p.metrics = {**(p.metrics or {}), **m}
    return _remind(now, log)


def _remind(now: datetime, log) -> int:
    out = []
    with session_scope() as s:
        for c in s.scalars(select(Campaign).where(Campaign.state == "ACTIVE")).all():
            if not (c.rules_json or {}).get("analytics_recording") or s.scalars(
                    select(Approval.id).where(Approval.entity_id == c.id, Approval.kind == KIND)).first():
                continue                                     # not wanted, or already said once
            posts = s.scalars(select(Post).join(Clip, Clip.id == Post.clip_id).where(
                Clip.campaign_id == c.id, Post.status == "PUBLISHED", Post.platform == "youtube")).all()
            good = [p for p in posts if (p.metrics or {}).get("views", 0) >= MIN_VIEWS and now - _aware(p.published_at) >= MIN_AGE]
            if not good:
                continue
            best = max(good, key=lambda p: p.metrics["views"])
            text = (f"Worth recording now: '{s.get(Clip, best.clip_id).title}' has {best.metrics['views']:,} views. "
                    f"{c.title} wants a screen recording of its viewers by country, sent in their support chat.")
            need = (c.rules_json or {}).get("audience_requirement")
            if need:
                text += f" They want {need}."
            audit.request_approval(s, "campaign", c.id, KIND, text)
            out.append((text, f"https://studio.youtube.com/video/{best.external_post_id}/analytics/tab-build_audience/period-default"))
    for text, link in out:
        log(f"  {text}\n  {link}")
        notify("warn", text, link)
        _toast("ClipSmelt: time to record your analytics", text)
    return len(out)


def recorded(s, campaign: Campaign, actor: str = "operator") -> None:
    a = audit.open_approval(s, "campaign", campaign.id, KIND)
    if a:
        audit.decide_approval(s, a, "approved", actor, "recording sent")


def _toast(title: str, text: str) -> None:
    """A Windows notification. Nice to have: the dashboard card is what counts."""
    if os.name != "nt":
        return
    script = ("[void][Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime];"
              "$x=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent('ToastText02');"
              "$t=$x.GetElementsByTagName('text');"
              "[void]$t.Item(0).AppendChild($x.CreateTextNode($env:CLIPSMELT_TITLE));"
              "[void]$t.Item(1).AppendChild($x.CreateTextNode($env:CLIPSMELT_TEXT));"
              "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
              "'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe')"
              ".Show([Windows.UI.Notifications.ToastNotification]::new($x))")
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, timeout=30,
                       env={**os.environ, "CLIPSMELT_TITLE": title, "CLIPSMELT_TEXT": text})
    except (OSError, subprocess.SubprocessError):
        pass
