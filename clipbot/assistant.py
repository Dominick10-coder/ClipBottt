"""ClipBot's chat assistant (the bubble in the dashboard).

Claude Haiku answers questions and runs commands by calling the tools below, which read ClipBot's own
database/log and call the same functions the dashboard buttons use. Deliberately missing: posting anything,
reading secrets, editing code or config. It has its own daily spend cap, separate from clip scoring.
"""
from __future__ import annotations

import json
import logging
import re
import threading
from datetime import date, datetime, timedelta, timezone

import anthropic

from clipbot.config import ROOT
from clipbot.db import iso, utcnow

log = logging.getLogger(__name__)

MODEL = "claude-haiku-5-5"
PRICE_IN, PRICE_OUT = 0.10, 0.50          # $ per 1M tokens
MAX_TOOL_ROUNDS = 8
HISTORY_TURNS = 12                         # earlier exchanges kept as context (text only)
CORE = ("jynxzi", "jankyrondo", "kaicenat", "plaqueboymax", "lacy", "clix", "stableronaldo", "jasontheween",
        "lospollostv", "adapt", "sketch", "fanum", "duke")

SYSTEM = """You are ClipBot's built-in assistant, a chat bubble on the ClipBot dashboard.

ClipBot is the user's personal Windows app that watches Twitch streamers, finds big moments (chat spikes, \
viewer-made clips, loudness jumps), transcribes them, has Claude score them 0-100, and auto-renders vertical clips \
(score 40+) for the user's TikTok clip page, which earns from Content Rewards / Whop campaigns. The user posts \
clips themselves. ClipBot only runs while the PC is awake.

How the pipeline flows: stream check (every 5 min) -> chat spikes / viewer clips become "moments" (status new) -> \
moment processing (every 2 min, 3 at a time): compliance gate (blocked = not an allowed streamer), find the VOD \
(no_vod = VODs off or deleted), download ~1 min of audio, transcribe, score with Claude -> scored moments at 40+ \
get a clip queued -> the renderer makes the mp4 (queued -> rendering -> done / failed / skipped). Moments older \
than 72h expire. Failed renders usually mean the VOD was deleted (common with Lacy) or the PC slept mid-render.

Your job: answer the user's questions about ClipBot and run their commands, using your tools. Always check with a \
tool instead of guessing; if a tool can't tell you something, say so plainly. You can pause/resume ClipBot, retry \
or skip clips, retry/re-send TikTok uploads, and trigger a scan.

Hard limits (explain them if asked):
- You never post or publish anything. Posting always needs the user's own "Approve & Post" click or manual post.
- You can't read API keys/.env, change settings, or edit ClipBot's code. For bugs or new features, tell the user to \
ask Claude Code (the coding assistant in their terminal) and give them a one-line description of the problem to paste.
- Campaign rules matter: streamers only, never TV/league broadcast footage.

Style: the user reads you in a small chat window. Be short and plain, like a helpful friend: 1-4 short sentences \
or a tight list. Lead with the answer. Use clip numbers (#123) so they can find them in the Clips tab. Times: the \
user is on US Eastern time. Refer to streamers by name; don't guess pronouns (Lacy is he/him). No markdown \
headings or tables; **bold** and simple "- " lists are fine."""


def _tool(name: str, description: str, props: dict | None = None, required: list[str] | None = None) -> dict:
    return {"name": name, "description": description,
            "input_schema": {"type": "object", "properties": props or {}, "required": required or [],
                             "additionalProperties": False}}


