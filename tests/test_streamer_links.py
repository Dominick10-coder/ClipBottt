import pytest

from clipbot.engine import streamer_candidates
from clipbot.scanner.base import Campaign


def camp(name, category="Streamer", brand="Reach"):
    return Campaign(id="x", source="t", name=name, brand=brand, category=category, type="cpm",
                    rate_per_1k=1, cap_per_clip=None, budget_total=1, budget_remaining=1)


@pytest.mark.parametrize("name,category,expected", [
    ("$7,500 Emiru Clipping Campaign", "Streamer", ["emiru"]),
    ("$30,000 LACY CLIPPING CAMPAIGN", "Streamer", ["lacy"]),
    ("Backyard Breaks [Clipping Campaign]", "Sports", ["backyardbreaks"]),
    ("Ishowspeed spotted with Rayhaan", "Entertainment", ["ishowspeed"]),
    ("Boeshi GTA 6 Clipping", "Twitch", ["boeshi"]),
    ("DANNY KIM - $5,000 Campaign", "Entertainment", ["dannykim"]),     # pair only, never "danny"
    ("Mumford & Sons / Chris Stapleton Live Performance", "Music", []),  # music: no linking
    ("Whethan & DEV - Bass Down Low (GTA VI)", "Music", []),
    ("GTA 6 x Foltyn", "Gaming", []),                                    # leading stopword
])
def test_streamer_candidates(name, category, expected):
    assert streamer_candidates(camp(name, category)) == expected


def test_brand_used_only_when_it_says_clipping():
    c = camp("GATTOUZ0 — OFFICIAL CLIPPING CAMPAIGN", "Entertainment", brand="Gattouz0 - Clipping")
    assert "gattouz0" in streamer_candidates(c)
    c2 = camp("DJ Tunez - GTA 6 Clipping", "Gaming", brand="Clip Ship")
    assert "ship" not in streamer_candidates(c2)
