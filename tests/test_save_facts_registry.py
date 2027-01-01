"""scripts/save_facts_registry.py against real git repositories (no network)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import save_facts_registry as sfr  # noqa: E402

A, B, C = ({"video_id": v, "title": f"Title {v} 🧽", "view_count": 0} for v in "ABC")


def sh(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def jsonl(*rows):
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)


def quota(*ops, date="2026-12-22"):
    log = [{"op": o, "units": u, "ts": t} for o, u, t in ops]
    return json.dumps({"date": date, "used": sum(x["units"] for x in log), "log": log}, indent=2)


def put(root, name, text):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


START = ("channels.list", 1, "2026-12-22T09:00:00")
GROWTH = ("channels.list", 1, "2026-12-22T17:42:56")
UPLOAD = ("videos.insert", 1600, "2026-12-22T17:44:05")


@pytest.fixture
def repos(tmp_path):
    """origin, `job` (the posting run's shallow checkout) and `other` (another workflow)."""
    origin, job, other = tmp_path / "origin.git", tmp_path / "job", tmp_path / "other"
    sh(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    sh(tmp_path, "clone", "-q", str(origin), str(other))
    for key, value in (("user.name", "t"), ("user.email", "t@example.com")):
        sh(other, "config", key, value)
    sh(other, "checkout", "-q", "-B", "main")
    put(other, sfr.REGISTRY, jsonl(A))
    put(other, sfr.QUOTA, quota(START))
    put(other, "analysis/log.json", "[]")
    put(other, ".gitignore", "logs/\nconfig/token.json\n")
    sh(other, "add", "-A")
    sh(other, "commit", "-qm", "start")
    sh(other, "push", "-q", "origin", "main")
    sh(tmp_path, "clone", "-q", "--depth", "1", origin.as_uri(), str(job))
    for key, value in (("user.name", "t"), ("user.email", "t@example.com")):
        sh(job, "config", key, value)
    return origin, job, other


def push_other(other, **files):
    for name, text in files.items():
        put(other, {"registry": sfr.REGISTRY, "quota": sfr.QUOTA, "log": "analysis/log.json"}[name], text)
    sh(other, "commit", "-qam", "other workflow")
    sh(other, "push", "-q", "origin", "main")


def on_main(origin, name):
    return sh(origin, "show", f"main:{name}")


def run_finished(job):
    put(job, sfr.REGISTRY, jsonl(A, B))
    put(job, sfr.QUOTA, quota(START, UPLOAD))


def test_the_2026_12_22_conflict_no_longer_loses_the_row(repos):
    origin, job, other = repos
    run_finished(job)
    push_other(other, quota=quota(START, GROWTH))  # facts_growth pushed while the video was made

    # The old loop on a copy of the same situation: the row is lost.
    old = job.parent / "old"
    subprocess.run(["cp", "-r", str(job), str(old)], check=True)
    sh(old, "add", "output/analytics")
    sh(old, "commit", "-qm", "registry")
    for _ in range(3):
        assert subprocess.run("git pull -q --rebase --autostash origin main && git push -q", shell=True, cwd=old,
                              capture_output=True).returncode != 0
    assert '"B"' not in on_main(origin, sfr.REGISTRY)

    assert sfr.save(job, waits=()) == 0
    assert on_main(origin, sfr.REGISTRY) == jsonl(A, B)
    saved = json.loads(on_main(origin, sfr.QUOTA))
    assert [x["op"] for x in saved["log"]] == ["channels.list", "channels.list", "videos.insert"]
    assert saved["used"] == 1602


def test_rows_and_view_counts_written_by_others_stay(repos):
    origin, job, other = repos
    run_finished(job)
    push_other(other, registry=jsonl(dict(A, view_count=893), C))
    assert sfr.save(job, waits=()) == 0
    assert on_main(origin, sfr.REGISTRY) == jsonl(dict(A, view_count=893), C, B)


def test_rejected_push_is_retried(repos):
    origin, job, _ = repos
    hook = origin / "hooks" / "pre-receive"  # GitHub refused one push on 2026-12-09
    hook.write_text('#!/bin/sh\nif [ ! -e refused ]; then touch refused; echo "fatal error in commit_refs" >&2; exit 1; fi\n')
    hook.chmod(0o755)
    run_finished(job)
    assert sfr.save(job, waits=(0,)) == 0
    assert on_main(origin, sfr.REGISTRY) == jsonl(A, B)


def test_permanent_failure_is_red_and_keeps_the_row(repos, capsys):
    origin, job, _ = repos
    hook = origin / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    run_finished(job)
    assert sfr.save(job, waits=(0, 0)) == 1
    assert "::error" in capsys.readouterr().out
    assert (job / "logs" / "unsaved_registry_rows.jsonl").read_text(encoding="utf-8") == jsonl(B)


def test_other_files_and_ignored_files(repos):
    origin, job, other = repos
    run_finished(job)
    put(job, "analysis/log.json", '["job"]')
    put(job, "output/analytics/new.json", "{}")
    put(job, "config/token.json", "refreshed")
    push_other(other, log='["newer on main"]')
    assert sfr.save(job, waits=()) == 0
    assert on_main(origin, "analysis/log.json") == '["newer on main"]'
    assert on_main(origin, "output/analytics/new.json") == "{}"
    assert (job / "config/token.json").read_text() == "refreshed"  # the token step runs after this


def test_nothing_to_save(repos):
    origin, job, _ = repos
    before = sh(origin, "rev-parse", "main")
    assert sfr.save(job, waits=()) == 0
    assert sh(origin, "rev-parse", "main") == before


def test_quota_of_another_day():
    old, new = quota(START), quota(UPLOAD, date="2026-12-23")
    assert sfr.merge_quota(old, new) == new and sfr.merge_quota(new, old) == new


def test_refuses_to_run_on_a_normal_computer():
    done = subprocess.run([sys.executable, str(ROOT / "scripts/save_facts_registry.py")], capture_output=True, text=True,
                          env={"PATH": "/usr/bin:/bin"})
    assert done.returncode == 1 and "Only for GitHub Actions" in done.stderr


def test_workflow_saves_after_a_successful_retry():
    steps = yaml.safe_load((ROOT / ".github/workflows/facts_daily.yml").read_text(encoding="utf-8"))["jobs"]["post-facts-short"]["steps"]
    by_name = {s.get("name"): s for s in steps}
    assert by_name["Post one Facts short"]["continue-on-error"] is True
    assert "failure()" not in by_name["Retry Facts short on failure"]["if"]
    save = by_name["Commit registry update"]
    assert save["if"].startswith("always()") and "save_facts_registry.py" in save["run"]
