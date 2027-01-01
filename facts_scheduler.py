"""Facts & Wonders shorts pipeline and autonomous scheduler."""

from __future__ import annotations

import asyncio
from collections import Counter
import json
import logging
import math
import os
import random
import re
import shutil
import subprocess
import tempfile
import time
from xml.etree import ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

import config_facts
from src import facts_dedup
from src import facts_quality as fq
from src import facts_voice as fv

load_dotenv()

ROOT = Path(__file__).resolve().parent
OUTPUT_DIR = ROOT / "output"
FACTS_DIR = OUTPUT_DIR / "facts"
FACTS_DIR.mkdir(parents=True, exist_ok=True)
FACTS_CTA = "Subscribe for daily 60-second science facts!"
# Every script ends with a question to the viewer (after the CTA) to get comments.
FACTS_QUESTION_FALLBACK = "Which fact surprised you the most?"
FACTS_COMMENT_PROMPT = "Tell me in the comments!"
FACTS_QUESTION_MAX_WORDS = 15
(OUTPUT_DIR / "analytics").mkdir(parents=True, exist_ok=True)
(ROOT / "logs").mkdir(parents=True, exist_ok=True)

FACTS_LOG_PATH = ROOT / "logs" / "facts_schedule.log"
ERROR_LOG_PATH = ROOT / "logs" / "error.log"

logger = logging.getLogger("facts_scheduler")
if not logger.handlers:
    logger.setLevel(logging.INFO)
    handler = logging.FileHandler(FACTS_LOG_PATH, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s [facts_scheduler] %(levelname)s: %(message)s"))
    logger.addHandler(handler)

error_logger = logging.getLogger("facts_scheduler.error")
if not error_logger.handlers:
    error_logger.setLevel(logging.ERROR)
    _err_handler = logging.FileHandler(ERROR_LOG_PATH, encoding="utf-8")
    _err_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    error_logger.addHandler(_err_handler)

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube",
]
TOKEN_FILE = ROOT / "config" / "youtube_token_facts.json"
CLIENT_SECRETS_FILE = ROOT / "config" / "youtube_client_secrets.json"

REGISTRY_PATH = OUTPUT_DIR / "analytics" / "facts_upload_registry.jsonl"
SCHEDULE_PATH = OUTPUT_DIR / "analytics" / "facts_daily_schedule.json"
CYCLE_REPORT_PATH = OUTPUT_DIR / "analytics" / "facts_cycle_latest.json"

MIN_SOURCE_HEIGHT = 720
MAX_SOURCE_HEIGHT = 1920  # portrait: 1080x1920 renditions when there are (sharper than 720x1280)
LANDSCAPE_SOURCE_HEIGHT = 1080  # landscape clips: 1920x1080, the middle is cropped to 9:16
MAX_DOWNLOAD_BYTES = 30 * 1024 * 1024  # 30MB
MAX_SOURCE_DURATION_SEC = 45.0
SEARCH_TIMEOUT_SEC = 15
MAX_SEARCH_KEYWORDS = 6
MAX_SEARCH_URLS = 40
FACTS_SUBTITLE_MAX_WORDS = 4
POST_JITTER_MIN_SEC = 120    # 2 min minimum — more human-like
POST_JITTER_MAX_SEC = 900   # up to 15 min — harder for YouTube to fingerprint
FACTS_DUPLICATE_LOOKBACK_DAYS = 90
FACTS_SCRIPT_ATTEMPTS = 8
RECENT_TOPIC_AVOID_COUNT = 20


def _active_facts_hashtags() -> list[str]:
    learned = getattr(config_facts, "LEARNED_HASHTAGS", None)
    if isinstance(learned, list):
        cleaned = [str(tag).strip() for tag in learned if str(tag).strip()]
        if cleaned:
            return cleaned
    return config_facts.SHORTS_HASHTAGS


def _optimize_title_for_growth(title: str) -> str:
    candidate = (title or "").strip()
    if not candidate:
        return candidate

    # Strip any trailing #Shorts first so we can control placement cleanly.
    clean = re.sub(r"\s*#[Ss]horts\s*$", "", candidate).strip()

    if not any(ch.isdigit() for ch in clean):
        if len(clean) <= 86:
            clean = f"{clean} (3 Facts)"
        else:
            clean = f"{clean[:82].rstrip()} (3 Facts)"

    # Always append #Shorts at the very end (not mid-title).
    if len(clean) <= 92:
        candidate = f"{clean} #Shorts"
    else:
        candidate = clean

    return candidate[:100].strip()


def _ffmpeg() -> str:
    return shutil.which("ffmpeg") or "ffmpeg"


def _safe_name(text: str, max_len: int = 60) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", text).strip("_")[:max_len] or "facts_short"


def _run(cmd: list[str], timeout: int = 600) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError(result.stderr[-500:] or "Command failed")
    return result


def _ffprobe_duration(path: Path) -> float:
    ffprobe = shutil.which("ffprobe") or "ffprobe"
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(path),
    ]
    try:
        out = subprocess.check_output(cmd, text=True).strip()
        return float(out)
    except Exception:
        return 57.0


def _split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+", text.strip())
    return [p.strip() for p in parts if p.strip()]


def _wrap_caption_words(sentence: str, max_words: int = 4) -> str:
    words = sentence.split()
    lines = [" ".join(words[i : i + max_words]) for i in range(0, len(words), max_words)]
    return "\\N".join(lines)


def _apply_highlight_markup(text: str) -> str:
    # Use a lambda so the matched word (m.group(1)) is inserted correctly.
    # The raw-string replacement r"\\1" does NOT reference the regex group —
    # it produces a literal \1 which corrupts ASS tags and causes "/" artefacts.
    out = text
    for word in config_facts.HIGHLIGHT_WORDS:
        pattern = re.compile(rf"\b({re.escape(word)})\b", re.IGNORECASE)
        out = pattern.sub(
            lambda m: "{\\c&H00FFFF&\\fs90}" + m.group(1) + "{\\r}",
            out,
        )
    return out


def _build_ass_subtitles(script_text: str, duration: float, out_path: Path) -> None:
    sentences = _split_sentences(script_text)
    if not sentences:
        sentences = [script_text]

    duration = max(0.5, float(duration))
    word_counts = [max(1, len(re.findall(r"[A-Za-z0-9']+", sentence))) for sentence in sentences]
    total_words = sum(word_counts) or len(sentences)

    raw_durations = [duration * (count / total_words) for count in word_counts]
    min_per_sentence = min(1.2, max(0.4, duration / (len(sentences) * 2.0)))

    if sum(max(value, min_per_sentence) for value in raw_durations) <= duration:
        segment_durations = [max(value, min_per_sentence) for value in raw_durations]
        scale = duration / sum(segment_durations)
        segment_durations = [value * scale for value in segment_durations]
    else:
        segment_durations = raw_durations
    styles = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,72,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,1,0,0,0,100,100,0,0,1,4,0,5,40,40,960,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    def fmt(seconds: float) -> str:
        seconds = max(0.0, seconds)
        h = int(seconds // 3600)
        m = int((seconds % 3600) // 60)
        s = seconds % 60
        return f"{h}:{m:02d}:{s:05.2f}"

    lines: list[str] = [styles]
    cursor = 0.0
    for idx, sentence in enumerate(sentences):
        start = cursor
        if idx == len(sentences) - 1:
            end = duration
        else:
            end = min(duration, cursor + segment_durations[idx])
            if end <= start:
                end = min(duration, start + 0.2)
        wrapped = _wrap_caption_words(sentence, 4)
        highlighted = _apply_highlight_markup(wrapped)
        lines.append(f"Dialogue: 0,{fmt(start)},{fmt(end)},Default,,0,0,0,,{highlighted}")
        cursor = end

    out_path.write_text("\n".join(lines), encoding="utf-8")


def _group_word_timings_to_captions(word_timings: list[dict], max_words: int = FACTS_SUBTITLE_MAX_WORDS) -> list[dict]:
    if not word_timings:
        return []

    captions: list[dict] = []
    for i in range(0, len(word_timings), max_words):
        chunk = word_timings[i : i + max_words]
        if not chunk:
            continue

        text_chunk = " ".join(str(item.get("text", "")).strip() for item in chunk).strip()
        if not text_chunk:
            continue

        start_sec = float(chunk[0].get("start", 0.0))
        end_sec = float(chunk[-1].get("end", start_sec))
        if end_sec <= start_sec:
            end_sec = start_sec + 0.05

        captions.append(
            {
                "text": text_chunk,
                "start": start_sec,
                "end": end_sec,
            }
        )

    return captions


def _chunk_timed_text(text: str, start: float, end: float, max_words: int = FACTS_SUBTITLE_MAX_WORDS) -> list[dict]:
    words = [w for w in text.split() if w.strip()]
    if not words:
        return []

    total_duration = max(0.1, end - start)
    chunks = [words[i : i + max_words] for i in range(0, len(words), max_words)]
    unit = total_duration / max(1, len(chunks))

    results: list[dict] = []
    for idx, chunk in enumerate(chunks):
        chunk_start = start + unit * idx
        chunk_end = end if idx == len(chunks) - 1 else start + unit * (idx + 1)
        if chunk_end <= chunk_start:
            chunk_end = chunk_start + 0.05
        results.append(
            {
                "text": " ".join(chunk),
                "start": chunk_start,
                "end": chunk_end,
            }
        )
    return results


def _build_ass_subtitles_from_captions(captions: list[dict], duration: float, out_path: Path) -> None:
    if not captions:
        return _build_ass_subtitles("", duration, out_path)

    duration = max(0.5, float(duration))
    styles = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,72,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,1,0,0,0,100,100,0,0,1,4,0,5,40,40,960,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    def fmt(seconds: float) -> str:
        seconds = max(0.0, seconds)
        h = int(seconds // 3600)
        m = int((seconds % 3600) // 60)
        s = seconds % 60
        return f"{h}:{m:02d}:{s:05.2f}"

    lines: list[str] = [styles]
    for idx, caption in enumerate(captions):
        start = max(0.0, float(caption.get("start", 0.0)))
        end = max(start + 0.05, float(caption.get("end", start + 0.05)))
        if start > duration:
            break
        end = min(duration, end)
        if idx == len(captions) - 1:
            end = duration

        text = str(caption.get("text", "")).strip()
        if not text:
            continue
        wrapped = _wrap_caption_words(text, FACTS_SUBTITLE_MAX_WORDS)
        highlighted = _apply_highlight_markup(wrapped)
        lines.append(f"Dialogue: 0,{fmt(start)},{fmt(end)},Default,,0,0,0,,{highlighted}")

    out_path.write_text("\n".join(lines), encoding="utf-8")


def _get_active_channel_info(youtube: Any) -> dict[str, str]:
    resp = youtube.channels().list(part="id,snippet", mine=True, maxResults=1).execute()
    try:
        from src.quota_guard import charge
        charge("channels.list")
    except Exception:
        pass
    items = resp.get("items") or []
    if not items:
        raise RuntimeError("No YouTube channel found for authenticated account")
    item = items[0]
    return {
        "id": item.get("id", ""),
        "name": (item.get("snippet") or {}).get("title", ""),
    }


def _validate_facts_channel(youtube: Any) -> None:
    info = _get_active_channel_info(youtube)
    expected_id = (config_facts.CHANNEL_ID or "").strip()
    expected_name = (config_facts.CHANNEL_NAME or "").strip()

    if expected_id and info["id"] != expected_id:
        raise RuntimeError(
            "Authenticated channel mismatch for Facts upload. "
            f"Expected channel_id={expected_id}, got channel_id={info['id']} ({info['name']})."
        )

    if (not expected_id) and expected_name and info["name"].strip().lower() != expected_name.lower():
        raise RuntimeError(
            "Authenticated channel mismatch for Facts upload. "
            f"Expected channel_name='{expected_name}', got '{info['name']}' (id={info['id']}). "
            "Set YOUTUBE_CHANNEL_ID_FACTS in .env for strict ID-based validation."
        )


def _is_interactive() -> bool:
    """True when a human can respond to a browser auth prompt."""
    import sys
    # GitHub Actions sets CI=true; Windows Task Scheduler has no tty
    if os.getenv("CI") or os.getenv("GITHUB_ACTIONS"):
        return False
    try:
        return sys.stdin.isatty()
    except Exception:
        return False


def _authenticate_youtube() -> Any:
    from google.auth.exceptions import RefreshError
    creds = None

    if TOKEN_FILE.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except RefreshError as e:
                TOKEN_FILE.unlink(missing_ok=True)
                if not _is_interactive():
                    raise RuntimeError(
                        "OAuth token expired and cannot be refreshed automatically. "
                        "Run 'py main.py facts-run-single' on your PC once to re-authenticate, "
                        "then update the YT_TOKEN_FACTS secret in GitHub."
                    ) from e
                logger.warning("Token revoked — re-authenticating interactively...")
                if not CLIENT_SECRETS_FILE.exists():
                    raise ValueError(f"Missing client secrets: {CLIENT_SECRETS_FILE}") from e
                flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRETS_FILE), SCOPES)
                creds = flow.run_local_server(port=8090)
        else:
            if not _is_interactive():
                raise RuntimeError(
                    "No valid OAuth token found and cannot open browser in this environment. "
                    "Run 'py main.py facts-run-single' on your PC to authenticate first."
                )
            if not CLIENT_SECRETS_FILE.exists():
                raise ValueError(f"Missing client secrets: {CLIENT_SECRETS_FILE}")
            flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRETS_FILE), SCOPES)
            creds = flow.run_local_server(port=8090)

        TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")

    youtube = build("youtube", "v3", credentials=creds)
    _validate_facts_channel(youtube)
    return youtube


