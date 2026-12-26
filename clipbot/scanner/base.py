"""Pluggable marketplace scanner interface.

To add a marketplace later: subclass CampaignScanner, set `source`, implement fetch_campaigns(),
and add it to SCANNERS in clipbot/scanner/__init__.py.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class Campaign:
    id: str                      # unique per source (prefixed with source in the DB)
    source: str
    name: str
    brand: str
    category: str
    type: str                    # "cpm" or "pool"
    rate_per_1k: float | None    # $ per 1,000 views
    cap_per_clip: float | None   # $ max payout per post
    budget_total: float | None
    budget_remaining: float | None
    platforms: list[str] = field(default_factory=list)
    requires_application: bool = False
    description: str = ""        # public summary / rules text
    url: str = ""


class ScannerError(Exception):
    """The marketplace page couldn't be read or parsed (e.g. its format changed)."""


class CampaignScanner(ABC):
    source: str = "base"

    @abstractmethod
    def fetch_campaigns(self) -> list[Campaign]:
        ...
