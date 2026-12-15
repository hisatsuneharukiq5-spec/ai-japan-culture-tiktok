"""Facts & Wonders narration: Google Cloud Text-to-Speech (Chirp 3 HD).

Each sentence is synthesized on its own, so the exact start and end of every
sentence is known (the cuts follow them). Word timings inside a sentence are
estimated from syllables, inside the speech part of that sentence's audio
(Chirp 3 HD returns no word timestamps). The karaoke captions use them.

The API key comes from the GOOGLE_TTS_API_KEY environment variable (a GitHub
secret) and is sent in a header, never in the URL, so it cannot end up in a log.
A monthly character count keeps usage inside the free tier.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import requests

logger = logging.getLogger("facts.voice")

GOOGLE_TTS_URL = "https://texttospeech.googleapis.com/v1/text:synthesize"


class VoiceUnavailable(RuntimeError):
    """Google TTS can't be used for this video (no key, over the monthly cap, or an API error)."""


@dataclass
class Narration:
    audio: Path
    duration: float
    engine: str
    sentences: list[dict[str, Any]] = field(default_factory=list)  # {"text", "start", "end"}
    words: list[dict[str, Any]] = field(default_factory=list)      # {"text", "start", "end"}
    chars_sent: int = 0


# ── Text helpers ─────────────────────────────────────────────────────────────

def split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+", (text or "").strip())
    return [p.strip() for p in parts if p.strip()]


def syllables(word: str) -> float:
    """Rough spoken length of a word, in syllables (numbers count their digits)."""
    w = word.lower()
    digits = re.sub(r"[^0-9]", "", w)
    if digits:
        return max(1.0, 1.3 * len(digits))
    letters = re.sub(r"[^a-z]", "", w)
    if not letters:
        return 0.5
    groups = re.findall(r"[aeiouy]+", letters)
    n = len(groups)
    if letters.endswith("e") and n > 1 and not letters.endswith(("le", "ee")):
        n -= 1
    return float(max(1, n))


def spoken_words(sentence: str) -> list[str]:
    """The words of a sentence as they are spoken and captioned (lone dashes etc. dropped)."""
    return [w for w in sentence.split() if re.search(r"[A-Za-z0-9]", w)]


def estimate_word_timings(sentence: str, speech_start: float, speech_end: float) -> list[dict[str, Any]]:
    """Spread the words of one sentence over its speech, by syllables; commas and dashes add a short pause."""
    tokens = sentence.split()
    words, weights = [], []
    for i, w in enumerate(tokens):
        if not re.search(r"[A-Za-z0-9]", w):  # a lone dash or symbol: a pause after the previous word
            if weights and i < len(tokens) - 1:
                weights[-1] = (weights[-1][0], weights[-1][1] + 0.6)
            continue
        pause = 0.6 if re.search(r"[,;:—–-]$", w) and i < len(tokens) - 1 else 0.0
        words.append(w)
        weights.append((syllables(w), pause))
    if not words:
        return []
    total = sum(s + p for s, p in weights) or 1.0
    span = max(0.05, speech_end - speech_start)
    out, t = [], speech_start
    for w, (s, p) in zip(words, weights):
        d = span * s / total
        out.append({"text": w, "start": round(t, 3), "end": round(t + d, 3)})
        t += d + span * p / total
    out[-1]["end"] = round(speech_end, 3)
    return out


# ── ffmpeg helpers ───────────────────────────────────────────────────────────

def probe_duration(path: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True, text=True,
    ).stdout.strip()
    try:
        return float(out)
    except ValueError:
        return 0.0


def speech_bounds(path: Path, duration: float) -> tuple[float, float]:
    """Where speech starts and ends in a sentence's audio (skips leading/trailing silence)."""
    err = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", str(path), "-af", "silencedetect=noise=-40dB:d=0.08", "-f", "null", "-"],
        capture_output=True, text=True,
    ).stderr
    starts = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", err)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", err)]
    lead = ends[0] if starts and starts[0] <= 0.02 and ends else 0.0
    # The last silence runs to the end of the file (MP3 padding can leave ~50 ms after it).
    tail = starts[-1] if starts and (len(ends) < len(starts) or ends[-1] >= duration - 0.12) else duration
    if tail <= lead + 0.1:
        return 0.0, duration
    return lead, tail


def to_wav(src: Path, out_path: Path, rate: int = 24000) -> float:
    """Decode to mono PCM WAV and return its exact length.

    MP3 files carry encoder padding, so their reported lengths are a few
    hundredths of a second off; added up over ten sentences, captions would drift.
    Sentence timings are measured on the decoded audio instead.
    """
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(src), "-ac", "1", "-ar", str(rate),
                    "-c:a", "pcm_s16le", str(out_path)], check=True)
    return probe_duration(out_path)


def concat_with_gaps(parts: list[Path], gap: float, out_path: Path) -> None:
    """Sentence audios one after another with `gap` seconds of silence in between, as one MP3."""
    inputs, filters, labels = [], [], []
    for i, p in enumerate(parts):
        inputs += ["-i", str(p)]
        pad = f",apad=pad_dur={gap:.3f}" if i < len(parts) - 1 and gap > 0 else ""
        filters.append(f"[{i}:a]aresample=24000,aformat=channel_layouts=mono{pad}[s{i}]")
        labels.append(f"[s{i}]")
    graph = ";".join(filters) + ";" + "".join(labels) + f"concat=n={len(parts)}:v=0:a=1[out]"
    subprocess.run(["ffmpeg", "-v", "error", "-y", *inputs, "-filter_complex", graph, "-map", "[out]",
                    "-c:a", "libmp3lame", "-b:a", "128k", str(out_path)], check=True)


