"""Voice (Google Chirp 3 HD, edge-tts as fallback), karaoke captions, background
music, photo zoom, footage search and model recording for Facts & Wonders.

Nothing here uses the network: Google, Pexels, Pixabay and Anthropic are faked.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import types
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest
import requests
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config_facts  # noqa: E402
import facts_scheduler as fs  # noqa: E402
from fakes import LEAD, TAIL, FakeGoogle  # noqa: E402
from fakes import Resp as _Resp  # noqa: E402
from src import facts_quality as fq  # noqa: E402
from src import facts_voice as fv  # noqa: E402

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")

FAKE_KEY = "fake-test-key-123"
VOICE = "en-US-Chirp3-HD-Zephyr"

SENTENCES = [
    "Lightning is five times hotter than the surface of the Sun.",
    "One bolt heats the air to 30,000 degrees — in a split second.",
    "Follow for more!",
]
BEATS = [
    {"part": "hook", "text": "Lightning is five times hotter than the Sun.", "visual": "lightning strike"},
    {"part": "reason", "text": "A bolt heats the air to 30,000 degrees in a split second.", "visual": "lightning bolt night"},
    {"part": "twist", "text": "That heat makes the air explode, and the blast is thunder.", "visual": "thunderstorm clouds"},
]
OUTRO = "Follow for more amazing facts! Have you ever seen lightning up close? Tell me in the comments!"


def _fake_edge(calls: list):
    async def fake_edge_words(text, path):  # silence of the right length + one timing per word
        calls.append(text)
        words = text.split()
        seconds = len(words) / 2.8
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono",
                        "-t", f"{seconds:.2f}", "-c:a", "libmp3lame", str(path)], check=True)
        step = seconds / len(words)
        return [{"text": w.strip(".,!?"), "start": i * step, "end": (i + 1) * step} for i, w in enumerate(words)]
    return fake_edge_words


# ── Google Chirp 3 HD ────────────────────────────────────────────────────────

@needs_ffmpeg
def test_google_key_goes_in_a_header_never_in_the_url(tmp_path):
    fake = FakeGoogle(tmp_path)
    fv.google_synthesize("Lightning is hotter than the Sun.", tmp_path / "a.mp3",
                         api_key=FAKE_KEY, voice=VOICE, speaking_rate=1.1, post=fake)
    call = fake.calls[0]
    assert call["url"] == "https://texttospeech.googleapis.com/v1/text:synthesize"
    assert FAKE_KEY not in call["url"] and call["headers"]["X-Goog-Api-Key"] == FAKE_KEY
    assert call["body"]["voice"] == {"languageCode": "en-US", "name": VOICE}
    assert call["body"]["audioConfig"] == {"audioEncoding": "MP3", "speakingRate": 1.1}
    assert (tmp_path / "a.mp3").stat().st_size > 1000


@needs_ffmpeg
def test_a_voice_that_refuses_the_speaking_rate_still_speaks(tmp_path):
    good = FakeGoogle(tmp_path)
    bodies = []

    def picky(url, headers=None, data=None, timeout=None, **kw):
        body = json.loads(data)
        bodies.append(body)
        if "speakingRate" in body["audioConfig"]:
            return _Resp(400, {"error": {"message": "Speaking rate is not supported for this voice."}})
        return good(url, headers=headers, data=data, timeout=timeout)

    fv.google_synthesize("Lightning is hot.", tmp_path / "a.mp3", api_key=FAKE_KEY, voice=VOICE,
                         speaking_rate=1.1, post=picky)
    assert len(bodies) == 2 and "speakingRate" not in bodies[1]["audioConfig"]
    assert (tmp_path / "a.mp3").stat().st_size > 1000


def test_google_errors_never_show_the_key(tmp_path):
    with pytest.raises(fv.VoiceUnavailable) as err:
        fv.google_synthesize("Hi.", tmp_path / "a.mp3", api_key=FAKE_KEY, voice=VOICE, speaking_rate=1.0,
                             post=FakeGoogle(tmp_path, status=403))
    assert "HTTP 403" in str(err.value) and FAKE_KEY not in str(err.value)

    def broken(url, **kw):
        raise requests.ConnectionError(f"failed: {url}?key={FAKE_KEY}")

    with pytest.raises(fv.VoiceUnavailable) as err:
        fv.google_synthesize("Hi.", tmp_path / "a.mp3", api_key=FAKE_KEY, voice=VOICE, speaking_rate=1.0, post=broken)
    assert FAKE_KEY not in str(err.value) and err.value.__suppress_context__


@needs_ffmpeg
def test_google_narration_sentence_spans_and_word_timings(tmp_path):
    fake = FakeGoogle(tmp_path)
    guard = fv.UsageGuard(tmp_path / "usage.json", 10_000)
    n = fv.narrate_google(SENTENCES, tmp_path / "n.mp3", api_key=FAKE_KEY, voice=VOICE, speaking_rate=1.1,
                          guard=guard, gap=0.12, cache={}, post=fake)
    assert n.engine == f"google:{VOICE}" and len(fake.calls) == 3
    assert n.chars_sent == sum(map(len, SENTENCES)) == guard.used()

    # Sentences follow each other with the gap in between; the file is as long as all of them.
    assert n.sentences[0]["start"] == 0
    for a, b in zip(n.sentences, n.sentences[1:]):
        assert b["start"] == pytest.approx(a["end"] + 0.12, abs=0.02)
    assert n.duration == pytest.approx(n.sentences[-1]["end"], abs=0.1)

    # One timing per spoken word (the lone dash is a pause, not a word), in order,
    # inside the speech of its own sentence.
    counts = [len(fv.spoken_words(s)) for s in SENTENCES]
    assert counts == [11, 12, 3] and len(n.words) == sum(counts)
    assert "—" not in [w["text"] for w in n.words]
    assert all(w["start"] < w["end"] for w in n.words)
    assert all(a["end"] <= b["start"] + 1e-6 for a, b in zip(n.words, n.words[1:]))
    i = 0
    for span, c in zip(n.sentences, counts):
        mine, i = n.words[i:i + c], i + c
        assert mine[0]["start"] == pytest.approx(span["start"] + LEAD, abs=0.07)
        assert mine[-1]["end"] == pytest.approx(span["end"] - TAIL, abs=0.08)


@needs_ffmpeg
def test_lengthening_only_pays_for_new_sentences(tmp_path):
    fake, cache = FakeGoogle(tmp_path), {}
    guard = fv.UsageGuard(tmp_path / "usage.json", 10_000)
    kw = dict(api_key=FAKE_KEY, voice=VOICE, speaking_rate=1.1, guard=guard, cache=cache, post=fake)
    fv.narrate_google(SENTENCES, tmp_path / "n.mp3", **kw)
    longer = SENTENCES[:2] + ["Thunder is the sound of that air exploding outward."] + SENTENCES[2:]
    n = fv.narrate_google(longer, tmp_path / "n.mp3", **kw)
    assert len(fake.calls) == 4 and len(n.sentences) == 4
    assert guard.used() == sum(map(len, longer))


@needs_ffmpeg
def test_a_repeated_sentence_is_synthesized_once_and_keeps_its_own_audio(tmp_path):
    fake = FakeGoogle(tmp_path)
    guard = fv.UsageGuard(tmp_path / "usage.json", 10_000)
    sents = SENTENCES * 3
    n = fv.narrate_google(sents, tmp_path / "n.mp3", api_key=FAKE_KEY, voice=VOICE, speaking_rate=1.1,
                          guard=guard, gap=0.12, cache={}, post=fake)
    assert len(fake.calls) == 3 and guard.used() == sum(map(len, SENTENCES))
    lengths = [round(x["end"] - x["start"], 2) for x in n.sentences]
    assert lengths[:3] * 3 == lengths and len(set(lengths[:3])) == 3

    # Over nine sentences the computed timings still match where speech really starts.
    import re as _re
    err = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(n.audio), "-af", "silencedetect=noise=-40dB:d=0.08",
                          "-f", "null", "-"], capture_output=True, text=True).stderr
    measured = [float(x) for x in _re.findall(r"silence_end: ([\d.]+)", err)][:len(sents)]
    firsts, i = [], 0
    for s in sents:
        firsts.append(n.words[i]["start"])
        i += len(fv.spoken_words(s))
    assert np.abs(np.array(measured) - np.array(firsts)).max() < 0.03


def test_monthly_cap_stops_google_before_any_request(tmp_path):
    fake = FakeGoogle(tmp_path)
    guard = fv.UsageGuard(tmp_path / "usage.json", 60)
    guard.add(40)
    with pytest.raises(fv.VoiceUnavailable, match="monthly"):
        fv.narrate_google(SENTENCES, tmp_path / "n.mp3", api_key=FAKE_KEY, voice=VOICE, speaking_rate=1.1,
                          guard=guard, post=fake)
    assert fake.calls == []


def test_usage_counter_starts_again_each_month(tmp_path):
    path = tmp_path / "usage.json"
    fv.UsageGuard(path, 100, now=lambda: datetime(2026, 12, 31, 23, 0)).add(90)
    assert fv.UsageGuard(path, 100, now=lambda: datetime(2026, 12, 31, 23, 30)).used() == 90
    january = fv.UsageGuard(path, 100, now=lambda: datetime(2027, 1, 1, 0, 5))
    assert january.used() == 0 and january.allows(100)


def test_no_key_means_no_google_request(tmp_path):
    fake = FakeGoogle(tmp_path)
    with pytest.raises(fv.VoiceUnavailable, match="not set"):
        fv.narrate_google(SENTENCES, tmp_path / "n.mp3", api_key="", voice=VOICE, speaking_rate=1.1,
                          guard=fv.UsageGuard(tmp_path / "u.json", 10_000), post=fake)
    assert fake.calls == []


# ── Choosing the voice in the run ────────────────────────────────────────────

def _voice_env(monkeypatch, tmp_path, key: str | None):
    if key:
        monkeypatch.setenv("GOOGLE_TTS_API_KEY", key)
    else:
        monkeypatch.delenv("GOOGLE_TTS_API_KEY", raising=False)
    monkeypatch.setattr(config_facts, "TTS_ENGINE", "google")
    monkeypatch.setattr(fs, "TTS_USAGE_PATH", tmp_path / "usage.json")


@needs_ffmpeg
def test_with_a_key_google_speaks_and_usage_is_counted(monkeypatch, tmp_path):
    fake, edge_calls = FakeGoogle(tmp_path), []
    _voice_env(monkeypatch, tmp_path, FAKE_KEY)
    monkeypatch.setattr(fv.requests, "post", fake)
    monkeypatch.setattr(fs, "_edge_tts_words", _fake_edge(edge_calls))
    n = fs._narrate(BEATS, OUTRO, tmp_path / "n.mp3", cache={})
    assert n.engine == f"google:{config_facts.GOOGLE_TTS_VOICE}" and edge_calls == []
    assert len(fake.calls) == len(BEATS) + 3 and len(n.sentences) == len(BEATS) + 3
    assert json.loads((tmp_path / "usage.json").read_text())["chars"] == n.chars_sent > 0


@needs_ffmpeg
def test_without_a_key_the_video_still_gets_edge_tts(monkeypatch, tmp_path, caplog):
    edge_calls = []
    _voice_env(monkeypatch, tmp_path, None)
    monkeypatch.setattr(fs, "_edge_tts_words", _fake_edge(edge_calls))
    n = fs._narrate(BEATS, OUTRO, tmp_path / "n.mp3", cache={})
    assert n.engine.startswith("edge:") and len(edge_calls) == 1
    assert len(n.sentences) == len(BEATS) + 3
    assert n.sentences[0]["start"] == 0 and n.sentences[-1]["end"] == pytest.approx(n.duration)
    assert all(a["end"] == b["start"] for a, b in zip(n.sentences, n.sentences[1:]))
    assert "GOOGLE_TTS_API_KEY is not set" in caplog.text


@needs_ffmpeg
def test_google_failure_falls_back_without_leaking_the_key(monkeypatch, tmp_path, caplog):
    edge_calls = []
    _voice_env(monkeypatch, tmp_path, FAKE_KEY)
    monkeypatch.setattr(fv.requests, "post", FakeGoogle(tmp_path, status=403))
    monkeypatch.setattr(fs, "_edge_tts_words", _fake_edge(edge_calls))
    n = fs._narrate(BEATS, OUTRO, tmp_path / "n.mp3", cache={})
    assert n.engine.startswith("edge:") and edge_calls
    assert "HTTP 403" in caplog.text and FAKE_KEY not in caplog.text


# ── Karaoke captions ─────────────────────────────────────────────────────────

HIGHLIGHT = r"{\c&H00E5FF&\fscx114\fscy114}"


def _dialogues(path: Path) -> list[tuple[float, float, str]]:
    def secs(t: str) -> float:
        h, m, s = t.split(":")
        return int(h) * 3600 + int(m) * 60 + float(s)

    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("Dialogue:"):
            parts = line.split(",", 9)
            out.append((secs(parts[1]), secs(parts[2]), parts[9]))
    return out


def test_karaoke_one_event_per_word_at_most_three_words_no_overlap(tmp_path):
    words = fv.estimate_word_timings("Lightning is 5 times hotter than the Sun, seriously.", 0.10, 3.0)
    words += fv.estimate_word_timings("One bolt heats air to 30,000 degrees!", 3.4, 6.0)
    events = fs._build_karaoke_ass(words, duration=6.5, out_path=tmp_path / "k.ass")
    lines = _dialogues(tmp_path / "k.ass")
    assert events == len(lines) == len(words)
    for (s0, e0, _), (s1, _, _) in zip(lines, lines[1:]):
        assert s0 < e0 <= s1 + 1e-9
    for (start, _, text), w in zip(lines, words):
        visible = re.sub(r"\{[^}]*\}", "", text).split()
        assert 1 <= len(visible) <= 3 and all(v == v.upper() for v in visible)
        assert not any(v.endswith((",", ".", ";", ":")) for v in visible)
        assert text.count(HIGHLIGHT) == 1
        said = text.split(HIGHLIGHT, 1)[1].split("{", 1)[0]
        assert said == w["text"].upper().rstrip(",.;:")
        assert start == pytest.approx(w["start"], abs=0.006)
        assert not ("SERIOUSLY" in visible and "ONE" in visible)  # a caption never runs into the next sentence
    shown = " ".join(t for _, _, t in lines)
    assert r"{\c&HFFD54F&}5" in shown and "30,000" in shown   # numbers in blue, kept whole


def test_caption_times_never_show_60_seconds(tmp_path):
    words = [{"text": "Almost", "start": 59.0, "end": 59.996}, {"text": "there", "start": 59.996, "end": 61.2}]
    fs._build_karaoke_ass(words, duration=62.0, out_path=tmp_path / "k.ass")
    text = (tmp_path / "k.ass").read_text(encoding="utf-8")
    assert "0:01:00.00" in text and ":60." not in text


@needs_ffmpeg
def test_karaoke_renders_the_spoken_word_in_yellow(tmp_path):
    words = fv.estimate_word_timings("Lightning is hotter than the Sun.", 0.0, 2.0)
    fs._build_karaoke_ass(words, duration=2.0, out_path=tmp_path / "k.ass")
    video = tmp_path / "v.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=0x303030:s=540x960:d=2:r=30",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video)], check=True)
    fs._apply_subtitles(video, tmp_path / "k.ass", tmp_path / "captioned.mp4")
    t = (words[0]["start"] + words[0]["end"]) / 2
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", str(tmp_path / "captioned.mp4"),
                    "-frames:v", "1", str(tmp_path / "f.png")], check=True)
    img = np.asarray(Image.open(tmp_path / "f.png").convert("RGB")).astype(int)
    yellow = (img[..., 0] > 200) & (img[..., 1] > 170) & (img[..., 2] < 90)
    white = (img > 220).all(axis=-1)
    assert yellow.sum() > 200 and white.sum() > 200   # "LIGHTNING" in yellow, "IS HOTTER" in white


# ── Cuts follow the measured sentences ──────────────────────────────────────

def test_cuts_follow_measured_sentence_spans():
    beats = [{"part": "hook" if i == 0 else "reason", "text": "word " * 8, "visual": f"q{i}"} for i in range(6)]
    spans = [1.6, 6.2, 5.0, 7.1, 6.3, 8.0, 9.8]   # 6 beats + outro, as measured from the narration
    total = sum(spans)
    cuts = fq.plan_cuts(beats, "Follow for more!", total, min_cuts=15, min_s=2, max_s=4, spans=spans)
    assert sum(c["seconds"] for c in cuts) == pytest.approx(total)
    assert len(cuts) >= 15 and all(2 - 1e-9 <= c["seconds"] <= 4 + 1e-9 for c in cuts)
    assert cuts[0]["query"] == "q0"                  # the short hook keeps its own footage
    ends = np.cumsum(spans)
    t = 0.0
    for c in cuts:                                   # each cut shows the sentence spoken at its middle
        mid = t + c["seconds"] / 2
        k = int(np.searchsorted(ends, mid))
        expected = "q0" if t == 0 else ("q0" if k == 6 else f"q{k}")
        assert c["query"] == expected, (t, c)
        t += c["seconds"]


def test_spans_that_do_not_fit_are_ignored():
    beats = [{"part": "hook", "text": "a b c d", "visual": "q0"}, {"part": "twist", "text": "e f g h", "visual": "q1"}]
    with_bad = fq.plan_cuts(beats, "x y", 40.0, spans=[1.0, 2.0])       # wrong length: word counts used
    without = fq.plan_cuts(beats, "x y", 40.0)
    assert [c["seconds"] for c in with_bad] == [c["seconds"] for c in without]


# ── Background music ────────────────────────────────────────────────────────

@needs_ffmpeg
def test_music_library_track_is_used_looped_and_levelled(monkeypatch, tmp_path):
    lib = tmp_path / "bgm"
    lib.mkdir()
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=220:duration=3",
                    "-c:a", "libmp3lame", str(lib / "calm.mp3")], check=True)
    (lib / "SOURCES.md").write_text("calm.mp3: YouTube Audio Library", encoding="utf-8")
    (lib / "library" / ".git").mkdir(parents=True)          # the private repo, fetched by the workflow
    shutil.copy(lib / "calm.mp3", lib / "library" / "bright.mp3")
    shutil.copy(lib / "calm.mp3", lib / "library" / ".git" / "not-music.mp3")
    monkeypatch.setattr(config_facts, "BGM_DIR", str(lib))
    assert [p.name for p in fs._bgm_tracks()] == ["calm.mp3", "bright.mp3"]
    (lib / "library" / "bright.mp3").unlink()
    assert [p.name for p in fs._bgm_tracks()] == ["calm.mp3"]
    out = tmp_path / "bgm.wav"
    assert fs._generate_bgm(duration=8.0, out_path=out) == "calm.mp3"
    assert fv.probe_duration(out) == pytest.approx(8.0, abs=0.05)


@needs_ffmpeg
def test_music_is_not_the_same_as_the_last_videos(monkeypatch, tmp_path):
    lib = tmp_path / "bgm"
    lib.mkdir()
    for name in ("a.mp3", "b.mp3", "c.mp3", "d.mp3"):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=220:duration=1",
                        "-c:a", "libmp3lame", str(lib / name)], check=True)
    monkeypatch.setattr(config_facts, "BGM_DIR", str(lib))
    picks = {fs._generate_bgm(1.0, tmp_path / "bgm.wav", recent=["a.mp3", "b.mp3", "c.mp3"]) for _ in range(5)}
    assert picks == {"d.mp3"}
    # With every track used recently, any track is fine (never no music).
    assert fs._generate_bgm(1.0, tmp_path / "bgm.wav", recent=["a.mp3", "b.mp3", "c.mp3", "d.mp3"]) in {
        "a.mp3", "b.mp3", "c.mp3", "d.mp3"}


@needs_ffmpeg
def test_no_music_library_means_the_generated_chord(monkeypatch, tmp_path):
    monkeypatch.setattr(config_facts, "BGM_DIR", str(tmp_path / "missing"))
    assert fs._bgm_tracks() == []
    assert fs._generate_bgm(duration=2.0, out_path=tmp_path / "bgm.wav") == "generated chord"


@needs_ffmpeg
def test_music_ducks_under_the_voice(tmp_path):
    video = tmp_path / "v.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=black:s=64x112:d=4:r=30",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video)], check=True)
    voice = tmp_path / "voice.mp3"   # speech from 0.5 to 1.5 s, then silence
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=24000:duration=1",
                    "-af", "adelay=500:all=1,apad=whole_dur=4", "-ac", "1", "-c:a", "libmp3lame", str(voice)], check=True)
    music = tmp_path / "music.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=220:sample_rate=44100:duration=4",
                    str(music)], check=True)
    out = tmp_path / "mixed.mp4"
    fs._mix_audio(video, voice, music, out, duration=4.0, bgm_volume=0.3)
    pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-f", "s16le", "-ac", "1", "-ar", "44100", "-"],
                         capture_output=True, check=True).stdout
    x = np.frombuffer(pcm, dtype=np.int16).astype(np.float64)

    def level(t0: float, t1: float, lo: float, hi: float) -> float:
        seg = x[int(t0 * 44100):int(t1 * 44100)]
        spec = np.abs(np.fft.rfft(seg * np.hanning(len(seg))))
        freqs = np.fft.rfftfreq(len(seg), 1 / 44100)
        return spec[(freqs > lo) & (freqs < hi)].max() / len(seg)

    music_during, music_after = level(0.8, 1.3, 200, 240), level(2.6, 3.6, 200, 240)
    assert music_during < music_after * 0.5                 # at least 6 dB quieter under the voice
    assert level(0.8, 1.3, 980, 1020) > music_during * 2    # and the voice is on top


# ── Photos with a slow move (Ken Burns) ─────────────────────────────────────

def _make_photo(path: Path, w: int = 800, h: int = 1200) -> None:
    rng = np.random.default_rng(7)
    im = Image.fromarray(rng.integers(0, 70, (h, w, 3), dtype=np.uint8))
    draw = ImageDraw.Draw(im)
    for x in range(0, w, w // 8):
        draw.rectangle([x, 0, x + w // 40, h], fill=(235, 235, 235))
    im.save(path, quality=90)


def _gray_frames(path: Path, w: int, h: int) -> np.ndarray:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.uint8).reshape(-1, h, w).astype(np.float64)


def _shifts_x(frames: np.ndarray) -> np.ndarray:
    """Horizontal movement between consecutive frames, in pixels (sub-pixel, by correlation)."""
    w = frames.shape[2]
    prof = frames[:, frames.shape[1] // 3: 2 * frames.shape[1] // 3, :].mean(axis=1)
    prof -= prof.mean(axis=1, keepdims=True)
    out = []
    for a, b in zip(prof, prof[1:]):
        c = np.fft.irfft(np.fft.rfft(b) * np.conj(np.fft.rfft(a)), n=w)
        k = int(np.argmax(c))
        y0, y1, y2 = c[k - 1], c[k], c[(k + 1) % w]
        sub = k + 0.5 * (y0 - y2) / (y0 - 2 * y1 + y2)
        out.append(sub - w if sub > w / 2 else sub)
    return np.array(out)


@needs_ffmpeg
@pytest.mark.parametrize("move", [0, 1, 2, 3])
def test_photo_zoom_clip_has_the_exact_length_and_moves(monkeypatch, tmp_path, move):
    monkeypatch.setattr(config_facts, "RESOLUTION", "360x640")
    photo = tmp_path / "photo.jpg"
    _make_photo(photo)
    out = tmp_path / "kb.mp4"
    assert fs._ken_burns_clip(photo, out, 2.5, index=move) == pytest.approx(2.5, abs=0.01)
    info = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                           "stream=width,height,r_frame_rate,time_base,nb_frames,pix_fmt", "-of", "json", str(out)],
                          capture_output=True, text=True, check=True).stdout
    s = json.loads(info)["streams"][0]
    assert (s["width"], s["height"], s["r_frame_rate"], s["time_base"], int(s["nb_frames"]), s["pix_fmt"]) == \
        (360, 640, "30/1", "1/15360", 75, "yuv420p")
    frames = _gray_frames(out, 360, 640)
    assert np.abs(frames[0] - frames[-1]).mean() > 3   # the shot moves


@needs_ffmpeg
def test_photo_pan_moves_evenly_every_frame(monkeypatch, tmp_path):
    monkeypatch.setattr(config_facts, "RESOLUTION", "360x640")
    photo = tmp_path / "photo.jpg"
    _make_photo(photo)
    fs._ken_burns_clip(photo, tmp_path / "pan.mp4", 2.0, index=2)
    shifts = _shifts_x(_gray_frames(tmp_path / "pan.mp4", 360, 640))
    assert shifts.mean() < -0.3                         # the picture slides left: the camera pans right
    assert shifts.std() < 0.15 and shifts.max() < -0.1  # every frame moves, by about the same amount


@needs_ffmpeg
def test_photo_and_video_cuts_join_without_stretching(monkeypatch, tmp_path):
    monkeypatch.setattr(config_facts, "RESOLUTION", "216x384")
    photo = tmp_path / "photo.jpg"
    _make_photo(photo)
    clip = tmp_path / "clip.mp4"   # 24 fps landscape source, like many stock clips
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=24:d=6",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip)], check=True)
    a = fs._ken_burns_clip(photo, tmp_path / "a.mp4", 2.5, index=0)
    b = fs._slice_clip(clip, tmp_path / "b.mp4", 3.0, start=1.0)
    c = fs._ken_burns_clip(photo, tmp_path / "c.mp4", 2.0, index=3)
    joined = fs._compose_vertical_track([tmp_path / "a.mp4", tmp_path / "b.mp4", tmp_path / "c.mp4"],
                                        tmp_path / "joined.mp4", expected_seconds=a + b + c)
    assert joined == pytest.approx(7.5, abs=0.05)


# ── Filling cuts: clip, then photo, then generated ──────────────────────────

def _fill_env(monkeypatch, tmp_path, videos, photos):
    monkeypatch.setattr(config_facts, "RESOLUTION", "216x384")
    monkeypatch.setattr(fs, "FACTS_DIR", tmp_path)
    photo = tmp_path / "photo_src.jpg"
    _make_photo(photo)
    monkeypatch.setattr(fs, "_search_footage", lambda query, exclude=None: videos(query))
    monkeypatch.setattr(fs, "_search_photos", lambda query, exclude=None: photos(query))
    monkeypatch.setattr(fs, "_download", lambda url, path: shutil.copy(photo, path))


@needs_ffmpeg
def test_cuts_without_matching_clips_get_matching_photos(monkeypatch, tmp_path):
    _fill_env(
        monkeypatch, tmp_path,
        videos=lambda q: [{"url": "clip-city", "description": "city skyline at sunset", "provider": "pexels",
                           "kind": "video", "relevant": False}],
        photos=lambda q: [{"url": f"photo-{q}", "description": f"{q} photo", "provider": "pexels-photo",
                           "kind": "photo", "relevant": True}],
    )
    cuts = [{"seconds": 2.5, "beat": 0, "query": "lightning strike"}, {"seconds": 3.0, "beat": 1, "query": "storm clouds"}]
    fs._fill_cuts(cuts, "t", subject="lightning")
    assert [c["kind"] for c in cuts] == ["photo", "photo"] and all(c["relevant"] for c in cuts)
    assert [c["provider"] for c in cuts] == ["pexels-photo", "pexels-photo"]
    assert [round(c["actual_seconds"] * 30) for c in cuts] == [75, 90]


@needs_ffmpeg
def test_cuts_with_nothing_found_are_generated_and_count_as_not_matching(monkeypatch, tmp_path):
    _fill_env(monkeypatch, tmp_path, videos=lambda q: [], photos=lambda q: [])
    cuts = [{"seconds": 2.0, "beat": 0, "query": "lightning strike"}]
    fs._fill_cuts(cuts, "t", subject="lightning")
    assert cuts[0]["provider"] == "generated" and cuts[0]["relevant"] is False


# ── Footage search: Pexels v1, 40 per page, landscape when portrait runs short ─

def _video(slug: str, w: int, h: int) -> dict:
    return {"url": f"https://www.pexels.com/video/{slug}/", "avg_color": "#808080",
            "video_files": [{"width": w, "height": h, "link": f"https://cdn.example/{slug}-{w}x{h}.mp4"}]}


def test_footage_search_uses_pexels_v1_and_adds_landscape_when_portrait_runs_short(monkeypatch):
    calls = []

    def fake_get(url, headers=None, params=None, timeout=None, **kw):
        calls.append((url, dict(params or {}), dict(headers or {})))
        if "pexels.com" in url:
            if params["orientation"] == "portrait":
                return _Resp(200, {"videos": [_video("lightning-strike-at-night-1", 1080, 1920)]})
            return _Resp(200, {"videos": [_video("lightning-bolt-storm-2", 1920, 1080),
                                          _video("lightning-over-city-3", 3840, 2160),   # too big to download
                                          _video("lightning-flash-sky-4", 1280, 720),    # too soft once cropped
                                          _video("lightning-storm-sea-5", 1920, 1080)]})
        return _Resp(200, {"hits": []})   # Pixabay

    monkeypatch.setenv("PEXELS_API_KEY", "pexels-fake")
    monkeypatch.setenv("PIXABAY_API_KEY", "pixabay-fake")
    monkeypatch.setattr(fs.requests, "get", fake_get)
    found = fs._search_footage("lightning strike")

    first_url, first_params, first_headers = calls[0]
    assert first_url == "https://api.pexels.com/v1/videos/search"
    assert first_params["per_page"] == 40 and first_params["orientation"] == "portrait"
    assert first_headers["Authorization"] == "pexels-fake" and "pexels-fake" not in json.dumps(first_params)
    order = [("pexels" if "pexels" in u else "pixabay", p.get("orientation")) for u, p, _ in calls]
    assert order == [("pexels", "portrait"), ("pixabay", "vertical"), ("pexels", "landscape")]  # 3 matching: stop
    links = [f["url"] for f in found]
    assert links[0].endswith("1080x1920.mp4") and len(links) == 3
    assert not any("3840x2160" in link or "1280x720" in link for link in links)


def test_pixabay_errors_never_log_the_key(monkeypatch, caplog):
    def fake_get(url, params=None, **kw):
        raise requests.ConnectionError(f"Max retries exceeded with url: /api/videos/?key={params['key']}&q=x")

    monkeypatch.setenv("PIXABAY_API_KEY", "pixabay-secret-value")
    monkeypatch.setattr(fs.requests, "get", fake_get)
    assert fs._pixabay_videos("lightning", "portrait") == []
    assert "pixabay-secret-value" not in caplog.text and "ConnectionError" in caplog.text


def test_photo_search_asks_pexels_for_sharp_portrait_photos(monkeypatch):
    calls = []
    portrait = "https://images.pexels.com/photos/123/p.jpeg?auto=compress&cs=tinysrgb&fit=crop&h=1200&w=800"

    def fake_get(url, headers=None, params=None, timeout=None, **kw):
        calls.append((url, dict(params or {})))
        if "pexels.com" in url:
            return _Resp(200, {"photos": [{"alt": "Lightning strikes over a dark sea",
                                           "url": "https://www.pexels.com/photo/lightning-123/",
                                           "src": {"portrait": portrait, "large": "https://images.pexels.com/l.jpeg"}}]})
        return _Resp(200, {"hits": []})

    monkeypatch.setenv("PEXELS_API_KEY", "pexels-fake")
    monkeypatch.delenv("PIXABAY_API_KEY", raising=False)
    monkeypatch.setattr(fs.requests, "get", fake_get)
    found = fs._search_photos("lightning strike")
    assert calls[0][0] == "https://api.pexels.com/v1/search" and calls[0][1]["orientation"] == "portrait"
    assert found[0]["kind"] == "photo" and found[0]["relevant"] and found[0]["url"] == portrait + "&dpr=2"


# ── Which model wrote the script is recorded ────────────────────────────────

def _fake_anthropic(monkeypatch, answers: dict):
    class Block:
        def __init__(self, kind, text=""):
            self.type, self.text = kind, text

    class Messages:
        def create(self, model, max_tokens, messages):
            answer = answers[model]
            if isinstance(answer, Exception):
                raise answer
            return types.SimpleNamespace(content=[Block(*b) for b in answer], stop_reason="end_turn")

    class Client:
        def __init__(self, api_key):
            self.messages = Messages()

    monkeypatch.setitem(sys.modules, "anthropic", types.SimpleNamespace(Anthropic=Client))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-anthropic-key")
    monkeypatch.setattr(config_facts, "ANTHROPIC_MODELS", list(answers))
    monkeypatch.setattr(fs, "_LAST_MODEL_USED", "")


def test_the_model_that_answered_is_recorded(monkeypatch):
    _fake_anthropic(monkeypatch, {
        "claude-sonnet-5-5": RuntimeError("overloaded"),
        "claude-haiku-5-5": [("thinking",), ("text", '{"ok": true}')],
    })
    assert fs._ask_model("hi") == '{"ok": true}'
    assert fs._LAST_MODEL_USED == "claude-haiku-5-5"


def test_a_model_with_no_text_is_not_recorded(monkeypatch):
    _fake_anthropic(monkeypatch, {
        "claude-sonnet-5-5": [("thinking",)],            # cut off while thinking: no text
        "claude-haiku-5-5": [("text", "[]")],
    })
    assert fs._ask_model("hi") == "[]"
    assert fs._LAST_MODEL_USED == "claude-haiku-5-5"


def test_the_fallback_model_is_haiku_5_5():
    assert "claude-haiku-5-5" in config_facts.ANTHROPIC_MODELS
    assert "claude-haiku-4-5" not in config_facts.ANTHROPIC_MODELS