def _search_pexels_videos(keywords: list[str], max_urls: int = 40) -> list[str]:
    key = os.getenv("PEXELS_API_KEY", "").strip()
    if not key:
        raise ValueError("PEXELS_API_KEY is required")

    headers = {"Authorization": key}
    urls: list[str] = []
    avoid_terms = {"dark", "night", "moody", "black"}

    def _is_bright(avg_color: str) -> bool:
        if not avg_color or not avg_color.startswith("#") or len(avg_color) != 7:
            return True
        try:
            r = int(avg_color[1:3], 16)
            g = int(avg_color[3:5], 16)
            b = int(avg_color[5:7], 16)
            # Perceived luminance heuristic.
            luminance = 0.2126 * r + 0.7152 * g + 0.0722 * b
            return luminance >= 90
        except Exception:
            return True

    for kw in keywords[:MAX_SEARCH_KEYWORDS]:
        params = {
            "query": kw,
            "orientation": "portrait",
            "per_page": 10,
            "page": random.randint(1, 5),
            "locale": "en-US",
        }
        try:
            resp = requests.get(
                "https://api.pexels.com/videos/search",
                headers=headers,
                params=params,
                timeout=SEARCH_TIMEOUT_SEC,
            )
        except requests.RequestException as exc:
            logger.warning("Pexels query failed for '%s': %s", kw, exc)
            continue
        if resp.status_code != 200:
            continue
        for video in resp.json().get("videos", []):
            tags_text = " ".join(t.get("title", "") for t in video.get("tags", []))
            if any(t in tags_text.lower() for t in avoid_terms):
                continue
            if not _is_bright(video.get("avg_color", "")):
                continue
            files = video.get("video_files", [])
            files = sorted(files, key=lambda f: (f.get("height", 0), f.get("width", 0)), reverse=True)
            picked = None
            for vf in files:
                h = int(vf.get("height", 0) or 0)
                w = int(vf.get("width", 0) or 0)
                if w <= 0 or h <= 0:
                    continue
                if h >= w and MIN_SOURCE_HEIGHT <= h <= MAX_SOURCE_HEIGHT:
                    picked = vf
                    break
            if picked and picked.get("link"):
                urls.append(picked["link"])

            if len(urls) >= max_urls:
                break
        if len(urls) >= max_urls:
            break

    unique_urls = list(dict.fromkeys(urls))
    return unique_urls


def _search_pixabay_videos(keywords: list[str], max_urls: int = 40) -> list[str]:
    key = os.getenv("PIXABAY_API_KEY", "").strip()
    if not key:
        logger.warning("PIXABAY_API_KEY not set; skipping Pixabay fallback")
        return []

    urls: list[str] = []
    for kw in keywords[:MAX_SEARCH_KEYWORDS]:
        params = {
            "key": key,
            "q": kw,
            "video_type": "film",
            "orientation": "vertical",
            "per_page": 10,
        }
        try:
            resp = requests.get("https://pixabay.com/api/videos/", params=params, timeout=SEARCH_TIMEOUT_SEC)
            resp.raise_for_status()
        except Exception as exc:
            logger.warning("Pixabay search failed for '%s': %s", kw, exc)
            continue
        for hit in resp.json().get("hits", []):
            videos = hit.get("videos", {})
            best_url = None
            best_h = -1
            for _, value in videos.items():
                w = int(value.get("width", 0) or 0)
                h = int(value.get("height", 0) or 0)
                if w <= 0 or h <= 0:
                    continue
                if h < w:
                    continue
                if not (MIN_SOURCE_HEIGHT <= h <= MAX_SOURCE_HEIGHT):
                    continue
                if h > best_h:
                    best_h = h
                    best_url = value.get("url")
            if best_url:
                urls.append(best_url)
        if len(urls) >= max_urls:
            break

    return list(dict.fromkeys(urls))


def _download(url: str, path: Path) -> None:
    max_retries = 3
    for attempt in range(1, max_retries + 1):
        try:
            with requests.get(url, stream=True, timeout=60) as resp:
                resp.raise_for_status()
                content_length = int(resp.headers.get("Content-Length") or 0)
                if content_length > MAX_DOWNLOAD_BYTES:
                    raise ValueError(
                        f"Source too large ({content_length / (1024 * 1024):.1f}MB > {MAX_DOWNLOAD_BYTES / (1024 * 1024):.0f}MB)"
                    )
                with open(path, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=8192):
                        f.write(chunk)
            return
        except ValueError as exc:
            logger.info("Skipping oversized clip: %s — %s", url, exc)
            if path.exists():
                path.unlink(missing_ok=True)
            raise
        except (requests.ConnectionError, requests.Timeout, OSError) as exc:
            if attempt == max_retries:
                error_logger.error("Download failed after %d attempts: %s — %s", max_retries, url, exc)
                raise
            wait = 2 ** attempt
            logger.warning("Download attempt %d/%d failed (%s); retrying in %ds", attempt, max_retries, exc, wait)
            time.sleep(wait)


def _has_motion(path: Path, min_bitrate_kbps: int = 80) -> bool:
    """Return True if clip has actual motion (not a static or near-static frame).

    Uses the video-stream bitrate as proxy: real footage encodes at ≥ 80 kbps
    even at low quality, while static-frame loops typically compress to < 20 kbps.
    Falls back to True (permissive) if ffprobe cannot be queried.
    """
    ffprobe = shutil.which("ffprobe") or "ffprobe"
    try:
        # Prefer stream-level bitrate
        r = subprocess.run(
            [ffprobe, "-v", "quiet",
             "-select_streams", "v:0",
             "-show_entries", "stream=bit_rate",
             "-of", "default=noprint_wrappers=1:nokey=1",
             str(path)],
            capture_output=True, text=True, timeout=10,
        )
        val = r.stdout.strip()
        if val and val != "N/A":
            return int(val) // 1000 >= min_bitrate_kbps
        # Fall back to format-level bitrate
        r2 = subprocess.run(
            [ffprobe, "-v", "quiet",
             "-show_entries", "format=bit_rate",
             "-of", "default=noprint_wrappers=1:nokey=1",
             str(path)],
            capture_output=True, text=True, timeout=10,
        )
        val2 = r2.stdout.strip()
        if val2 and val2 != "N/A":
            return int(val2) // 1000 >= min_bitrate_kbps
    except Exception:
        pass
    return True  # Assume motion if check cannot run


def _generate_lavfi_clip(out_path: Path, duration: float = 4.0, index: int = 0) -> None:
    """Generate a visually animated clip via ffmpeg built-in sources.

    Used when real stock-footage sources return too few usable clips.
    Tries successively simpler sources so at least one always succeeds.
    """
    # testsrc2 with hue-rotation: colorful motion, always available
    hue_speed = 15 + (index % 5) * 8  # vary rotation speed per clip
    w, h = _target_size()
    attempts = [
        [
            _ffmpeg(), "-y", "-f", "lavfi",
            "-i", f"testsrc2=s={w}x{h}:r=30",
            "-vf", f"hue=H='t*{hue_speed}',eq=contrast=0.25:brightness=-0.15:saturation=0.6",
            "-t", f"{duration:.2f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-an",
            str(out_path),
        ],
        # Fallback: life (Conway's Game of Life) scaled up
        [
            _ffmpeg(), "-y", "-f", "lavfi",
            "-i", f"life=s={max(2, w // 4)}x{max(2, h // 4)}:r=30",
            "-vf", f"scale={w}:{h}:flags=neighbor,negate",
            "-t", f"{duration:.2f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-an",
            str(out_path),
        ],
        # Absolute fallback: solid dark color (no motion but always works)
        [
            _ffmpeg(), "-y", "-f", "lavfi",
            "-i", f"color=navy:s={w}x{h}:r=30",
            "-t", f"{duration:.2f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-an",
            str(out_path),
        ],
    ]
    for cmd in attempts:
        try:
            _run(cmd, timeout=30)
            return
        except Exception:
            if out_path.exists():
                out_path.unlink(missing_ok=True)
    raise RuntimeError(f"All lavfi fallback attempts failed for {out_path}")


def _count_scene_changes(video_path: Path, threshold: float = 0.08) -> int:
    """Count scene changes using ffmpeg scdet filter. Used for loop detection.

    ffmpeg 6+ outputs 'lavfi.scd.score: N' for every frame where score > threshold.
    Actual scene cuts (clip-to-clip transitions) have scores > 0.3; lower values
    are frame-to-frame noise within the same scene.
    """
    try:
        result = subprocess.run(
            [_ffmpeg(), "-i", str(video_path),
             "-vf", f"scdet=threshold={threshold}", "-f", "null", "-"],
            capture_output=True, text=True, timeout=90,
        )
        # Count frames whose scene-cut score exceeds 0.3 (strong clip transition).
        # ffmpeg scdet output format varies by version:
        #   ffmpeg 4.x: "scene score: 0.456 at pts_time:1.23"
        #   ffmpeg 5.x: "lavfi.scd.score: 0.456"
        #   ffmpeg 6.x: "Scene change at pts ... score: 0.456"
        count = 0
        for line in result.stderr.splitlines():
            m = re.search(r"(?:scd\.score|lavfi\.scd\.score|scene score|scene_score|score):\s*([0-9]+\.?[0-9]*)", line)
            if m:
                try:
                    if float(m.group(1)) > 0.3:
                        count += 1
                except ValueError:
                    pass
        return count
    except Exception:
        return 999  # Assume OK if check cannot run


def _validate_video_quality(video_path: Path, expected_duration: float) -> tuple[bool, list[str]]:
    """Check video quality before upload. Returns (ok, issues).

    Detects: missing file, wrong duration, missing audio, repeated footage (looping).
    """
    issues: list[str] = []

    if not video_path.exists():
        return False, ["Video file not found"]

    size_mb = video_path.stat().st_size / (1024 * 1024)
    if size_mb < 0.5:
        issues.append(f"Video too small ({size_mb:.1f} MB — likely corrupt)")

    actual_dur = _ffprobe_duration(video_path)
    if abs(actual_dur - expected_duration) > 3.0:
        issues.append(
            f"Duration mismatch: expected {expected_duration:.1f}s, got {actual_dur:.1f}s"
        )

    ffprobe = shutil.which("ffprobe") or "ffprobe"
    r = subprocess.run(
        [ffprobe, "-v", "quiet", "-select_streams", "a:0",
         "-show_entries", "stream=codec_name",
         "-of", "default=noprint_wrappers=1:nokey=1", str(video_path)],
        capture_output=True, text=True, timeout=15,
    )
    if not r.stdout.strip():
        issues.append("No audio stream found")

    # A healthy ~57s short should have at least 8 scene changes (one per ~7s)
    scene_count = _count_scene_changes(video_path)
    min_scenes = max(6, int(expected_duration / 7))
    if scene_count < min_scenes:
        issues.append(
            f"Possible looping/repeated footage: only {scene_count} scene changes "
            f"detected (minimum {min_scenes} expected for {expected_duration:.0f}s video)"
        )

    return len(issues) == 0, issues


BGM_EXTENSIONS = (".mp3", ".m4a", ".wav", ".ogg", ".flac")


def _bgm_tracks() -> list[Path]:
    """Music files under config_facts.BGM_DIR, subfolders included (the workflow puts the
    private facts-bgm repo in assets/bgm/library); nothing inside hidden folders like .git."""
    folder = Path(__file__).resolve().parent / config_facts.BGM_DIR
    if not folder.is_dir():
        return []
    return sorted(
        p for p in folder.rglob("*")
        if p.is_file() and p.suffix.lower() in BGM_EXTENSIONS
        and not any(part.startswith(".") for part in p.relative_to(folder).parts)
    )


