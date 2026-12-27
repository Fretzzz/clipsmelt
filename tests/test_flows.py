"""Publish/submit flows without real media (dry-run sink)."""
import pytest
from sqlalchemy.exc import IntegrityError

from clipagent import ingest, publish, submission
from clipagent.models import Approval, Post, SourceAsset, Submission

from .conftest import activate, make_active_account, make_campaign, make_clip, set_level


@pytest.fixture
def ready(session, tmp_path):
    acct = make_active_account(session, "youtube", "me")
    camp = make_campaign(session)
    activate(session, camp)
    clip = make_clip(session, camp)
    # the dry-run publisher checks the rendered file exists
    from clipagent.storage import storage
    p = storage().path(clip.render_key)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\0" * 10)
    return session, camp, acct, clip


def test_l1_manual_flow_end_to_end(ready):
    s, camp, acct, clip = ready
    assert publish.approve_clip(s, clip) == "READY_MANUAL"
    post = publish.record_manual_post(s, clip, acct, "https://youtube.com/shorts/abc")
    assert clip.state == "PUBLISHED"
    sub = s.query(Submission).filter_by(post_id=post.id).one()
    assert sub.pack["post_url"] == "https://youtube.com/shorts/abc"
    assert s.query(Approval).filter_by(kind="SUBMISSION", decided_at=None).count() == 1
    submission.confirm_submitted(s, sub)
    assert clip.state == "UNDER_REVIEW"
    submission.record_review(s, sub, "rejected", "off-brief")
    submission.appeal(s, sub, "it is on brief")
    with pytest.raises(ValueError):
        submission.appeal(s, sub)          # only once
    submission.record_review(s, sub, "approved", views=12000, earnings_usd=18.0)
    assert clip.state == "EARNING"
    assert submission.reconcile(s, 18.0)["ok"]


def test_manual_post_cannot_go_to_two_accounts_on_one_platform(ready):
    s, camp, acct, clip = ready
    other = make_active_account(s, "youtube", "second")
    publish.approve_clip(s, clip)
    publish.record_manual_post(s, clip, acct, "https://youtube.com/shorts/1")
    clip2_state = clip.state
    assert clip2_state == "PUBLISHED"
    with pytest.raises(ValueError):
        publish.record_manual_post(s, clip, other, "https://youtube.com/shorts/2")


def test_l2_dry_run_schedules_and_publishes_once(ready, monkeypatch):
    s, camp, acct, clip = ready
    set_level(monkeypatch, "L2", dry_run=True)
    r = publish.approve_clip(s, clip)
    assert r.startswith("SCHEDULED")
    publish.publish_due(s, log=lambda *_: None)
    post = s.query(Post).one()
    assert post.status == "PUBLISHED" and post.url.startswith("dryrun://")
    assert clip.state == "PUBLISHED"
    publish.publish_due(s, log=lambda *_: None)            # second run must not post again
    assert s.query(Post).count() == 1
    assert s.query(Submission).count() == 0                # dry-run posts are never submitted


def test_idempotency_key_blocks_double_post(ready):
    s, camp, acct, clip = ready
    s.add(Post(clip_id=clip.id, account_id=acct.id, platform="youtube", mode="dry_run", idempotency_key="k"))
    s.flush()
    s.add(Post(clip_id=clip.id, account_id=acct.id, platform="youtube", mode="dry_run", idempotency_key="k"))
    with pytest.raises(IntegrityError):
        s.flush()
    s.rollback()


def test_halt_cancels_schedule_and_denies(ready, monkeypatch):
    s, camp, acct, clip = ready
    set_level(monkeypatch, "L2", dry_run=True)
    publish.approve_clip(s, clip)
    assert publish.halt_all(s) == 1
    assert clip.state == "NEEDS_HUMAN"
    assert s.query(Post).one().status == "CANCELLED"


def test_policy_denial_parks_clip(ready, monkeypatch):
    s, camp, acct, clip = ready
    set_level(monkeypatch, "L2", dry_run=True)
    publish.approve_clip(s, clip)
    acct.is_public = False
    publish.publish_due(s, log=lambda *_: None)
    assert clip.state == "NEEDS_HUMAN"
    assert "not public" in s.query(Post).one().last_error


def test_expired_approval_discards(ready):
    from datetime import datetime, timedelta, timezone
    s, camp, acct, clip = ready
    from clipagent import audit
    audit.request_approval(s, "clip", clip.id, "CLIP", "x")
    s.flush()
    publish.expire_approvals(s, datetime.now(timezone.utc) + timedelta(hours=49))
    assert clip.state == "DISCARDED"


# ---- ingest guards
def test_platform_urls_refused(session):
    camp = make_campaign(session)
    camp.state = "ACTIVE"
    with pytest.raises(ingest.IngestRefused, match="social platforms"):
        ingest.ingest_source(session, camp, {"location": "https://www.youtube.com/watch?v=abc",
                                             "permission_basis": "campaign_provided",
                                             "permission_evidence": "brief says so"})


def test_missing_evidence_refused_and_asks_human(session):
    camp = make_campaign(session)
    camp.state = "ACTIVE"
    with pytest.raises(ingest.IngestRefused):
        ingest.ingest_source(session, camp, {"location": "x.mp4", "permission_basis": "campaign_provided",
                                             "permission_evidence": ""})
    assert session.query(Approval).filter_by(kind="PERMISSION").count() == 1


def test_db_rejects_asset_without_evidence(session):
    camp = make_campaign(session)
    session.add(SourceAsset(campaign_id=camp.id, origin_url="x", permission_basis="campaign_provided",
                            permission_evidence=""))
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()


def test_share_link_conversion():
    assert ingest.direct_download_url("https://www.dropbox.com/s/abc/v.mp4?dl=0").endswith("dl=1")
    assert "download?id=FILEID&export=download&confirm=t" in ingest.direct_download_url(
        "https://drive.google.com/file/d/FILEID/view?usp=sharing")
