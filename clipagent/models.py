"""Data model (plan §5). Portable across SQLite (Phase 1) and PostgreSQL (Phase 2+).

Postgres is the source of truth: every state change is a row update plus an `events` row.
Only clipagent.orchestrator writes the `state` columns.
"""
from __future__ import annotations

import uuid
from datetime import date, datetime, timezone

from sqlalchemy import (
    JSON, BigInteger, Boolean, CheckConstraint, Date, DateTime, Float, ForeignKey, Index,
    Integer, LargeBinary, String, Text, UniqueConstraint, Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

JSONType = JSON().with_variant(JSONB(), "postgresql")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_id() -> uuid.UUID:
    return uuid.uuid4()


class Base(DeclarativeBase):
    pass


class Operator(Base):
    __tablename__ = "operators"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    display_name: Mapped[str] = mapped_column(String(200))
    cr_profile_url: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Campaign(Base):
    __tablename__ = "campaigns"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    external_id: Mapped[str] = mapped_column(String(200), unique=True)
    url: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    brand: Mapped[str | None] = mapped_column(Text)
    niche: Mapped[str | None] = mapped_column(String(100))
    state: Mapped[str] = mapped_column(String(40), default="DISCOVERED")
    cpm_cents: Mapped[int | None] = mapped_column(Integer)
    budget_total_cents: Mapped[int | None] = mapped_column(BigInteger)
    budget_remaining_cents: Mapped[int | None] = mapped_column(BigInteger)
    burn_cents_per_day: Mapped[int | None] = mapped_column(BigInteger)
    creators_count: Mapped[int | None] = mapped_column(Integer)
    platforms: Mapped[list] = mapped_column(JSONType, default=list)
    min_len_s: Mapped[int | None] = mapped_column(Integer)
    max_len_s: Mapped[int | None] = mapped_column(Integer)
    language: Mapped[str | None] = mapped_column(String(20))
    requires_fan_page: Mapped[bool] = mapped_column(Boolean, default=False)
    ai_allowed: Mapped[bool | None] = mapped_column(Boolean)          # None = unknown = not allowed
    disclosure_required: Mapped[bool] = mapped_column(Boolean, default=False)
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rules_json: Mapped[dict] = mapped_column(JSONType, default=dict)
    rules_hash: Mapped[str | None] = mapped_column(String(64))
    approved_rules_hash: Mapped[str | None] = mapped_column(String(64))   # what the operator signed off on
    score: Mapped[float | None] = mapped_column(Float)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    assets: Mapped[list["SourceAsset"]] = relationship(back_populates="campaign")

    @property
    def runway_days(self) -> float | None:
        if self.budget_remaining_cents is None or not self.burn_cents_per_day:
            return None
        return self.budget_remaining_cents / self.burn_cents_per_day


class CampaignRuleSnapshot(Base):
    __tablename__ = "campaign_rule_snapshots"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    campaign_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("campaigns.id"))
    taken_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    rules_hash: Mapped[str] = mapped_column(String(64))
    body: Mapped[dict] = mapped_column(JSONType)


class PlatformAccount(Base):
    __tablename__ = "platform_accounts"
    __table_args__ = (
        UniqueConstraint("platform", "handle"),
        CheckConstraint("platform in ('tiktok','instagram','youtube','x')", name="ck_platform"),
    )
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    operator_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("operators.id"))
    platform: Mapped[str] = mapped_column(String(20))
    handle: Mapped[str] = mapped_column(String(200))
    external_id: Mapped[str | None] = mapped_column(String(200))
    niche: Mapped[list] = mapped_column(JSONType, default=list)
    state: Mapped[str] = mapped_column(String(40), default="NEW")
    cr_linked_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    is_public: Mapped[bool] = mapped_column(Boolean, default=True)
    has_posting_history: Mapped[bool] = mapped_column(Boolean, default=False)  # skips ramp phases A and B
    daily_cap: Mapped[int] = mapped_column(Integer, default=3)
    cap_chosen: Mapped[bool | None] = mapped_column(Boolean)      # you set daily_cap yourself: it replaces the warm-up's limit
    onboarding_started_on: Mapped[date | None] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    credential: Mapped["OAuthCredential | None"] = relationship(back_populates="account", uselist=False)