def _generate_bgm(duration: float, out_path: Path, recent: list[str] | None = None) -> str:
    """Background music for one video; returns what was used.

    A track from config_facts.BGM_DIR (YouTube Audio Library, no attribution
    needed), not one of the `recent` videos' tracks when there are others,
    looped or cut to length, levelled and faded. Without tracks, a soft
    generated chord as before.
    """
    tracks = _bgm_tracks()
    if tracks:
        fresh = [t for t in tracks if t.name not in set(recent or ())]
        track = random.choice(fresh or tracks)
        fade = min(1.5, duration / 4)
        # atrim/apad instead of -t: with a looped MP3, -t comes out ~50 ms short.
        _run([
            _ffmpeg(), "-y", "-stream_loop", "-1", "-i", str(track),
            "-af", f"loudnorm=I=-20:TP=-2:LRA=11,atrim=duration={duration:.3f},afade=t=in:st=0:d={fade:.2f},"
                   f"afade=t=out:st={max(0.0, duration - fade):.2f}:d={fade:.2f},apad=whole_dur={duration:.3f}",
            "-ac", "2", "-ar", "44100", str(out_path),
        ])
        return track.name
    _generate_chord_bgm(duration, out_path)
    return "generated chord"


def _generate_chord_bgm(duration: float, out_path: Path) -> None:
    """Generate a soft ambient chord — copyright-free, always available.
    Rotates through 4 major/minor chords so each video sounds slightly different.
    """
    # (root_hz, third_hz, fifth_hz, octave_hz) — rotated randomly
    _CHORDS = [
        (261, 329, 392, 523),   # C major: C4+E4+G4+C5
        (294, 370, 440, 587),   # D major: D4+F#4+A4+D5
        (349, 440, 523, 698),   # F major: F4+A4+C5+F5
        (220, 261, 329, 440),   # A minor: A3+C4+E4+A4
    ]
    root, third, fifth, octave = random.choice(_CHORDS)
    dur = duration
    fade_dur = min(2.0, dur / 4)
    fade_out_start = max(0.0, dur - fade_dur)
    cmd = [
        _ffmpeg(), "-y",
        "-f", "lavfi", "-i", f"sine=frequency={root}:sample_rate=44100:duration={dur}",
        "-f", "lavfi", "-i", f"sine=frequency={third}:sample_rate=44100:duration={dur}",
        "-f", "lavfi", "-i", f"sine=frequency={fifth}:sample_rate=44100:duration={dur}",
        "-f", "lavfi", "-i", f"sine=frequency={octave}:sample_rate=44100:duration={dur}",
        "-filter_complex",
        (
            f"[0:a]volume=0.16[a0];[1:a]volume=0.12[a1];"
            f"[2:a]volume=0.09[a2];[3:a]volume=0.06[a3];"
            f"[a0][a1][a2][a3]amix=inputs=4:normalize=0,"
            f"afade=t=in:st=0:d={fade_dur:.1f},"
            f"afade=t=out:st={fade_out_start:.1f}:d={fade_dur:.1f}"
        ),
        str(out_path),
    ]
    _run(cmd)


def _target_size() -> tuple[int, int]:
    w, h = str(getattr(config_facts, "RESOLUTION", "1080x1920")).lower().split("x")
    return int(w), int(h)


