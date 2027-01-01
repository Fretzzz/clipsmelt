"""Command line: `agent <command>` (or `python -m clipagent <command>`)."""
from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import click
from sqlalchemy import String, cast, func, select

from . import accounts as acc_mod
from . import audit, campaigns, publish, submission
from .config import get_settings
from .db import init_engine, session_scope
from .models import (Approval, Campaign, Clip, ClipCandidate, Incident, OnboardingTask,
                     PlatformAccount, Post, SourceAsset, Submission, SystemFlag, utcnow)
from .policy import is_halted, latest_health, set_halt
from .states import CLIP_COLUMNS


def resolve(s, model, prefix: str):
    """Look up a row by full UUID or a unique prefix of it."""
    try:
        row = s.get(model, uuid.UUID(prefix))
        if row:
            return row
    except ValueError:
        pass
    pk = list(model.__table__.primary_key.columns)[0]
    rows = s.scalars(select(model).where(func.replace(cast(pk, String), "-", "").like(
        prefix.replace("-", "") + "%"))).all()
    if len(rows) != 1:
        raise click.ClickException(f"{model.__name__}: {'no' if not rows else 'ambiguous'} match for {prefix!r}")
    return rows[0]


def short(u) -> str:
    return str(u).replace("-", "")[:8]


@click.group()
@click.option("-v", "--verbose", is_flag=True)
def main(verbose: bool) -> None:
    """ClipSmelt: autonomous production, gated publishing, on your own real accounts."""
    logging.basicConfig(level=logging.INFO if verbose else logging.WARNING, format="%(message)s")
    init_engine()


# ------------------------------------------------------------------ status

@main.command()
def status() -> None:
    """Overview: autonomy, kill switch, pipeline counts, what needs you."""
    st = get_settings()
    with session_scope() as s:
        click.echo(f"Autonomy {st.autonomy_level} | dry-run {'ON' if st.dry_run else 'OFF'} | "
                   f"halt {'ON' if is_halted(s) else 'off'} | db {st.database_url}")
        counts = dict(s.execute(select(Clip.state, func.count()).group_by(Clip.state)).all())
        click.echo("Pipeline: " + " | ".join(
            f"{name} {sum(counts.get(x, 0) for x in group)}" for name, group in CLIP_COLUMNS))
        camps = s.scalars(select(Campaign).order_by(Campaign.score.desc().nulls_last())).all()
        click.echo(f"Campaigns: {len(camps)}  " + ", ".join(f"{c.title} [{c.state}]" for c in camps[:5]))
        accts = s.scalars(select(PlatformAccount)).all()
        click.echo(f"Accounts: {len(accts)}  " + ", ".join(
            f"{a.platform}/@{a.handle} [{a.state}, health {latest_health(s, a.id)}]" for a in accts))
        open_a = s.scalars(select(Approval).where(Approval.decided_at.is_(None))
                           .order_by(Approval.requested_at)).all()
        click.echo(f"\nNeeds you ({len(open_a)}):")
        for a in open_a:
            click.echo(f"  [{a.kind}] {short(a.entity_id)}  {a.summary}")
        inc = s.scalar(select(func.count(Incident.id)).where(Incident.resolved_at.is_(None)))
        click.echo(f"Open incidents: {inc}")


# ------------------------------------------------------------------ kill switch

@main.command()
@click.option("--reason", default="")
def halt(reason: str) -> None:
    """Kill switch: stop every automated action now."""
    with session_scope() as s:
        n = publish.halt_all(s, "operator", reason)
    click.echo(f"HALTED. {n} scheduled post(s) cancelled. `agent resume` to continue.")


@main.command()
def resume() -> None:
    """Lift the kill switch."""
    with session_scope() as s:
        set_halt(s, False, "operator")
    click.echo("Resumed.")


# ------------------------------------------------------------------ campaigns

@main.group()
def campaign() -> None:
    """Campaign intake, terms, rules."""


@campaign.command("add")
@click.argument("files", nargs=-1, type=click.Path(exists=True, dir_okay=False, path_type=Path), required=True)
def campaign_add(files: tuple[Path, ...]) -> None:
    """Add or refresh campaigns from JSON files (examples/campaign.example.json)."""
    src = campaigns.ManualFileSource(list(files))
    with session_scope() as s:
        for raw in src.list_active():
            c, what = campaigns.upsert(s, raw, actor="operator")
            click.echo(f"{short(c.id)}  {c.title}: {what}")
            if c.state == "DISCOVERED":
                r = campaigns.qualify(s, c)
                click.echo(f"          -> {c.state} ({r}); score {c.score}")


