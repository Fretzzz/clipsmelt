<div align="center">

# 🎬 Clip Agent

**Turns long footage into finished vertical clips, posts them, and submits them for payment.**

You approve the clips. It does the rest.

![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-dashboard-009688?logo=fastapi&logoColor=white)
![FFmpeg](https://img.shields.io/badge/FFmpeg-video-007808?logo=ffmpeg&logoColor=white)
![Platforms](https://img.shields.io/badge/posts_to-YouTube_%C2%B7_Instagram-FF0033)

<img src="docs/images/dashboard.png" alt="The Clip Agent dashboard with three demo clips waiting for review" width="860">

</div>

Clip Agent is a self-hosted tool for clipping campaigns, where brands pay creators per 1,000 views
(built around [Content Rewards](https://contentrewards.com)). Give it the footage a campaign provides and it
finds the best moments, edits them, checks them against the campaign's rules and posts them to your own accounts
through the platforms' official APIs.

## How it works

```mermaid
flowchart LR
    A[Campaign footage] --> B[Transcribe<br>and find moments]
    B --> C[Edit to 9:16]
    C --> D[Quality and<br>rule checks]
    D --> E{You approve}
    E -->|yes| F[Final edit]
    E -->|no| X[Discarded]
    F --> G[Posting queue]
    G --> H[YouTube<br>Instagram]
    H --> I[Submitted<br>for payout]
```

## What it does

| | |
|---|---|
| 🔎 **Finds the moments** | Transcribes with Whisper, then scores windows by what is said and how loud it gets |
| ✂️ **Edits for the feed** | Best 1.5 seconds first, a short title with the stakes, 9:16 framing and levelled sound |
| 💬 **Captions every word** | One word at a time, placed away from faces, cards and prices |
| ✅ **Checks the rules** | Length, required tags, banned topics, repeats and loudness, before anything can go out |
| 📅 **Posts on a schedule** | Daily limits, gaps between posts and the hours your audience is awake |
| 🤖 **Autopilot** | Optional, chosen per campaign: approved clips are edited, posted and submitted with no more clicks |
| ⏸ **Pauses instantly** | One button stops everything, or just one account |

## Quick start

You need **Python 3.11+** and **[FFmpeg](https://ffmpeg.org/download.html)** on your PATH. The commands are for Windows PowerShell.

```powershell
git clone https://github.com/Fretzzz/clip-agent.git
cd clip-agent
python -m venv .venv
.\.venv\Scripts\python -m pip install -e ".[whisper,llm,dev]"
copy .env.example .env
.\.venv\Scripts\agent secrets new-kek
```

Paste the key from the last command into `CLIPAGENT_KEK` in `.env`. It encrypts your account tokens.

**Try it on demo footage.** Nothing is posted: test mode is on by default.

```powershell
.\.venv\Scripts\python scripts\make_fixture.py examples\fixture\source.mp4
.\.venv\Scripts\agent account add youtube yourhandle --niche productivity --history
.\.venv\Scripts\agent account tasks <account-id>
.\.venv\Scripts\agent account done <task-id> <task-id> <task-id> <task-id> <task-id>
.\.venv\Scripts\agent account verify-cr <account-id>
.\.venv\Scripts\agent campaign add examples\campaign.example.json
.\.venv\Scripts\agent campaign accept <campaign-id>
.\.venv\Scripts\agent tick
.\.venv\Scripts\agent serve
```

Then open <http://127.0.0.1:8000>.

Clips are only made for accounts that are set up, so the account steps come first. For the demo a made-up handle is
fine; with a real account, do each task before you tick it off.

> The final edit also needs [Node.js 22](https://nodejs.org) and the
> [video-edit skill](https://github.com/tenfoldmarc/video-edit-skill) in `~/.claude/skills/video-edit`.
> Finding moments, previews and review work without them.

## Everyday use

| Command | What it does |
|---|---|
| `agent serve` | Opens the dashboard |
| `agent run` | Keeps finding, editing and checking clips |
| `agent poster` | Posts the queue and keeps logins fresh |
| `agent status` | Shows what's waiting, posted and earning |
| `agent halt` / `agent resume` | Stops everything / starts again |

**Add a campaign:** copy [`campaigns/TEMPLATE.json`](campaigns/TEMPLATE.json), fill it in from the brief and run
`agent campaign add`. Every field is explained in [`campaigns/README.md`](campaigns/README.md).

**Connect an account:** open **Accounts** in the dashboard. You sign in on Google's or Meta's own page; this tool
never sees your password.

<details>
<summary><b>Autopilot in detail</b></summary>

Off until you switch it on, for the campaigns you tick. It then:

1. checks each preview with Claude against the brief, writes the title, and approves or rejects it;
2. makes the final edit and checks the finished video again;
3. queues it on every connected account the campaign accepts, within the daily limits;
4. submits the post in Content Rewards, if you ticked that.

Without an Anthropic API key the checks by Claude are off: you approve the clips and the rest still runs.
Step 4 needs `pip install playwright` and one sign-in with `agent cr-login`. If a sign-in page or a human check
appears, it stops and tells you.

</details>

<details>
<summary><b>Run it on a server</b></summary>

An x86-64 server with Ubuntu 24.04, about 4 CPUs and 8 GB of memory, with your SSH key on it:

```powershell
.\.venv\Scripts\python deploy\move.py check root@SERVER
.\.venv\Scripts\python deploy\move.py prepare root@SERVER
.\.venv\Scripts\python deploy\move.py switch root@SERVER
```

`switch` stops the copy on your PC, so two copies never post the same clip.

</details>

## What it won't do

- Create, buy or rotate accounts
- Automate likes, follows, comments or views
- Download from YouTube, TikTok, Instagram, Twitch or X: only footage you have permission to use
- Ask for passwords, or get around CAPTCHAs and two-step checks
- Move money or touch payouts

You're responsible for following each campaign's rules and each platform's terms.

## Status

| Part | State |
|---|---|
| Finding, editing, checking and reviewing clips | Working |
| Instagram posting | Working, used for real posts |
| YouTube posting | Built and connected, first real upload still to come |
| TikTok | Uploads drafts; not tried with a real account yet |
| Server version | Built, not tried on a real server yet |

## Project layout

```
clipagent/
  media/         transcription, moment finding, editing, captions, quality checks
  publishers/    YouTube, Instagram and TikTok, official APIs only
  api/           the dashboard
  policy.py      the checks in front of every action
  autopilot.py   hands-off mode
campaigns/       campaign files (yours stay on your PC)
deploy/          server setup
tests/           run with: python -m pytest -q
```

**Contributing?** Turn on the guard that blocks keys and private files from being committed:

```powershell
git config core.hooksPath .githooks
```