# ── Monthly character guard ─────────────────────────────────────────────────

class UsageGuard:
    """Characters sent to Google this month, kept in a small JSON file."""

    def __init__(self, path: Path, limit: int, now: Callable[[], datetime] = datetime.now):
        self.path, self.limit, self.now = path, int(limit), now

    def _load(self) -> dict[str, Any]:
        month = self.now().strftime("%Y-%m")
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if data.get("month") == month:
                return data
        except (OSError, ValueError):
            pass
        return {"month": month, "chars": 0}

    def used(self) -> int:
        return int(self._load()["chars"])

    def allows(self, n: int) -> bool:
        return self.used() + n <= self.limit

    def add(self, n: int) -> None:
        data = self._load()
        data["chars"] = int(data["chars"]) + int(n)
        data["limit"] = self.limit
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


# ── Google Chirp 3 HD ────────────────────────────────────────────────────────

def google_synthesize(text: str, out_path: Path, *, api_key: str, voice: str, speaking_rate: float,
                      post: Callable[..., Any] | None = None, timeout: float = 60.0) -> None:
    post = post or requests.post
    lang = "-".join(voice.split("-")[:2]) or "en-US"
    body = {
        "input": {"text": text},
        "voice": {"languageCode": lang, "name": voice},
        "audioConfig": {"audioEncoding": "MP3", "speakingRate": speaking_rate},
    }
    headers = {"X-Goog-Api-Key": api_key, "Content-Type": "application/json"}

    def send() -> Any:
        try:
            return post(GOOGLE_TTS_URL, headers=headers, data=json.dumps(body), timeout=timeout)
        except requests.RequestException as exc:
            raise VoiceUnavailable(f"Google TTS request failed: {type(exc).__name__}") from None

    def error_message(r: Any) -> str:
        try:
            return str(r.json().get("error", {}).get("message", ""))
        except ValueError:
            return ""

    resp = send()
    if resp.status_code == 400 and "rate" in error_message(resp).lower():
        # A voice that refuses the speaking rate still speaks at its normal pace.
        logger.warning("Google TTS refused speakingRate %.2f; using the voice's normal pace", speaking_rate)
        body["audioConfig"].pop("speakingRate", None)
        resp = send()
    if resp.status_code != 200:
        raise VoiceUnavailable(f"Google TTS HTTP {resp.status_code}: {error_message(resp)[:200]}")
    audio = resp.json().get("audioContent")
    if not audio:
        raise VoiceUnavailable("Google TTS returned no audio")
    out_path.write_bytes(base64.b64decode(audio))


def narrate_google(
    sentences: list[str],
    out_path: Path,
    *,
    api_key: str,
    voice: str,
    speaking_rate: float,
    guard: UsageGuard,
    gap: float = 0.12,
    cache: dict[str, Path] | None = None,
    post: Callable[..., Any] | None = None,
) -> Narration:
    """One Google request per sentence (cached across lengthen/shorten rounds), then joined."""
    if not api_key:
        raise VoiceUnavailable("GOOGLE_TTS_API_KEY is not set")
    cache = {} if cache is None else cache
    todo = list(dict.fromkeys(s for s in sentences if s not in cache))  # each new sentence once
    chars = sum(len(s) for s in todo)
    if not guard.allows(chars):
        raise VoiceUnavailable(f"monthly Google TTS limit reached ({guard.used()} + {chars} > {guard.limit} chars)")
    for s in todo:
        tag = hashlib.sha1(s.encode("utf-8")).hexdigest()[:12]  # one file per sentence text
        mp3 = out_path.with_name(f"{out_path.stem}_{tag}.mp3")
        google_synthesize(s, mp3, api_key=api_key, voice=voice, speaking_rate=speaking_rate, post=post)
        guard.add(len(s))
        wav = mp3.with_suffix(".wav")
        to_wav(mp3, wav)
        cache[s] = wav

    parts = [cache[s] for s in sentences]
    concat_with_gaps(parts, gap, out_path)
    spans, words, t = [], [], 0.0
    for s, part in zip(sentences, parts):
        d = probe_duration(part)   # exact: decoded PCM
        lead, tail = speech_bounds(part, d)
        spans.append({"text": s, "start": round(t, 3), "end": round(t + d, 3)})
        words += estimate_word_timings(s, t + lead, t + tail)
        t += d + gap
    return Narration(audio=out_path, duration=probe_duration(out_path), engine=f"google:{voice}",
                     sentences=spans, words=words, chars_sent=chars)


def spans_from_words(sentences: list[str], words: list[dict[str, Any]], total: float) -> list[dict[str, Any]]:
    """Sentence spans from word timings (edge-tts), matching words to sentences in order."""
    spans, i = [], 0
    for s in sentences:
        n = len(spoken_words(s))
        chunk = words[i:i + n] if n else []
        i += n
        start = chunk[0]["start"] if chunk else (spans[-1]["end"] if spans else 0.0)
        end = chunk[-1]["end"] if chunk else start
        spans.append({"text": s, "start": start, "end": end})
    for a, b in zip(spans, spans[1:]):  # hand pauses to the sentence before them
        a["end"] = b["start"]
    if spans:
        spans[0]["start"], spans[-1]["end"] = 0.0, total
    return spans
