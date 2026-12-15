"""Facts & Wonders video quality (2026-12-15 review of the lightning Short e-M-Qs5_4b0):
cuts every 2-4 s (at least 15), footage that matches each sentence, no fixed filler,
the hook first, hook -> reasons -> twist -> question, and a gate before upload."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import config_facts  # noqa: E402
import facts_scheduler as fs  # noqa: E402
from fakes import FakeGoogle  # noqa: E402
from src import facts_quality as fq  # noqa: E402
from src import facts_voice as fv  # noqa: E402

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not installed")

BEATS = [
    {"part": "hook", "text": "Lightning is five times hotter than the surface of the Sun.", "visual": "lightning strike night"},
    {"part": "reason", "text": "A bolt heats the air around it to about 30,000 degrees Celsius in microseconds.", "visual": "lightning bolt slow motion"},
    {"part": "reason", "text": "That air expands so fast it breaks the sound barrier, and that blast is thunder.", "visual": "thunderstorm clouds"},
    {"part": "reason", "text": "Earth gets hit around 100 times every second, mostly over land near the equator.", "visual": "storm over land aerial"},
    {"part": "reason", "text": "Most bolts are only a few centimetres wide but several kilometres long.", "visual": "lightning bolt sky"},
    {"part": "twist", "text": "One flash over the American South stretched 829 kilometres, longer than the distance from Tokyo to Hiroshima.", "visual": "lightning across sky"},
]
MIN_W, MAX_W = config_facts.SCRIPT_MIN_WORDS, config_facts.SCRIPT_MAX_WORDS


def with_text(i, text, part=None):
    beats = [dict(b) for b in BEATS]
    beats[i]["text"] = text
    if part:
        beats[i]["part"] = part
    return beats


# ── Script gate ──────────────────────────────────────────────────────────────

def test_good_script_passes():
    assert fq.script_issues(BEATS, MIN_W, MAX_W) == []


@pytest.mark.parametrize("beats, expected", [
    (with_text(0, "This is so cool: lightning is five times hotter than the Sun."), "stock phrase"),
    (with_text(0, "Did you know lightning is five times hotter than the Sun's surface?"), "stock phrase"),
    (with_text(0, "Have you ever wondered how hot lightning really gets when it hits?"), "stock phrase"),
    (with_text(0, "Lightning, which you have probably seen many times during summer storms at night, is five times hotter than the Sun."), "hook too long"),
    (with_text(5, "Your body also creates around twenty-five million new cells every second, scientists say."), "old filler"),
    (with_text(5, "Lightning can heat the air to 30,000 degrees, which is really very hot indeed for sure."), "said twice"),
    (with_text(5, "Most bolts are only a few centimetres wide but several kilometres long indeed."), "nearly the same"),
    (BEATS[:-1], "last beat is not the twist"),
    (BEATS[:1] + BEATS[-1:], "needs hook"),
])
def test_script_gate_rejects(beats, expected):
    issues = fq.script_issues(beats, MIN_W, MAX_W)
    assert any(expected in i for i in issues), issues


def test_shortening_keeps_hook_and_twist():
    shorter = fq.drop_one_reason(BEATS)
    assert shorter[0] == BEATS[0] and shorter[-1] == BEATS[-1] and len(shorter) == len(BEATS) - 1
    two_reasons = [BEATS[0], BEATS[1], BEATS[2], BEATS[-1]]
    assert fq.drop_one_reason(two_reasons) is None  # never fewer than 2 reasons


def test_lengthening_goes_before_the_twist():
    extra = [{"part": "reason", "text": "Sprites flash red above storms, 80 km up.", "visual": "red sprite lightning"}]
    longer = fq.insert_reasons(BEATS, extra)
    assert longer[-1] == BEATS[-1] and longer[-2]["text"].startswith("Sprites")


def test_no_fixed_filler_left_in_the_pipeline():
    source = (ROOT / "facts_scheduler.py").read_text(encoding="utf-8").lower()
    for marker in fq.OLD_FILLER_MARKERS:
        assert marker not in source, marker


# ── Cut plan ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("seconds", [30.0, 38.0, 45.0, 52.5, 59.0])
def test_cut_plan_every_2_to_4_seconds_at_least_15(seconds):
    outro = fs._outro("Have you ever seen lightning up close?")
    cuts = fq.plan_cuts(BEATS, outro, seconds, min_cuts=15, min_s=2.0, max_s=4.0)
    assert len(cuts) >= 15
    assert all(2.0 - 1e-6 <= c["seconds"] <= 4.0 + 1e-6 for c in cuts), [round(c["seconds"], 2) for c in cuts]
    assert sum(c["seconds"] for c in cuts) == pytest.approx(seconds)
    assert [c["beat"] for c in cuts] == sorted(c["beat"] for c in cuts if c["beat"] >= 0) + [-1] * sum(c["beat"] < 0 for c in cuts)
    assert cuts[0]["query"] == BEATS[0]["visual"] and cuts[-1]["query"] == BEATS[0]["visual"]  # outro reuses the hook's shot


def test_cut_frames_add_up_exactly():
    cuts = fq.plan_cuts(BEATS, "Subscribe! Seen one? Tell me in the comments!", 44.37)
    frames = fq.cut_frames(cuts, 30, 44.37)
    assert sum(frames) == round(44.37 * 30)
    assert all(55 <= f <= 125 for f in frames)


# ── Footage filter ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("description, query, usable, relevant", [
    ("https://www.pexels.com/video/a-man-posing-in-underwear-5384672/", "lightning strike night", False, False),
    ("https://www.pexels.com/video/fashion-model-in-a-studio-3205/", "stomach anatomy", False, False),
    ("https://www.pexels.com/video/man-thinking-in-a-studio-8001/", "lightning strike night", False, False),
    ("https://www.pexels.com/video/a-man-walking-in-the-rain-1234/", "thunderstorm clouds", False, False),
    ("https://www.pexels.com/video/woman-running-in-the-park-2222/", "person running", True, True),
    ("https://www.pexels.com/video/lightning-strike-during-a-storm-856392/", "lightning strike night", True, True),
    ("storm, thunder, lightning, weather https://pixabay.com/videos/storm-123/", "thunderstorm clouds", True, False),
    ("https://www.pexels.com/video/city-skyline-at-sunset-777/", "lightning strike night", True, False),
])
def test_footage_filter(description, query, usable, relevant):
    ok, rel, _ = fq.judge_footage(description, query)
    assert (ok, rel) == (usable, relevant)


def test_dark_subjects_keep_dark_footage():
    assert fq.is_dark_query("lightning strike night") and fq.is_dark_query("galaxy stars")
    assert not fq.is_dark_query("stomach anatomy 3d")


# ── Video gate ───────────────────────────────────────────────────────────────

def cuts_of(n, seconds=3.0, relevant=True):
    return [{"seconds": seconds, "actual_seconds": seconds, "relevant": relevant, "usable": True} for _ in range(n)]


def test_video_gate_passes_a_good_video():
    assert fq.video_issues(cuts_of(16), 48.0, 48.0, 15) == []


@pytest.mark.parametrize("cuts, joined, expected, scenes, needle", [
    (cuts_of(3, 18.0), 54.0, 54.0, 3, "only 3 cuts"),
    (cuts_of(16), 125.0, 48.0, 15, "stretched"),          # the 2026-12-15 bug
    (cuts_of(16, relevant=False), 48.0, 48.0, 15, "match their sentence"),
    (cuts_of(16), 48.0, 48.0, 2, "looks frozen"),
    (cuts_of(15, 5.0), 75.0, 75.0, 15, "not 2-4s"),
])
def test_video_gate_blocks(cuts, joined, expected, scenes, needle):
    issues = fq.video_issues(cuts, joined, expected, scenes)
    assert any(needle in i for i in issues), issues


# ── ffmpeg: cutting and joining (regression test for the lightning Short) ───

COLORS = {"red": (255, 0, 0), "lime": (0, 255, 0), "blue": (0, 0, 255), "yellow": (255, 255, 0),
          "magenta": (255, 0, 255), "cyan": (0, 255, 255), "white": (255, 255, 255), "orange": (255, 165, 0)}
SOURCES = [  # colour, size, frame rate: mixed like real Pexels/Pixabay footage
    ("red", "108x192", "30"), ("lime", "192x108", "25"), ("blue", "72x128", "60"), ("yellow", "108x192", "24"),
    ("magenta", "216x384", "30000/1001"), ("cyan", "128x72", "50"), ("white", "108x192", "25"),
    ("orange", "192x108", "60000/1001"),
]


def _make_sources(tmp: Path) -> list[Path]:
    paths = []
    for i, (color, size, rate) in enumerate(SOURCES, 1):
        p = tmp / f"src_{i}.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c={color}:s={size}:r={rate}:d=8",
                        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(p)], check=True)
        paths.append(p)
    return paths


def _color_at(video: Path, t: float) -> str:
    px = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.2f}", "-i", str(video), "-frames:v", "1",
                         "-vf", "scale=1:1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True).stdout
    return min(COLORS, key=lambda k: sum((a - b) ** 2 for a, b in zip(COLORS[k], px[:3])))


@needs_ffmpeg
def test_mixed_frame_rates_join_without_stretching(tmp_path):
    sources = _make_sources(tmp_path)
    cuts = []
    for i, src in enumerate(sources, 1):
        seg = tmp_path / f"cut_{i}.mp4"
        actual = fs._slice_clip(src, seg, 3.0, start=1.0, size=(108, 192), fps=30)
        assert actual == pytest.approx(3.0, abs=0.04)
        cuts.append(seg)
    joined = fs._compose_vertical_track(cuts, tmp_path / "joined.mp4")
    assert joined == pytest.approx(24.0, abs=0.1)  # the old code made 8 x 3 s into 100+ s
    seen = [_color_at(tmp_path / "joined.mp4", 3.0 * k + 1.5) for k in range(8)]
    assert seen == [c for c, _, _ in SOURCES]  # each source for exactly its own 3 s, in order


@needs_ffmpeg
def test_join_refuses_a_stretched_result(tmp_path):
    src = _make_sources(tmp_path)[0]
    seg = tmp_path / "cut.mp4"
    fs._slice_clip(src, seg, 3.0, size=(108, 192), fps=30)
    with pytest.raises(RuntimeError, match="add up to"):
        fs._compose_vertical_track([seg, seg], tmp_path / "joined.mp4", expected_seconds=20.0)


# ── The whole run, offline: footage, cuts, gate, upload decision ────────────

def _fake_run_env(monkeypatch, tmp_path, footage, voice="edge"):
    """Run run_facts_short with no network: fake model, fake TTS, local footage.

    voice="edge": no Google key, edge-tts (faked as silence) speaks.
    voice="google": a key is set and a fake Google Chirp 3 HD speaks (a tone per sentence)."""
    srcs = _make_sources(tmp_path)
    uploads = []
    monkeypatch.setattr(config_facts, "RESOLUTION", "108x192")
    monkeypatch.setattr(fs, "FACTS_DIR", tmp_path)
    monkeypatch.setattr(fs, "REGISTRY_PATH", tmp_path / "registry.jsonl")
    monkeypatch.setattr(fs, "_authenticate_youtube", lambda: object())
    monkeypatch.setattr(fs, "_registry_rows", lambda: [])
    monkeypatch.setattr(fs, "_ensure_not_duplicate_title", lambda yt, title: (True, ""))
    monkeypatch.setattr(fs, "_build_script", lambda **kw: {
        "title": "Lightning Is 5x Hotter Than The Sun! ⚡", "topic": "lightning", "theme": "secrets of the Earth",
        "beats": BEATS, "question": "Have you ever seen lightning up close?"})

    async def fake_edge_words(text, path):  # edge-tts: silence of the right length + word timings
        words = text.split()
        seconds = len(words) / 2.8
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono",
                        "-t", f"{seconds:.2f}", "-c:a", "libmp3lame", str(path)], check=True)
        step = seconds / len(words)
        return [{"text": w.strip(".,!?"), "start": i * step, "end": (i + 1) * step} for i, w in enumerate(words)]

    monkeypatch.setattr(fs, "_edge_tts_words", fake_edge_words)
    monkeypatch.setattr(fs, "TTS_USAGE_PATH", tmp_path / "tts_usage.json")
    monkeypatch.setattr(config_facts, "TTS_ENGINE", "google")
    if voice == "google":
        monkeypatch.setenv("GOOGLE_TTS_API_KEY", "fake-test-key-123")
        monkeypatch.setattr(fv.requests, "post", FakeGoogle(tmp_path, seconds_per_char=0.07))
    else:
        monkeypatch.delenv("GOOGLE_TTS_API_KEY", raising=False)
    monkeypatch.setattr(fs, "_search_footage", lambda query, exclude=None: footage(query, srcs, exclude or set()))
    monkeypatch.setattr(fs, "_search_photos", lambda query, exclude=None: [])
    monkeypatch.setattr(fs, "_bgm_tracks", lambda: [])
    monkeypatch.setattr(fs, "_download", lambda url, path: shutil.copy(url, path))
    monkeypatch.setattr(fs, "_has_motion", lambda path: True)
    monkeypatch.setattr(fs, "_upload_to_youtube", lambda **kw: uploads.append(kw) or "VIDEO123")
    # No side effects outside tmp_path: quota counter, post-upload growth actions, thumbnail.
    import src.growth_engine as growth_engine
    import src.quota_guard as quota_guard
    import src.thumbnail_generator as thumbnail_generator
    monkeypatch.setattr(quota_guard, "_QUOTA_FILE", tmp_path / "quota.json")
    monkeypatch.setattr(growth_engine, "post_upload_actions", lambda **kw: {"skipped": "test"})
    monkeypatch.setattr(thumbnail_generator, "create_facts_thumbnail", lambda **kw: (_ for _ in ()).throw(RuntimeError("test")))
    real_validate = fs._validate_video_quality

    def validate_ignoring_size(path, duration):  # tiny test frames make tiny files
        _, issues = real_validate(path, duration)
        issues = [i for i in issues if "too small" not in i]
        return not issues, issues

    monkeypatch.setattr(fs, "_validate_video_quality", validate_ignoring_size)
    return uploads


@needs_ffmpeg
@pytest.mark.parametrize("voice", ["edge", "google"])
def test_offline_run_cuts_and_uploads(monkeypatch, tmp_path, capsys, voice):
    def footage(query, srcs, exclude):  # every source matches the query
        return [{"url": str(s), "description": f"{query} {i}", "provider": "pexels", "relevant": True}
                for i, s in enumerate(srcs) if str(s) not in exclude]

    uploads = _fake_run_env(monkeypatch, tmp_path, footage, voice=voice)
    entry = fs.run_facts_short()
    assert entry["video_id"] == "VIDEO123" and len(uploads) == 1
    cq = entry["clip_quality"]
    assert cq["cuts"] >= 15 and cq["matching_share"] >= 0.8 and cq["lavfi_clips"] == 0
    assert entry["beats"][0] == "hook" and entry["beats"][-1] == "twist"
    out = capsys.readouterr().out
    assert "[facts-quality] cuts=" in out and f"voice={voice}:" in out and "bgm=generated chord" in out
    saved = json.loads((tmp_path / "registry.jsonl").read_text().splitlines()[-1])
    assert saved["question"] == "Have you ever seen lightning up close?"
    assert saved["voice"].startswith(f"{voice}:") and saved["bgm"] == "generated chord" and "model" in saved
    assert saved["clip_quality"]["photos"] == 0
    # Word-by-word captions: one caption event per spoken word.
    ass = next(tmp_path.glob("*.ass")).read_text(encoding="utf-8")
    assert ass.count("Dialogue:") >= len(fv.spoken_words(" ".join(b["text"] for b in BEATS)))


@needs_ffmpeg
def test_offline_run_refuses_to_upload_unrelated_footage(monkeypatch, tmp_path):
    def footage(query, srcs, exclude):  # nothing matches the sentences
        return [{"url": str(s), "description": "city skyline at sunset", "provider": "pexels", "relevant": False}
                for s in srcs if str(s) not in exclude]

    uploads = _fake_run_env(monkeypatch, tmp_path, footage)
    with pytest.raises(RuntimeError, match="Quality gate failed twice"):
        fs.run_facts_short()
    assert uploads == []
