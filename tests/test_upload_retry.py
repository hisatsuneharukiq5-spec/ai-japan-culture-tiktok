"""Offline tests for src/upload_retry.py (resumable uploads that survive a dropped connection).

Run:  python -m pytest tests/test_upload_retry.py -v      (unittest also works)

Nothing here talks to YouTube: the upload request is a fake that plays back a script of
chunk results and errors.
"""
from __future__ import annotations

import http.client
import ssl
import unittest

from src.upload_retry import is_retriable, next_chunk_with_retry


class FakeStatus:
    def __init__(self, progress: float):
        self._progress = progress

    def progress(self) -> float:
        return self._progress


class FakeRequest:
    """next_chunk() returns or raises the next item of `script`."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0

    def next_chunk(self):
        self.calls += 1
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class FakeHttpError(Exception):
    """Shaped like googleapiclient.errors.HttpError: the status lives on .resp."""

    def __init__(self, status: int):
        super().__init__(f"HTTP {status}")
        self.resp = type("Resp", (), {"status": status})()


def run(script, **kw):
    sleeps: list[float] = []
    req = FakeRequest(script)
    result = next_chunk_with_retry(req, sleep=sleeps.append, rand=lambda: 1.0, **kw)
    return result, req, sleeps


class UploadRetryTests(unittest.TestCase):
    def test_dropped_connection_mid_upload_is_resumed(self):
        eof = ssl.SSLEOFError(8, "EOF occurred in violation of protocol (_ssl.c:2427)")
        result, req, sleeps = run([(FakeStatus(0.3), None), eof, BrokenPipeError(32, "Broken pipe"),
                                   (FakeStatus(0.6), None), (None, {"id": "abc123"})])
        self.assertEqual(result, {"id": "abc123"})
        self.assertEqual(req.calls, 5)
        self.assertEqual(sleeps, [1.0, 2.0])  # 1s, then 2s for the second failure in a row

    def test_a_good_chunk_resets_the_count(self):
        script = []
        for _ in range(4):  # four separate hiccups, each followed by progress
            script += [ConnectionResetError(104, "reset"), (FakeStatus(0.5), None)]
        script.append((None, {"id": "x"}))
        result, _, sleeps = run(script, max_retries=1)
        self.assertEqual(result["id"], "x")
        self.assertEqual(sleeps, [1.0, 1.0, 1.0, 1.0])

    def test_server_errors_retry_but_client_errors_do_not(self):
        result, _, _ = run([FakeHttpError(503), (None, {"id": "y"})])
        self.assertEqual(result["id"], "y")
        with self.assertRaises(FakeHttpError):
            run([FakeHttpError(403), (None, {"id": "never"})])  # quota / permission: waiting won't help

    def test_gives_up_after_max_retries_in_a_row(self):
        with self.assertRaises(TimeoutError):
            run([TimeoutError("timed out")] * 4, max_retries=3)

    def test_delay_is_capped(self):
        _, _, sleeps = run([http.client.RemoteDisconnected("closed")] * 9 + [(None, {"id": "z"})], max_delay=60)
        self.assertEqual(sleeps, [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0, 60.0])

    def test_progress_is_reported(self):
        seen: list[float] = []
        run([(FakeStatus(0.5), None), (None, {"id": "p"})], on_progress=lambda s: seen.append(s.progress()))
        self.assertEqual(seen, [0.5])

    def test_what_counts_as_retriable(self):
        self.assertTrue(is_retriable(ssl.SSLEOFError(8, "EOF")))
        self.assertTrue(is_retriable(http.client.IncompleteRead(b"")))
        self.assertTrue(is_retriable(FakeHttpError(500)))
        self.assertFalse(is_retriable(ssl.SSLCertVerificationError("bad cert")))
        self.assertFalse(is_retriable(FileNotFoundError("video.mp4")))
        self.assertFalse(is_retriable(ValueError("bad metadata")))
        self.assertFalse(is_retriable(FakeHttpError(400)))


if __name__ == "__main__":
    unittest.main()