class OAuthCredential(Base):
    __tablename__ = "oauth_credentials"
    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("platform_accounts.id", ondelete="CASCADE"), primary_key=True)
    scopes: Mapped[list] = mapped_column(JSONType, default=list)
    access_token_enc: Mapped[bytes] = mapped_column(LargeBinary)
    refresh_token_enc: Mapped[bytes | None] = mapped_column(LargeBinary)
    data_key_enc: Mapped[bytes] = mapped_column(LargeBinary)      # envelope: per-row data key, wrapped by the KEK
    key_id: Mapped[str] = mapped_column(String(100))             # which KEK wrapped the data key
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    account: Mapped[PlatformAccount] = relationship(back_populates="credential")


class AccountHealthSnapshot(Base):
    __tablename__ = "account_health_snapshots"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("platform_accounts.id", ondelete="CASCADE"))
    taken_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    score: Mapped[int] = mapped_column(Integer)
    components: Mapped[dict] = mapped_column(JSONType)
    flags: Mapped[list] = mapped_column(JSONType, default=list)
    __table_args__ = (CheckConstraint("score between 0 and 100", name="ck_health_score"),)


class OnboardingTask(Base):
    __tablename__ = "onboarding_tasks"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("platform_accounts.id", ondelete="CASCADE"))
    phase: Mapped[str] = mapped_column(String(20))       # SETUP|PRESENCE|LOW_VOLUME|RAMP
    title: Mapped[str] = mapped_column(Text)
    due_on: Mapped[date | None] = mapped_column(Date)
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    evidence_url: Mapped[str | None] = mapped_column(Text)


class SourceAsset(Base):
    __tablename__ = "source_assets"
    __table_args__ = (
        CheckConstraint(
            "permission_basis in ('campaign_provided','written_permission','open_license')",
            name="ck_permission_basis"),
        CheckConstraint("length(permission_evidence) > 0", name="ck_permission_evidence"),
    )
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    campaign_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("campaigns.id"))
    origin_url: Mapped[str] = mapped_column(Text)
    permission_basis: Mapped[str] = mapped_column(String(40))
    permission_evidence: Mapped[str] = mapped_column(Text, nullable=False)   # link or quoted clause; required
    sha256: Mapped[str | None] = mapped_column(String(64))
    storage_key: Mapped[str | None] = mapped_column(Text)
    duration_s: Mapped[float | None] = mapped_column(Float)
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    transcript_key: Mapped[str | None] = mapped_column(Text)
    language: Mapped[str | None] = mapped_column(String(20))
    ingested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    analyzed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    campaign: Mapped[Campaign] = relationship(back_populates="assets")


class ClipCandidate(Base):
    __tablename__ = "clip_candidates"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("source_assets.id"))
    start_s: Mapped[float] = mapped_column(Float)
    end_s: Mapped[float] = mapped_column(Float)
    transcript: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str | None] = mapped_column(Text)
    scores: Mapped[dict] = mapped_column(JSONType, default=dict)  # hook, self_contained, emotion, risk_flags, total
    rank: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="NEW")   # NEW|SELECTED|REJECTED
    reason: Mapped[str | None] = mapped_column(Text)


class Clip(Base):
    __tablename__ = "clips"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    campaign_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("campaigns.id"))
    candidate_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("clip_candidates.id"))
    account_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("platform_accounts.id"))
    state: Mapped[str] = mapped_column(String(40), default="CANDIDATE")
    render_key: Mapped[str | None] = mapped_column(Text)
    duration_s: Mapped[float | None] = mapped_column(Float)
    title: Mapped[str | None] = mapped_column(Text)
    caption_text: Mapped[str | None] = mapped_column(Text)
    fingerprint: Mapped[str | None] = mapped_column(String(64))       # perceptual hash, dedupe
    uses_synthetic_media: Mapped[bool] = mapped_column(Boolean, default=False)
    qa_report: Mapped[dict | None] = mapped_column(JSONType)
    render_attempts: Mapped[int] = mapped_column(Integer, default=0)
    reedits: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    candidate: Mapped[ClipCandidate] = relationship()
    campaign: Mapped[Campaign] = relationship()