@campaign.command("list")
def campaign_list() -> None:
    with session_scope() as s:
        for c in s.scalars(select(Campaign).order_by(Campaign.score.desc().nulls_last())).all():
            cpm = f"${c.cpm_cents / 100:.2f}" if c.cpm_cents else "?"
            rw = f"{c.runway_days:.1f}d" if c.runway_days is not None else "?"
            click.echo(f"{short(c.id)}  {c.state:<12} score {c.score!s:<8} CPM {cpm:<7} runway {rw:<6} "
                       f"{','.join(c.platforms or [])}  {c.title}")


@campaign.command("show")
@click.argument("cid")
def campaign_show(cid: str) -> None:
    with session_scope() as s:
        c = resolve(s, Campaign, cid)
        click.echo(json.dumps({
            "id": str(c.id), "title": c.title, "state": c.state, "score": c.score, "url": c.url,
            "platforms": c.platforms, "len": [c.min_len_s, c.max_len_s], "ai_allowed": c.ai_allowed,
            "disclosure_required": c.disclosure_required, "rules": c.rules_json,
            "rules_changed_since_approval": bool(c.approved_rules_hash and c.rules_hash != c.approved_rules_hash),
            "rule_diff": campaigns.rule_diff(s, c),
        }, indent=2, default=str))


@campaign.command("accept")
@click.argument("cid")
def campaign_accept(cid: str) -> None:
    """H1: you accepted this campaign's terms in CR; activate it here."""
    with session_scope() as s:
        c = resolve(s, Campaign, cid)
        try:
            campaigns.accept_terms(s, c)
        except PermissionError as e:
            raise click.ClickException(str(e))
        click.echo(f"{c.title} is ACTIVE. Rules hash {c.rules_hash[:12]} recorded as approved.")


@campaign.command("decline")
@click.argument("cid")
def campaign_decline(cid: str) -> None:
    from .transitions import transition
    with session_scope() as s:
        c = resolve(s, Campaign, cid)
        transition(s, c, "ARCHIVED", "operator", reason="declined")
        a = audit.open_approval(s, "campaign", c.id, "TERMS")
        if a:
            audit.decide_approval(s, a, "rejected")
        click.echo("Archived.")


@main.group()
def discover() -> None:
    """Look for campaigns: a ranked shortlist you say yes or no to."""


@discover.command("import")
@click.argument("file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--source", default="Content Rewards directory, read by Claude")
def discover_import(file: Path, source: str) -> None:
    """Import campaigns found by hand or by Claude (a JSON list in the campaign-file shape)."""
    from . import discovery
    items = json.loads(file.read_text(encoding="utf-8"))
    with session_scope() as s:
        for c, what in discovery.import_suggestions(s, items, source):
            click.echo(f"{short(c.id)}  {c.title}: {what}")


@discover.command("list")
def discover_list() -> None:
    """The current shortlist, best fit first."""
    from . import discovery
    with session_scope() as s:
        for x in discovery.suggestions(s):
            click.echo(f"{x['score']:>3}  {x['id'][:8]}  {x['title'][:60]}")
            for b in x["blockers"]:
                click.echo(f"       x {b}")


@campaign.command("scrap")
@click.argument("cid")
@click.option("--list-files", "list_files", is_flag=True, help="Print the campaign's files, one per line.")
def campaign_scrap(cid: str, list_files: bool) -> None:
    """Drop a campaign: archive it and discard its clips. Files are listed, never deleted here."""
    with session_scope() as s:
        c = resolve(s, Campaign, cid)
        paths = campaigns.scrap(s, c)
        title = c.title
    if list_files:
        for p in paths:
            click.echo(str(p))
    else:
        click.echo(f"{title}: archived, {len(paths)} file(s)/folder(s) belong to it (--list-files to print them).")


@campaign.command("reapprove")
@click.argument("cid")
def campaign_reapprove(cid: str) -> None:
    """H6: you reviewed the rules diff (`campaign show`); resume the campaign."""
    with session_scope() as s:
        c = resolve(s, Campaign, cid)
        campaigns.reapprove_rules(s, c)
        click.echo(f"{c.title}: rules re-approved, state {c.state}.")


@campaign.command("requalify")
def campaign_requalify() -> None:
    """Re-run filters on FILTERED_OUT campaigns (after you link an account, for example)."""
    with session_scope() as s:
        for c in s.scalars(select(Campaign).where(Campaign.state == "FILTERED_OUT")).all():
            click.echo(f"{c.title}: {campaigns.qualify(s, c)} -> {c.state}")


