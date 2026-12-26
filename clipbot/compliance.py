"""Compliance gate: may ClipBot download footage/audio from this streamer?

Allowed only if
  1. the streamer is in config `compliance.allowed_streamers` (you checked their clipping policy), or
  2. the streamer has an active paid campaign (linked to it, or named in it).
Everyone else: moments are still shown (chat spikes, Twitch clips), but nothing is downloaded.
Used by Phase 2 (audio for transcripts) and Phase 3 (clipping).
"""
from __future__ import annotations

import re

from clipbot.config import Config
from clipbot.db import DB


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def campaigns_for(login: str, db: DB, display_name: str = "", moment: dict | None = None) -> list[dict]:
    """ALL active campaigns this streamer's clips can be submitted to (linked to them or naming them),
    best paying first. With `moment`, campaigns that only pay for certain streams (see campaign_rules) are
    left out unless the moment's stream fits."""
    from clipbot.campaign_rules import stream_fits, stream_info
    login = (login or "").lower()
    keys = {k for k in (_norm(login), _norm(display_name)) if len(k) >= 4}
    out = []
    info = stream_info(db, moment) if moment else None
    for c in db.campaigns():
        if c["status"] not in ("active", "low_budget"):
            continue
        text = _norm(f"{c['name']} {c['brand']} {c['description']}")
        if login in c["linked_streamers"] or any(k in text for k in keys):
            if info is not None and not stream_fits(c.get("stream_rule"), info):
                continue
            out.append(c)
    return sorted(out, key=lambda c: (c["type"] == "pool", -(c["rate_per_1k"] or 0), -(c["score"] or 0)))


def check(login: str, db: DB, cfg: Config, display_name: str = "") -> tuple[bool, str]:
    login = (login or "").lower()
    skip = {x.lower() for x in (cfg.raw.get("compliance", {}) or {}).get("skip_streamers", []) or []}
    if login in skip:
        return False, "skipped by you (compliance.skip_streamers)"
    keys = {k for k in (_norm(login), _norm(display_name)) if len(k) >= 4}
    for c in db.campaigns():
        if c["status"] not in ("active", "low_budget"):
            continue
        if login in c["linked_streamers"]:
            return True, f"campaign: {c['name']}"
        text = _norm(f"{c['name']} {c['brand']} {c['description']}")
        if any(k in text for k in keys):
            return True, f"campaign: {c['name']}"
    # no campaign: streamers you allowed yourself (checked first would hide their campaign link)
    allowed = {x.lower() for x in (cfg.raw.get("compliance", {}) or {}).get("allowed_streamers", []) or []}
    allowed |= {x.lower() for x in (db.kv_get("allowed_extra", []) or [])}
    if login in allowed:
        return True, "allowed by you"
    return False, "no active campaign or allowed policy"
