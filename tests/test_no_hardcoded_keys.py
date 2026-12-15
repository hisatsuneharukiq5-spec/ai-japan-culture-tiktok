"""No API key, token or OAuth secret may be written into a tracked file.

Keys come from the environment: GitHub Secrets in Actions, .env locally.
On a hit this prints only the file, line and kind of key, never the value.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PATTERNS = {
    "Google API key": r"AIza[0-9A-Za-z\-_]{35}",
    "Anthropic key": r"sk-ant-[A-Za-z0-9\-_]{20,}",
    "OpenAI key": r"sk-(?:proj-)?[A-Za-z0-9]{32,}",
    "GitHub token": r"(?:ghp_|gho_|ghs_|github_pat_)[A-Za-z0-9_]{20,}",
    "Google OAuth client secret": r"GOCSPX-[A-Za-z0-9\-_]{20,}",
    "Google refresh token": r"1//0[A-Za-z0-9\-_]{30,}",
    "Google access token": r"ya29\.[A-Za-z0-9\-_]{20,}",
    "key in a getenv default": r"getenv\(\s*[\"'][A-Z0-9_]*(?:KEY|TOKEN|SECRET)[A-Z0-9_]*[\"']\s*,\s*[\"'][^\"']{16,}[\"']",
    "key assigned in code": r"(?i)\b[a-z0-9_]*(?:api_?key|secret|token)\s*=\s*[\"'][A-Za-z0-9\-_\.]{24,}[\"']",
}
CREDENTIAL_FILES = r"(^|/)(token[^/]*\.json|client_secrets?[^/]*\.json|credentials[^/]*\.json|\.env|[^/]*\.pem)$"


def _tracked_files() -> list[str]:
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    return [f for f in out.splitlines() if f]


def test_no_key_like_values_in_tracked_files():
    hits = []
    for name in _tracked_files():
        path = ROOT / name
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for kind, pattern in PATTERNS.items():
                if re.search(pattern, line):
                    hits.append(f"{name}:{lineno}: {kind}")
    assert not hits, "Key-like values in tracked files (move them to GitHub Secrets / .env):\n" + "\n".join(hits)


def test_no_credential_files_are_tracked():
    tracked = [f for f in _tracked_files() if re.search(CREDENTIAL_FILES, f) and not f.endswith(".example")]
    assert not tracked, f"Credential files must not be committed: {tracked}"