# ------------------------------------------------------------------ accounts

@main.group()
def account() -> None:
    """Your real, CR-linked accounts: onboarding, health, tokens."""


@account.command("add")
@click.argument("platform", type=click.Choice(["tiktok", "instagram", "youtube", "x"]))
@click.argument("handle")
@click.option("--niche", multiple=True)
@click.option("--history", is_flag=True, help="Account already has a posting history (skips ramp A and B).")
@click.option("--cap", default=3, show_default=True, help="Daily posting cap (below every platform limit).")
def account_add(platform, handle, niche, history, cap) -> None:
    """Register an account you own. The agent never creates accounts."""
    with session_scope() as s:
        a = acc_mod.add_account(s, platform, handle.lstrip("@"), list(niche), history, cap)
        click.echo(f"{short(a.id)}  {platform}/@{a.handle} ONBOARDING. Tasks: agent account tasks {short(a.id)}")


@account.command("list")
def account_list() -> None:
    with session_scope() as s:
        for a in s.scalars(select(PlatformAccount)).all():
            idx, phase = acc_mod.ramp_phase(a)
            click.echo(f"{short(a.id)}  {a.platform:<9} @{a.handle:<20} {a.state:<10} health "
                       f"{latest_health(s, a.id)!s:<4} {phase:<20} cap {acc_mod.effective_cap(a)}/{a.daily_cap} "
                       f"CR-verified {'yes' if a.cr_linked_verified else 'NO'} public {'yes' if a.is_public else 'NO'}")


@account.command("cap")
@click.argument("aid")
@click.argument("per_day", type=int)
def account_cap(aid: str, per_day: int) -> None:
    """Choose how many posts a day an account gets, instead of the warm-up's limit."""
    with session_scope() as s:
        a = resolve(s, PlatformAccount, aid)
        try:
            acc_mod.choose_cap(s, a, per_day)
        except ValueError as e:
            raise click.ClickException(str(e))
        click.echo(f"{a.platform}/@{a.handle}: {acc_mod.effective_cap(a)} posts a day")


@account.command("tasks")
@click.argument("aid")
def account_tasks(aid: str) -> None:
    with session_scope() as s:
        a = resolve(s, PlatformAccount, aid)
        for t in s.scalars(select(OnboardingTask).where(OnboardingTask.account_id == a.id)
                           .order_by(OnboardingTask.due_on)).all():
            click.echo(f"{'done' if t.done_at else 'todo'} {short(t.id)} {t.phase:<9} due {t.due_on}  {t.title}")


@account.command("done")
@click.argument("task_ids", nargs=-1, required=True)
@click.option("--evidence", default=None)
def account_done(task_ids, evidence) -> None:
    """Tick off onboarding tasks you did yourself."""
    with session_scope() as s:
        for tid in task_ids:
            t = resolve(s, OnboardingTask, tid)
            t.done_at, t.evidence_url = utcnow(), evidence
            audit.log(s, "operator", "account", t.account_id, "onboarding.task_done", task=t.title)
            click.echo(f"done: {t.title}")


@account.command("verify-cr")
@click.argument("aid")
@click.option("--public/--private", default=True)
def account_verify_cr(aid: str, public: bool) -> None:
    """Record that this account is linked AND verified inside CR (not just in Whop settings)."""
    with session_scope() as s:
        a = resolve(s, PlatformAccount, aid)
        a.cr_linked_verified, a.is_public = True, public
        audit.log(s, "operator", "account", a.id, "account.cr_verified", public=public)
        click.echo(f"@{a.handle}: CR link verified. {acc_mod.advance_onboarding(s, a)}")


@account.command("set-token")
@click.argument("aid")
@click.option("--scopes", default="", help="Comma-separated OAuth scopes granted.")
@click.option("--expires-in", type=int, default=None)
@click.option("--external-id", default=None, help="Platform user id (Instagram user id, YouTube channel id).")
def account_set_token(aid, scopes, expires_in, external_id) -> None:
    """Store OAuth tokens (encrypted). Tokens are read from a hidden prompt, never from args."""
    access = click.prompt("Access token", hide_input=True)
    refresh = click.prompt("Refresh token (blank if none)", hide_input=True, default="", show_default=False)
    from .publishers.base import store_tokens
    with session_scope() as s:
        a = resolve(s, PlatformAccount, aid)
        store_tokens(s, a, access, refresh or None, [x.strip() for x in scopes.split(",") if x.strip()], expires_in)
        if external_id:
            a.external_id = external_id
        audit.log(s, "operator", "account", a.id, "account.token_stored", scopes=scopes)
        click.echo(f"Token stored for @{a.handle} (AES-256-GCM, envelope encrypted).")


