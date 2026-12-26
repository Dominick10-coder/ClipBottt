"""SQLite storage. One shared connection guarded by a lock (scheduler jobs run in threads)."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS campaigns (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    name TEXT, brand TEXT, category TEXT, type TEXT,
    rate_per_1k REAL, cap_per_clip REAL,
    budget_total REAL, budget_remaining REAL,
    platforms TEXT, requires_application INTEGER,
    description TEXT, url TEXT,
    first_seen TEXT, last_seen TEXT,
    status TEXT,                -- active | low_budget | exhausted | not_listed
    matched INTEGER DEFAULT 0, match_reason TEXT,
    linked_streamers TEXT DEFAULT '[]',
    score REAL DEFAULT 0,
    stream_rule TEXT                -- which streams count (JSON, see clipbot/campaign_rules.py)
);
CREATE TABLE IF NOT EXISTS streams (
    stream_id TEXT PRIMARY KEY,   -- one row per broadcast session
    platform TEXT, user_login TEXT, user_name TEXT,
    title TEXT, category TEXT, viewers INTEGER, peak_viewers INTEGER,
    started_at TEXT, first_seen TEXT, last_seen TEXT,
    thumbnail_url TEXT,
    is_watchlist INTEGER, is_sports_reaction INTEGER, sports_relevance REAL,
    restream_risk INTEGER, reasons TEXT,
    campaign_id TEXT, score REAL, peak_score REAL,
    live INTEGER
);
CREATE TABLE IF NOT EXISTS alerts_sent (
    key TEXT PRIMARY KEY, kind TEXT, sent_at TEXT, title TEXT, suppressed INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS moments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_login TEXT, user_name TEXT, user_id TEXT, stream_id TEXT, stream_title TEXT, category TEXT,
    video_id TEXT, signal_ts TEXT, vod_offset REAL,
    sources TEXT DEFAULT '[]',            -- ["chat_spike", "clip"]
    chat_count INTEGER, chat_baseline REAL, chat_sample TEXT,
    clip_id TEXT UNIQUE, clip_url TEXT, clip_title TEXT, clip_views INTEGER, clip_duration REAL,
    loudness_spike_db REAL,
    gate_allowed INTEGER, gate_reason TEXT,
    segment_start REAL, segment_end REAL,  -- seconds into the VOD
    transcript TEXT, words_json TEXT,
    signal_score REAL, screen_score REAL, final_score REAL, model_used TEXT,
    why TEXT, hooks TEXT, title TEXT, standalone INTEGER, sports_reaction INTEGER,
    best_start REAL, best_end REAL,        -- seconds into the VOD, suggested cut
    status TEXT,                           -- new | blocked | no_vod | analyzed | scored | failed | dismissed | expired
    error TEXT, starred INTEGER DEFAULT 0, created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_moments_status ON moments(status);
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    clip_id INTEGER, platform TEXT,          -- youtube | tiktok | instagram
    campaign_id TEXT, title TEXT, caption TEXT,
    status TEXT,                            -- queued | uploading | in_drafts | posted | failed
    external_id TEXT, url TEXT, error TEXT,
    queued_at TEXT, sent_at TEXT, posted_at TEXT,
    views_1h INTEGER, views_24h INTEGER, views_7d INTEGER,
    views_latest INTEGER, views_checked_at TEXT,
    submitted INTEGER DEFAULT 0, submitted_at TEXT, reminded_at TEXT,
    publish_id TEXT, platform_status TEXT,    -- TikTok upload id + its processing status
    likes_latest INTEGER, comments_latest INTEGER, shares_latest INTEGER
);
CREATE INDEX IF NOT EXISTS idx_posts_status ON posts(status);
CREATE TABLE IF NOT EXISTS work_time (day TEXT PRIMARY KEY, seconds INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS clips (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    moment_id INTEGER, user_login TEXT,
    start_sec REAL, end_sec REAL,          -- seconds into the VOD
    layout TEXT, hook TEXT, captions_text TEXT,
    auto INTEGER DEFAULT 0,                -- 1 = auto-drafted (score 80+)
    status TEXT,                           -- queued | rendering | done | failed
    output_path TEXT, error TEXT, render_seconds REAL,
    created_at TEXT, finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_streams_live ON streams(live);
CREATE INDEX IF NOT EXISTS idx_alerts_time ON alerts_sent(sent_at);
"""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None = None) -> str:
    return (dt or utcnow()).isoformat(timespec="seconds")


