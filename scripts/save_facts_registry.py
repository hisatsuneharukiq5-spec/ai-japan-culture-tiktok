"""Commit this run's upload registry to main, whatever else was pushed meanwhile.

Run by facts_daily.yml after a video is uploaded. The old `git pull --rebase` loop lost the
row when another workflow had changed facts_quota_today.json: the first attempt stopped in a
conflict and the next ones could not start (2026-12-22, video nGcSE91dj8Q), so the same
subject was posted again two days later.

There is no merge here: each attempt starts from the newest origin/main and adds what this
run produced on top of it:
  registry   rows whose video_id is not on main yet (existing rows are never touched)
  quota      the union of both logs of the same quota day
  others     this run's version, unless main changed the file meanwhile (then main's stays)

Exit code 1 (a red run) when nothing could be pushed; the rows are then left in
logs/unsaved_registry_rows.jsonl, which the workflow uploads as an artifact.

It resets the checkout to origin/main, so it refuses to run outside GitHub Actions.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

REGISTRY = "output/analytics/facts_upload_registry.jsonl"
QUOTA = "output/analytics/facts_quota_today.json"
TRACKED_DIRS = ("output/analytics", "analysis")
MESSAGE = "ci: facts registry update [skip ci]"
WAITS = (10, 20, 40, 60)  # seconds between attempts


def git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    done = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, encoding="utf-8")
    if check and done.returncode:
        raise RuntimeError(f"git {args[0]} failed: {(done.stderr or done.stdout).strip()[-400:]}")
    return done


def _rows(text: str) -> list[tuple[str, str]]:
    """(video_id, raw line) of every readable row."""
    found = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("video_id"):
            found.append((str(row["video_id"]), line.strip()))
    return found


def add_missing_rows(main_text: str, local_text: str) -> tuple[str, list[str]]:
    known = {vid for vid, _ in _rows(main_text)}
    new = [line for vid, line in _rows(local_text) if vid not in known]
    if not new:
        return main_text, []
    base = main_text if not main_text or main_text.endswith("\n") else main_text + "\n"
    return base + "\n".join(new) + "\n", new


def merge_quota(main_text: str, local_text: str) -> str:
    try:
        main, local = json.loads(main_text), json.loads(local_text)
        if main["date"] != local["date"]:
            return main_text if main["date"] > local["date"] else local_text
        # Identical calls in the same second are real (e.g. 5 list pages): keep the larger count.
        merged = list(main["log"])
        left = [json.dumps(x, sort_keys=True) for x in main["log"]]
        for item in local["log"]:
            key = json.dumps(item, sort_keys=True)
            if key in left:
                left.remove(key)
            else:
                merged.append(item)
        merged.sort(key=lambda x: str(x.get("ts", "")))
        return json.dumps({**main, "used": sum(int(x["units"]) for x in merged), "log": merged},
                          ensure_ascii=False, indent=2)
    except (ValueError, KeyError, TypeError):
        return local_text or main_text


def _read(path: Path) -> str:
    return path.read_bytes().decode("utf-8") if path.exists() else ""


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def save(root: Path, waits: tuple[float, ...] = WAITS) -> int:
    start = git(root, "rev-parse", "HEAD").stdout.strip()
    git(root, "add", "--", *[d for d in TRACKED_DIRS if (root / d).exists()])
    changed = git(root, "-c", "core.quotepath=off", "diff", "--cached", "--name-only", "--diff-filter=AM").stdout.splitlines()
    if not changed:
        print("Nothing to save.")
        return 0
    ours = {name: (root / name).read_bytes() for name in changed}
    local_registry = _read(root / REGISTRY)
    _, new_rows = add_missing_rows(git(root, "show", f"{start}:{REGISTRY}", check=False).stdout, local_registry)

    error = ""
    for attempt in range(len(waits) + 1):
        if attempt:
            time.sleep(waits[attempt - 1])
        try:
            git(root, "fetch", "--quiet", "origin", "+refs/heads/main:refs/remotes/origin/main")
            main_changed = set(git(root, "-c", "core.quotepath=off", "diff", "--name-only", start, "origin/main").stdout.splitlines())
            git(root, "reset", "--quiet", "--hard", "origin/main")
            for name, data in ours.items():
                path = root / name
                if name == REGISTRY:
                    text, _ = add_missing_rows(_read(path), local_registry)
                    _write(path, text)
                elif name == QUOTA:
                    _write(path, merge_quota(_read(path), data.decode("utf-8")))
                elif name not in main_changed:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
            git(root, "add", "--", *ours)
            if not git(root, "diff", "--cached", "--name-only").stdout.strip():
                print("Already on main.")
                return 0
            git(root, "commit", "--quiet", "-m", MESSAGE)
            git(root, "push", "--quiet", "origin", "HEAD:main")
            print(f"[facts-registry] saved {len(new_rows)} new row(s) on attempt {attempt + 1}")
            return 0
        except RuntimeError as exc:
            error = str(exc)
            print(f"Attempt {attempt + 1} failed: {error}")

    if new_rows:
        _write(root / "logs" / "unsaved_registry_rows.jsonl", "\n".join(new_rows) + "\n")
    print(f"::error title=Facts registry not saved::{len(new_rows)} uploaded video(s) are not in the registry on main. {error.splitlines()[0] if error else ''}")
    return 1


if __name__ == "__main__":
    if os.environ.get("GITHUB_ACTIONS") != "true":
        sys.exit("Only for GitHub Actions: this resets the checkout to origin/main.")
    sys.exit(save(Path(__file__).resolve().parents[1]))