@account.command("health")
def account_health() -> None:
    """Take a health snapshot of every account now."""
    with session_scope() as s:
        for a in s.scalars(select(PlatformAccount).where(PlatformAccount.state != "RETIRED")).all():
            h = acc_mod.record_health(s, a)
            click.echo(f"@{a.handle} ({a.platform}): {h.score} {h.flags or ''} -> {a.state}")
            click.echo(f"    {h.components}")


@account.command("safety")
@click.argument("aid")
@click.argument("message")
def account_safety(aid: str, message: str) -> None:
    """Report a strike, restriction, CAPTCHA, 2FA or identity check. Pauses the account."""
    with session_scope() as s:
        a = resolve(s, PlatformAccount, aid)
        acc_mod.report_platform_safety(s, a, message)
        click.echo(f"@{a.handle} PAUSED. Resolve it on the platform yourself, then `agent account review {short(a.id)}`.")


@account.command("review")
@click.argument("aid")
def account_review(aid: str) -> None:
    """H5: you reviewed a paused account; send it back through onboarding gates."""
    from .transitions import transition
    with session_scope() as s:
        a = resolve(s, PlatformAccount, aid)
        for i in s.scalars(select(Incident).where(Incident.entity_id == a.id, Incident.resolved_at.is_(None))).all():
            i.resolved_at, i.resolution = utcnow(), "operator review"
        for kind in ("HEALTH", "SAFETY"):
            ap = audit.open_approval(s, "account", a.id, kind)
            if ap:
                audit.decide_approval(s, ap, "approved")
        transition(s, a, "ONBOARDING", "operator", reason="review complete")
        click.echo(f"@{a.handle}: {acc_mod.advance_onboarding(s, a)}")


# ------------------------------------------------------------------ pipeline

@main.command()
@click.option("--render-limit", default=10, show_default=True)
def tick(render_limit: int) -> None:
    """Run one pass of every stage."""
    from .orchestrator import tick as run_tick
    stats = run_tick(click.echo, render_limit=render_limit)
    click.echo(f"tick done {stats}")


@main.command()
@click.option("--every", default=1800, show_default=True, help="Seconds between ticks.")
def run(every: int) -> None:
    """Run the orchestrator in a loop (Ctrl+C to stop)."""
    from .orchestrator import tick as run_tick
    while True:
        try:
            run_tick(click.echo)
        except Exception as e:  # noqa: BLE001
            click.echo(f"tick failed: {e}")
        time.sleep(every)


@main.command()
@click.option("--every", default=60, show_default=True, help="Seconds between checks.")
@click.option("--power-off", is_flag=True, help="Turn the PC off once the night's last post is up and submitted (Windows).")
def poster(every: int, power_off: bool) -> None:
    """Post the clips you queued, keep tokens fresh and back up the database (Ctrl+C to stop)."""
    from . import poweroff
    from .posting import run_forever
    if power_off:
        try:
            poweroff.check_supported()
        except RuntimeError as e:
            raise click.ClickException(str(e)) from None
        click.echo("the PC turns off after the night's last post")
    run_forever(every, click.echo, power_off)


@main.command("queue")
def show_queue() -> None:
    """Show the posting queue and when each clip should go out."""
    from .posting import view
    with session_scope() as s:
        for q in view(s):
            when = datetime.fromisoformat(q["eta"]).astimezone().strftime("%a %H:%M") if q["eta"] else "paused"
            click.echo(f"{when}  {q['status']:<8} {q['account']}  {s.get(Clip, uuid.UUID(q['clip_id'])).title}")


@main.command("cr-login")
def cr_login() -> None:
    """Sign in to Content Rewards yourself, once, so posts can be submitted for you."""
    from .cr_submit import sign_in
    sign_in(click.echo)


@main.command("cr-check")
def cr_check() -> None:
    """Look now for approvals, rejections and replies in Content Rewards (the poster does this every hour)."""
    from .cr_watch import run_once
    if not run_once(log=click.echo, force=True):
        click.echo("Nothing new.")


@main.command("cr-notice")
def cr_notice() -> None:
    """Read a campaign's new notice and agree to it, so its clips can be posted and submitted again."""
    from .cr_submit import NEW_NOTICE, approve_notice
    with session_scope() as s:
        new = s.get(SystemFlag, NEW_NOTICE)
        if not new:
            click.echo("No new notice.")
            return
        click.echo(new.value["text"] + "\n")
        if click.confirm("Have you read this, and should ClipSmelt confirm it for you when it submits?"):
            approve_notice(s, new.value["text"])
            s.delete(new)
            click.echo("Saved. Waiting clips go out within half an hour, in their usual hours.")


