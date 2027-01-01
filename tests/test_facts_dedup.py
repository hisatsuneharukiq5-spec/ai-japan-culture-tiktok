"""Duplicate subjects: what counts as a repeat, uploads the registry missed, and posting never stops."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import config_facts  # noqa: E402
import facts_scheduler as fs  # noqa: E402
from src import facts_dedup as fd  # noqa: E402
from tests.test_facts_titles_themes import GOOD_BEATS, _Stop  # noqa: E402


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


NOW = datetime(2026, 12, 31, 12, 0, 0)
BODY = "the human body"


def up(title, topic="", days=3, **kw):
    return {"title": title, "topic": topic, "video_id": title[:11],
            "created_at": (NOW - timedelta(days=days)).isoformat(timespec="seconds"), **kw}


def check(new, *old):
    hit = fd.find_conflict(new, list(old), now=NOW)
    return hit and hit["level"]


@pytest.mark.parametrize("topic", ["Glass sponge", "Glass sponge lifespan", "Glass sponge longevity", "Deep-sea glass sponges"])
def test_the_december_glass_sponge_pair_is_stopped_however_the_topic_is_worded(topic):
    old = up("This Glass Sponge Can Live 11,000 Years! 🧽 #Shorts", topic)
    assert check(up("A Glass Sponge Has Been Alive For 11,000 Years! 🧽", "Monorhaphis chuni glass sponge"), old) == "hard"


def test_entity_from_the_model_catches_a_scientific_name():
    old = up("Oldest Animal Ever Found! 🧽", "Monorhaphis chuni", entity="glass sponge")
    assert check(up("This Sponge Is Ancient! 🧽", "Hexactinellid", entity="Glass sponge"), old) == "hard"


def test_the_december_gut_pair_is_a_soft_conflict_for_14_days():
    new = up("Your Gut Hosts 38 Trillion Living Bacteria! 🦠", "Gut microbiome", theme=BODY)
    lining = dict(title="Your Gut Lining Rebuilds Itself in Just 5 Days! 🔄", topic="Small intestine lining renewal", theme=BODY)
    assert check(new, up(days=3, **lining)) == "soft"
    assert check(new, up(days=15, **lining)) is None


@pytest.mark.parametrize("new, old", [
    (("Greenland sharks", "Greenland Shark"), ("Whale sharks", "Whale shark")),
    (("Lake Natron burns", "Lake Natron"), ("Lake Baikal is old", "Lake Baikal")),
    (("Pistol shrimp", "Pistol shrimp"), ("Mantis shrimp", "Mantis shrimp punch")),
    (("Flatworm brain", "Planarian flatworm regeneration"), ("Your liver", "Human liver regeneration")),
])
def test_different_subjects_pass(new, old):
    assert check(up(*new), up(*old)) is None


def test_same_entity_is_free_again_after_30_days():
    assert check(up("x", "Glass sponge"), up("y", "Glass sponge", days=31)) is None


def test_place():
    old = up("Hottest Place On Earth! 🌋", "Acid springs", place="Dallol, Ethiopia")
    assert check(up("Neon Pools! 🌋", "Salt chimneys", place="Dallol"), old) == "hard"
    assert check(up("Lava Lake! 🌋", "Erta Ale", place="Erta Ale, Ethiopia"), old) is None
    assert check(up("a", "Blood Falls", place="Antarctica"), up("b", "Lake Vostok", place="Antarctica")) is None


@pytest.mark.parametrize("title, numbers", [
    ("This Glass Sponge Can Live 11,000 Years! 🧽 (3 Facts) #Shorts", [(11000, "year")]),
    ("The Insane Distance of Voyager 1: 24 Billion Km Away! 🚀", [(24e9, "km")]),
    ("Earth's Hidden 8th Continent Is 94% Underwater! 🌊", [(94, "%")]),
    ("Death Valley's 300 kg Rocks Slide On Their Own! 🪨", [(300, "kg")]),
    ("Only 5% of people know this about Venus #Shorts", []),
    ("A Desert Pit Has Burned Nonstop Since 1971! 🔥", []),
])
def test_title_numbers(title, numbers):
    assert fd.title_numbers(title) == numbers


def test_close_number_needs_the_same_unit():
    whale = up("Bowhead Whales Can Live Over 200 Years! 🐋", "Bowhead whale")
    assert check(up("Jonathan the Tortoise Is Over 190 Years Old! 🐢", "Jonathan the tortoise"), whale) == "soft"
    assert check(up("Your Kidneys Filter 200 Liters! 💧", "Kidneys"), whale) is None
    assert check(up("The Shark That Lives 400 Years! 🦈", "Greenland shark"), whale) is None


def test_hard_wins_over_a_newer_soft_conflict():
    sponge = up("Sponge! 11,000 Years", "Glass sponge", days=20)
    other = up("This Seed Slept 11,000 Years!", "Arctic lupine seed", days=1)
    assert check(up("Glass Sponge: 11,000 Years!", "Glass sponge"), sponge, other) == "hard"


# ── Uploads the registry never recorded ─────────────────────────────────────

class _Call:
    def __init__(self, payload):
        self.payload = payload

    def execute(self):
        return self.payload


class FakeYouTube:
    """channels().list + two pages of playlistItems().list."""

    def __init__(self, pages):
        self.pages, self.read = pages, 0

    def channels(self):
        return self

    def playlistItems(self):  # noqa: N802
        return self

    def list(self, part, **kw):
        if "mine" in kw:
            return _Call({"items": [{"contentDetails": {"relatedPlaylists": {"uploads": "UU1"}}}]})
        self.read = 1
        return _Call(self.pages[0])

    def list_next(self, request, response):
        if self.read >= len(self.pages):
            return None
        self.read += 1
        return _Call(self.pages[self.read - 1])


def item(vid, title, days):
    at = (_utcnow() - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"snippet": {"title": title, "publishedAt": at, "resourceId": {"videoId": vid}}}


@pytest.fixture
def quota(monkeypatch, tmp_path):
    import src.quota_guard as quota_guard
    monkeypatch.setattr(quota_guard, "_QUOTA_FILE", tmp_path / "quota.json")


def test_unrecorded_uploads_are_found_on_the_channel(quota, capsys):
    yt = FakeYouTube([
        {"items": [item("known", "Known", 1), item("lost", "This Glass Sponge Can Live 11,000 Years!", 2)]},
        {"items": [item("lost2", "Lost too", 20), item("old", "Too old", 40)]},
        {"items": [item("older", "Never read", 50)]},
    ])
    missing = fs._unrecorded_uploads(yt, [{"video_id": "known"}])
    assert [m["video_id"] for m in missing] == ["lost2", "lost"]
    assert yt.read == 2  # stops at the first page that is older than 30 days
    assert "2 upload(s) missing" in capsys.readouterr().out
    assert check({"title": "A Glass Sponge Has Been Alive!", "topic": "Monorhaphis chuni glass sponge"},
                 dict(missing[1], created_at=NOW.isoformat())) == "hard"
    assert check({"title": "Hydra Never Age!", "topic": "Hydra"}, dict(missing[1], created_at=NOW.isoformat())) is None


def test_channel_list_failure_never_stops_a_post(quota):
    assert fs._unrecorded_uploads(object(), []) == []


# ── The run loop ────────────────────────────────────────────────────────────

def _run(monkeypatch, tmp_path, rows, scripts, unrecorded=()):
    """Run until the narration; returns (accepted hook text, number of scripts asked)."""
    asked, spoken = [], {}

    def fake_build(topic=None, excluded_topics=None, theme=None, avoid=""):
        asked.append({"excluded": set(excluded_topics), "avoid": avoid})
        title, subject, extra = scripts[min(len(asked), len(scripts)) - 1]
        beats = [dict(GOOD_BEATS[0], text=f"{subject} opens this video with a big surprise.")] + GOOD_BEATS[1:]
        return {"title": title, "topic": subject, "beats": beats, "question": "Would you try it?", "theme": theme, **extra}

    def fake_narrate(beats, outro, path, cache=None):
        spoken["hook"] = beats[0]["text"]
        raise _Stop

    monkeypatch.setattr(fs, "_authenticate_youtube", lambda: object())
    monkeypatch.setattr(fs, "_registry_rows", lambda: list(rows))
    monkeypatch.setattr(fs, "_unrecorded_uploads", lambda yt, r: list(unrecorded))
    monkeypatch.setattr(fs, "_build_script", fake_build)
    monkeypatch.setattr(fs, "_ensure_not_duplicate_title", lambda yt, title: (True, ""))
    monkeypatch.setattr(fs, "_narrate", fake_narrate)
    monkeypatch.setattr(fs, "FACTS_DIR", tmp_path)
    with pytest.raises((_Stop, RuntimeError)) as caught:
        fs.run_facts_short()
    return spoken.get("hook", ""), asked, caught.value


def recent(title, topic="", days=2, **kw):
    return {"title": title, "topic": topic, "video_id": title[:11],
            "created_at": (_utcnow() - timedelta(days=days)).isoformat(timespec="seconds"), **kw}


def test_run_skips_a_subject_known_only_from_the_channel(monkeypatch, tmp_path):
    lost = recent("This Glass Sponge Can Live 11,000 Years! 🧽 #Shorts")
    hook, asked, _ = _run(monkeypatch, tmp_path, [], [
        ("A Glass Sponge Is Ancient! 🧽", "Monorhaphis chuni glass sponge", {}),
        ("Hydra Never Grow Old! 🧬", "Hydra", {}),
    ], unrecorded=[lost])
    assert hook.startswith("Hydra") and len(asked) == 2


def test_soft_conflict_is_avoided_when_something_fresh_comes_up(monkeypatch, tmp_path):
    rows = [recent("Your Gut Lining Rebuilds In 5 Days! 🔄", "Small intestine lining", theme=BODY)]
    hook, asked, _ = _run(monkeypatch, tmp_path, rows, [
        ("Your Gut Hosts Trillions! 🦠", "Gut microbiome", {"theme": BODY}),
        ("Your Spleen Is A Secret Reservoir! 🩸", "Human spleen", {"theme": BODY}),
    ])
    assert hook.startswith("Human spleen") and len(asked) == 2
    assert "gut" in asked[0]["avoid"] and "5 day" in asked[0]["avoid"]
    assert "gut microbiome" in asked[1]["excluded"]


def test_posting_goes_on_when_only_soft_conflicts_come_up(monkeypatch, tmp_path, capsys):
    rows = [recent("Your Gut Lining Rebuilds In 5 Days! 🔄", "Small intestine lining", theme=BODY)]
    hook, asked, _ = _run(monkeypatch, tmp_path, rows, [
        ("Your Gut Hosts Trillions! 🦠", "Gut microbiome", {"theme": BODY}),
        ("Your Stomach Is Acid-Proof! 🧪", "Stomach acid", {"theme": BODY}),
    ])
    # The second one repeats itself from attempt 3 on; the first soft one is used.
    assert hook.startswith("Gut microbiome") and len(asked) == fs.FACTS_SCRIPT_ATTEMPTS
    assert "rule relaxed to keep posting" in capsys.readouterr().out


def test_the_same_entity_is_never_relaxed(monkeypatch, tmp_path):
    rows = [recent("This Glass Sponge Can Live 11,000 Years! 🧽", "Glass sponge")]
    hook, asked, error = _run(monkeypatch, tmp_path, rows, [("Glass Sponge Again! 🧽", "Glass sponge age", {})])
    assert hook == "" and isinstance(error, RuntimeError) and "subject used in the last" in str(error)


def test_prompt_asks_for_the_key_and_passes_the_notes(monkeypatch):
    seen = {}

    def fake_model(prompt, **kw):
        seen["prompt"] = prompt
        return '{"title": "Hydra! 🧬", "topic": "Hydra ageless", "entity": "hydra", "place": null, "question": "Why?", "beats": []}'

    monkeypatch.setattr(fs, "_ask_model", fake_model)
    data = fs._build_script(excluded_topics={"glass sponge"}, theme=config_facts.PRIORITY_THEMES[0], avoid="- Body parts used: gut")
    assert "- Body parts used: gut" in seen["prompt"] and '"entity"' in seen["prompt"] and "glass sponge" in seen["prompt"]
    assert data["entity"] == "hydra" and data["place"] == ""


# ── The registry itself ─────────────────────────────────────────────────────

def test_the_three_lost_uploads_are_in_the_registry_once():
    ids = [r.get("video_id") for r in fs._registry_rows()]
    for vid in ("iT1kK9GMkkU", "DzLhOq6LMVg", "nGcSE91dj8Q"):
        assert ids.count(vid) == 1


def test_notes_spell_out_big_numbers():
    notes = fd.avoid_notes([up("Voyager 1: 24 Billion Km Away! 🚀", "Voyager 1"), up("It Moves 2.5 cm, 1.5 km! 🌍", "Plates")], now=NOW)
    assert "24,000,000,000 km" in notes and "1.5 km" in notes
