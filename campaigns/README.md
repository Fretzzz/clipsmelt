# Campaign files

One JSON file per campaign. Copy `TEMPLATE.json` to `<short-name>.json`, fill it in from the
campaign page, then:

```powershell
.\.venv\Scripts\agent campaign add campaigns\<short-name>.json
```

Re-running `campaign add` on an edited file refreshes it. If a rule changed on an active
campaign, the campaign pauses until you review the diff (`agent campaign show <id>`) and run
`agent campaign reapprove <id>`.

| Field | Notes |
|---|---|
| `external_id` | Any stable id; the slug or id from the campaign URL works. |
| `cpm_usd` | Reward per 1,000 views. Used for ranking. |
| `budget_remaining_usd`, `burn_usd_per_day` | Optional. Campaigns with under 2 days of runway are skipped. |
| `platforms` | Only these get clips: `youtube`, `tiktok`, `instagram`, `x`. |
| `min_len_s`, `max_len_s` | Clip length bounds from the brief. |
| `ai_allowed` | `true`, `false`, or `null` (unknown, treated as not allowed). Captions, cuts and reframing are not "AI content"; AI voices, faces and lip-sync are. |
| `disclosure_required` | `true` if the brief asks for #ad / paid-partnership labels. API posting is then refused where the label can't be set, so you post those by hand. |
| `rules.required_hashtags` / `required_mentions` | Added to every caption; QA fails a clip without them. |
| `rules.required_on_screen_text` | Burned into the top of every clip. |
| `rules.banned_topics` / `banned_words` | Windows mentioning these are dropped. |
| `rules.watermark` | Small text bottom-right, e.g. your handle. Empty for none. |
| `sources[].location` | Campaign-provided footage only. Social-platform URLs are refused. |
| `sources[].permission_basis` | `campaign_provided`, `written_permission`, or `open_license`. |
| `sources[].permission_evidence` | Required: the brief link or the quoted sentence that allows clipping. |
| `sources[].transcript` | Optional `.srt`/`.vtt` from the campaign; skips transcription. |