@main.command("cr-session-import", hidden=True)
def cr_session_import() -> None:
    """Store a Content Rewards sign-in made on your PC (read from standard input; used by deploy/move.py)."""
    import json
    import sys
    from .cr_submit import save_session
    with session_scope() as s:
        save_session(s, json.load(sys.stdin))
    click.echo("Saved.")


@main.command()
def backup() -> None:
    """Copy the database into DATA_DIR/backups now."""
    from .backup import backup as run
    click.echo(run() or "no SQLite database to back up")


@main.command()
@click.option("--state", default=None)
def clips(state: str | None) -> None:
    """List clips."""
    with session_scope() as s:
        q = select(Clip).order_by(Clip.created_at.desc())
        if state:
            q = q.where(Clip.state == state.upper())
        for c in s.scalars(q).all():
            sc = (s.get(ClipCandidate, c.candidate_id).scores or {}).get("total")
            click.echo(f"{short(c.id)}  {c.state:<18} {c.duration_s or 0:5.1f}s score {sc!s:<6} {c.title}")


@main.group()
def clip() -> None:
    """Review one clip."""


@clip.command("cut")
@click.argument("asset_id")
@click.argument("start", type=float)
@click.argument("end", type=float)
@click.argument("title")
def clip_cut(asset_id: str, start: float, end: float, title: str) -> None:
    """Hand-pick a moment: make a clip from START to END seconds of a source asset.
    It goes through the normal preview, QA and your approval. For footage with no speech."""
    from .pipeline import build_caption
    from .transitions import transition
    with session_scope() as s:
        asset = next((a for a in s.scalars(select(SourceAsset)).all() if str(a.id).startswith(asset_id)), None)
        if not asset:
            raise click.ClickException(f"no asset {asset_id}")
        camp = s.get(Campaign, asset.campaign_id)
        if camp.state != "ACTIVE":
            raise click.ClickException(f"campaign is {camp.state}")
        dur = end - start
        if not (float(camp.min_len_s or 1) <= dur <= float(camp.max_len_s or 600)):
            raise click.ClickException(f"{dur:.1f}s is outside the campaign's {camp.min_len_s}-{camp.max_len_s}s")
        cand = ClipCandidate(asset_id=asset.id, start_s=start, end_s=end, transcript="", title=title,
                             scores={"total": 1.0, "hand_picked": True}, rank=0, status="SELECTED",
                             reason="hand-picked")
        s.add(cand)
        s.flush()
        c = Clip(campaign_id=camp.id, candidate_id=cand.id, title=title, duration_s=dur,
                 caption_text=build_caption(title, camp))
        s.add(c)
        s.flush()
        audit.log(s, "operator", "clip", c.id, "clip.created", hand_picked=True, start=start, end=end)
        transition(s, c, "SELECTED", "operator", score=1.0)
        click.echo(f"{short(c.id)}  {start:.1f}-{end:.1f}s  {title}")


@clip.command("words")
@click.argument("cid")
@click.argument("spec")
def clip_words_cmd(cid: str, spec: str) -> None:
    """On-screen words for footage with no speech: "1.2:RIP 3.4:WAIT 5.0:$1,271" (seconds from the
    clip start). One word each, shown until the next. Re-render or approve to use them; "" clears."""
    with session_scope() as s:
        clip = resolve(s, Clip, cid)
        cand = s.get(ClipCandidate, clip.candidate_id)
        items = []
        for tok in spec.split():
            at, _, word = tok.partition(":")
            if not word:
                raise click.ClickException(f"bad item {tok!r}: use seconds:WORD")
            items.append((float(at), word))
        items.sort()
        dur = cand.end_s - cand.start_s
        words = []
        for i, (at, word) in enumerate(items):
            nxt = items[i + 1][0] if i + 1 < len(items) else dur
            s0 = cand.start_s + at
            words.append({"w": word, "s": round(s0, 3), "e": round(min(cand.start_s + nxt - 0.05, s0 + 1.2), 3)})
        cand.scores = {**(cand.scores or {}), "hype_words": words}
        audit.log(s, "operator", "clip", clip.id, "clip.words_set", count=len(words))
        click.echo(f"{short(clip.id)}: {len(words)} words")