TOOLS = [
    _tool("get_status", "Overall health: running or paused, last result of each background job, how many moments are "
          "waiting / processed, the render queue, newest clip, Claude spend today and total."),
    _tool("live_streamers", "Which streamers are live on Twitch right now (game, viewers, how long, title). "
          "Defaults to the streamers ClipBot cares about plus everyone it tracked recently.",
          {"logins": {"type": "array", "items": {"type": "string"},
                      "description": "Optional Twitch logins to check, e.g. ['jynxzi']"}}),
    _tool("list_clips", "Rendered or pending clips, best score first (or newest first).",
          {"status": {"type": "string", "enum": ["any", "done", "queued", "rendering", "failed", "skipped"]},
           "streamer": {"type": "string", "description": "Twitch login, optional"},
           "hours": {"type": "number", "description": "Only clips made in the last N hours (default 48)"},
           "order": {"type": "string", "enum": ["score", "newest"]},
           "limit": {"type": "integer", "description": "Max rows, default 10"}}),
    _tool("clip_details", "Everything about one clip: its moment, score, Claude's reasoning, hook, error, post status.",
          {"clip_id": {"type": "integer"}}, ["clip_id"]),
    _tool("list_moments", "Detected moments and what happened to them (why not clipped, errors).",
          {"status": {"type": "string", "enum": ["any", "new", "scored", "failed", "blocked", "no_vod", "expired"]},
           "streamer": {"type": "string"}, "hours": {"type": "number", "description": "default 24"},
           "limit": {"type": "integer", "description": "default 10"}}),
    _tool("list_posts", "Recent TikTok/YouTube posts and drafts: status, views, likes, whether submitted to a campaign.",
          {"limit": {"type": "integer", "description": "default 10"}}),
    _tool("list_campaigns", "Active Content Rewards / Whop campaigns ClipBot knows about (rate, budget left, streamers).",
          {"limit": {"type": "integer", "description": "default 8"}}),
    _tool("recent_alerts", "The latest notifications ClipBot sent (drafts ready, streamers live, problems).",
          {"limit": {"type": "integer", "description": "default 10"}}),
    _tool("recent_log", "Recent lines from ClipBot's log, for diagnosing problems. Default: only warnings and errors.",
          {"lines": {"type": "integer", "description": "default 40, max 150"},
           "contains": {"type": "string", "description": "Only lines containing this text"},
           "all_levels": {"type": "boolean", "description": "Include INFO lines too"}}),
    _tool("pause_clipbot", "Pause ClipBot: stops scanning, chat listening, moment processing and rendering. The dashboard "
          "and this chat stay on. Stays paused through restarts until resumed."),
    _tool("resume_clipbot", "Resume ClipBot after a pause and run a fresh scan right away."),
    _tool("scan_now", "Run a stream/campaign scan immediately instead of waiting for the timer."),
    _tool("retry_clip", "Put a failed or skipped clip back in the render queue.", {"clip_id": {"type": "integer"}}, ["clip_id"]),
    _tool("skip_clip", "Mark a clip as skipped so it leaves the queue / Clips list (reversible with retry_clip).",
          {"clip_id": {"type": "integer"}}, ["clip_id"]),
    _tool("retry_post", "Retry a failed TikTok/YouTube upload, or re-send a TikTok draft that never showed up. "
          "This only re-uploads to the user's drafts/inbox; it never publishes.",
          {"post_id": {"type": "integer"}}, ["post_id"]),
]

_LOG_SECRET = re.compile(r"(?i)(key|token|secret|password|authorization|bearer)\S*\s*[:=]?\s*\S+")


def _local(ts: str | None) -> str:
    if not ts:
        return "-"
    try:
        return datetime.fromisoformat(ts).astimezone().strftime("%a %b %d %I:%M %p").replace(" 0", " ")
    except ValueError:
        return ts


def _since(hours: float) -> str:
    return iso(utcnow() - timedelta(hours=float(hours)))


def _limit(v, default: int, cap: int = 40) -> int:
    try:
        return max(1, min(cap, int(v or default)))
    except (TypeError, ValueError):
        return default


