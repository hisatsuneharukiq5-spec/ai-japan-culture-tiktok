"""Resumable YouTube uploads that survive a dropped connection.

googleapiclient's `request.next_chunk()` raises when the network drops in the middle of a
chunk (ssl "UNEXPECTED_EOF_WHILE_READING", BrokenPipeError, connection reset, a 5xx from
YouTube). It also remembers the failure: the next call first asks YouTube how many bytes
arrived and carries on from there. So a short network hiccup only needs a pause and one more
`next_chunk()`, not a new upload, and not a re-render of a 60-minute video.

Before this helper, the Obscura uploaders called `next_chunk()` in a bare loop, so one
dropped connection anywhere in a long-form upload failed the whole run.
"""
from __future__ import annotations

import http.client
import logging
import random
import ssl
import time
from typing import Any, Callable

RETRIABLE_STATUS = {500, 502, 503, 504}

_RETRIABLE_EXCEPTIONS: tuple[type[BaseException], ...] = (
    ConnectionError,             # BrokenPipeError, ConnectionResetError, ConnectionAbortedError, ...
    TimeoutError,                # socket.timeout is an alias since Python 3.10
    ssl.SSLError,                # e.g. "EOF occurred in violation of protocol" mid-upload
    http.client.HTTPException,   # IncompleteRead, RemoteDisconnected, BadStatusLine, ...
)
try:  # googleapiclient's default transport
    import httplib2

    _RETRIABLE_EXCEPTIONS += (httplib2.HttpLib2Error,)
except ImportError:  # pragma: no cover - httplib2 ships with googleapiclient
    pass


def is_retriable(exc: BaseException) -> bool:
    """True for errors that a pause and a resumed chunk can fix."""
    status = getattr(getattr(exc, "resp", None), "status", None)  # googleapiclient HttpError
    if status is not None:
        try:
            return int(status) in RETRIABLE_STATUS
        except (TypeError, ValueError):
            return False
    if isinstance(exc, ssl.SSLCertVerificationError):  # a bad certificate does not heal by waiting
        return False
    return isinstance(exc, _RETRIABLE_EXCEPTIONS)


def next_chunk_with_retry(
    request: Any,
    *,
    logger: logging.Logger | None = None,
    max_retries: int = 10,
    max_delay: float = 60.0,
    on_progress: Callable[[Any], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    rand: Callable[[], float] = random.random,
) -> dict:
    """Drive a resumable upload to the end and return YouTube's response.

    Up to `max_retries` failures in a row are retried, waiting about 1, 2, 4, ... seconds
    (at most `max_delay`, with jitter). Every chunk that gets through resets the count, so
    a long upload can ride out several separate hiccups. Other errors are raised at once.
    """
    log = logger or logging.getLogger(__name__)
    failures = 0
    response = None
    while response is None:
        try:
            status, response = request.next_chunk()
        except Exception as exc:  # noqa: BLE001 - sorted by is_retriable() below
            if not is_retriable(exc):
                raise
            failures += 1
            if failures > max_retries:
                log.error("Upload failed after %d retries in a row: %s: %s", max_retries, type(exc).__name__, exc)
                raise
            delay = min(max_delay, 2.0 ** (failures - 1)) * (0.5 + rand() / 2)
            log.warning("Upload interrupted (%s: %s). Resuming in %.1fs (retry %d/%d).",
                        type(exc).__name__, exc, delay, failures, max_retries)
            sleep(delay)
            continue
        failures = 0
        if status is not None and on_progress is not None:
            on_progress(status)
    return response