@clip.command("refinish")
@click.argument("cids", nargs=-1, required=True)
def clip_refinish(cids) -> None:
    """Redo the final edit of approved clips that aren't queued or posted yet. Takes minutes per clip."""
    from . import finish
    ids = []
    with session_scope() as s:
        for cid in cids:
            c = resolve(s, Clip, cid)
            try:
                finish.again(s, c)
            except ValueError as e:
                raise click.ClickException(f"{short(c.id)}: {e}") from None
            ids.append(c.id)
    for i in ids:
        finish.finish_clip(i, click.echo)


@clip.command("version")
@click.argument("cid")
@click.argument("platform", type=click.Choice(["youtube", "instagram"]))
@click.argument("video", type=click.Path(exists=True, dir_okay=False))
@click.argument("title")
def clip_version(cid: str, platform: str, video: str, title: str) -> None:
    """Use a different cut and title of this clip on one platform. The video must be in DATA_DIR/media."""
    from . import versions
    with session_scope() as s:
        c = resolve(s, Clip, cid)
        try:
            v = versions.put(s, c, platform, Path(video), title)
        except ValueError as e:
            raise click.ClickException(str(e)) from None
        click.echo(f"{short(c.id)} on {platform}: {v['title']!r} ({v['duration']:.1f}s)")


@clip.command("show")
@click.argument("cid")
def clip_show(cid: str) -> None:
    from .storage import storage
    with session_scope() as s:
        c = resolve(s, Clip, cid)
        cand = s.get(ClipCandidate, c.candidate_id)
        click.echo(json.dumps({
            "id": str(c.id), "state": c.state, "title": c.title, "caption": c.caption_text,
            "file": str(storage().path(c.render_key)) if c.render_key else None,
            "window": [cand.start_s, cand.end_s], "scores": cand.scores, "qa": c.qa_report,
            "transcript": cand.transcript, "last_error": c.last_error,
        }, indent=2, default=str))


@clip.command("approve")
@click.argument("cids", nargs=-1, required=True)
@click.option("--caption", default=None, help="Replace the caption before approving.")
def clip_approve(cids, caption) -> None:
    """H3: you watched the clip (preview) and approve it."""
    with session_scope() as s:
        for cid in cids:
            c = resolve(s, Clip, cid)
            r = publish.approve_clip(s, c, caption=caption)
            click.echo(f"{short(c.id)} -> {r}")


@clip.command("reject")
@click.argument("cids", nargs=-1, required=True)
@click.option("--note", default="")
def clip_reject(cids, note) -> None:
    with session_scope() as s:
        for cid in cids:
            c = resolve(s, Clip, cid)
            publish.reject_clip(s, c, note=note)
            click.echo(f"{short(c.id)} discarded")


@clip.command("retry")
@click.argument("cid")
def clip_retry(cid: str) -> None:
    """NEEDS_HUMAN -> SELECTED (re-render) after you fixed the cause."""
    from .transitions import transition
    with session_scope() as s:
        c = resolve(s, Clip, cid)
        c.render_attempts = 0
        transition(s, c, "SELECTED", "operator", reason="operator retry")
        click.echo("queued for re-render")


@clip.command("rerender")
@click.argument("cids", nargs=-1)
@click.option("--campaign", "camp_id", help="Every clip of this campaign still awaiting approval.")
def clip_rerender(cids, camp_id) -> None:
    """AWAITING_APPROVAL -> SELECTED: render again (new style or fixed code). The clip goes
    back through QA and needs your approval again."""
    from .transitions import transition
    with session_scope() as s:
        clips = [resolve(s, Clip, cid) for cid in cids]
        if camp_id:
            camp = resolve(s, Campaign, camp_id)
            clips += s.scalars(select(Clip).where(Clip.campaign_id == camp.id,
                                                  Clip.state == "AWAITING_APPROVAL")).all()
        if not clips:
            raise click.ClickException("no clips given")
        for c in clips:
            c.render_attempts, c.reedits = 0, 0
            transition(s, c, "SELECTED", "operator", reason="operator re-render")
            click.echo(f"{short(c.id)} queued for re-render")


@clip.command("requeue")
@click.argument("cid")
def clip_requeue(cid: str) -> None:
    """NEEDS_HUMAN -> AWAITING_APPROVAL: send a rendered clip back to the approval inbox."""
    from .transitions import transition
    with session_scope() as s:
        c = resolve(s, Clip, cid)
        if not (c.qa_report or {}).get("passed"):
            raise click.ClickException("clip has no passing QA report; use `clip retry` to re-render")
        for p in s.scalars(select(Post).where(Post.clip_id == c.id, Post.status.in_(
                ("CANCELLED", "BLOCKED", "FAILED", "UNKNOWN")))).all():
            p.idempotency_key = f"{p.idempotency_key}:retired:{short(uuid.uuid4())}"
        transition(s, c, "AWAITING_APPROVAL", "operator", reason="requeued")
        for a in s.scalars(select(Approval).where(Approval.entity_id == c.id, Approval.kind == "CLIP",
                                                  Approval.decision == "approved")).all():
            a.decision = "superseded"
        audit.request_approval(s, "clip", c.id, "CLIP", f"(requeued) {c.title}")
        click.echo("back in the approval inbox")