class Assistant:
    def __init__(self, engine):
        self.eng = engine
        self.db = engine.db
        ac = engine.cfg.raw.get("assistant", {}) or {}
        self.daily_budget = float(ac.get("daily_budget_usd", 0.25))
        key = engine.cfg.secret("ANTHROPIC_API_KEY") if hasattr(engine.cfg, "secret") else ""
        self.client = anthropic.Anthropic(api_key=key, timeout=60.0, max_retries=2) if key else None
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ spend + history
    def _spend_key(self) -> str:
        return f"assistant_spend:{date.today().isoformat()}"

    def spent_today(self) -> float:
        return float(self.db.kv_get(self._spend_key(), 0.0))

    def history(self) -> list[dict]:
        return self.db.kv_get("assistant_history", []) or []

    def clear(self) -> None:
        self.db.kv_set("assistant_history", [])

    def _save(self, user: str, reply: str, actions: list[str]) -> None:
        h = self.history()
        h.append({"role": "user", "text": user, "at": iso()})
        h.append({"role": "assistant", "text": reply, "actions": actions, "at": iso()})
        self.db.kv_set("assistant_history", h[-80:])

    # ------------------------------------------------------------------ chat
    def ask(self, text: str) -> dict:
        text = (text or "").strip()[:2000]
        if not text:
            return {"reply": "Type a question or a command, like \"who's live?\" or \"pause\".", "actions": []}
        if self.client is None:
            return {"reply": "I can't reach Claude: there's no ANTHROPIC_API_KEY in ClipBot's .env.", "actions": []}
        if self.spent_today() >= self.daily_budget:
            return {"reply": f"I've hit today's chat budget (${self.daily_budget:.2f}). I'll be back tomorrow, or "
                             f"raise assistant.daily_budget_usd in config.yaml.", "actions": []}
        with self._lock:                               # one conversation at a time
            reply, actions = self._run(text)
        self._save(text, reply, actions)
        return {"reply": reply, "actions": actions}

    def _messages(self, text: str) -> list[dict]:
        msgs: list[dict] = []
        for h in self.history()[-2 * HISTORY_TURNS:]:
            role = "user" if h["role"] == "user" else "assistant"
            body = h["text"] if role == "user" else (h["text"] + (
                f"\n[actions taken: {', '.join(h['actions'])}]" if h.get("actions") else ""))
            if msgs and msgs[-1]["role"] == role:
                msgs[-1]["content"] += "\n" + body
            else:
                msgs.append({"role": role, "content": body})
        if msgs and msgs[0]["role"] != "user":
            msgs.pop(0)
        now = datetime.now().astimezone().strftime("%A %b %d %Y, %I:%M %p %Z")
        msgs.append({"role": "user", "content": f"[{now}] {text}"})
        if len(msgs) >= 2 and msgs[-2]["role"] == "user":       # keep roles alternating
            last = msgs.pop()
            msgs[-1]["content"] += "\n" + last["content"]
        return msgs

    def _run(self, text: str) -> tuple[str, list[str]]:
        msgs = self._messages(text)
        actions: list[str] = []
        spent = 0.0
        try:
            for _round in range(MAX_TOOL_ROUNDS):
                resp = self.client.messages.create(
                    model=MODEL, max_tokens=4000, system=SYSTEM, tools=TOOLS, messages=msgs,
                    output_config={"effort": "low"}, cache_control={"type": "ephemeral"})
                u = resp.usage
                tin = (u.input_tokens or 0) + (getattr(u, "cache_creation_input_tokens", 0) or 0) * 1.25 \
                    + (getattr(u, "cache_read_input_tokens", 0) or 0) * 0.1
                spent += (tin * PRICE_IN + (u.output_tokens or 0) * PRICE_OUT) / 1_000_000
                if resp.stop_reason == "refusal":
                    return "I can't help with that one.", actions
                if resp.stop_reason != "tool_use":
                    reply = "\n".join(b.text for b in resp.content if b.type == "text").strip()
                    return reply or "Done.", actions
                msgs.append({"role": "assistant", "content": resp.content})
                results = []
                for b in resp.content:
                    if b.type != "tool_use":
                        continue
                    out, is_err = self._call_tool(b.name, b.input if isinstance(b.input, dict) else {}, actions)
                    results.append({"type": "tool_result", "tool_use_id": b.id, "content": out, "is_error": is_err})
                msgs.append({"role": "user", "content": results})
            return "That took more steps than I'm allowed. Try asking in smaller pieces.", actions
        except anthropic.AuthenticationError:
            return "Claude rejected ClipBot's API key. Ask Claude Code to check the ANTHROPIC_API_KEY.", actions
        except anthropic.RateLimitError:
            return "Claude is rate-limiting me right now. Try again in a minute.", actions
        except anthropic.BadRequestError as e:
            msg = str(e.message)
            if "credit" in msg.lower() or "balance" in msg.lower():
                return "The Claude API account is out of credit, so I (and clip scoring) can't run. Top it up in the Claude Console.", actions
            log.warning("Assistant bad request: %s", msg)
            return f"Something went wrong talking to Claude ({msg[:120]}).", actions
        except anthropic.APIStatusError as e:
            return f"Claude's API had a problem (error {e.status_code}). Try again shortly.", actions
        except anthropic.APIConnectionError:
            return "I can't reach Claude: no internet connection?", actions
        finally:
            self.db.kv_set(self._spend_key(), round(self.spent_today() + spent, 6))

    # ------------------------------------------------------------------ tools
    def _call_tool(self, name: str, args: dict, actions: list[str]) -> tuple[str, bool]:
        fn = getattr(self, f"t_{name}", None)
        if fn is None:
            return f"Unknown tool {name}", True
        try:
            out = fn(**args)
            if name in ACTION_TOOLS:
                actions.append(out.split("\n")[0][:80])
            return out if isinstance(out, str) else json.dumps(out, default=str), False
        except TypeError as e:
            return f"Bad arguments for {name}: {e}", True
        except Exception as e:
            log.exception("Assistant tool %s failed", name)
            return f"{name} failed: {e}", True

    def t_get_status(self) -> str:
        db, eng = self.db, self.eng
        moments = {r["status"]: r["n"] for r in db.query(
            "SELECT status, count(*) n FROM moments WHERE created_at >= ? GROUP BY status", (_since(24),))}
        clips = {r["status"]: r["n"] for r in db.query("SELECT status, count(*) n FROM clips GROUP BY status")}
        newest = db.query("SELECT id, user_login, hook, created_at FROM clips WHERE status='done' "
                          "ORDER BY id DESC LIMIT 1")
        sc = eng.moments.scorer
        log_tail = (ROOT / "logs" / "clipbot.log")
        stuck = 0
        if log_tail.exists():
            tail = log_tail.read_text(encoding="utf-8", errors="replace").splitlines()[-400:]
            stuck = sum(1 for l in tail if "run_moment_processing" in l and "maximum number of running" in l
                        and l[:13] >= (datetime.now() - timedelta(minutes=30)).strftime("%Y-%m-%d %H"))
        return json.dumps({
            "state": "PAUSED" if eng.paused else "running",
            "jobs_last_result": eng.status,
            "moments_last_24h_by_status": moments,
            "clips_by_status_all_time": clips,
            "newest_done_clip": ({**newest[0], "created_at": _local(newest[0]["created_at"])} if newest else None),
            "moment_processing_overlaps_recently": stuck,
            "claude_scoring_spend_today_usd": round(sc.spent_today(), 4),
            "claude_scoring_daily_budget_usd": sc.daily_budget,
            "claude_total_spend_usd": round(sc.spent_total() + sum(
                float(r["value"]) for r in db.query("SELECT value FROM kv WHERE key LIKE 'assistant_spend:%'")), 3),
            "claude_credit_usd": sc.credit,
            "chat_assistant_spend_today_usd": round(self.spent_today(), 4),
            "now_local": datetime.now().strftime("%a %b %d %I:%M %p"),
        }, default=str)

    def t_live_streamers(self, logins: list[str] | None = None) -> str:
        if not logins:
            recent = [r["user_login"] for r in self.db.query(
                "SELECT DISTINCT user_login FROM moments WHERE created_at >= ? AND status != 'blocked'", (_since(72),))]
            logins = list(dict.fromkeys(list(CORE) + list(self.eng.cfg.watchlist) + recent))
        logins = [l.strip().lower().lstrip("@") for l in logins if l and l.strip()][:100]
        data = self.eng.twitch._helix("/streams", [("user_login", l) for l in logins])["data"]
        now = datetime.now(timezone.utc)
        out = []
        for s in sorted(data, key=lambda s: -s["viewer_count"]):
            started = datetime.fromisoformat(s["started_at"].replace("Z", "+00:00"))
            mins = int((now - started).total_seconds() // 60)
            try:
                from clipbot import compliance
                ok, why = compliance.check(s["user_login"], self.db, self.eng.cfg, s["user_name"])
            except Exception:
                ok, why = None, "unknown"
            out.append({"streamer": s["user_name"], "login": s["user_login"], "game": s["game_name"],
                        "viewers": s["viewer_count"], "live_for": f"{mins // 60}h {mins % 60}m",
                        "title": s["title"][:90], "clipbot_clips_them": ok,
                        **({} if ok else {"not_clipped_because": str(why)[:100]})})
        return json.dumps({"checked": len(logins), "live": out,
                           "note": "Only streamers with clipbot_clips_them=true get clipped; lead with those."})

    def t_list_clips(self, status: str = "any", streamer: str = "", hours: float = 48, order: str = "score",
                     limit: int = 10) -> str:
        sql = ("SELECT k.id, k.user_login, k.status, k.hook, k.error, k.created_at, round(k.end_sec-k.start_sec) secs, "
               "m.final_score score, m.title FROM clips k LEFT JOIN moments m ON m.id=k.moment_id WHERE k.created_at >= ?")
        params: list = [_since(hours or 48)]
        if status and status != "any":
            sql += " AND k.status=?"; params.append(status)
        if streamer:
            sql += " AND k.user_login=?"; params.append(streamer.lower().lstrip("@"))
        sql += " ORDER BY " + ("m.final_score DESC, k.id DESC" if order != "newest" else "k.id DESC") + " LIMIT ?"
        params.append(_limit(limit, 10))
        rows = self.db.query(sql, params)
        for r in rows:
            r["created_at"] = _local(r["created_at"])
            if r.get("error"):
                r["error"] = r["error"][:160]
        return json.dumps({"clips": rows}, default=str)

    def t_clip_details(self, clip_id: int) -> str:
        c = self.db.get_clip(int(clip_id))
        if not c:
            return f"No clip #{clip_id}."
        m = self.db.get_moment(c["moment_id"]) or {}
        posts = self.db.query("SELECT id, platform, status, url, views_latest, submitted, error FROM posts "
                              "WHERE clip_id=? ORDER BY id DESC", (c["id"],))
        return json.dumps({
            "clip": {k: c.get(k) for k in ("id", "user_login", "status", "hook", "layout", "error", "output_path")}
            | {"seconds": round((c["end_sec"] or 0) - (c["start_sec"] or 0)), "created": _local(c.get("created_at"))},
            "moment": {k: m.get(k) for k in ("id", "title", "final_score", "screen_score", "why", "category",
                                             "stream_title", "clip_views", "chat_count", "sources")}
            | {"transcript_start": (m.get("transcript") or "")[:500]},
            "posts": posts}, default=str)

    def t_list_moments(self, status: str = "any", streamer: str = "", hours: float = 24, limit: int = 10) -> str:
        sql = ("SELECT id, user_login, status, final_score score, signal_score, title, error, gate_reason, sources, "
               "clip_views, created_at FROM moments WHERE created_at >= ?")
        params: list = [_since(hours or 24)]
        if status and status != "any":
            sql += " AND status=?"; params.append(status)
        if streamer:
            sql += " AND user_login=?"; params.append(streamer.lower().lstrip("@"))
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(_limit(limit, 10))
        rows = self.db.query(sql, params)
        for r in rows:
            r["created_at"] = _local(r["created_at"])
            r["clip"] = (self.db.clip_for_moment(r["id"]) or {}).get("id")
        counts = {r["status"]: r["n"] for r in self.db.query(
            "SELECT status, count(*) n FROM moments WHERE created_at >= ? GROUP BY status", (params[0],))}
        return json.dumps({"counts_in_window": counts, "moments": rows}, default=str)

    def t_list_posts(self, limit: int = 10) -> str:
        rows = self.db.query("SELECT id, clip_id, platform, status, coalesce(caption, title) caption, url, error, "
                             "views_latest views, likes_latest likes, submitted, queued_at FROM posts "
                             "ORDER BY id DESC LIMIT ?", (_limit(limit, 10),))
        for r in rows:
            r["queued_at"] = _local(r["queued_at"])
            r["caption"] = (r["caption"] or "")[:80]
        return json.dumps({"posts": rows}, default=str)

    def t_list_campaigns(self, limit: int = 8) -> str:
        rows = self.db.query("SELECT name, brand, rate_per_1k, cap_per_clip, budget_remaining, budget_total, status, "
                             "linked_streamers, url, stream_rule FROM campaigns WHERE status IN ('active','low_budget') "
                             "ORDER BY matched DESC, score DESC LIMIT ?", (_limit(limit, 8),))
        from clipbot.campaign_rules import describe
        for r in rows:                              # which streams the campaign pays for
            r["streams_that_count"] = describe(json.loads(r.pop("stream_rule")) if r.get("stream_rule") else None)
        return json.dumps({"campaigns": rows}, default=str)

    def t_recent_alerts(self, limit: int = 10) -> str:
        rows = self.db.query("SELECT kind, title, sent_at, suppressed FROM alerts_sent ORDER BY sent_at DESC LIMIT ?",
                             (_limit(limit, 10),))
        for r in rows:
            r["sent_at"] = _local(r["sent_at"])
        return json.dumps({"alerts": rows}, default=str)

    def t_recent_log(self, lines: int = 40, contains: str = "", all_levels: bool = False) -> str:
        p = ROOT / "logs" / "clipbot.log"
        if not p.exists():
            return "No log file yet."
        tail = p.read_text(encoding="utf-8", errors="replace").splitlines()[-4000:]
        stamped = [l for l in tail if l[:4].isdigit()]                 # skip traceback bodies
        if not all_levels:
            stamped = [l for l in stamped if " WARNING " in l or " ERROR " in l]
        if contains:
            stamped = [l for l in stamped if contains.lower() in l.lower()]
        out = [_LOG_SECRET.sub(r"\1=[hidden]", l)[:220] for l in stamped[-_limit(lines, 40, 150):]]
        return "\n".join(out) or "No matching log lines."

    # ---- actions
    def t_pause_clipbot(self) -> str:
        if self.eng.paused:
            return "ClipBot was already paused."
        self.eng.set_paused(True)
        return "Paused ClipBot (scanning, chat listening, processing and rendering stopped)."

    def t_resume_clipbot(self) -> str:
        if not self.eng.paused:
            return "ClipBot was already running."
        self.eng.set_paused(False)
        return "Resumed ClipBot; a fresh scan is starting."

    def t_scan_now(self) -> str:
        if self.eng.paused:
            return "ClipBot is paused; resume it first."
        threading.Thread(target=self.eng.run_all_once, daemon=True).start()
        return "Started a scan; results show up in a minute or two."

    def t_retry_clip(self, clip_id: int) -> str:
        c = self.db.get_clip(int(clip_id))
        if not c:
            return f"No clip #{clip_id}."
        if c["status"] not in ("failed", "skipped"):
            return f"Clip #{clip_id} is {c['status']}; only failed or skipped clips can be retried."
        self.db.update_clip(c["id"], status="queued", error=None)
        return f"Re-queued clip #{clip_id} for rendering."

    def t_skip_clip(self, clip_id: int) -> str:
        c = self.db.get_clip(int(clip_id))
        if not c:
            return f"No clip #{clip_id}."
        if c["status"] == "rendering":
            return f"Clip #{clip_id} is rendering right now; skip it once it's done."
        self.db.update_clip(c["id"], status="skipped", error="Skipped from chat")
        return f"Skipped clip #{clip_id}."

    def t_retry_post(self, post_id: int) -> str:
        r = self.db.get_post(int(post_id))
        if not r:
            return f"No post #{post_id}."
        if r["status"] == "failed":
            self.db.update_post(r["id"], status="queued", error=None)
            return f"Retrying upload #{post_id} (it goes to drafts/inbox, not published)."
        if r["platform"] == "tiktok" and r["status"] == "in_drafts":
            self.db.update_post(r["id"], status="queued", error=None, publish_id=None, platform_status=None)
            return f"Re-sending TikTok draft #{post_id} to your inbox."
        return f"Post #{post_id} is {r['status']}; only failed uploads or TikTok drafts can be retried."


ACTION_TOOLS = {"pause_clipbot", "resume_clipbot", "scan_now", "retry_clip", "skip_clip", "retry_post"}


def updates_since(db, since: str | None, limit: int = 20) -> list[dict]:
    """Notifications ClipBot sent (drafts ready, problems, streamers live) for the bubble's update feed."""
    since = since or _since(24)
    rows = db.query("SELECT key, kind, title, sent_at FROM alerts_sent WHERE sent_at > ? AND coalesce(suppressed,0)=0 "
                    "ORDER BY sent_at DESC LIMIT ?", (since, limit))
    for r in rows:
        r["when"] = _local(r["sent_at"])
    return rows
