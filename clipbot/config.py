"""Loads config.yaml (settings) and .env (secrets)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from dotenv import load_dotenv

from clipbot.scoring import ScoringWeights
from clipbot.monitor.sports_detect import SportsRules

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class Config:
    raw: dict
    vault_dir: Path                 # <vault>/<subfolder>
    watchlist: list[str]
    scoring: ScoringWeights
    sports: SportsRules
    secrets: dict = field(repr=False, default_factory=dict)

    @property
    def discovery(self) -> dict:
        return self.raw.get("discovery", {})

    @property
    def campaigns(self) -> dict:
        return self.raw.get("campaigns", {})

    @property
    def schedule(self) -> dict:
        return self.raw.get("schedule", {})

    @property
    def notifications(self) -> dict:
        return self.raw.get("notifications", {})

    def secret(self, name: str) -> str:
        return self.secrets.get(name, "") or ""


def load_config(path: Path | None = None) -> Config:
    path = path or ROOT / "config.yaml"
    load_dotenv(ROOT / ".env", encoding="utf-8-sig", override=False)
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}

    obs = raw.get("obsidian", {})
    vault = Path(obs.get("vault_path", ROOT / "Vault"))
    vault_dir = vault / obs.get("subfolder", "ClipBot")

    watch = [w.strip().lower() for w in raw.get("watchlist", {}).get("twitch", []) if w]

    weights = ScoringWeights(**raw.get("scoring", {}))
    disc = raw.get("discovery", {})
    sports = SportsRules(
        sports_keywords=raw.get("sports_keywords", []),
        reaction_keywords=raw.get("reaction_keywords", []),
        restream_red_flags=raw.get("restream_red_flags", []),
        sports_categories=disc.get("sports_categories", []),
        reaction_categories=disc.get("reaction_categories", []),
    )
    secrets = {k: os.environ.get(k, "") for k in (
        "TWITCH_CLIENT_ID", "TWITCH_CLIENT_SECRET", "DISCORD_WEBHOOK_URL",
        "YOUTUBE_API_KEY", "KICK_CLIENT_ID", "KICK_CLIENT_SECRET", "ANTHROPIC_API_KEY",
        "TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET", "META_APP_ID", "META_APP_SECRET")}
    return Config(raw=raw, vault_dir=vault_dir, watchlist=watch, scoring=weights,
                  sports=sports, secrets=secrets)