def _compose_vertical_track(clips: list[Path], out_path: Path, expected_seconds: float | None = None) -> float:
    """Join cuts made by _slice_clip, end to end, and check nothing was stretched.

    The cuts already share size, frame rate and time base, so they are joined
    without re-encoding. (Joining clips with different frame rates through the
    concat demuxer used to stretch some of them to 16-20 s: 2026-12-15.)
    Returns the joined length in seconds.
    """
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as tf:
        concat_list = Path(tf.name)
        for clip in clips:
            safe = str(clip.resolve()).replace("'", "'\\''")
            tf.write(f"file '{safe}'\n")
    try:
        _run([_ffmpeg(), "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list), "-an", "-c", "copy", str(out_path)])
    finally:
        concat_list.unlink(missing_ok=True)

    joined = _ffprobe_duration(out_path)
    if expected_seconds is None:
        expected_seconds = sum(_ffprobe_duration(c) for c in clips)
    if abs(joined - expected_seconds) > max(0.3, 0.02 * len(clips)):
        raise RuntimeError(
            f"Joined track is {joined:.2f}s but the {len(clips)} cuts add up to {expected_seconds:.2f}s"
        )
    return joined


def _slice_clip(
    input_path: Path,
    out_path: Path,
    seconds: float,
    start: float = 0.0,
    size: tuple[int, int] | None = None,
    fps: int | None = None,
    loop: bool = False,
) -> float:
    """Cut `seconds` from `start`, as a vertical clip every cut shares: same size,
    frame rate, pixel format and time base, so cuts join cleanly. Returns the length."""
    w, h = size or _target_size()
    fps = int(fps or config_facts.FPS)
    frames = max(1, round(seconds * fps))
    cmd = [_ffmpeg(), "-y"]
    if loop:
        cmd += ["-stream_loop", "-1"]
    cmd += [
        "-ss", f"{max(0.0, start):.3f}", "-i", str(input_path),
        "-vf", f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},fps={fps},setsar=1,format=yuv420p",
        "-frames:v", str(frames), "-r", str(fps), "-video_track_timescale", str(fps * 512),
        "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
        str(out_path),
    ]
    _run(cmd)
    return _ffprobe_duration(out_path)


def _trim_to_duration(input_video: Path, out_path: Path, duration: float) -> None:
    src_dur = _ffprobe_duration(input_video)

    if src_dur >= duration - 0.5:
        # No looping needed — just trim/copy to exact length
        cmd = [
            _ffmpeg(), "-y", "-i", str(input_video),
            "-t", f"{duration:.2f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-an",
            str(out_path),
        ]
        _run(cmd, timeout=180)
        return

    # Source is shorter than target — loop using concat demuxer (avoids stream_loop
    # freeze bug on Windows where ffmpeg can stall indefinitely with -stream_loop -1)
    loops = math.ceil(duration / max(src_dur, 0.1)) + 1
    logger.warning(
        "Base track (%.1fs) shorter than target (%.1fs); using concat ×%d",
        src_dur, duration, loops,
    )
    concat_txt = out_path.with_suffix(".concat.txt")
    try:
        concat_txt.write_text(
            "\n".join(f"file '{str(input_video).replace(chr(92), '/')}'" for _ in range(loops)),
            encoding="utf-8",
        )
        cmd = [
            _ffmpeg(), "-y",
            "-f", "concat", "-safe", "0", "-i", str(concat_txt),
            "-t", f"{duration:.2f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-an",
            str(out_path),
        ]
        _run(cmd, timeout=300)
    finally:
        concat_txt.unlink(missing_ok=True)


def _apply_subtitles(video_path: Path, ass_path: Path, out_path: Path) -> None:
    subtitle_path = str(ass_path.resolve()).replace("\\", "/").replace(":", "\\:")
    cmd = [
        _ffmpeg(),
        "-y",
        "-i",
        str(video_path),
        "-vf",
        f"ass='{subtitle_path}'",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "20",
        "-an",
        str(out_path),
    ]
    _run(cmd)


def _mix_audio(
    video_path: Path, narration_mp3: Path, bgm_mp3: Path, out_path: Path, duration: float, bgm_volume: float = 0.2
) -> None:
    """Voice on top; the music ducks (gets quieter) while the voice speaks."""
    cmd = [
        _ffmpeg(),
        "-y",
        "-i",
        str(video_path),
        "-i",
        str(narration_mp3),
        "-stream_loop",
        "-1",
        "-i",
        str(bgm_mp3),
        "-filter_complex",
        (
            "[1:a]aformat=sample_rates=44100:channel_layouts=stereo,asplit=2[voice][key];"
            f"[2:a]aformat=sample_rates=44100:channel_layouts=stereo,volume={bgm_volume:.2f}[music];"
            "[music][key]sidechaincompress=threshold=0.03:ratio=6:attack=20:release=400[ducked];"
            "[voice][ducked]amix=inputs=2:duration=first:dropout_transition=2:normalize=0[aout]"
        ),
        "-map",
        "0:v:0",
        "-map",
        "[aout]",
        "-t",
        f"{duration:.2f}",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-movflags",
        "+faststart",
        str(out_path),
    ]
    _run(cmd)


_LAST_MODEL_USED = ""


def _ask_model(prompt: str, max_tokens: int = 8000) -> str:
    """Text of the first model in ANTHROPIC_MODELS that answers. Records which one did."""
    global _LAST_MODEL_USED
    import anthropic

    key = os.getenv("ANTHROPIC_API_KEY", "").strip()
    if not key:
        raise ValueError("ANTHROPIC_API_KEY is not set")
    client = anthropic.Anthropic(api_key=key)
    model_candidates = list(dict.fromkeys(getattr(config_facts, "ANTHROPIC_MODELS", []))) or ["claude-sonnet-5-5"]
    last_exc: Exception | None = None
    for model_name in model_candidates:
        try:
            message = client.messages.create(
                model=model_name,
                max_tokens=max_tokens,  # Sonnet 5.5 thinks by default; thinking tokens count toward max_tokens
                messages=[{"role": "user", "content": prompt}],
            )
            if getattr(message, "stop_reason", "") == "max_tokens":
                logger.warning("Model output hit max_tokens (%d); the JSON may be cut off", max_tokens)
            # The response may start with a thinking block; take the first text block.
            text = next(b.text for b in message.content if b.type == "text").strip()
            logger.info("Facts script generated with model: %s", model_name)
            _LAST_MODEL_USED = model_name
            return text
        except Exception as model_exc:
            last_exc = model_exc
            logger.warning("Anthropic model failed (%s): %s", model_name, model_exc)
    raise RuntimeError(f"All configured Anthropic models failed: {last_exc}")


def _json_from_model(text: str) -> Any:
    if "```" in text:
        text = re.sub(r"^```(?:json)?|```$", "", text.split("```", 1)[1].rsplit("```", 1)[0].strip()).strip()
    start = min([i for i in (text.find("{"), text.find("[")) if i >= 0] or [0])
    return json.loads(text[start:])


_BEAT_RULES = f"""Structure (one sentence per beat; every beat adds something new):
1. "hook" (exactly 1): the single most shocking fact about the subject, stated directly as a claim,
   with the shocking part in the first 6 words (they are heard in the first 2 seconds). At most
   {fq.HOOK_MAX_WORDS} words. No "This is so cool", no "Did you know", no greeting, not a question.
2. "reason" (3 to 5): why or how it happens, with real, verifiable numbers.
3. "twist" (exactly 1): an even more surprising related fact, kept for last as the payoff.
Never repeat a number or a claim. No padding sentences that are not about the subject.
For every beat give "visual": a 2-4 word stock-footage search query for what the viewer should SEE
during that sentence: concrete things or scenes (e.g. "lightning strike night", "stomach anatomy 3d",
"jellyfish underwater"). No people unless the sentence is about a person."""


def _build_script(
    topic: str | None = None,
    excluded_topics: set[str] | None = None,
    theme: str | None = None,
    avoid: str = "",
) -> dict[str, Any]:
    """Beats, script, title, subject and closing question for one Short.

    `topic` forces a subject. Otherwise `theme` (or the next one from the
    rotation) is narrowed to one specific subject that is not in
    `excluded_topics` (the subjects used in the last 30 days). `avoid` adds
    prompt lines about recently used body parts and numbers.
    On failure the beats are empty, which the script gate rejects: no stock
    fallback script is ever uploaded.
    """
    excluded_topics = excluded_topics or set()
    theme = theme or ("" if topic else _choose_theme(_registry_rows()))
    selected_topic = topic or theme

    try:
        avoided_topics = "; ".join(sorted(excluded_topics)) if excluded_topics else "N/A"
        # Title templates and example titles come only from this channel's own top
        # videos (facts_brain). Randomise which are shown so Claude doesn't always pick the same one.
        learned_templates = [
            t for t in getattr(config_facts, "LEARNED_TITLE_TEMPLATES", []) if not _is_banned_title(t)
        ] or list(getattr(config_facts, "PROVEN_TITLE_TEMPLATES", [])) or ["Did you know that {fact}?"]
        top_titles = list(getattr(config_facts, "LEARNED_TOP_TITLES", []))
        shown = random.sample(learned_templates, min(4, len(learned_templates)))
        template_examples = "\n".join(f"  - {t}" for t in shown)
        top_examples = (
            "\n".join(f"  - {t}" for t in random.sample(top_titles, min(4, len(top_titles))))
            if top_titles else "  - Your Stomach Grows A New Lining Every 3 Days! 🤯"
        )
        if topic:
            subject_rule = f"- Subject: {topic}"
        else:
            subject_rule = (
                f"- Theme: {theme}. Pick ONE specific, surprising subject inside this theme "
                "(a specific organ, creature, place or event), not the whole theme\n"
                f"- Do NOT pick any of these subjects (used in the last "
                f"{config_facts.SUBJECT_REPEAT_BAN_DAYS} days): {avoided_topics}"
            )
            if avoid:
                subject_rule += f"\n{avoid}"

        prompt = f"""Write a YouTube Shorts narration for channel '{config_facts.CHANNEL_NAME}', as beats.

{subject_rule}
- {config_facts.SCRIPT_MIN_WORDS} to {config_facts.SCRIPT_MAX_WORDS} words in total across all beats
- Short, punchy sentences (max 18 words each); tone: {config_facts.TONE}
- Do not add a call to action or a question; they are added after your beats

{_BEAT_RULES}

For the title, use one of these templates (they got the most views on this channel; fill in the blanks):
{template_examples}

Titles that got the most views on this channel (match this style):
{top_examples}

Title rules:
- One concrete, surprising claim about the subject, with a specific number or a vivid verb
- End with one fitting emoji
- The title MUST be about the same subject as the script (no mismatches)
- Never use vague hype such as "is SO cool" or "Why X is more Y than you think"
- If using "Only X% of people know this", use believable percentages: 1%, 2%, 5%, or 10% — NEVER use 0.001%, 0.0001% etc. (those look fake)
- Do NOT leave placeholder text like {{fact}}, {{subject}}, {{emoji}} — fill them in with real content
- Keep title under 80 characters

Question for the viewer (said right after the script ends):
- One short question about this subject that viewers can answer in a word or two
- Max {FACTS_QUESTION_MAX_WORDS - 3} words, ends with "?"; do not mention comments or subscribing

Return strict JSON:
{{"title": "...", "topic": "the specific subject in 1 to 5 words",
  "entity": "only the common English name of the creature, organ, object or event (e.g. glass sponge, not its lifespan)",
  "place": "the specific named place the video is about, or an empty string", "question": "...",
  "beats": [{{"part": "hook", "text": "...", "visual": "..."}}, {{"part": "reason", ...}}, ..., {{"part": "twist", ...}}]}}
"""
        data = _json_from_model(_ask_model(prompt))
        beats = fq.parse_beats(data.get("beats"))
        title = data.get("title", f"Did You Know: {selected_topic.title()} Facts")
        # Reject titles that still contain unfilled template placeholders.
        if re.search(r"\{[a-z_]+\}", title):
            logger.warning("Title has unfilled placeholders — using fallback: %s", title)
            title = f"Did You Know: {selected_topic.title()} Facts #Shorts"
        return {
            "title": title,
            "beats": beats,
            "script": fq.assemble_script(beats, FACTS_CTA),
            "topic": data.get("topic", selected_topic),
            "entity": str(data.get("entity") or "").strip(),
            "place": str(data.get("place") or "").strip(),
            "theme": theme,
            "question": _viewer_question(str(data.get("question", ""))),
        }
    except Exception as exc:
        logger.warning("Script generation failed: %s", exc)

    return {
        "title": "",
        "beats": [],
        "script": "",
        "topic": selected_topic,
        "theme": theme,
        "question": FACTS_QUESTION_FALLBACK,
    }


def _extra_reason_beats(subject: str, beats: list[dict[str, str]], n: int = 2) -> list[dict[str, str]]:
    """More on-topic beats when the narration is too short (instead of fixed filler)."""
    current = "\n".join(f"- [{b['part']}] {b['text']}" for b in beats)
    prompt = f"""This YouTube Shorts narration about "{subject}" is a little too short:
{current}

Write {n} more "reason" beats that go deeper into the same subject: new facts with real,
verifiable numbers. Never repeat a number or a claim above. One sentence each, max 18 words.
For every beat give "visual": a 2-4 word stock-footage search query for what the viewer should see.
Return strict JSON: [{{"part": "reason", "text": "...", "visual": "..."}}]"""
    try:
        return fq.parse_beats(_json_from_model(_ask_model(prompt, max_tokens=2000)))[:n]
    except Exception as exc:
        logger.warning("Could not get extra beats: %s", exc)
        return []


# ── Themes, subjects and the closing question ─────────────────────────────
_THEME_KEYWORDS = {
    "the human body": r"\b(your|body|brain|stomach|bones?|blood|heart|skin|eyes?|lungs?|liver|teeth|cells?|dna|muscles?|sleep|nose|ears?|hair|gut)\b",
    "immortal and ageless creatures": r"immortal|ageless|never dies|reverses aging|live forever|lifespan|oldest living|regrow|regenerat",
    "secrets of the Earth": r"\b(earth'?s?|ocean|volcano(es)?|lightning|core|desert|mountains?|caves?|tectonic|earthquakes?|glaciers?)\b",
}
_SUBJECT_STOPWORDS = {
    "the", "a", "an", "of", "and", "in", "on", "to", "for", "your", "our", "its", "is", "are", "that", "this",
    "facts", "fact", "about", "how", "why", "what", "secret", "secrets", "human", "body", "earth", "earths",
    "creature", "creatures", "amazing", "incredible", "shocking", "science", "surprising",
}


def _registry_rows() -> list[dict[str, Any]]:
    if not REGISTRY_PATH.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in REGISTRY_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    return rows


def _theme_of(row: dict[str, Any]) -> str:
    """The theme a registry row belongs to (stored since 2026-12; guessed for older rows)."""
    if row.get("theme"):
        return str(row["theme"])
    text = f"{row.get('title', '')} {row.get('topic', '')}".lower()
    for theme in getattr(config_facts, "PRIORITY_THEMES", []):
        pattern = _THEME_KEYWORDS.get(theme)
        if pattern and re.search(pattern, text):
            return theme
    return ""


def _choose_theme(
    rows: list[dict[str, Any]],
    rand: Any = None,
    choice: Any = None,
    exclude: set[str] | None = None,
) -> str:
    """Mostly the least recently used priority theme; sometimes a secondary one."""
    rand = rand or random.random
    choice = choice or random.choice
    exclude = exclude or set()
    priority = [t for t in getattr(config_facts, "PRIORITY_THEMES", []) if t not in exclude]
    secondary = [t for t in getattr(config_facts, "SECONDARY_THEMES", []) if t not in exclude]
    if not priority or (secondary and rand() >= config_facts.PRIORITY_THEME_SHARE):
        return choice(secondary or priority or ["science surprises"])
    last_used: dict[str, int] = {}
    for age, row in enumerate(reversed(rows)):  # age 0 = newest upload
        theme = _theme_of(row)
        if theme in priority and theme not in last_used:
            last_used[theme] = age
    oldest = max(last_used.get(t, len(rows) + 1) for t in priority)
    return choice([t for t in priority if last_used.get(t, len(rows) + 1) == oldest])


def _subject_words(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    return {w[:-1] if len(w) > 3 and w.endswith("s") else w for w in words if w not in _SUBJECT_STOPWORDS and len(w) > 2}


def _same_subject(a: str, b: str) -> bool:
    wa, wb = _subject_words(a), _subject_words(b)
    if not wa or not wb:
        return False
    if wa <= wb or wb <= wa:
        return True
    return len(wa & wb) / len(wa | wb) >= 0.6


def _recent_subjects(
    rows: list[dict[str, Any]],
    days: int | None = None,
    now: datetime | None = None,
) -> list[str]:
    """Subjects (registry `topic`) uploaded within the last `days` days, newest first."""
    days = config_facts.SUBJECT_REPEAT_BAN_DAYS if days is None else days
    threshold = (now or datetime.now()) - timedelta(days=days)
    subjects: list[str] = []
    for row in reversed(rows):
        try:
            created = datetime.fromisoformat(str(row.get("created_at", "")))
        except ValueError:
            continue
        if created.tzinfo is not None:
            created = created.astimezone().replace(tzinfo=None)
        if created < threshold:
            continue
        subject = _normalize_topic(str(row.get("topic", "")))
        if subject and subject not in subjects:
            subjects.append(subject)
    return subjects


def _repeats_recent_subject(subject: str, recent: list[str] | set[str]) -> str | None:
    """The recent subject that `subject` repeats, if any."""
    return next((r for r in recent if _same_subject(subject, r)), None)


def _is_banned_title(title: str) -> bool:
    text = (title or "").strip().lower()
    return any(re.search(p, text) for p in getattr(config_facts, "BANNED_TITLE_PATTERNS", []))


def _viewer_question(raw: str) -> str:
    """A short question for the viewer, or the fallback when the model's is unusable."""
    q = re.sub(r"\s+", " ", (raw or "")).strip().strip('"')
    words = q.split()
    if (
        not q.endswith("?")
        or not 2 <= len(words) <= FACTS_QUESTION_MAX_WORDS
        or re.search(r"#|https?://|subscribe", q, re.IGNORECASE)
    ):
        return FACTS_QUESTION_FALLBACK
    return q


def _outro(question: str) -> str:
    """What every script ends with: the CTA, then the question to the viewer."""
    q = _viewer_question(question)
    if re.search(r"\bcomment", q, re.IGNORECASE):
        return f"{FACTS_CTA} {q}"
    return f"{FACTS_CTA} {q} {FACTS_COMMENT_PROMPT}"


async def _edge_tts_words(text: str, output_path: Path) -> list[dict]:
    """edge-tts narration; returns one timing per word (WordBoundary)."""
    import edge_tts

    communicator = edge_tts.Communicate(
        text=text,
        voice=config_facts.VOICE,
        rate=config_facts.VOICE_RATE,
        pitch=config_facts.VOICE_PITCH,
    )
    words: list[dict] = []
    with open(output_path, "wb") as audio_file:
        async for chunk in communicator.stream():
            if chunk.get("type") == "audio":
                audio_file.write(chunk["data"])
            elif chunk.get("type") == "WordBoundary":
                piece = str(chunk.get("text", "")).strip()
                if piece:
                    start = int(chunk.get("offset", 0)) / 10_000_000
                    end = start + int(chunk.get("duration", 0)) / 10_000_000
                    words.append({"text": piece, "start": start, "end": end})
    return words


async def _edge_tts_save(text: str, output_path: Path) -> list[dict]:
    import edge_tts

    communicator = edge_tts.Communicate(
        text=text,
        voice=config_facts.VOICE,
        rate=config_facts.VOICE_RATE,
        pitch=config_facts.VOICE_PITCH,
    )
    word_timings: list[dict] = []
    sentence_timings: list[dict] = []

    with open(output_path, "wb") as audio_file:
        async for chunk in communicator.stream():
            chunk_type = chunk.get("type")
            if chunk_type == "audio":
                audio_file.write(chunk["data"])
            elif chunk_type == "WordBoundary":
                text_piece = str(chunk.get("text", "")).strip()
                if not text_piece:
                    continue
                offset = int(chunk.get("offset", 0))
                duration = int(chunk.get("duration", 0))
                start_sec = offset / 10_000_000
                end_sec = (offset + duration) / 10_000_000
                word_timings.append({"text": text_piece, "start": start_sec, "end": end_sec})
            elif chunk_type == "SentenceBoundary":
                text_piece = str(chunk.get("text", "")).strip()
                if not text_piece:
                    continue
                offset = int(chunk.get("offset", 0))
                duration = int(chunk.get("duration", 0))
                start_sec = offset / 10_000_000
                end_sec = (offset + duration) / 10_000_000
                sentence_timings.append({"text": text_piece, "start": start_sec, "end": end_sec})

    if word_timings:
        return _group_word_timings_to_captions(word_timings, max_words=FACTS_SUBTITLE_MAX_WORDS)

    if sentence_timings:
        fallback_captions: list[dict] = []
        for sentence in sentence_timings:
            fallback_captions.extend(
                _chunk_timed_text(
                    text=str(sentence.get("text", "")),
                    start=float(sentence.get("start", 0.0)),
                    end=float(sentence.get("end", 0.0)),
                    max_words=FACTS_SUBTITLE_MAX_WORDS,
                )
            )
        return fallback_captions

    return []


def _generate_audio(script_text: str, out_path: Path) -> list[dict]:
    return asyncio.run(_edge_tts_save(script_text, out_path))


TTS_USAGE_PATH = OUTPUT_DIR / "analytics" / "facts_tts_usage.json"


def _narrate(beats: list[dict[str, str]], outro: str, out_path: Path, cache: dict[str, Path] | None = None) -> fv.Narration:
    """Narration with exact sentence spans and word timings.

    Google Chirp 3 HD first (sentence by sentence; `cache` keeps sentences already
    synthesized so lengthening or shortening only pays for new ones). If there is
    no key, the monthly cap is reached or Google fails, edge-tts is used instead,
    so the video still goes out.
    """
    sentences = [b["text"] for b in beats] + fv.split_sentences(outro)
    if config_facts.TTS_ENGINE == "google":
        try:
            return fv.narrate_google(
                sentences,
                out_path,
                api_key=os.getenv("GOOGLE_TTS_API_KEY", "").strip(),
                voice=config_facts.GOOGLE_TTS_VOICE,
                speaking_rate=config_facts.GOOGLE_TTS_SPEAKING_RATE,
                guard=fv.UsageGuard(TTS_USAGE_PATH, config_facts.GOOGLE_TTS_MONTHLY_CHAR_LIMIT),
                gap=config_facts.SENTENCE_GAP_SEC,
                cache=cache,
            )
        except fv.VoiceUnavailable as exc:
            logger.warning("Google TTS not used, falling back to edge-tts: %s", exc)
            error_logger.error("Google TTS not used, falling back to edge-tts: %s", exc)

    text = " ".join(sentences)
    words = asyncio.run(_edge_tts_words(text, out_path))
    duration = _ffprobe_duration(out_path)
    return fv.Narration(
        audio=out_path,
        duration=duration,
        engine=f"edge:{config_facts.VOICE}",
        sentences=fv.spans_from_words(sentences, words, duration),
        words=words,
    )


def _caption_groups(words: list[dict[str, Any]], max_words: int) -> list[list[dict[str, Any]]]:
    """1..max_words words per caption; a new caption after punctuation or a pause."""
    groups: list[list[dict[str, Any]]] = []
    for i, w in enumerate(words):
        if not groups or len(groups[-1]) >= max_words:
            groups.append([w])
        else:
            prev = groups[-1][-1]
            if re.search(r"[.!?,;:]$", prev["text"]) or float(w["start"]) - float(prev["end"]) > 0.35:
                groups.append([w])
            else:
                groups[-1].append(w)
    return groups


def _build_karaoke_ass(words: list[dict[str, Any]], duration: float, out_path: Path) -> int:
    """Word-by-word captions: 1-3 words on screen, the word being said in yellow and a
    little bigger, numbers in light blue. Returns the number of caption events."""
    duration = max(0.5, float(duration))
    upper = bool(getattr(config_facts, "CAPTION_UPPERCASE", True))
    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 1

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Karaoke,Arial,88,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,6,2,2,60,60,640,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    def fmt(t: float) -> str:
        cs = int(round(max(0.0, t) * 100))  # ASS times are h:mm:ss.cc
        return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"

    def show(word: str) -> str:
        word = word.replace("{", "").replace("}", "").replace("\\", "").rstrip(",.;:")
        return word.upper() if upper else word

    current = r"{\c&H00E5FF&\fscx114\fscy114}"   # yellow, slightly bigger (ASS colours are &HBBGGRR)
    number = r"{\c&HFFD54F&}"                     # light blue
    lines = [header]
    groups = _caption_groups(words, int(getattr(config_facts, "CAPTION_MAX_WORDS", 3)))
    events = 0
    for gi, group in enumerate(groups):
        nxt = groups[gi + 1][0]["start"] if gi + 1 < len(groups) else duration
        group_end = nxt if nxt - group[-1]["end"] < 0.5 else group[-1]["end"] + 0.25
        group_end = min(duration, group_end)
        for wi, w in enumerate(group):
            start = group[0]["start"] if wi == 0 else w["start"]
            end = group[wi + 1]["start"] if wi + 1 < len(group) else group_end
            if start >= duration or end <= start:
                continue
            parts = []
            for k, other in enumerate(group):
                text = show(other["text"])
                if k == wi:
                    parts.append(f"{current}{text}{{\\r}}")
                elif re.search(r"\d", other["text"]):
                    parts.append(f"{number}{text}{{\\r}}")
                else:
                    parts.append(text)
            lines.append(f"Dialogue: 0,{fmt(start)},{fmt(min(end, duration))},Karaoke,,0,0,0,,{' '.join(parts)}")
            events += 1
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return events


def _keywords_from_topic(topic: str) -> list[str]:
    base = [w for w in re.findall(r"[A-Za-z]{3,}", topic.lower())]
    base.extend(["science", "nature", "space", "colorful", "bright", "macro"])
    unique = list(dict.fromkeys(base))
    return unique[:MAX_SEARCH_KEYWORDS]


def _build_description() -> str:
    hooks = (
        "Amazing facts you can learn in under 60 seconds. "
        "Subscribe for daily science, space, and nature surprises. "
        "Comment your favorite fact for the next video."
    )
    return hooks + "\n\n" + " ".join(_active_facts_hashtags())


def _strip_cta(script_text: str, outro: str = FACTS_CTA) -> str:
    """The script without its ending (the outro, or the bare CTA)."""
    text = script_text.strip()
    for ending in (outro, FACTS_CTA):
        if ending and text.endswith(ending):
            return text[: -len(ending)].rstrip(" .!?")
    return text


def _ensure_cta(script_text: str, outro: str = FACTS_CTA) -> str:
    base = _strip_cta(script_text, outro)
    if not base:
        return outro
    end = base[-1]
    if end not in ".!?":
        base += "."
    return f"{base} {outro}"


def _upload_to_youtube(
    video_path: Path,
    title: str,
    description: str,
    tags: list[str],
    publish_at: datetime | None = None,
    youtube: Any = None,
) -> str:
    if youtube is None:
        youtube = _authenticate_youtube()
    status_payload: dict[str, Any] = {
        "privacyStatus": config_facts.DEFAULT_PRIVACY,
        "selfDeclaredMadeForKids": False,
        "containsSyntheticMedia": True,
        "selfDeclaredAsModifiedContent": True,
    }

    if publish_at is not None:
        publish_utc = publish_at.astimezone(timezone.utc).replace(microsecond=0)
        status_payload["privacyStatus"] = "private"
        status_payload["publishAt"] = publish_utc.isoformat().replace("+00:00", "Z")

    body = {
        "snippet": {
            "title": title[:100],
            "description": description[:5000],
            "categoryId": "27",
            "defaultLanguage": config_facts.LANGUAGE,
            "tags": [t.lstrip("#") for t in tags],
        },
        "status": status_payload,
    }

    status = body.setdefault("status", {})
    status["containsSyntheticMedia"] = True
    status["selfDeclaredAsModifiedContent"] = True

    media = MediaFileUpload(str(video_path), mimetype="video/mp4", resumable=True, chunksize=2 * 1024 * 1024)
    req = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    while response is None:
        _, response = req.next_chunk()

    # Track quota: upload costs 1600 units
    try:
        from src.quota_guard import charge
        charge("videos.insert")
    except Exception:
        pass

    return response["id"]


def _append_registry(entry: dict[str, Any]) -> None:
    REGISTRY_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(REGISTRY_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _normalize_title(value: str) -> str:
    text = (value or "").lower()
    text = re.sub(r"#\w+", " ", text)
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _normalize_topic(value: str) -> str:
    text = (value or "").strip().lower()
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _recent_registry_topics(limit: int = RECENT_TOPIC_AVOID_COUNT) -> list[str]:
    if limit <= 0 or not REGISTRY_PATH.exists():
        return []

    topics: list[str] = []
    seen: set[str] = set()
    for line in reversed(REGISTRY_PATH.read_text(encoding="utf-8").splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except Exception:
            continue

        normalized = _normalize_topic(str(item.get("topic", "")))
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        topics.append(normalized)
        if len(topics) >= limit:
            break

    return topics


def _find_registry_duplicate(title: str, lookback_days: int = FACTS_DUPLICATE_LOOKBACK_DAYS) -> dict[str, Any] | None:
    normalized = _normalize_title(title)
    if not normalized or not REGISTRY_PATH.exists():
        return None

    threshold = datetime.now() - timedelta(days=lookback_days)
    for line in reversed(REGISTRY_PATH.read_text(encoding="utf-8").splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except Exception:
            continue

        created_at = str(item.get("created_at", ""))
        try:
            created_dt = datetime.fromisoformat(created_at)
            if created_dt < threshold:
                break
        except Exception:
            pass

        existing_title = str(item.get("title", ""))
        if _normalize_title(existing_title) == normalized:
            return item
    return None


def _find_youtube_duplicate_id(youtube: Any, title: str) -> str | None:
    normalized = _normalize_title(title)
    if not normalized:
        return None

    # Walk the channel's uploads playlist: channels.list (1 unit) + playlistItems.list
    # (1 unit per 50 videos), instead of search.list (100 units per page).
    try:
        from src.quota_guard import can_afford, charge
    except Exception:
        can_afford = None
        charge = None

    def _charge(op: str) -> None:
        if charge is not None:
            try:
                charge(op)
            except Exception:
                pass

    if can_afford is not None and not (can_afford("channels.list") and can_afford("playlistItems.list")):
        logger.warning("Quota low: skipping YouTube duplicate title check")
        return None

    _charge("channels.list")
    channels = youtube.channels().list(part="contentDetails", mine=True, maxResults=1).execute()
    items = channels.get("items") or []
    uploads_id = (((items[0] if items else {}).get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads")
    if not uploads_id:
        logger.warning("Uploads playlist not found: skipping YouTube duplicate title check")
        return None

    request = youtube.playlistItems().list(part="snippet", playlistId=uploads_id, maxResults=50)
    while request:
        _charge("playlistItems.list")
        response = request.execute()
        for item in response.get("items", []):
            snippet = item.get("snippet") or {}
            existing_title = str(snippet.get("title", ""))
            if _normalize_title(existing_title) == normalized:
                return (snippet.get("resourceId") or {}).get("videoId")

        request = youtube.playlistItems().list_next(request, response)

    return None


def _unrecorded_uploads(youtube: Any, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Videos of the last 30 days that are on the channel but not in the registry.

    A run whose registry push failed leaves no row, so the subject check would not see
    that video (2026-12-22). Never stops a post: on any error the registry is used alone.
    """
    try:
        from src.quota_guard import can_afford, charge

        if not can_afford("playlistItems.list", 5):
            return []
        charge("channels.list")
        channels = youtube.channels().list(part="contentDetails", mine=True, maxResults=1).execute()
        uploads_id = channels["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
        oldest = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=config_facts.SUBJECT_REPEAT_BAN_DAYS)
        uploads: list[dict[str, Any]] = []
        request = youtube.playlistItems().list(part="snippet", playlistId=uploads_id, maxResults=50)
        for _ in range(4):  # newest first; 3 videos a day = 2 pages for 30 days
            charge("playlistItems.list")
            response = request.execute()
            page = [
                {
                    "video_id": ((item.get("snippet") or {}).get("resourceId") or {}).get("videoId"),
                    "title": (item.get("snippet") or {}).get("title", ""),
                    "created_at": (item.get("snippet") or {}).get("publishedAt", ""),
                }
                for item in response.get("items", [])
            ]
            recent = [u for u in page if (facts_dedup.created_at(u) or oldest) > oldest]
            uploads.extend(recent)
            if len(recent) < len(page):
                break
            request = youtube.playlistItems().list_next(request, response)
            if not request:
                break
        missing = facts_dedup.missing_from_registry(uploads, rows)
        if missing:
            print(f"[facts-dedup] {len(missing)} upload(s) missing from the registry: "
                  + "; ".join(f"{u['video_id']} {u['title']}" for u in missing))
        return missing
    except Exception as exc:
        logger.warning("Could not compare the registry with the channel: %s", exc)
        print("[facts-dedup] channel list unavailable: checking against the registry only")
        return []


def _ensure_not_duplicate_title(youtube: Any, title: str) -> tuple[bool, str]:
    reg_dup = _find_registry_duplicate(title)
    if reg_dup:
        return False, f"registry duplicate: {reg_dup.get('video_id', 'unknown')}"

    yt_dup = _find_youtube_duplicate_id(youtube, title)
    if yt_dup:
        return False, f"youtube duplicate: {yt_dup}"

    return True, ""


def _load_today_posts() -> list[dict[str, Any]]:
    today = date.today().isoformat()
    if not REGISTRY_PATH.exists():
        return []

    rows: list[dict[str, Any]] = []
    for line in REGISTRY_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except Exception:
            continue

        created_at = str(item.get("created_at", ""))
        if created_at.startswith(today):
            rows.append(item)
    return rows


def _is_bright_color(avg_color: str) -> bool:
    if not avg_color or not avg_color.startswith("#") or len(avg_color) != 7:
        return True
    try:
        r, g, b = (int(avg_color[i:i + 2], 16) for i in (1, 3, 5))
        return 0.2126 * r + 0.7152 * g + 0.0722 * b >= 90  # perceived luminance
    except ValueError:
        return True


def _pick_video_file(files: list[dict[str, Any]], orientation: str = "portrait", width_key: str = "width",
                     height_key: str = "height", link_key: str = "link") -> str | None:
    """Largest rendition of the right shape that is not too big to download.

    portrait: height MIN_SOURCE_HEIGHT..MAX_SOURCE_HEIGHT. landscape: 1080p only; its
    middle 9:16 is cropped and enlarged, so anything smaller looks soft (a photo with
    a slow zoom looks better than that)."""
    best, best_h = None, -1
    for vf in files:
        w, h = int(vf.get(width_key, 0) or 0), int(vf.get(height_key, 0) or 0)
        if w <= 0 or h <= 0 or not vf.get(link_key):
            continue
        if orientation == "portrait":
            ok = h >= w and MIN_SOURCE_HEIGHT <= h <= MAX_SOURCE_HEIGHT
        else:
            ok = w > h and h == LANDSCAPE_SOURCE_HEIGHT
        if ok and h > best_h:
            best, best_h = vf[link_key], h
    return best


def _pick_portrait_file(files: list[dict[str, Any]], width_key: str = "width", height_key: str = "height",
                        link_key: str = "link") -> str | None:
    return _pick_video_file(files, "portrait", width_key, height_key, link_key)


PEXELS_VIDEO_SEARCH = "https://api.pexels.com/v1/videos/search"   # /videos/ is being retired
PEXELS_PHOTO_SEARCH = "https://api.pexels.com/v1/search"
FOOTAGE_PER_PAGE = 40


def _pexels_videos(query: str, orientation: str, dark_ok: bool) -> list[dict[str, Any]]:
    key = os.getenv("PEXELS_API_KEY", "").strip()
    if not key:
        return []
    try:
        resp = requests.get(
            PEXELS_VIDEO_SEARCH,
            headers={"Authorization": key},
            params={"query": query, "orientation": orientation, "per_page": FOOTAGE_PER_PAGE, "page": 1,
                    "locale": "en-US"},
            timeout=SEARCH_TIMEOUT_SEC,
        )
        if resp.status_code != 200:
            logger.warning("Pexels video search HTTP %s for '%s'", resp.status_code, query)
            return []
        out = []
        for video in resp.json().get("videos", []):
            if not dark_ok and not _is_bright_color(video.get("avg_color", "")):
                continue
            if float(video.get("duration") or 0) > MAX_SOURCE_DURATION_SEC:  # too long: not worth downloading
                continue
            link = _pick_video_file(video.get("video_files", []), orientation)
            if link:
                # The page URL slug describes the clip ("lightning-strike-at-night-856392").
                out.append({"url": link, "description": str(video.get("url", "")), "provider": "pexels",
                            "kind": "video"})
        return out
    except requests.RequestException as exc:
        logger.warning("Pexels query failed for '%s': %s", query, exc)
        return []


def _pixabay_videos(query: str, orientation: str) -> list[dict[str, Any]]:
    key = os.getenv("PIXABAY_API_KEY", "").strip()
    if not key:
        return []
    try:
        resp = requests.get(
            "https://pixabay.com/api/videos/",
            params={"key": key, "q": query, "video_type": "film", "per_page": FOOTAGE_PER_PAGE,
                    "orientation": "vertical" if orientation == "portrait" else "horizontal"},
            timeout=SEARCH_TIMEOUT_SEC,
        )
        resp.raise_for_status()
        out = []
        for hit in resp.json().get("hits", []):
            if float(hit.get("duration") or 0) > MAX_SOURCE_DURATION_SEC:
                continue
            link = _pick_video_file(list(hit.get("videos", {}).values()), orientation, link_key="url")
            if link:
                out.append({"url": link, "description": f"{hit.get('tags', '')} {hit.get('pageURL', '')}",
                            "provider": "pixabay", "kind": "video"})
        return out
    except Exception as exc:
        # Only the error type: the Pixabay key travels in the URL and must not reach a log.
        logger.warning("Pixabay query failed (%s) for '%s'", type(exc).__name__, query)
        return []


def _judge(found: list[dict[str, Any]], query: str, exclude: set[str]) -> list[dict[str, Any]]:
    results, seen = [], set()
    for f in found:
        if f["url"] in exclude or f["url"] in seen:
            continue
        seen.add(f["url"])
        usable, relevant, reason = fq.judge_footage(f["description"], query)
        if not usable:
            logger.info("Footage dropped for '%s' (%s): %s", query, reason, f["description"][:80])
            continue
        results.append(dict(f, relevant=relevant))
    results.sort(key=lambda f: not f["relevant"])  # stable: matching first, search order kept
    return results


def _search_footage(query: str, exclude: set[str] | None = None, per_page: int | None = None) -> list[dict[str, Any]]:
    """Stock clips for one sentence's visual query, best first (matching ones first).

    Portrait clips first; when fewer than 3 match, landscape clips too (the middle
    is cropped to 9:16). Posed people / fashion are always dropped; other people
    only stay when the sentence is about people. Dark clips are kept when the
    subject is dark (lightning, space, night...).
    """
    exclude = exclude or set()
    dark_ok = fq.is_dark_query(query)
    found = _pexels_videos(query, "portrait", dark_ok)
    for source in (lambda: _pixabay_videos(query, "portrait"),
                   lambda: _pexels_videos(query, "landscape", dark_ok),
                   lambda: _pixabay_videos(query, "landscape")):
        if sum(1 for f in _judge(found, query, exclude) if f["relevant"]) >= 3:
            break
        found += source()
    return _judge(found, query, exclude)


def _pexels_photo_link(src: dict[str, str]) -> str | None:
    """The portrait crop (800x1200) at double size: 1600x2400, enough for a 1080x1920 zoom."""
    portrait = src.get("portrait") or ""
    if portrait:
        return portrait if "dpr=" in portrait else portrait + ("&" if "?" in portrait else "?") + "dpr=2"
    return src.get("large2x") or src.get("large") or src.get("original")


def _search_photos(query: str, exclude: set[str] | None = None) -> list[dict[str, Any]]:
    """Stock photos for one sentence (shown with a slow zoom), matching ones first."""
    exclude = exclude or set()
    found: list[dict[str, Any]] = []
    key = os.getenv("PEXELS_API_KEY", "").strip()
    if key:
        try:
            resp = requests.get(PEXELS_PHOTO_SEARCH, headers={"Authorization": key},
                                params={"query": query, "orientation": "portrait", "per_page": 15, "locale": "en-US"},
                                timeout=SEARCH_TIMEOUT_SEC)
            if resp.status_code == 200:
                for photo in resp.json().get("photos", []):
                    link = _pexels_photo_link(photo.get("src", {}))
                    if link:
                        found.append({"url": link, "description": f"{photo.get('alt', '')} {photo.get('url', '')}",
                                      "provider": "pexels-photo", "kind": "photo"})
        except requests.RequestException as exc:
            logger.warning("Pexels photo query failed for '%s': %s", query, exc)
    pix = os.getenv("PIXABAY_API_KEY", "").strip()
    if pix and sum(1 for f in _judge(found, query, exclude) if f["relevant"]) < 3:
        try:
            resp = requests.get("https://pixabay.com/api/",
                                params={"key": pix, "q": query, "image_type": "photo", "orientation": "vertical",
                                        "per_page": 20, "safesearch": "true"},
                                timeout=SEARCH_TIMEOUT_SEC)
            resp.raise_for_status()
            for hit in resp.json().get("hits", []):
                link = hit.get("largeImageURL") or hit.get("webformatURL")
                if link:
                    found.append({"url": link, "description": f"{hit.get('tags', '')} {hit.get('pageURL', '')}",
                                  "provider": "pixabay-photo", "kind": "photo"})
        except Exception as exc:
            logger.warning("Pixabay photo query failed (%s) for '%s'", type(exc).__name__, query)
    return _judge(found, query, exclude)


KEN_BURNS_MARGIN = 1.15  # the photo is prepared 15% bigger than the frame; every move stays inside it


def _ken_burns_frame(base: Any, w: int, h: int, move: int, p: float) -> Any:
    """One frame (PIL image, w x h) of a slow move over `base`; p goes from 0 to 1."""
    from PIL import Image

    s = KEN_BURNS_MARGIN
    bw, bh = base.size
    if move == 0:                       # zoom in
        z, cx, cy = 1 + (s - 1) * p, bw / 2, bh / 2
    elif move == 1:                     # zoom out
        z, cx, cy = s - (s - 1) * p, bw / 2, bh / 2
    else:                               # pan left to right (2) or top to bottom (3), slightly zoomed
        z = 1.12
        hx, hy = w / 2 * s / z, h / 2 * s / z   # half the visible window, in base pixels
        cx = hx + (bw - 2 * hx) * p if move == 2 else bw / 2
        cy = hy + (bh - 2 * hy) * p if move == 3 else bh / 2
    k = s / z                           # base pixels per frame pixel
    return base.transform((w, h), Image.Transform.AFFINE, (k, 0, cx - w / 2 * k, 0, k, cy - h / 2 * k),
                          resample=Image.Resampling.BILINEAR)


def _ken_burns_clip(image: Path, out_path: Path, seconds: float, index: int = 0) -> float:
    """A still photo as a moving shot: slow zoom in, zoom out or pan (by index).

    Frames are drawn with sub-pixel precision (ffmpeg's zoompan rounds every frame
    to whole pixels, which makes slow moves shake), with the same size, frame rate
    and time base as the other cuts so they join cleanly. Returns the length.
    """
    import tempfile

    from PIL import Image, ImageOps

    w, h = _target_size()
    fps = int(config_facts.FPS)
    frames = max(1, round(seconds * fps))
    size = (round(w * KEN_BURNS_MARGIN), round(h * KEN_BURNS_MARGIN))
    with Image.open(image) as im:
        base = ImageOps.fit(ImageOps.exif_transpose(im).convert("RGB"), size, Image.Resampling.LANCZOS)
    cmd = [
        _ffmpeg(), "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", str(fps),
        "-i", "-", "-frames:v", str(frames), "-r", str(fps), "-video_track_timescale", str(fps * 512),
        "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p", str(out_path),
    ]
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=err)
        try:
            for i in range(frames):
                proc.stdin.write(_ken_burns_frame(base, w, h, index % 4, i / max(1, frames - 1)).tobytes())
            proc.stdin.close()
            code = proc.wait(timeout=180)
        except (BrokenPipeError, subprocess.TimeoutExpired):
            proc.kill()
            code = proc.wait()
        if code != 0:
            err.seek(0)
            raise RuntimeError(f"Photo zoom clip failed: {err.read().decode(errors='ignore')[-400:]}")
    return _ffprobe_duration(out_path)


def _fill_cuts(
    cuts: list[dict[str, Any]],
    prefix: str,
    subject: str,
    avoid_urls: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Footage for every planned cut, cut to its exact length.

    In order: a matching clip for the cut's sentence, a matching photo (slow zoom),
    the same two for the video's subject, then any usable clip, and only as a last
    resort a generated background (which counts as not matching, so the gate sees it).
    """
    avoid_urls = set(avoid_urls or ())
    fps = int(config_facts.FPS)
    frames = fq.cut_frames(cuts, fps, sum(c["seconds"] for c in cuts))
    video_pools: dict[str, list[dict[str, Any]]] = {}
    photo_pools: dict[str, list[dict[str, Any]]] = {}
    sources: dict[str, tuple[Path, float] | None] = {}
    uses: Counter[str] = Counter()
    prev_url = ""

    def videos(query: str) -> list[dict[str, Any]]:
        if query not in video_pools:
            video_pools[query] = _search_footage(query, exclude=avoid_urls) if query else []
        return video_pools[query]

    def photos(query: str) -> list[dict[str, Any]]:
        if query not in photo_pools:
            photo_pools[query] = _search_photos(query, exclude=avoid_urls) if query else []
        return photo_pools[query]

    def source(cand: dict[str, Any]) -> tuple[Path, float] | None:
        url = cand["url"]
        if url not in sources:
            ext = ".jpg" if cand.get("kind") == "photo" else ".mp4"
            path = FACTS_DIR / f"{prefix}_src_{len(sources) + 1:02d}{ext}"
            sources[url] = None
            try:
                _download(url, path)
                if cand.get("kind") == "photo":
                    if path.stat().st_size > 10_000:
                        sources[url] = (path, 0.0)
                    else:
                        path.unlink(missing_ok=True)
                else:
                    dur = _ffprobe_duration(path)
                    if 0 < dur <= MAX_SOURCE_DURATION_SEC and _has_motion(path):
                        sources[url] = (path, dur)
                    else:
                        path.unlink(missing_ok=True)
            except Exception as exc:
                logger.warning("Footage download failed, trying next source: %s", exc)
                path.unlink(missing_ok=True)
        return sources[url]

    def pick(pool: list[dict[str, Any]], only_relevant: bool) -> tuple[dict[str, Any], tuple[Path, float]] | None:
        cands = [c for c in pool if c["url"] != prev_url and (c["relevant"] or not only_relevant)]
        for cand in sorted(cands, key=lambda c: (uses[c["url"]], not c["relevant"])):
            src = source(cand)
            if src:
                return cand, src
        return None

    for idx, (cut, n_frames) in enumerate(zip(cuts, frames), start=1):
        seconds = n_frames / fps
        seg = FACTS_DIR / f"{prefix}_cut_{idx:02d}.mp4"
        chosen = None
        for query in dict.fromkeys([cut["query"], subject]):
            chosen = pick(videos(query), True) or pick(photos(query), True)
            if chosen:
                break
        if not chosen:
            chosen = pick(videos(cut["query"]), False)

        if chosen:
            cand, (path, dur) = chosen
            relevant = fq.judge_footage(cand["description"], cut["query"])[1] or fq.judge_footage(cand["description"], subject)[1]
            if cand.get("kind") == "photo":
                actual = _ken_burns_clip(path, seg, seconds, index=idx)
            else:
                start = random.uniform(0.3, dur - seconds - 0.2) if dur >= seconds + 0.8 else 0.0
                actual = _slice_clip(path, seg, seconds, start=start, loop=dur < seconds + 0.1)
            cut.update(clip=seg, url=cand["url"], provider=cand["provider"], kind=cand.get("kind", "video"),
                       relevant=relevant, usable=True, actual_seconds=actual)
            uses[cand["url"]] += 1
            prev_url = cand["url"]
        else:
            raw = FACTS_DIR / f"{prefix}_gen_{idx:02d}.mp4"
            _generate_lavfi_clip(raw, duration=seconds + 0.5, index=idx)
            actual = _slice_clip(raw, seg, seconds)
            cut.update(clip=seg, url="", provider="generated", kind="generated", relevant=False, usable=True,
                       actual_seconds=actual)
            prev_url = ""
    return cuts


def run_facts_short(topic: str | None = None, publish_after_hours: float | None = None) -> dict[str, Any]:
    global _LAST_MODEL_USED
    _LAST_MODEL_USED = ""  # set again by the model call for this video
    started = datetime.now()
    logger.info("Facts short generation started (topic=%s)", topic or "random")

    youtube = _authenticate_youtube()
    script_data: dict[str, Any] | None = None
    title = ""
    script_text = ""
    topic_used = ""
    duplicate_reason = ""
    rows = _registry_rows()
    # Subjects used in the last SUBJECT_REPEAT_BAN_DAYS days may not come back.
    recent_topics = set(_recent_subjects(rows)) if topic is None else set()
    theme = _choose_theme(rows) if topic is None else ""
    tried_themes: set[str] = set()
    # What the channel already covered: the registry plus uploads it never recorded.
    covered = rows + _unrecorded_uploads(youtube, rows) if topic is None else []
    recent_topics |= {_normalize_topic(str(r.get("title", ""))) for r in covered[len(rows):]}
    avoid = facts_dedup.avoid_notes(covered, soft_days=config_facts.SOFT_REPEAT_BAN_DAYS) if covered else ""
    fallback: tuple[dict[str, Any], str, str] | None = None  # only breaks a soft rule

    for attempt in range(1, FACTS_SCRIPT_ATTEMPTS + 1):
        script_data = _build_script(topic=topic, excluded_topics=recent_topics, theme=theme or None, avoid=avoid)
        title = str(script_data.get("title", "")).strip()
        script_text = str(script_data.get("script", "")).strip()
        topic_used = str(script_data.get("topic", "")).strip()

        conflict = facts_dedup.find_conflict(
            script_data, covered,
            hard_days=config_facts.SUBJECT_REPEAT_BAN_DAYS,
            soft_days=config_facts.SOFT_REPEAT_BAN_DAYS,
            tolerance=config_facts.CLOSE_NUMBER_TOLERANCE,
        ) if topic is None else None
        repeated = _repeats_recent_subject(topic_used, recent_topics) if topic is None else None
        if not repeated and conflict and conflict["level"] == "hard":
            repeated = f"{conflict['row'].get('title', '')} [{conflict['reason']}]"
        if repeated:
            duplicate_reason = f"subject used in the last {config_facts.SUBJECT_REPEAT_BAN_DAYS} days: {topic_used} (~ {repeated})"
            logger.warning(
                "Repeated FACTS subject rejected (attempt %d/%d): %s ~ %s (theme %s)",
                attempt,
                FACTS_SCRIPT_ATTEMPTS,
                topic_used,
                repeated,
                theme,
            )
            print(f"[facts-dedup] rejected: {title} ~ {repeated}")
            # A theme can run short of fresh subjects: move on to another one.
            tried_themes.add(theme)
            theme = _choose_theme(rows, exclude=tried_themes)
            continue

        if _is_banned_title(title):
            duplicate_reason = f"banned title shape: {title}"
            logger.warning("Banned FACTS title shape rejected (attempt %d/%d): %s", attempt, FACTS_SCRIPT_ATTEMPTS, title)
            continue

        # Script gate: hook first (no stock opener), reasons, twist last; no filler, no repeats.
        problems = fq.script_issues(  # word count: +-10 slack; the narration length is fixed later with real beats
            list(script_data.get("beats") or []), config_facts.SCRIPT_MIN_WORDS - 10, config_facts.SCRIPT_MAX_WORDS + 10
        )
        if problems:
            duplicate_reason = "script gate: " + "; ".join(problems)
            logger.warning("Script rejected by the quality gate (attempt %d/%d): %s", attempt, FACTS_SCRIPT_ATTEMPTS, problems)
            continue

        title = _optimize_title_for_growth(title)
        ok, reason = _ensure_not_duplicate_title(youtube, title)
        if ok and conflict:  # same body part or a close number: try for something fresher
            duplicate_reason = f"{conflict['reason']} (~ {conflict['row'].get('title', '')})"
            print(f"[facts-dedup] avoided: {title} ~ {duplicate_reason}")
            fallback = fallback or (script_data, title, duplicate_reason)
            recent_topics.add(_normalize_topic(topic_used))
            continue
        if ok:
            duplicate_reason = ""
            break

        duplicate_reason = reason
        logger.warning("Duplicate FACTS title candidate rejected (attempt %d/%d): %s | %s", attempt, FACTS_SCRIPT_ATTEMPTS, title, reason)

    if duplicate_reason and fallback:  # nothing fresher came up: posting goes on
        script_data, title, soft_reason = fallback
        topic_used = str(script_data.get("topic", "")).strip()
        duplicate_reason = ""
        print(f"[facts-dedup] rule relaxed to keep posting: {title} ~ {soft_reason}")
    if duplicate_reason:
        raise RuntimeError(f"Could not generate non-duplicate FACTS video title after {FACTS_SCRIPT_ATTEMPTS} attempts: {duplicate_reason}")

    # The script: beats (hook -> reasons -> twist), then the CTA and a question to the viewer.
    beats: list[dict[str, str]] = list((script_data or {}).get("beats") or [])
    question = _viewer_question(str((script_data or {}).get("question", "")))
    outro = _outro(question)
    theme_used = str((script_data or {}).get("theme") or theme or "")
    entity, place = (str((script_data or {}).get(k) or "") for k in ("entity", "place"))
    print(f"[facts-dedup] accepted: {title} | topic={topic_used} | entity={entity or '-'} | place={place or '-'}")
    script_text = fq.assemble_script(beats, outro)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe = _safe_name(title)

    audio_path = FACTS_DIR / f"{timestamp}_{safe}_narration.mp3"
    tts_cache: dict[str, Path] = {}  # sentences already synthesized (Google is billed per character)
    narration = _narrate(beats, outro, audio_path, cache=tts_cache)
    audio_duration = narration.duration

    # Too short: more beats about the same subject from the model (never fixed filler).
    for _ in range(2):
        if audio_duration >= config_facts.DURATION_MIN_SEC - 0.5:
            break
        extra = _extra_reason_beats(topic_used, beats, n=2)
        longer = fq.insert_reasons(beats, extra) if extra else None
        if not longer or fq.script_issues(longer, config_facts.SCRIPT_MIN_WORDS, config_facts.SCRIPT_MAX_WORDS + 40):
            logger.warning("Could not lengthen the narration with on-topic beats; keeping %.1fs", audio_duration)
            break
        beats = longer
        narration = _narrate(beats, outro, audio_path, cache=tts_cache)
        audio_duration = narration.duration
        logger.info("Lengthened FACTS narration with %d more beats: %.2fs", len(extra), audio_duration)

    # Too long: drop reason beats from the middle. Hook, twist and question stay.
    for _ in range(4):
        if audio_duration <= config_facts.DURATION_MAX_SEC - 0.1:
            break
        shorter = fq.drop_one_reason(beats)
        if not shorter:
            break
        beats = shorter
        narration = _narrate(beats, outro, audio_path, cache=tts_cache)
        audio_duration = narration.duration
        logger.info("Shortened FACTS narration by one beat: %.2fs", audio_duration)
    script_text = fq.assemble_script(beats, outro)

    if audio_duration > config_facts.DURATION_MAX_SEC:
        raise RuntimeError(
            f"Facts narration still exceeds max duration after shortening ({audio_duration:.2f}s > {config_facts.DURATION_MAX_SEC}s)"
        )
    min_seconds_for_cuts = config_facts.CLIP_COUNT_MIN * config_facts.CLIP_DURATION_MIN
    if audio_duration + 0.3 < min_seconds_for_cuts:
        raise RuntimeError(
            f"Facts narration too short for {config_facts.CLIP_COUNT_MIN} cuts ({audio_duration:.2f}s < {min_seconds_for_cuts}s)"
        )

    target_duration = round(min(float(config_facts.DURATION_MAX_SEC), audio_duration + 0.3), 2)
    subtitle_duration = max(0.5, min(float(audio_duration), target_duration))

    # Seconds each beat (and the outro) is on air, measured from the narration: cuts follow
    # them. Each beat runs until the next sentence starts; the first one from 0.
    n_beats = len(beats)
    starts = [float(x["start"]) for x in narration.sentences]
    spans: list[float] | None = None
    if len(starts) > n_beats:
        bounds = [0.0] + starts[1:n_beats + 1]
        spans = [bounds[i + 1] - bounds[i] for i in range(n_beats)] + [target_duration - starts[n_beats]]

    ass_path = FACTS_DIR / f"{timestamp}_{safe}.ass"
    if narration.words:
        _build_karaoke_ass(narration.words, duration=subtitle_duration, out_path=ass_path)
    else:
        _build_ass_subtitles(script_text, duration=subtitle_duration, out_path=ass_path)
    bgm_path = FACTS_DIR / f"{timestamp}_{safe}_bgm.wav"
    recent_bgm = [str(r.get("bgm", "")) for r in rows[-3:]]  # no track twice within 4 videos
    bgm_used = _generate_bgm(duration=target_duration, out_path=bgm_path, recent=recent_bgm)
    bgm_volume = config_facts.BGM_VOLUME if bgm_used != "generated chord" else 0.2

    def _render(attempt_tag: str, avoid_urls: set[str]) -> tuple[Path, list[dict[str, Any]], list[str]]:
        """Footage -> cuts -> joined track -> subtitles + audio; returns the video and the gate's findings."""
        cuts = fq.plan_cuts(
            beats, outro, target_duration,
            min_cuts=config_facts.CLIP_COUNT_MIN,
            min_s=config_facts.CLIP_DURATION_MIN,
            max_s=config_facts.CLIP_DURATION_MAX,
            spans=spans,
        )
        _fill_cuts(cuts, f"{timestamp}_{safe}_{attempt_tag}", subject=topic_used, avoid_urls=avoid_urls)
        expected = sum(float(c["actual_seconds"]) for c in cuts)
        base = FACTS_DIR / f"{timestamp}_{safe}_{attempt_tag}_base.mp4"
        try:
            joined = _compose_vertical_track([c["clip"] for c in cuts], base, expected_seconds=expected)
        except RuntimeError as join_exc:
            return base, cuts, [str(join_exc)]
        trimmed = FACTS_DIR / f"{timestamp}_{safe}_{attempt_tag}_trim.mp4"
        _trim_to_duration(base, trimmed, duration=target_duration)
        captioned = FACTS_DIR / f"{timestamp}_{safe}_{attempt_tag}_captioned.mp4"
        _apply_subtitles(trimmed, ass_path, captioned)
        final = FACTS_DIR / f"{timestamp}_{safe}_{attempt_tag}_final.mp4"
        _mix_audio(captioned, audio_path, bgm_path, final, duration=target_duration, bgm_volume=bgm_volume)

        issues = fq.video_issues(
            cuts, joined, expected, _count_scene_changes(base),
            min_cuts=config_facts.CLIP_COUNT_MIN,
            min_s=config_facts.CLIP_DURATION_MIN,
            max_s=config_facts.CLIP_DURATION_MAX,
            min_relevant_share=config_facts.MIN_RELEVANT_CUT_SHARE,
        )
        _, basic_issues = _validate_video_quality(final, target_duration)
        return final, cuts, issues + basic_issues

    # ── Pre-upload quality gate: cuts, footage that matches, nothing stretched ──
    final_video, cuts, gate_issues = _render("a", set())
    if gate_issues:
        logger.warning("Quality gate failed — rebuilding with different footage: %s", gate_issues)
        error_logger.error("Quality gate failed before upload: %s", gate_issues)
        used = {c.get("url", "") for c in cuts if c.get("url")}
        final_video, cuts, gate_issues = _render("b", used)
    relevant_share = sum(1 for c in cuts if c.get("relevant")) / max(1, len(cuts))
    gate_line = (
        f"[facts-quality] cuts={len(cuts)} "
        f"lengths={min(c['actual_seconds'] for c in cuts):.1f}-{max(c['actual_seconds'] for c in cuts):.1f}s "
        f"matching={relevant_share:.0%} photos={sum(1 for c in cuts if c.get('kind') == 'photo')} "
        f"generated={sum(1 for c in cuts if c.get('provider') == 'generated')} "
        f"narration={audio_duration:.1f}s voice={narration.engine} model={_LAST_MODEL_USED or '?'} "
        f"bgm={bgm_used} issues={gate_issues or 'none'}"
    )
    print(gate_line)
    logger.info(gate_line)
    if gate_issues:
        raise RuntimeError(f"Quality gate failed twice; not uploading: {gate_issues}")

    description = _build_description()
    ok_final, reason_final = _ensure_not_duplicate_title(youtube, title)
    if not ok_final:
        raise RuntimeError(f"Duplicate detected before upload; aborting post: {reason_final}")

    publish_at: datetime | None = None
    if publish_after_hours is not None and publish_after_hours > 0:
        publish_at = datetime.now(timezone.utc) + timedelta(hours=float(publish_after_hours))

    video_id = _upload_to_youtube(
        video_path=final_video,
        title=title,
        description=description,
        tags=_active_facts_hashtags(),
        publish_at=publish_at,
        youtube=youtube,
    )

    real_clip_count = sum(1 for c in cuts if c.get("provider") != "generated")
    lavfi_clip_count = len(cuts) - real_clip_count
    entry = {
        "created_at": started.isoformat(timespec="seconds"),
        "video_id": video_id,
        "title": title,
        "topic": topic_used,
        "theme": theme_used,
        "entity": entity,
        "place": place,
        "question": question,
        "duration": target_duration,
        "video_path": str(final_video),
        "scheduled_time": datetime.now().strftime("%H:%M"),
        "scheduled_publish_at": publish_at.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z") if publish_at else "",
        "view_count": 0,
        "clip_quality": {
            "real_clips": real_clip_count,
            "lavfi_clips": lavfi_clip_count,
            "total_used": len(cuts),
            "cuts": len(cuts),
            "matching_share": round(relevant_share, 2),
            "queries": list(dict.fromkeys(c["query"] for c in cuts)),
            "photos": sum(1 for c in cuts if c.get("kind") == "photo"),
        },
        "beats": [b["part"] for b in beats],
        "model": _LAST_MODEL_USED,
        "voice": narration.engine,
        "bgm": bgm_used,
        "containsSyntheticMedia": True,
        "selfDeclaredMadeForKids": False,
    }
    _append_registry(entry)

    # Generate and upload thumbnail
    try:
        from src.thumbnail_generator import create_facts_thumbnail
        safe_fn = re.sub(r"[^\w\-]", "_", title[:40])
        thumb_path = create_facts_thumbnail(
            title=title,
            topic=topic_used,
            output_filename=f"facts_{timestamp}_{safe_fn}.jpg",
        )
        youtube.thumbnails().set(
            videoId=video_id,
            media_body=MediaFileUpload(str(thumb_path), mimetype="image/jpeg"),
        ).execute()
        try:
            from src.quota_guard import charge
            charge("thumbnails.set")
        except Exception:
            pass
        logger.info("Thumbnail set for %s: %s", video_id, thumb_path.name)
    except Exception as thumb_exc:
        logger.warning("Thumbnail generation/upload failed (non-fatal): %s", thumb_exc)

    # Post-upload growth actions: comment, playlist, description trending keywords
    try:
        from src.growth_engine import post_upload_actions
        growth_result = post_upload_actions(
            youtube=youtube,
            video_id=video_id,
            title=title,
            topic=topic_used,
            base_description=description,
        )
        entry["growth"] = growth_result
        logger.info(
            "Growth actions: comment=%s playlist=%s desc=%s",
            growth_result.get("comment_posted"),
            growth_result.get("playlist_added"),
            growth_result.get("description_updated"),
        )
    except Exception as growth_exc:
        logger.warning("Growth actions failed (non-fatal): %s", growth_exc)

    logger.info("Facts short upload complete: %s", video_id)
    return entry


def run_facts_batch(count: int = 5) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    # Schedule each video 2 hours apart, starting from now
    for i in range(count):
        try:
            logger.info("Batch upload %s/%s (scheduled +%dh)", i + 1, count, i * 2)
            # Each video is scheduled i*2 hours after now
            results.append(run_facts_short(publish_after_hours=i * 2))
        except Exception as exc:
            logger.exception("facts-run item failed")
            results.append({"ok": False, "error": str(exc), "index": i + 1})
    return results


def generate_schedule(day: date | None = None, preferred_hours: list[int] | None = None) -> list[str]:
    day = day or date.today()
    rng = random.Random(f"{day.isoformat()}-facts")

    learned_hours = getattr(config_facts, "PREFERRED_POST_HOURS", None)
    default_hours = learned_hours if isinstance(learned_hours, list) and learned_hours else [3, 7, 11, 15, 19]
    allowed_hours = preferred_hours[:] if preferred_hours else default_hours
    allowed_hours = [h for h in allowed_hours if 0 <= h <= 23]
    if len(allowed_hours) < 3:
        allowed_hours = [3, 7, 11, 15, 19]

    # Randomize daily post count (3–6) — avoids a fixed "bot-like" cadence
    target_count = rng.randint(3, 6)

    times: list[tuple[int, int]] = []
    attempts = 0
    while len(times) < target_count and attempts < 500:
        attempts += 1
        hour = rng.choice(allowed_hours)
        minute = rng.randint(0, 59)
        candidate = hour * 60 + minute
        if all(abs(candidate - (h * 60 + m)) >= 120 for h, m in times):
            times.append((hour, minute))

    if len(times) < 3:
        # Guaranteed fallback with 2h gaps.
        times = [(3, 12), (11, 18), (19, 14)]

    times_sorted = sorted(times)
    return [f"{h:02d}:{m:02d}" for h, m in times_sorted]


def today_schedule() -> dict[str, Any]:
    today_str = date.today().isoformat()
    preferred = getattr(config_facts, "PREFERRED_POST_HOURS", [3, 7, 11, 15, 19])
    payload = {
        "date": today_str,
        "times": generate_schedule(date.today(), preferred_hours=preferred),
        "rules": {
            "min_interval_minutes": 120,
            "window": "03:00-19:59",
            "no_consecutive_posts": True,
        },
    }

    if SCHEDULE_PATH.exists():
        try:
            current = json.loads(SCHEDULE_PATH.read_text(encoding="utf-8"))
            if current.get("date") == today_str:
                return current
        except Exception:
            pass

    SCHEDULE_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("Generated new daily schedule: %s", payload["times"])
    return payload


def run_daily_autonomous_cycle() -> dict[str, Any]:
    logger.info("Starting autonomous daily facts cycle")
    cycle_result: dict[str, Any] = {"started_at": datetime.now().isoformat(timespec="seconds")}

    try:
        import facts_brain

        cycle_result["analysis"] = facts_brain.run_daily_analysis_safe()
    except Exception as exc:
        cycle_result["analysis"] = {"ok": False, "error": str(exc)}

    schedule_payload = today_schedule()
    cycle_result["schedule"] = schedule_payload
    cycle_result["errors"] = []

    posted: list[dict[str, Any]] = []
    now = datetime.now()

    today_posts = _load_today_posts()
    due_now = 0
    for t in schedule_payload["times"]:
        h, m = map(int, t.split(":"))
        target = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if target <= now:
            due_now += 1

    already_posted = len(today_posts)
    missed_count = max(0, due_now - already_posted)
    catchup_runs = 1 if missed_count > 0 else 0
    cycle_result["catchup"] = {
        "due_now": due_now,
        "already_posted_today": already_posted,
        "missed_count": missed_count,
        "executed_now": catchup_runs,
    }

    if catchup_runs:
        jitter = random.randint(POST_JITTER_MIN_SEC, POST_JITTER_MAX_SEC)
        logger.info("Missed scheduled Facts upload(s) detected (%d). Running 1 catch-up in %ds", missed_count, jitter)
        time.sleep(jitter)
        try:
            posted.append(run_facts_short())
        except Exception as exc:
            logger.exception("Catch-up post failed")
            cycle_result["errors"].append({"phase": "catchup", "error": str(exc)})
            try:
                logger.info("Retrying catch-up post once after failure")
                posted.append(run_facts_short())
            except Exception as retry_exc:
                logger.exception("Catch-up retry failed")
                posted.append({"ok": False, "phase": "catchup", "error": str(retry_exc)})
                cycle_result["errors"].append({"phase": "catchup-retry", "error": str(retry_exc)})

    for t in schedule_payload["times"]:
        h, m = map(int, t.split(":"))
        target = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if target <= datetime.now():
            continue

        wait_sec = (target - datetime.now()).total_seconds()
        if wait_sec > 0:
            logger.info("Waiting %.1f sec until scheduled upload %s", wait_sec, t)
            time.sleep(wait_sec)

        jitter = random.randint(POST_JITTER_MIN_SEC, POST_JITTER_MAX_SEC)
        logger.info("Applying anti-pattern jitter before upload: %ds", jitter)
        time.sleep(jitter)

        try:
            posted.append(run_facts_short())
        except Exception as exc:
            logger.exception("Scheduled post failed at %s", t)
            cycle_result["errors"].append({"phase": "scheduled", "time": t, "error": str(exc)})
            try:
                logger.info("Retrying scheduled post once at %s", t)
                posted.append(run_facts_short())
            except Exception as retry_exc:
                logger.exception("Retry failed at %s", t)
                posted.append({"ok": False, "time": t, "error": str(retry_exc)})
                cycle_result["errors"].append({"phase": "scheduled-retry", "time": t, "error": str(retry_exc)})

    cycle_result["posted"] = posted
    cycle_result["finished_at"] = datetime.now().isoformat(timespec="seconds")
    CYCLE_REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    CYCLE_REPORT_PATH.write_text(json.dumps(cycle_result, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("Autonomous daily cycle finished")
    return cycle_result


def setup_windows_scheduler() -> dict[str, Any]:
    task_name = config_facts.FACTS_SCHEDULER_TASK_NAME
    start_time = config_facts.FACTS_SCHEDULER_START_TIME
    workdir = str(ROOT)
    py_cmd = "py"
    command = f"{py_cmd} main.py facts-scheduler-execute"

    primary_ps = f"""
$Action = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument '/c cd /d "{workdir}" && {command}'
$Trigger = New-ScheduledTaskTrigger -Daily -At {start_time}
$Settings = New-ScheduledTaskSettingsSet -WakeToRun -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 20) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 15)
$Settings.DisallowStartIfOnBatteries = $false
$Settings.StopIfGoingOnBatteries = $false
$principalUser = "{os.getenv('USERDOMAIN', '')}\\{os.getenv('USERNAME', '')}".Trim('\\')
if (-not $principalUser) {{
    $principalUser = $env:UserName
}}
$Principal = New-ScheduledTaskPrincipal -UserId $principalUser -LogonType S4U -RunLevel Highest
Register-ScheduledTask -TaskName '{task_name}' -Action $Action -Trigger $Trigger -Settings $Settings -Principal $Principal -Force | Out-Null
""".strip()

    fallback_ps = f"""
$Action = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument '/c cd /d "{workdir}" && {command}'
$Trigger = New-ScheduledTaskTrigger -Daily -At {start_time}
$Settings = New-ScheduledTaskSettingsSet -WakeToRun -StartWhenAvailable -MultipleInstances IgnoreNew
$Settings.DisallowStartIfOnBatteries = $false
$Settings.StopIfGoingOnBatteries = $false
Register-ScheduledTask -TaskName '{task_name}' -Action $Action -Trigger $Trigger -Settings $Settings -Force | Out-Null
""".strip()

    result = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", primary_ps],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        logger.warning("Primary scheduler registration failed, trying fallback mode: %s", result.stderr.strip())
        result = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", fallback_ps],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or "Failed to register scheduled task")

    logger.info("Windows task scheduler registered: %s at %s", task_name, start_time)
    return {"ok": True, "task": task_name, "start_time": start_time}


def scheduler_status() -> dict[str, Any]:
    payload = today_schedule()
    task_name = config_facts.FACTS_SCHEDULER_TASK_NAME
    query = subprocess.run(
        ["schtasks", "/Query", "/TN", task_name],
        capture_output=True,
        text=True,
    )
    payload["task_registered"] = query.returncode == 0
    return payload


def remove_windows_scheduler() -> dict[str, Any]:
    task_name = config_facts.FACTS_SCHEDULER_TASK_NAME
    result = subprocess.run(
        ["schtasks", "/Delete", "/TN", task_name, "/F"],
        capture_output=True,
        text=True,
    )
    ok = result.returncode == 0
    if ok:
        logger.info("Removed scheduled task: %s", task_name)
    else:
        logger.warning("Failed to remove task %s: %s", task_name, result.stderr.strip())
    return {"ok": ok, "task": task_name, "stderr": result.stderr.strip()}
