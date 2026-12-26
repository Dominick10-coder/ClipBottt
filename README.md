# ClipBot

Your personal clipping agent. It runs in the background on Windows and:

- **Scans Content Rewards** every 2 hours for campaigns (rate per 1K, cap, budget left) and flags ones in your niche.
- **Watches Twitch** every 5 minutes: your watchlist, streamers who have campaigns, and the top sports / Just Chatting
  streams for **sports reactions** (watch parties, "reacts", NBA/NFL/2K…).
- **Scores** every opportunity and **alerts you** on Discord + Windows toast (deduped, max 12/hour).
- **Writes Obsidian notes**: `Campaign Tracker.md`, `Live Now.md`, `Daily/YYYY-MM-DD.md`.

Streamers only: anything that looks like a pirated TV/league restream is labelled ⚠️ and never alerted on.

- **Finds clip-worthy moments** (Phase 2) for watchlist/campaign streamers: chat explosions, viewer-made Twitch clips and
  loudness jumps → local transcript (faster-whisper) → Claude score, explanation and 3 hooks → **Clip Queue.md** and
  the dashboard at **http://localhost:8765**.

- **Cuts clips** (Phase 3): ✂ Clip on a moment opens the clip studio (VOD preview, start/end, layout, hook, editable
  captions) and renders a 1080×1920 MP4 with word-pop captions and the hook. Moments Claude scores 80+ are
  **auto-drafted**. Clips land in `clips\` and in **Clip Log.md**.

- **Posts** (Phase 4) only when you click **🚀 Approve & Post**: YouTube Shorts and Instagram Reels publish directly,
  TikTok clips go to your **TikTok drafts** and you post them from the app. Views tracked at 1h / 24h / 7d, campaign
  submission reminders, and a **weekly earnings report** (`Weekly/YYYY-Www.md`).

Status: **Phases 1-4** built. Posting is tested end-to-end once each account is connected (🔌 Accounts tab).

---

## Setup

1. **Python 3.12** (already installed on this PC). Create the environment once:
   ```powershell
   cd "C:\Users\Dom LaDuca\ClipBot"
   py -3.12 -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```
2. **Secrets** go in `.env` (never commit it; `.gitignore` already excludes it). See the keys section below.
3. **Settings** go in `config.yaml`: Obsidian path, watchlist, viewer minimums, keywords, scoring weights.
4. **Test run** (prints alerts instead of sending them, writes notes to `data\dryrun_notes`):
   ```powershell
   .\.venv\Scripts\python.exe -m clipbot --once --dry-run
   ```
5. **Run for real** (tray icon appears near the clock):
   ```powershell
   .\.venv\Scripts\pythonw.exe -m clipbot
   ```
6. **Start at login:**
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\install_startup.ps1          # add
   powershell -ExecutionPolicy Bypass -File .\install_startup.ps1 -Remove  # remove
   ```

**Tray menu:** status line · Pause/Resume · **Open dashboard** (also: double-click the icon) · Scan now · Open notes folder · Open log · Quit.
Logs: `logs\clipbot.log` (rotates at 2 MB, keeps 5). Database: `data\clipbot.db`.

---

## API keys (`.env`)

