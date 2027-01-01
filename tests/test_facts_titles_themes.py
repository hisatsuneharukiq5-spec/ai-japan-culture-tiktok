"""Facts & Wonders: titles learned from this channel only, theme rotation,
the 30-day subject ban, and the closing question to the viewer (2026-12)."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import config_facts  # noqa: E402
import facts_brain as fb  # noqa: E402
import facts_scheduler as fs  # noqa: E402

NOW = datetime(2026, 12, 15, 12, 0, 0)

GOOD_BEATS = [
    {"part": "hook", "text": "Tardigrades can survive ten days in the vacuum of space.", "visual": "tardigrade microscope"},
    {"part": "reason", "text": "They dry out and pull their legs in, becoming a tiny barrel called a tun.", "visual": "tardigrade microscope"},
    {"part": "reason", "text": "In that state their metabolism drops to almost zero, below one hundredth of normal.", "visual": "microscope cells"},
    {"part": "reason", "text": "A special protein wraps their DNA and shields it from radiation damage.", "visual": "dna strand"},
    {"part": "reason", "text": "Add a drop of water and they wake up within hours, as if nothing happened.", "visual": "water drop macro"},
    {"part": "reason", "text": "Scientists have revived them after decades frozen in Antarctic moss samples.", "visual": "antarctica ice"},
    {"part": "twist", "text": "In 2019 thousands of them crash-landed on the Moon aboard an Israeli lander, and they may still be there.", "visual": "moon surface"},
]


def row(title, views, days_ago=10, topic="", theme=None):
    r = {
        "title": title,
        "view_count": views,
        "created_at": (NOW - timedelta(days=days_ago)).isoformat(timespec="seconds"),
        "topic": topic,
    }
    if theme is not None:
        r["theme"] = theme
    return r


# ── Title learning (facts_brain) ─────────────────────────────────────────────

@pytest.mark.parametrize("title, template", [
    ("Your Stomach Grows A New Lining Every 3 Days! 🤯 #Shorts", "Your {body_part} {shocking_claim}! {emoji}"),
    ("Giant Sequoias Are IMMORTAL Trees! 🌲", "{subject} {shocking_claim}! {emoji}"),
    ("The Immortal Jellyfish That Reverses Aging! 🌊 (3 Facts) #Shorts", "The {creature} That {shocking_ability}! {emoji}"),
    ("Earth's Shocking Lightning Facts! ⚡🌍", "Earth's {shocking_secret}! {emoji}"),
    ("The Insane Speed of Voyager 1! 🚀", "The {adjective} {property} of {subject}! {emoji}"),
    ("Your Bones Are Stronger Than You Think!", "Your {body_part} {shocking_claim}! {emoji}"),
    ("Mars is SO cool #Shorts", None),
    ("Why octopuses are more clever than you think #Shorts", None),
])
def test_own_titles_map_to_templates(title, template):
    assert fb._title_template(title) == template


def test_title_templates_come_from_own_top_videos_not_competitors():
    rows = [row(f"Your Organ {i} Does Something Wild! 🤯", 1000 + i) for i in range(6)]
    rows += [row(f"Did you know that fact {i}?", 300 + i) for i in range(6)]
    rows += [row(f"Topic {i} is SO cool #Shorts", 5000) for i in range(3)]  # banned, even with views
    summary = {
        "competitor": {"title_templates": ["{topic} is SO cool #Shorts", "Watch {topic} go viral #Shorts"]},
        "trends": {},
        "internal": {},
        "_rows": rows,
    }
    changes = fb._compose_changes(summary)
    templates = changes["LEARNED_TITLE_TEMPLATES"]
    assert templates[0] == "Your {body_part} {shocking_claim}! {emoji}"
    assert "Watch {topic} go viral #Shorts" not in templates
    assert not any(fb._is_banned_title(t) for t in templates)
    assert changes["LEARNED_TOP_TITLES"][0].startswith("Your Organ 5")
    assert not any("SO cool" in t for t in changes["LEARNED_TOP_TITLES"])


def test_young_videos_are_not_learned_from_yet():
    rows = [row("Your Heart Beats 100,000 Times A Day! ❤️", 50000, days_ago=1)]
    rows += [row(f"Did you know that fact {i}?", 300, days_ago=10) for i in range(3)]
    assert fb._learn_title_templates(rows, now=NOW)[0] == "Did you know that {fact}?"


def test_proven_templates_fill_in_without_data():
    assert fb._learn_title_templates([]) == config_facts.PROVEN_TITLE_TEMPLATES[: fb.MAX_TITLE_TEMPLATES]


def test_managed_block_keeps_top_titles():
    updates = {
        "LEARNED_TOPIC_STYLE": "x",
        "LEARNED_TITLE_TEMPLATES": ["Your {body_part} {shocking_claim}! {emoji}"],
        "LEARNED_TOP_TITLES": ["Your Brain Eats Itself While You Sleep 🧠"],
        "LEARNED_HOOK_PHRASES": [],
        "LEARNED_HASHTAGS": [],
        "PREFERRED_POST_HOURS": [],
    }
    out = fb._replace_managed_block("# FACTS_BRAIN_MANAGED_START\n# FACTS_BRAIN_MANAGED_END\n", updates)
    assert "LEARNED_TOP_TITLES = [" in out and "Your Brain Eats Itself" in out


def test_current_config_has_no_banned_templates():
    assert not any(fb._is_banned_title(t) for t in config_facts.LEARNED_TITLE_TEMPLATES)


# ── Titles (facts_scheduler) ─────────────────────────────────────────────────

@pytest.mark.parametrize("title, banned", [
    ("Mars is SO cool #Shorts", True),
    ("Why Octopuses Are Smarter Than You Think (3 Facts) #Shorts", True),
    ("Your Bones Are Stronger Than You Think!", False),
    ("Your Stomach Grows A New Lining Every 3 Days! 🤯", False),
])
def test_banned_title_shapes(title, banned):
    assert fs._is_banned_title(title) is banned


# ── Themes and the 30-day subject ban ────────────────────────────────────────

def test_least_recently_used_priority_theme_comes_next():
    body, immortal, earth = config_facts.PRIORITY_THEMES
    rows = [row("a", 1, theme=immortal), row("b", 1, theme=earth), row("c", 1, theme=body)]  # body is newest
    theme = fs._choose_theme(rows, rand=lambda: 0.0, choice=lambda xs: xs[0])
    assert theme == immortal


def test_never_used_priority_theme_goes_first():
    body, immortal, earth = config_facts.PRIORITY_THEMES
    rows = [row("a", 1, theme=body), row("b", 1, theme=immortal)]
    assert fs._choose_theme(rows, rand=lambda: 0.0, choice=lambda xs: xs[0]) == earth


def test_some_videos_explore_secondary_themes():
    theme = fs._choose_theme([], rand=lambda: 0.99, choice=lambda xs: xs[0])
    assert theme == config_facts.SECONDARY_THEMES[0]


def test_excluded_theme_is_skipped():
    body, immortal, earth = config_facts.PRIORITY_THEMES
    theme = fs._choose_theme([], rand=lambda: 0.0, choice=lambda xs: xs[0], exclude={body})
    assert theme in (immortal, earth)


def test_theme_is_guessed_for_old_rows():
    assert fs._theme_of({"title": "Your Stomach Acid Can DISSOLVE Metal! 🤯"}) == "the human body"
    assert fs._theme_of({"title": "The Immortal Jellyfish That Reverses Aging!"}) == "immortal and ageless creatures"
    assert fs._theme_of({"title": "Earth's Shocking Lightning Facts! ⚡"}) == "secrets of the Earth"
    assert fs._theme_of({"title": "x", "theme": "space records"}) == "space records"


def test_recent_subjects_cover_the_last_30_days_only():
    rows = [
        row("old", 1, days_ago=45, topic="Bristlecone pines"),
        row("new", 1, days_ago=29, topic="Immortal jellyfish"),
        row("newest", 1, days_ago=1, topic="Stomach lining"),
    ]
    assert fs._recent_subjects(rows, days=30, now=NOW) == ["stomach lining", "immortal jellyfish"]


@pytest.mark.parametrize("a, b, same", [
    ("Immortal jellyfish", "Turritopsis dohrnii immortal jellyfish", True),
    ("Earth's core", "Earth's core temperature", True),
    ("Tardigrades", "tardigrade", True),
    ("Stomach lining", "Stomach acid", False),
    ("Human body", "Human body", False),  # too generic to ban
])
def test_same_subject(a, b, same):
    assert fs._same_subject(a, b) is same


# ── The question at the end of the script ───────────────────────────────────

def test_question_and_outro():
    q = fs._viewer_question("Would you rather regrow your skin or your stomach?")
    assert q.endswith("?")
    outro = fs._outro(q)
    assert outro == f"{fs.FACTS_CTA} {q} {fs.FACTS_COMMENT_PROMPT}"
    assert fs._outro("Which one would you try? Comment below!") .count("comment") == 1


@pytest.mark.parametrize("raw", ["", "Tell me your favourite fact.", "Subscribe now?", "Which one? #facts",
                                 "One two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen?"])
def test_bad_questions_fall_back(raw):
    assert fs._viewer_question(raw) == fs.FACTS_QUESTION_FALLBACK


def test_old_cta_only_scripts_still_work():
    script = fs._ensure_cta("Lightning is hot.")
    assert script == f"Lightning is hot. {fs.FACTS_CTA}"
    assert fs._strip_cta(script) == "Lightning is hot"


# ── The run loop: subject ban, theme switch, banned titles, outro ───────────

class _Stop(Exception):
    pass


def test_run_rejects_repeats_and_banned_titles_and_ends_with_the_question(monkeypatch, tmp_path):
    body, immortal, earth = config_facts.PRIORITY_THEMES
    rows = [row("x", 1, days_ago=3, topic="Immortal jellyfish", theme=immortal)]
    replies = iter([
        {"title": "The Immortal Jellyfish That Never Dies! 🌊", "topic": "Turritopsis immortal jellyfish",
         "beats": GOOD_BEATS, "question": "Would you live forever?"},
        {"title": "Why tardigrades are tougher than you think", "topic": "Tardigrades",
         "beats": GOOD_BEATS, "question": "Could you survive space?"},
        {"title": "Tardigrades Survive In Space! 🐻", "topic": "Tardigrades",
         "beats": GOOD_BEATS, "question": "Which tardigrade power would you want?"},
    ])
    themes_asked = []

    def fake_build(topic=None, excluded_topics=None, theme=None, avoid=""):
        themes_asked.append(theme)
        assert "immortal jellyfish" in excluded_topics
        return dict(next(replies), theme=theme)

    spoken = {}

    def fake_narrate(beats, outro, path, cache=None):
        from src import facts_quality as fq
        spoken["text"] = fq.assemble_script(beats, outro)
        raise _Stop

    monkeypatch.setattr(fs, "_authenticate_youtube", lambda: object())
    monkeypatch.setattr(fs, "_registry_rows", lambda: rows)
    monkeypatch.setattr(fs, "_unrecorded_uploads", lambda yt, r: [])
    monkeypatch.setattr(fs, "_build_script", fake_build)
    monkeypatch.setattr(fs, "_ensure_not_duplicate_title", lambda yt, title: (True, ""))
    monkeypatch.setattr(fs, "_narrate", fake_narrate)
    monkeypatch.setattr(fs.random, "random", lambda: 0.0)  # always a priority theme
    monkeypatch.setattr(fs, "FACTS_DIR", tmp_path)

    with pytest.raises(_Stop):
        fs.run_facts_short()

    assert len(themes_asked) == 3
    assert themes_asked[1] != themes_asked[0]  # moved on after the repeated subject
    assert spoken["text"].startswith(GOOD_BEATS[0]["text"])  # the hook is the first thing said
    assert spoken["text"].endswith(
        f"{fs.FACTS_CTA} Which tardigrade power would you want? {fs.FACTS_COMMENT_PROMPT}"
    )