class DB:
    def __init__(self, path: Path | str):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.executescript(SCHEMA)
            self._migrate()
            self.conn.commit()

    def _migrate(self) -> None:
        ccols = {r[1] for r in self.conn.execute("PRAGMA table_info(campaigns)").fetchall()}
        if ccols and "stream_rule" not in ccols:
            self.conn.execute("ALTER TABLE campaigns ADD COLUMN stream_rule TEXT")
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(streams)").fetchall()}
        if "user_id" not in cols:
            self.conn.execute("ALTER TABLE streams ADD COLUMN user_id TEXT")
        pcols = {r[1] for r in self.conn.execute("PRAGMA table_info(posts)").fetchall()}
        for col in ("publish_id", "platform_status"):
            if pcols and col not in pcols:
                self.conn.execute(f"ALTER TABLE posts ADD COLUMN {col} TEXT")
        for col in ("likes_latest", "comments_latest", "shares_latest"):
            if pcols and col not in pcols:
                self.conn.execute(f"ALTER TABLE posts ADD COLUMN {col} INTEGER")

    # ---- generic ----
    def query(self, sql: str, params=()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def execute(self, sql: str, params=()) -> None:
        with self.lock:
            self.conn.execute(sql, params)
            self.conn.commit()

    def kv_get(self, key: str, default=None):
        rows = self.query("SELECT value FROM kv WHERE key=?", (key,))
        return json.loads(rows[0]["value"]) if rows else default

    def kv_set(self, key: str, value) -> None:
        self.execute("INSERT INTO kv(key,value,updated_at) VALUES(?,?,?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                     (key, json.dumps(value), iso()))

    # ---- campaigns ----
    def campaign_count(self) -> int:
        return self.query("SELECT COUNT(*) n FROM campaigns")[0]["n"]

    def get_campaign(self, cid: str) -> dict | None:
        rows = self.query("SELECT * FROM campaigns WHERE id=?", (cid,))
        return rows[0] if rows else None

    def upsert_campaign(self, c: dict) -> bool:
        """Insert or update. Returns True if the campaign is new."""
        existing = self.get_campaign(c["id"])
        now = iso()
        cols = ["source", "name", "brand", "category", "type", "rate_per_1k", "cap_per_clip",
                "budget_total", "budget_remaining", "platforms", "requires_application",
                "description", "url", "status", "matched", "match_reason", "linked_streamers", "score"]
        vals = [c.get(k) for k in cols]
        with self.lock:
            if existing:
                sets = ", ".join(f"{k}=?" for k in cols)
                self.conn.execute(f"UPDATE campaigns SET {sets}, last_seen=? WHERE id=?", (*vals, now, c["id"]))
            else:
                self.conn.execute(
                    f"INSERT INTO campaigns(id, {', '.join(cols)}, first_seen, last_seen) "
                    f"VALUES(?, {', '.join('?' * len(cols))}, ?, ?)", (c["id"], *vals, now, now))
            self.conn.commit()
        return existing is None

    def mark_unlisted(self, source: str, seen_ids: set[str]) -> None:
        with self.lock:
            for r in self.conn.execute("SELECT id FROM campaigns WHERE source=? AND status NOT IN ('not_listed', 'ended')",
                                       (source,)).fetchall():
                if r["id"] not in seen_ids:
                    self.conn.execute("UPDATE campaigns SET status='not_listed' WHERE id=?", (r["id"],))
            self.conn.commit()

    def campaigns(self, listed_only: bool = True) -> list[dict]:
        where = "WHERE status!='not_listed'" if listed_only else ""
        rows = self.query(f"SELECT * FROM campaigns {where} ORDER BY score DESC")
        for r in rows:
            r["platforms"] = json.loads(r["platforms"] or "[]")
            r["linked_streamers"] = json.loads(r["linked_streamers"] or "[]")
            r["stream_rule"] = json.loads(r["stream_rule"]) if r.get("stream_rule") else None
        return rows

    def set_stream_rule(self, campaign_id: str, rule: dict | None) -> None:
        self.execute("UPDATE campaigns SET stream_rule=? WHERE id=?",
                     (json.dumps(rule) if rule is not None else None, campaign_id))

    def campaigns_first_seen_since(self, since: datetime) -> list[dict]:
        return [c for c in self.campaigns(listed_only=False) if c["first_seen"] >= iso(since)]

    # ---- streams ----
    def upsert_stream(self, s: dict) -> None:
        now = iso()
        existing = self.query("SELECT peak_viewers, peak_score FROM streams WHERE stream_id=?", (s["stream_id"],))
        peak_v = max(s["viewers"], existing[0]["peak_viewers"] if existing else 0)
        peak_s = max(s["score"], existing[0]["peak_score"] if existing else 0)
        cols = ["platform", "user_id", "user_login", "user_name", "title", "category", "viewers", "started_at",
                "thumbnail_url", "is_watchlist", "is_sports_reaction", "sports_relevance",
                "restream_risk", "reasons", "campaign_id", "score"]
        vals = [s.get(k) for k in cols]
        with self.lock:
            if existing:
                sets = ", ".join(f"{k}=?" for k in cols)
                self.conn.execute(f"UPDATE streams SET {sets}, peak_viewers=?, peak_score=?, last_seen=?, live=1 "
                                  f"WHERE stream_id=?", (*vals, peak_v, peak_s, now, s["stream_id"]))
            else:
                self.conn.execute(
                    f"INSERT INTO streams(stream_id, {', '.join(cols)}, peak_viewers, peak_score, first_seen, last_seen, live) "
                    f"VALUES(?, {', '.join('?' * len(cols))}, ?, ?, ?, ?, 1)",
                    (s["stream_id"], *vals, peak_v, peak_s, now, now))
            self.conn.commit()

    def mark_offline(self, live_ids: set[str], platform: str = "twitch") -> None:
        with self.lock:
            for r in self.conn.execute("SELECT stream_id FROM streams WHERE live=1 AND COALESCE(platform, 'twitch')=?",
                                       (platform,)).fetchall():
                if r["stream_id"] not in live_ids:
                    self.conn.execute("UPDATE streams SET live=0 WHERE stream_id=?", (r["stream_id"],))
            self.conn.commit()

    def live_streams(self, platform: str | None = None) -> list[dict]:
        if platform:
            return self.query("SELECT * FROM streams WHERE live=1 AND COALESCE(platform, 'twitch')=? ORDER BY score DESC",
                              (platform,))
        return self.query("SELECT * FROM streams WHERE live=1 ORDER BY score DESC")

    def watch_extra(self, platform: str = "twitch") -> list[str]:
        """Streamers you added with the Watch button (on top of config.yaml's watchlist)."""
        return list(self.kv_get(f"watch_extra:{platform}", []) or [])

    def set_watch(self, platform: str, login: str, on: bool) -> list[str]:
        cur = [x for x in self.watch_extra(platform) if x != login]
        if on:
            cur.append(login)
        self.kv_set(f"watch_extra:{platform}", cur)
        return cur

    def streams_seen_since(self, since: datetime) -> list[dict]:
        return self.query("SELECT * FROM streams WHERE last_seen>=? ORDER BY peak_score DESC", (iso(since),))

    # ---- alerts ----
    def alert_exists(self, key: str) -> bool:
        return bool(self.query("SELECT 1 FROM alerts_sent WHERE key=?", (key,)))

    def record_alert(self, key: str, kind: str, title: str, suppressed: int = 0) -> None:
        """suppressed: 0 = sent, 1 = held back by the hourly cap, 2 = silently marked (never sent, not counted)."""
        self.execute("INSERT OR IGNORE INTO alerts_sent(key,kind,sent_at,title,suppressed) VALUES(?,?,?,?,?)",
                     (key, kind, iso(), title, int(suppressed)))

    def alerts_sent_since(self, since: datetime, include_suppressed: bool = False) -> list[dict]:
        extra = "" if include_suppressed else "AND suppressed=0"
        return self.query(f"SELECT * FROM alerts_sent WHERE sent_at>=? {extra} ORDER BY sent_at", (iso(since),))

    def suppressed_count_since(self, since: datetime) -> int:
        return self.query("SELECT COUNT(*) n FROM alerts_sent WHERE sent_at>=? AND suppressed=1",
                          (iso(since),))[0]["n"]

    # ---- moments (Phase 2) ----
    MOMENT_JSON = ("sources", "hooks")

    def _moment_row(self, r: dict) -> dict:
        for k in self.MOMENT_JSON:
            r[k] = json.loads(r[k]) if r.get(k) else []
        return r

    def insert_moment(self, m: dict) -> int:
        m = {**m}
        for k in self.MOMENT_JSON:
            if k in m and not isinstance(m[k], str):
                m[k] = json.dumps(m[k])
        m.setdefault("created_at", iso()); m["updated_at"] = iso()
        keys = list(m)
        with self.lock:
            cur = self.conn.execute(f"INSERT INTO moments({', '.join(keys)}) VALUES({', '.join('?' * len(keys))})",
                                    [m[k] for k in keys])
            self.conn.commit()
            return cur.lastrowid

    def update_moment(self, mid: int, **fields) -> None:
        for k in self.MOMENT_JSON:
            if k in fields and not isinstance(fields[k], str):
                fields[k] = json.dumps(fields[k])
        fields["updated_at"] = iso()
        sets = ", ".join(f"{k}=?" for k in fields)
        self.execute(f"UPDATE moments SET {sets} WHERE id=?", (*fields.values(), mid))

    def get_moment(self, mid: int) -> dict | None:
        rows = self.query("SELECT * FROM moments WHERE id=?", (mid,))
        return self._moment_row(rows[0]) if rows else None

    def moments(self, statuses: tuple[str, ...] | None = None, limit: int = 200) -> list[dict]:
        if statuses:
            q = f"SELECT * FROM moments WHERE status IN ({', '.join('?' * len(statuses))}) "
            params: tuple = statuses
        else:
            q, params = "SELECT * FROM moments ", ()
        q += "ORDER BY COALESCE(final_score, screen_score, signal_score, 0) DESC, signal_ts DESC LIMIT ?"
        return [self._moment_row(r) for r in self.query(q, (*params, limit))]

    def moment_near(self, user_login: str, ts: str, seconds: float) -> dict | None:
        """An existing moment for the same streamer within +-seconds of ts (to merge signals)."""
        from datetime import datetime as _dt
        t = _dt.fromisoformat(ts)
        lo, hi = iso(t - timedelta(seconds=seconds)), iso(t + timedelta(seconds=seconds))
        rows = self.query("SELECT * FROM moments WHERE user_login=? AND signal_ts BETWEEN ? AND ? "
                          "ORDER BY signal_ts LIMIT 1", (user_login, lo, hi))
        return self._moment_row(rows[0]) if rows else None

    SPORTS_WINDOW = 2700.0    # a watch party lasts a whole game: moments within 45 min of a sports one count too

    def sports_nearby(self, video_id: str | None, t: float | None, exclude_id: int | None = None,
                      window: float = SPORTS_WINDOW) -> bool:
        """Did Claude hear a sports broadcast in another moment of the same VOD within `window` seconds?
        Claude judges each moment alone and misses some (a quiet stretch of a watch party), so a broadcast
        heard anywhere nearby means the screen probably still shows it."""
        if not video_id or t is None:
            return False
        return bool(self.query(
            "SELECT 1 FROM moments WHERE video_id=? AND sports_reaction=1 AND id!=? "
            "AND ABS(COALESCE(segment_start, 0) - ?) <= ? LIMIT 1", (video_id, exclude_id or -1, float(t), window)))

    def clip_seen(self, clip_id: str) -> bool:
        return bool(self.query("SELECT 1 FROM moments WHERE clip_id=?", (clip_id,)))

    # ---- clips (Phase 3) ----
    def insert_clip(self, c: dict) -> int:
        c = {**c, "created_at": iso(), "status": c.get("status", "queued")}
        keys = list(c)
        with self.lock:
            cur = self.conn.execute(f"INSERT INTO clips({', '.join(keys)}) VALUES({', '.join('?' * len(keys))})",
                                    [c[k] for k in keys])
            self.conn.commit()
            return cur.lastrowid

    def update_clip(self, cid: int, **fields) -> None:
        sets = ", ".join(f"{k}=?" for k in fields)
        self.execute(f"UPDATE clips SET {sets} WHERE id=?", (*fields.values(), cid))

    def get_clip(self, cid: int) -> dict | None:
        rows = self.query("SELECT * FROM clips WHERE id=?", (cid,))
        return rows[0] if rows else None

    def clips(self, limit: int = 200) -> list[dict]:
        return self.query("SELECT c.*, m.user_name, m.title AS moment_title, m.final_score, m.category "
                          "FROM clips c LEFT JOIN moments m ON m.id=c.moment_id ORDER BY c.id DESC LIMIT ?", (limit,))

    def next_queued_clip(self) -> dict | None:
        rows = self.query("SELECT * FROM clips WHERE status='queued' ORDER BY auto ASC, id ASC LIMIT 1")
        return rows[0] if rows else None

    def clip_for_moment(self, moment_id: int) -> dict | None:
        rows = self.query("SELECT * FROM clips WHERE moment_id=? ORDER BY id DESC LIMIT 1", (moment_id,))
        return rows[0] if rows else None

    # ---- posts (Phase 4) ----
    def insert_post(self, p: dict) -> int:
        p = {**p, "queued_at": iso(), "status": p.get("status", "queued")}
        keys = list(p)
        with self.lock:
            cur = self.conn.execute(f"INSERT INTO posts({', '.join(keys)}) VALUES({', '.join('?' * len(keys))})",
                                    [p[k] for k in keys])
            self.conn.commit()
            return cur.lastrowid

    def update_post(self, pid: int, **fields) -> None:
        sets = ", ".join(f"{k}=?" for k in fields)
        self.execute(f"UPDATE posts SET {sets} WHERE id=?", (*fields.values(), pid))

    def get_post(self, pid: int) -> dict | None:
        rows = self.query("SELECT * FROM posts WHERE id=?", (pid,))
        return rows[0] if rows else None

    def posts(self, where: str = "", params: tuple = (), limit: int = 500) -> list[dict]:
        return self.query("SELECT p.*, c.user_login, c.hook, c.layout, c.start_sec, c.end_sec, c.output_path, "
                          "m.user_name, m.title AS moment_title, m.id AS moment_id "
                          "FROM posts p LEFT JOIN clips c ON c.id=p.clip_id LEFT JOIN moments m ON m.id=c.moment_id "
                          f"{('WHERE ' + where) if where else ''} ORDER BY p.id DESC LIMIT ?", (*params, limit))

    def next_queued_post(self) -> dict | None:
        rows = self.query("SELECT * FROM posts WHERE status='queued' ORDER BY id LIMIT 1")
        return rows[0] if rows else None

    def add_work_seconds(self, day: str, seconds: int) -> None:
        self.execute("INSERT INTO work_time(day, seconds) VALUES(?, ?) "
                     "ON CONFLICT(day) DO UPDATE SET seconds = seconds + excluded.seconds", (day, int(seconds)))

    def work_seconds(self, first_day: str, last_day: str) -> int:
        return int(self.query("SELECT COALESCE(SUM(seconds), 0) s FROM work_time WHERE day BETWEEN ? AND ?",
                              (first_day, last_day))[0]["s"])

    def prune(self, days: int = 30) -> None:
        cutoff = iso(utcnow() - timedelta(days=days))
        self.execute("DELETE FROM streams WHERE live=0 AND last_seen<?", (cutoff,))

    def prune_moments(self, keep_days: int = 7) -> None:
        cutoff = iso(utcnow() - timedelta(days=keep_days))
        self.execute("DELETE FROM moments WHERE starred=0 AND signal_ts<? AND id NOT IN (SELECT moment_id FROM clips)",
                     (cutoff,))