# ------------------------------------------------------------------ posting

@main.group()
def post() -> None:
    """Record posts you made by hand (L1) or TikTok drafts you published."""


@post.command("mark")
@click.argument("cid")
@click.option("--account", "aid", required=True)
@click.option("--url", required=True)
def post_mark(cid, aid, url) -> None:
    """L1: you posted clip CID on ACCOUNT by hand; record the link and build the submission pack."""
    with session_scope() as s:
        c = resolve(s, Clip, cid)
        a = resolve(s, PlatformAccount, aid)
        try:
            p = publish.record_manual_post(s, c, a, url)
        except ValueError as e:
            raise click.ClickException(str(e))
        sub = s.scalars(select(Submission).where(Submission.post_id == p.id)).first()
        click.echo(f"recorded. Submission pack {short(sub.id)}: agent submission show {short(sub.id)}")


@post.command("mark-live")
@click.argument("pid")
@click.option("--url", required=True)
def post_mark_live(pid, url) -> None:
    """You tapped Post on a TikTok draft; record its public URL."""
    with session_scope() as s:
        p = resolve(s, Post, pid)
        publish.mark_published(s, p, url, "operator")
        click.echo("recorded.")


@main.command()
def posts() -> None:
    """Posts and the schedule."""
    with session_scope() as s:
        for p in s.scalars(select(Post).order_by(Post.scheduled_for.desc().nulls_last())).all():
            a = s.get(PlatformAccount, p.account_id)
            click.echo(f"{short(p.id)}  {p.status:<10} {p.mode:<8} {p.platform:<9} @{a.handle:<16} "
                       f"{p.scheduled_for or ''} {p.url or ''} {p.last_error or ''}")


# ------------------------------------------------------------------ submissions

@main.group(name="submission")
def submission_grp() -> None:
    """Submission packs and CR review outcomes."""


@submission_grp.command("list")
def submission_list() -> None:
    with session_scope() as s:
        for x in s.scalars(select(Submission)).all():
            click.echo(f"{short(x.id)}  {x.status:<10} {x.pack.get('platform')} {x.pack.get('post_url')} "
                       f"views {x.views_verified} earned ${(x.earnings_cents or 0) / 100:.2f} "
                       f"{x.rejection_reason or ''}")


@submission_grp.command("show")
@click.argument("sid")
def submission_show(sid: str) -> None:
    with session_scope() as s:
        click.echo(json.dumps(resolve(s, Submission, sid).pack, indent=2))


@submission_grp.command("confirm")
@click.argument("sid")
def submission_confirm(sid: str) -> None:
    """H7: you submitted the post in CR."""
    with session_scope() as s:
        x = resolve(s, Submission, sid)
        try:
            submission.confirm_submitted(s, x, human_confirmed=True)
        except PermissionError as e:
            raise click.ClickException(str(e))
        click.echo("marked SUBMITTED / UNDER_REVIEW")


@submission_grp.command("review")
@click.argument("sid")
@click.option("--outcome", type=click.Choice(["approved", "rejected", "paid"]), required=True)
@click.option("--reason", default="")
@click.option("--views", type=int, default=None)
@click.option("--earnings", type=float, default=None, help="USD")
def submission_review(sid, outcome, reason, views, earnings) -> None:
    """Record CR's decision."""
    with session_scope() as s:
        submission.record_review(s, resolve(s, Submission, sid), outcome, reason, views, earnings)
        click.echo("recorded")


@submission_grp.command("appeal")
@click.argument("sid")
@click.option("--note", default="")
def submission_appeal(sid, note) -> None:
    """H8: appeal a rejection (CR allows one)."""
    with session_scope() as s:
        try:
            submission.appeal(s, resolve(s, Submission, sid), note)
        except ValueError as e:
            raise click.ClickException(str(e))
        click.echo("appealed")


@submission_grp.command("close")
@click.argument("sid")
def submission_close(sid) -> None:
    with session_scope() as s:
        submission.close(s, resolve(s, Submission, sid))
        click.echo("closed")


