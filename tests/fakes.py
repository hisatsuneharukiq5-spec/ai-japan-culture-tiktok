"""Fakes shared by the Facts tests (no network)."""

from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path

import requests

LEAD, TAIL = 0.10, 0.15  # silence the fake Google leaves before and after each sentence


class Resp:
    def __init__(self, status: int, payload: dict):
        self.status_code, self._payload = status, payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code != 200:
            raise requests.HTTPError(f"HTTP {self.status_code}")


def tone_mp3(path: Path, seconds: float, freq: int = 440) -> None:
    subprocess.run([
        "ffmpeg", "-v", "error", "-y", "-f", "lavfi",
        "-i", f"sine=frequency={freq}:sample_rate=24000:duration={seconds:.3f}",
        "-af", f"adelay={int(LEAD * 1000)}:all=1,apad=pad_dur={TAIL}",
        "-ac", "1", "-c:a", "libmp3lame", "-b:a", "64k", str(path),
    ], check=True)


class FakeGoogle:
    """Stands in for requests.post to Google Text-to-Speech: a tone per sentence."""

    def __init__(self, tmp: Path, status: int = 200, seconds_per_char: float = 0.045):
        self.tmp, self.status, self.calls, self.per_char = tmp, status, [], seconds_per_char

    def __call__(self, url, headers=None, data=None, timeout=None, **kw):
        body = json.loads(data)
        self.calls.append({"url": url, "headers": dict(headers or {}), "body": body})
        if self.status != 200:
            return Resp(self.status, {"error": {"message": "API key not valid. Please pass a valid API key."}})
        part = self.tmp / f"google_{len(self.calls)}.mp3"
        tone_mp3(part, self.per_char * len(body["input"]["text"]))
        return Resp(200, {"audioContent": base64.b64encode(part.read_bytes()).decode()})