class Post(Base):
    __tablename__ = "posts"
    __table_args__ = (
        CheckConstraint("mode in ('direct','draft','manual','dry_run')", name="ck_post_mode"),
        Index("ix_posts_account_sched", "account_id", "scheduled_for"),
    )
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    clip_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("clips.id"))
    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("platform_accounts.id"))
    platform: Mapped[str] = mapped_column(String(20))
    mode: Mapped[str] = mapped_column(String(20))
    scheduled_for: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    external_post_id: Mapped[str | None] = mapped_column(String(200))
    url: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="SCHEDULED")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    consent_recorded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # TikTok preview + consent
    idempotency_key: Mapped[str] = mapped_column(String(200), unique=True)
    metrics: Mapped[dict] = mapped_column(JSONType, default=dict)
    caption: Mapped[str | None] = mapped_column(Text)      # as posted here; platforms need different tags

    clip: Mapped[Clip] = relationship()
    account: Mapped[PlatformAccount] = relationship()


class Submission(Base):
    __tablename__ = "submissions"
    __table_args__ = (
        UniqueConstraint("post_id", "campaign_id"),
        CheckConstraint("method in ('manual','assisted','api')", name="ck_sub_method"),
    )
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    post_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("posts.id"))
    campaign_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("campaigns.id"))
    method: Mapped[str] = mapped_column(String(20), default="manual")
    pack: Mapped[dict] = mapped_column(JSONType, default=dict)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(20), default="PENDING")  # PENDING|SUBMITTED|APPROVED|REJECTED|APPEALED|CLOSED|PAID
    rejection_reason: Mapped[str | None] = mapped_column(Text)
    appeal_count: Mapped[int] = mapped_column(Integer, default=0)
    views_verified: Mapped[int | None] = mapped_column(BigInteger)
    earnings_cents: Mapped[int | None] = mapped_column(BigInteger)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    post: Mapped[Post] = relationship()


class Approval(Base):
    __tablename__ = "approvals"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    entity_type: Mapped[str] = mapped_column(String(40))
    entity_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(String(40))   # CLIP|CLIP_BATCH|TERMS|SUBMISSION|HEALTH|RULES_CHANGED|REAUTH|PERMISSION|SAFETY|ANALYTICS
    summary: Mapped[str | None] = mapped_column(Text)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    reminded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision: Mapped[str | None] = mapped_column(String(20))    # approved|rejected|expired
    note: Mapped[str | None] = mapped_column(Text)


class Event(Base):
    """Append-only audit log. On Postgres, revoke UPDATE/DELETE on this table (see deploy/postgres-init.sql)."""
    __tablename__ = "events"
    __table_args__ = (Index("ix_events_entity", "entity_type", "entity_id", "ts"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    actor: Mapped[str] = mapped_column(String(100))     # system|operator|worker:<name>
    entity_type: Mapped[str] = mapped_column(String(40))
    entity_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    action: Mapped[str] = mapped_column(String(100))
    payload: Mapped[dict] = mapped_column(JSONType, default=dict)


class Incident(Base):
    __tablename__ = "incidents"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    severity: Mapped[str] = mapped_column(String(10), default="warn")   # info|warn|error|critical
    entity_type: Mapped[str] = mapped_column(String(40))
    entity_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    error_class: Mapped[str] = mapped_column(String(40))
    message: Mapped[str] = mapped_column(Text)
    job: Mapped[dict] = mapped_column(JSONType, default=dict)     # what to retry
    owner: Mapped[str | None] = mapped_column(String(100))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolution: Mapped[str | None] = mapped_column(Text)


class SystemFlag(Base):
    """Key/value switches: halt (kill switch), autonomy override, breaker state."""
    __tablename__ = "system_flags"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[dict] = mapped_column(JSONType, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


Index("ix_clips_state", Clip.state)