@main.command()
@click.option("--cr-balance", type=float, required=True, help="Balance shown in CR (USD).")
def reconcile(cr_balance: float) -> None:
    """Weekly: compare tracked earnings with the CR balance."""
    with session_scope() as s:
        click.echo(json.dumps(submission.reconcile(s, cr_balance), indent=2))


# ------------------------------------------------------------------ incidents, compliance, secrets

@main.command()
def incidents() -> None:
    with session_scope() as s:
        for i in s.scalars(select(Incident).where(Incident.resolved_at.is_(None))
                           .order_by(Incident.opened_at.desc())).all():
            click.echo(f"{short(i.id)}  {i.severity:<8} {i.error_class:<16} {i.entity_type} "
                       f"{short(i.entity_id) if i.entity_id else ''}  {i.message[:120]}")


@main.command("resolve-incident")
@click.argument("iid")
@click.option("--note", default="resolved")
def resolve_incident(iid, note) -> None:
    with session_scope() as s:
        i = resolve(s, Incident, iid)
        i.resolved_at, i.resolution = utcnow(), note
        audit.log(s, "operator", "incident", i.id, "incident.resolved", note=note)
        click.echo("resolved")


@main.group()
def compliance() -> None:
    """Record Phase 0 decisions that unlock features."""


@compliance.command("cr-confirmation")
@click.option("--evidence", required=True, help="Where the written CR answer is saved (docs/compliance/...).")
@click.option("--off", is_flag=True)
def compliance_cr(evidence, off) -> None:
    """Record CR's WRITTEN confirmation that tool-assisted posting/submission is acceptable."""
    with session_scope() as s:
        s.merge(SystemFlag(key="cr_written_confirmation", value={"on": not off, "evidence": evidence}))
        audit.log(s, "operator", "system", None, "compliance.cr_confirmation", on=not off, evidence=evidence)
        click.echo("recorded")


@compliance.command("l3-allow")
@click.argument("cids", nargs=-1)
def compliance_l3(cids) -> None:
    """Set the campaign allow-list for L3 auto-publish (still needs AUTONOMY_LEVEL=L3, AUTO_PUBLISH=true)."""
    with session_scope() as s:
        ids = [str(resolve(s, Campaign, c).id) for c in cids]
        s.merge(SystemFlag(key="l3_allow_list", value={"campaign_ids": ids}))
        audit.log(s, "operator", "system", None, "compliance.l3_allow_list", campaign_ids=ids)
        click.echo(f"allow-list: {ids}")


@main.group()
def secrets() -> None:
    """Key management."""


@secrets.command("new-kek")
def secrets_new_kek() -> None:
    """Print a new 256-bit key-encryption key. Put it in your secrets manager as CLIPAGENT_KEK."""
    from .crypto import new_kek_b64
    click.echo(new_kek_b64())


@main.command()
@click.option("--days", default=None, type=int, help="Default: RAW_SOURCE_RETENTION_DAYS (30).")
@click.option("--yes", is_flag=True, help="Delete without asking.")
def cleanup(days, yes) -> None:
    """Delete raw third-party source files N days after their campaign ended."""
    from .storage import storage
    days = days or get_settings().raw_source_retention_days
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    with session_scope() as s:
        targets = []
        for a in s.scalars(select(SourceAsset).join(Campaign).where(
                Campaign.state.in_(("ARCHIVED", "EXPIRED", "EXHAUSTED")))).all():
            c = s.get(Campaign, a.campaign_id)
            ended = c.deadline_at or c.last_seen_at
            ended = ended if ended.tzinfo else ended.replace(tzinfo=timezone.utc)
            if ended < cutoff and a.storage_key and storage().exists(a.storage_key):
                targets.append(a)
        if not targets:
            click.echo("nothing to delete")
            return
        for a in targets:
            click.echo(f"  {storage().path(a.storage_key)}")
        if not yes and not click.confirm(f"Delete {len(targets)} raw source file(s)? Rendered clips are kept."):
            return
        for a in targets:
            storage().path(a.storage_key).unlink(missing_ok=True)
            audit.log(s, "operator", "asset", a.id, "asset.raw_deleted")
            a.storage_key = None
        click.echo("deleted")


@main.command()
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", default=8000, show_default=True)
def serve(host: str, port: int) -> None:
    """Dashboard and review page (http://127.0.0.1:8000)."""
    import os

    import uvicorn
    if host not in ("127.0.0.1", "localhost", "::1") and len(os.environ.get("DASHBOARD_TOKEN", "")) < 20:
        raise click.ClickException("Set DASHBOARD_TOKEN (20+ characters) before opening the dashboard to other machines.")
    uvicorn.run("clipagent.api.app:app", host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