| Key | Needed for | How to get it |
|---|---|---|
| `TWITCH_CLIENT_ID`, `TWITCH_CLIENT_SECRET` | Phase 1 (live checks) | [dev.twitch.tv/console](https://dev.twitch.tv/console) → Register Your Application → name "ClipBot", OAuth redirect `http://localhost`, category "Application Integration" → **Manage** → copy Client ID → **New Secret**. |
| `DISCORD_WEBHOOK_URL` | Phase 1 (alerts) | Discord server → channel ⚙️ **Edit Channel** → **Integrations** → **Webhooks** → **New Webhook** → **Copy Webhook URL**. |
| `ANTHROPIC_API_KEY` | Phase 2 (moment scoring) | [console.anthropic.com](https://console.anthropic.com) → **API Keys** → Create Key. Usage is billed per token; set a monthly spend limit in the console. |
| `YOUTUBE_API_KEY` + OAuth client | Phase 4 (Shorts upload + view counts) | [console.cloud.google.com](https://console.cloud.google.com) → new project → enable **YouTube Data API v3** → Credentials. Uploading needs an **OAuth client (Desktop app)**, not just an API key. Default quota: 10,000 units/day; one upload costs about 1,600. |
| TikTok | Phase 4 | [developers.tiktok.com](https://developers.tiktok.com) → create app → add **Content Posting API**. Until TikTok **audits** your app, posts can only be **private** (SELF_ONLY). Apply early. |
| Instagram | Phase 4 | Needs an Instagram **Business or Creator** account linked to a Facebook Page, plus a Meta developer app with `instagram_content_publish`. |
| `KICK_CLIENT_ID/SECRET` | optional | Not used yet (all current streamers are on Twitch). |

If you ever paste a key somewhere public, rotate it (Twitch: **New Secret**; Discord: delete and recreate the webhook).

---

## How it decides things

**Campaign "matches your niche"** if it mentions a watchlist streamer, is linked to a Twitch partner named in its title
(e.g. "$7,500 Emiru Clipping Campaign" → `emiru`), is in a category listed in `campaigns.match_categories`, or contains a
`match_keywords` word. Wrong streamer link? Add the login to `campaigns.ignore_streamer_links`. Missing link? Add it to
`campaigns.streamer_links`.

**Stream score (0-100)** = money × viewers × sports
- money: no campaign → 0.25 ("no paid campaign" label, never hidden); with a campaign → 0.25 + 0.75 × rate × budget-left
- viewers: log scale, 100k = 1.0, 10k = 0.8, 1k = 0.6
- sports: sports reaction = 1.0, unrelated = 0.5

**Campaign score (0-100)** = rate (vs $3/1K) × budget left × cap per post × niche match.

**Alerts** (each fires once):
- new niche campaign
- niche campaign under 20% budget
- watchlist / campaign streamer goes live (🏀 version if it's a sports reaction, plus a follow-up if they switch to one)
- any other sports reaction over 20,000 viewers.

On the very first run you get one "ClipBot is running" summary instead of dozens of alerts.

---

## Content Rewards: what we can and can't see

Checked 2026-12-02. `robots.txt` allows `/c/discover` and `/c/campaigns/*` and **disallows `/api/`**, so ClipBot reads only
the public Discover page (once per 2h, cached 30 min, 5s between requests, honest User-Agent) and never calls their API.
- ✅ rate per 1K, cap per post, budget total/left, platforms, category, "requires application"
- ⚠️ only the campaigns the page shows on first load (~85-90), not ones behind "load more"
- ⚠️ the **full rules/brief need a login**; notes show the public summary and link to the campaign page
- If their page format changes, you get one Discord alert per day ("ClipBot can't read content_rewards").

## Moment finder (Phase 2)

1. **Signals.** ClipBot reads chat of live watchlist/campaign streamers **anonymously and read-only** (it never sends
   messages) and flags a *chat spike* when a 15-second window has 3× the usual messages (and at least 25). Every 15
   minutes it also pulls the top **viewer-made clips** of the last 24h from the official Get Clips API.
2. **Compliance gate.** Audio is downloaded **only** for streamers with an active paid campaign or listed in
   `compliance.allowed_streamers`. Others still show up (🔒) with chat/clip signals, but nothing is downloaded.
3. **Audio + transcript.** For allowed streamers: ~60 s of **audio only** from the stream's VOD (yt-dlp), loudness
   measured, transcribed locally with faster-whisper `small.en` on the CPU (~5 s per minute of audio). The audio file
   is deleted right after. Needs public VODs: if a streamer has VODs off or sub-only, the moment shows "📼 no VOD".
4. **Claude.** Moments with a decent signal score go to **Claude Haiku 5.5** (~$0.0003 each). If Haiku rates it 70+,
   **Claude Opus 5.5** re-scores it (~$0.01 each) with better judgment and hooks. Daily cap:
   `moments.claude.daily_budget_usd` (default $0.50). If the key is rejected or credit runs out you get one Discord alert.
5. **Output.** Dashboard (score, why, 3 hooks, suggested cut, transcript, VOD link at the right second, Star/Dismiss)
   and `Clip Queue.md`. Moments Claude scores 80+ also trigger a 🎬 Discord/toast alert.

## Clipping (Phase 3)

- **Clip studio**: in the dashboard click **✂ Clip** on a transcribed moment (or open `http://localhost:8765/#clip=<id>`;
  Discord alerts link there). Preview the VOD, nudge start/end, pick a hook (or write one), fix caption words, **Render**.
- **Facecam box**: the first time you clip a streamer, click **Load frame** and drag a box around their facecam, then
  **Save box**. It's stored per streamer (`facecam:<login>` in the database) and reused for every clip.
- **Layouts** (1080×1920):
  - *Facecam only*: square face crop over a blurred copy of itself. **Always used for sports reactions and
    Just Chatting**, so a TV/league broadcast or screen share on stream never ends up in your clip.
  - *Stacked*: facecam on top, gameplay below. Only for real games (2K, Madden, Fortnite…).
- **Captions**: 2-3 bold uppercase words at a time, the spoken word in gold, timed from the whisper transcript.
  Edit the text in the studio; same word count keeps exact timing, otherwise timing is spread evenly.
- **Hook**: white box at the top for `clipper.hook_seconds` (default 4s).
- **How it renders**: ffmpeg reads the exact section straight from the VOD stream (frame-accurate, nothing else is
  downloaded) and encodes x264. ~10-30s per 30s clip on this laptop. One render at a time.
- **Auto-drafts**: when Claude scores a moment 80+ and you've saved that streamer's facecam box, a draft renders
  automatically with Claude's cut and first hook, and you get a "🎬 Draft ready" alert. No box yet → the alert tells
  you to draw it. Turn off with `clipper.auto_draft: false`.
- **Compliance**: every frame grab and render re-checks the gate (active campaign or `compliance.allowed_streamers`).

## Posting (Phase 4)

**Rule: nothing is ever posted unless you click ☀ Approve & Post.** Auto-drafts are only rendered.

- **🎬 Clips → 🚀 Approve & Post** shows the video, the campaign, its **required hashtags** (auto-filled from the
  public description; fix and **Save** them per campaign from the campaign's rules page), caption, hashtags,
  YouTube title, the final caption preview with a ✅/⚠ required-tag check, and the platforms. The server refuses
  to post if a required tag is missing.
- **TikTok** (Content Posting API, *Upload*): the clip lands in your TikTok inbox/drafts; open TikTok, tap the
  notification, paste the caption (📈 Posts → Copy caption) and post publicly. TikTok allows **5 unposted drafts
  per 24h**. ClipBot then finds your public post via the Display API (or paste the link yourself) and tracks views.
  Direct posting is not used: unaudited apps can only post *private* videos and need the account set to private.
- **YouTube Shorts**: posts publicly (Google: "Videos uploaded from unverified API projects aren't restricted to
  private"). Quota: 100 uploads/day.
- **Instagram Reels**: Facebook Login route (the only documented way to upload a file from this PC); needs an
  Instagram Creator/Business account linked to a Facebook Page.
- **📈 Posts**: status, views (1h / 24h / 7d / now), estimated net earnings, Copy link/caption, **Mark submitted**,
  link to the campaign page. Discord reminds you to submit each live post (when it goes live, again after 24h).
- **Weekly report** (Obsidian `ClipBot/Weekly/`): views, estimated earnings per campaign (views ÷ 1000 × rate,
  capped per post, minus the 10% fee), best hooks, best streamers, and **earnings per hour**. Your time is counted
  while the dashboard is open and you're active in it (1 minute at a time, idle tabs don't count).
- Tokens are stored in `secrets\` (git-ignored). App keys go in `.env`: `TIKTOK_CLIENT_KEY`, `TIKTOK_CLIENT_SECRET`,
  `META_APP_ID`, `META_APP_SECRET`; YouTube uses `secrets\youtube_client_secret.json`.

## Automatic clipping + daily report

- **ClipBot clips by itself.** Every moment Claude scores at or above `clipper.auto_draft_min_score` (default **55**)
  is rendered automatically, for streamers with an active campaign or in `compliance.allowed_streamers`. It also
  catches up on good moments from the last 48 hours that weren't clipped yet.
- **No facecam box needed.** If you haven't drawn one, ClipBot finds the camera with OpenCV's YuNet face detector
  (the face that stays in the same spot across several frames), grows it into a camera-shaped box and saves it.
  Redraw it in the clip studio if it's ever off. Model file: `models/yunet/face_detection_yunet_2023mar.onnx`.
- **Daily report at 4:00 AM** (`reports.daily_time`): a Discord message, Obsidian note `ClipBot/Reports/<date>`, and
  a folder `clips/Ready to post/<date>/` with every new clip plus a `.txt` caption (hook, campaign's required
  hashtags, your defaults, and the campaign link to submit to). Clips tab: **Send report now** and
  **Open today's Ready to post folder**. If the PC was asleep at 4:00 AM, the report is sent when it wakes (up to 12 hours late).
- **Discover tab** lists everyone live on Twitch (and YouTube with `YOUTUBE_API_KEY`); **Watch** adds a streamer.

## Twitch limits

Helix allows 800 requests/minute per app. A full ClipBot check uses about 10-15 requests every 5 minutes.

---

## Tests
```powershell
.\.venv\Scripts\python.exe -m pytest
```
Covers scoring, sports/restream detection, campaign → streamer linking, the Content Rewards parser, the Obsidian writer, chat-spike detection, loudness, moment merging, Claude cost/budget math, the Clip Queue note and the job scheduler.

## Code layout
```
clipbot/
  main.py        tray app + scheduler + CLI (--once, --dry-run)
  engine.py      the core loop: campaign scan, stream check, alerts, notes
  config.py db.py http.py scoring.py
  scanner/       base.py (plug-in interface) + content_rewards.py
  monitor/       twitch.py (Helix) + sports_detect.py
  notify/        Discord webhook + Windows toast + dedupe/rate cap
  obsidian/      note renderers + atomic writer
  compliance.py  the download gate (campaign or allowed policy)
  moments/       chat.py (IRC + spikes), media.py (yt-dlp/ffmpeg/loudness), transcribe.py,
                 scorer.py (Claude Haiku -> Opus), pipeline.py
  dashboard/     FastAPI app + index.html (localhost only)
  clipper/       layout.py (9:16 filter graphs + watch-party rule), captions.py (ASS word-pop), render.py (queue)
  poster/        compose.py (captions/hashtags/earnings), tiktok.py, youtube.py, instagram.py, manager.py (queue,
                 view tracking, reminders), base.py (tokens + localhost sign-in)
tests/
```
To add another marketplace: subclass `CampaignScanner` in `clipbot/scanner/`, return `Campaign` objects, and add it to
`Engine.scanners`.
