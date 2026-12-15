"""Facts & Wonders: story beats, cut plan, footage relevance and the pre-upload
quality gate. Pure functions only (no network, no ffmpeg), so they are easy to test.

A script is a list of beats, one sentence each, in a fixed shape:
    hook   - the single most shocking fact, said in the first ~2 seconds
    reason - why or how it happens (2 or more beats)
    twist  - an even more surprising fact, saved for last
followed in code by the CTA and a question to the viewer (the outro).
"""

from __future__ import annotations

import math
import re
from typing import Any

# ── Beats and the script gate ────────────────────────────────────────────────

PARTS = ("hook", "reason", "twist")
HOOK_MAX_WORDS = 12
# Openers that waste the first two seconds. The hook must be the fact itself.
BANNED_OPENERS = re.compile(
    r"^(this is (so )?cool|this is (so )?(amazing|crazy|wild)|did you know|hey\b|hi\b|hello\b|welcome|"
    r"here'?s\b|in this video|today\b|let'?s talk|ever wondered|have you ever|what if i told you)",
    re.IGNORECASE,
)
# The fixed padding sentences the old pipeline appended to every video. They must never come back.
OLD_FILLER_MARKERS = (
    "twenty-five million new cells every second",
    "25 million new cells",
    "teaspoon of neutron-star matter",
    "teaspoon of neutron star matter",
    "superheat air to nearly thirty thousand degrees",
    "tiny changes in temperature can affect how fast chemical reactions",
    "deep-sea creatures survive under pressure hundreds of times",
    "earth's core is about 5,200 c, hotter than some stars",
)
_STOP = {
    "the", "a", "an", "of", "and", "or", "in", "on", "to", "for", "with", "at", "by", "from", "is", "are", "was",
    "were", "be", "it", "its", "this", "that", "these", "those", "you", "your", "can", "could", "will", "would",
    "than", "then", "as", "so", "just", "even", "more", "most", "very", "every", "into", "about", "over", "they",
    "their", "them", "has", "have", "had", "not", "no", "but", "if", "what", "when", "why", "how", "which",
}


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", (text or "").lower())


def _content_words(text: str) -> set[str]:
    return {w.rstrip("s") if len(w) > 3 else w for w in _words(text) if w not in _STOP and len(w) > 2}


def _numbers(text: str) -> set[str]:
    """Numbers with 2+ digits, normalised ("30,000" -> "30000")."""
    return {n.replace(",", "") for n in re.findall(r"\d[\d,]*\d", text or "") if len(n.replace(",", "")) >= 2}


def parse_beats(raw: Any) -> list[dict[str, str]]:
    """Clean the model's beats: known parts, one sentence each, a visual query each."""
    beats: list[dict[str, str]] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        text = re.sub(r"\s+", " ", str(item.get("text", ""))).strip()
        if not text:
            continue
        if text[-1] not in ".!?":
            text += "."
        part = str(item.get("part", "reason")).strip().lower()
        part = part if part in PARTS else "reason"
        visual = re.sub(r"\s+", " ", str(item.get("visual", ""))).strip().lower()
        if not visual:
            visual = " ".join(sorted(_content_words(text), key=len, reverse=True)[:2])
        beats.append({"part": part, "text": text, "visual": visual})
    return beats


def beats_text(beats: list[dict[str, str]]) -> str:
    return " ".join(b["text"] for b in beats).strip()


def assemble_script(beats: list[dict[str, str]], outro: str) -> str:
    body = beats_text(beats)
    return f"{body} {outro}".strip() if body else outro


def script_issues(beats: list[dict[str, str]], min_words: int, max_words: int) -> list[str]:
    """Reasons this script must not be used (empty list = OK)."""
    issues: list[str] = []
    if len(beats) < 4:
        return [f"needs hook, 2+ reasons and a twist; got {len(beats)} beats"]
    parts = [b["part"] for b in beats]
    if parts[0] != "hook":
        issues.append("first beat is not the hook")
    if parts[-1] != "twist":
        issues.append("last beat is not the twist")
    if parts.count("hook") != 1 or parts.count("twist") != 1:
        issues.append("needs exactly one hook and one twist")
    if parts.count("reason") < 2:
        issues.append("needs at least 2 reason beats")

    hook = beats[0]["text"]
    if BANNED_OPENERS.search(hook.strip()):
        issues.append(f"hook opens with a stock phrase instead of the fact: {hook[:40]!r}")
    if len(hook.split()) > HOOK_MAX_WORDS:
        issues.append(f"hook too long ({len(hook.split())} words > {HOOK_MAX_WORDS}) for the first 2 seconds")
    if hook.rstrip().endswith("?"):
        issues.append("hook is a question, not a claim")

    n_words = len(beats_text(beats).split())
    if not min_words <= n_words <= max_words:
        issues.append(f"{n_words} words (allowed {min_words}-{max_words})")

    low = beats_text(beats).lower()
    for marker in OLD_FILLER_MARKERS:
        if marker in low:
            issues.append(f"old filler sentence: {marker!r}")

    seen_numbers: dict[str, int] = {}
    for i, b in enumerate(beats):
        for n in _numbers(b["text"]):
            if n in seen_numbers and seen_numbers[n] != i:
                issues.append(f"number {n} said twice (beats {seen_numbers[n] + 1} and {i + 1})")
            seen_numbers.setdefault(n, i)
    for i in range(len(beats)):
        for j in range(i + 1, len(beats)):
            a, b = _content_words(beats[i]["text"]), _content_words(beats[j]["text"])
            if a and b and len(a & b) / len(a | b) >= 0.7:
                issues.append(f"beats {i + 1} and {j + 1} say nearly the same thing")
    return issues


def drop_one_reason(beats: list[dict[str, str]]) -> list[dict[str, str]] | None:
    """Shorter script: drop the last reason beat. Hook and twist always stay."""
    reasons = [i for i, b in enumerate(beats) if b["part"] == "reason"]
    if len(reasons) <= 2:
        return None
    return [b for i, b in enumerate(beats) if i != reasons[-1]]


def insert_reasons(beats: list[dict[str, str]], extra: list[dict[str, str]]) -> list[dict[str, str]]:
    """Longer script: new reason beats go just before the twist."""
    extra = [dict(b, part="reason") for b in extra]
    if beats and beats[-1]["part"] == "twist":
        return beats[:-1] + extra + beats[-1:]
    return beats + extra


# ── Cut plan ─────────────────────────────────────────────────────────────────

def plan_cuts(
    beats: list[dict[str, str]],
    outro: str,
    total_seconds: float,
    *,
    min_cuts: int = 15,
    min_s: float = 2.0,
    max_s: float = 4.0,
    target_s: float = 3.0,
    spans: list[float] | None = None,
) -> list[dict[str, Any]]:
    """Cuts of min_s..max_s seconds covering total_seconds exactly.

    `spans` are the measured seconds of each beat plus the outro (from the
    narration), so cuts change with the sentences. Without them, time is shared
    between beats by word count. Each cut shows footage for its beat's visual
    query; the outro reuses the hook's.
    """
    segments: list[tuple[int, str, float]] = []  # (beat index or -1, query, weight)
    for i, b in enumerate(beats):
        segments.append((i, b["visual"], float(max(1, len(b["text"].split())))))
    hook_query = beats[0]["visual"] if beats else "science"
    segments.append((-1, hook_query, float(max(1, len(outro.split())))))
    if spans and len(spans) == len(segments) and all(x > 0 for x in spans):
        segments = [(beat, query, float(x)) for (beat, query, _), x in zip(segments, spans)]
    total_words = sum(w for _, _, w in segments)
    # When each beat (and the outro) ends, in seconds.
    timeline, t = [], 0.0
    for beat, query, words in segments:
        t += total_seconds * words / total_words
        timeline.append((t, beat, query))

    def label(cuts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Each cut shows the footage of the sentence spoken at its midpoint; the first
        cut always shows the hook's (the first seconds decide whether people stay)."""
        start = 0.0
        for k, c in enumerate(cuts):
            mid = start + c["seconds"] / 2
            _, beat, query = next((x for x in timeline if mid <= x[0] + 1e-9), timeline[-1])
            if k == 0 and beats:
                beat, query = 0, hook_query
            c["beat"], c["query"] = beat, query
            start += c["seconds"]
        return cuts

    target = max(min_s, min(target_s, total_seconds / max(1, min_cuts)))
    cuts: list[dict[str, Any]] = []
    for beat, query, words in segments:
        span = total_seconds * words / total_words
        n = max(1, round(span / target))
        while span / n > max_s:
            n += 1
        while n > 1 and span / n < min_s:
            n -= 1
        cuts.extend({"seconds": span / n, "beat": beat, "query": query} for _ in range(n))

    # Merge cuts that are too short into the shorter neighbour (labelled again at the end).
    while len(cuts) > 1:
        i = min(range(len(cuts)), key=lambda k: cuts[k]["seconds"])
        if cuts[i]["seconds"] >= min_s:
            break
        j = i - 1 if i == len(cuts) - 1 else (i + 1 if i == 0 else min((i - 1, i + 1), key=lambda k: cuts[k]["seconds"]))
        lo = min(i, j)
        cuts[lo:lo + 2] = [dict(cuts[lo], seconds=cuts[i]["seconds"] + cuts[j]["seconds"])]
    # Split anything too long, then keep splitting the longest until there are enough cuts.
    out: list[dict[str, Any]] = []
    for c in cuts:
        n = max(1, math.ceil(c["seconds"] / max_s - 1e-9))
        out.extend(dict(c, seconds=c["seconds"] / n) for _ in range(n))
    cuts = out
    while len(cuts) < min_cuts:
        i = max(range(len(cuts)), key=lambda k: cuts[k]["seconds"])
        if cuts[i]["seconds"] / 2 < min_s:
            break
        half = dict(cuts[i], seconds=cuts[i]["seconds"] / 2)
        cuts[i:i + 1] = [half, dict(half)]
    if len(cuts) >= min_cuts or total_seconds < min_cuts * min_s:
        return label(cuts)

    # Short narration: sentence-aligned cuts can't reach min_cuts. Use equal cuts.
    return label([{"seconds": total_seconds / min_cuts} for _ in range(min_cuts)])


def cut_frames(cuts: list[dict[str, Any]], fps: int, total_seconds: float) -> list[int]:
    """Whole frames per cut, adding up exactly to round(total_seconds * fps)."""
    total = round(total_seconds * fps)
    frames, acc, used = [], 0.0, 0
    for c in cuts:
        acc += c["seconds"] * fps
        f = round(acc) - used
        frames.append(max(1, f))
        used += frames[-1]
    frames[-1] += total - sum(frames)
    return frames


# ── Footage relevance ────────────────────────────────────────────────────────

# Never used: posed people, fashion, underwear. (A man posing in underwear ended up
# in the 2026-12-15 lightning video.)
PORTRAIT_WORDS = {
    "portrait", "posing", "pose", "poses", "model", "models", "fashion", "beauty", "studio", "underwear",
    "lingerie", "bikini", "swimsuit", "swimwear", "selfie", "headshot", "glamour", "makeup", "catwalk",
    "photoshoot", "shirtless", "sexy", "sensual", "seductive", "boudoir", "topless", "nude",
}
# People in general: only when the sentence is about people or the body seen from outside.
PEOPLE_WORDS = {
    "man", "men", "woman", "women", "person", "people", "girl", "girls", "boy", "boys", "guy", "guys", "lady",
    "ladies", "male", "female", "couple", "businessman", "businesswoman", "gentleman", "teenager", "adult",
}
PEOPLE_QUERY_WORDS = PEOPLE_WORDS | {
    "human", "humans", "runner", "running", "athlete", "doctor", "patient", "baby", "babies", "child", "children",
    "kid", "kids", "face", "hand", "hands", "finger", "fingers", "sleeping", "crowd", "swimmer", "diver",
    "astronaut", "skin", "hair", "smile", "eye", "eyes",
}
# Generic words in footage queries that say nothing about the subject.
_QUERY_FILLER = {"slow", "motion", "close", "closeup", "shot", "footage", "video", "clip", "4k", "hd", "background",
                 "view", "scene", "stock", "cinematic", "animation", "3d", "macro", "detail", "detailed"}
DARK_QUERY_WORDS = {
    "night", "dark", "space", "galaxy", "star", "stars", "lightning", "storm", "thunderstorm", "cave", "deep",
    "abyss", "aurora", "nebula", "black", "hole", "volcano", "lava", "fire", "bioluminescence", "bioluminescent",
    "moon", "planet", "universe", "cosmos", "meteor", "comet", "eclipse", "trench",
}


def _norm(words: set[str]) -> set[str]:
    return {w[:-1] if len(w) > 3 and w.endswith("s") else w for w in words}


def footage_words(text: str) -> set[str]:
    """Words describing a stock clip (Pexels page slug, Pixabay tags)."""
    return _norm(set(re.findall(r"[a-z]+", (text or "").lower())))


def query_words(query: str) -> set[str]:
    return _norm({w for w in re.findall(r"[a-z0-9]+", (query or "").lower())
                  if w not in _STOP and w not in _QUERY_FILLER and len(w) > 2})


def is_dark_query(query: str) -> bool:
    return bool(set(re.findall(r"[a-z]+", (query or "").lower())) & DARK_QUERY_WORDS)


def judge_footage(description: str, query: str) -> tuple[bool, bool, str]:
    """(usable, relevant, reason) for a stock clip described by `description`."""
    words = footage_words(description)
    raw_words = set(re.findall(r"[a-z]+", (description or "").lower()))
    if raw_words & PORTRAIT_WORDS:
        return False, False, "posed people / fashion"
    q_raw = set(re.findall(r"[a-z]+", (query or "").lower()))
    if raw_words & PEOPLE_WORDS and not (q_raw & PEOPLE_QUERY_WORDS):
        return False, False, "people, but the sentence is not about people"
    relevant = bool(words & query_words(query))
    return True, relevant, "matches the sentence" if relevant else "no word in common with the sentence"


# ── Pre-upload video gate ────────────────────────────────────────────────────

def video_issues(
    cuts: list[dict[str, Any]],
    joined_seconds: float,
    expected_seconds: float,
    scene_changes: int | None,
    *,
    min_cuts: int = 15,
    min_s: float = 2.0,
    max_s: float = 4.0,
    min_relevant_share: float = 0.8,
) -> list[str]:
    """Reasons this video must not be uploaded (empty list = OK)."""
    issues: list[str] = []
    if len(cuts) < min_cuts:
        issues.append(f"only {len(cuts)} cuts (at least {min_cuts})")
    off = [c for c in cuts if not (min_s - 0.05 <= float(c.get("actual_seconds", c["seconds"])) <= max_s + 0.05)]
    if off:
        issues.append(f"{len(off)} cuts not {min_s:g}-{max_s:g}s long")
    if abs(joined_seconds - expected_seconds) > max(0.3, 0.02 * len(cuts)):
        issues.append(f"joined track is {joined_seconds:.1f}s but the cuts add up to {expected_seconds:.1f}s "
                      "(clips stretched or dropped)")
    if cuts:
        share = sum(1 for c in cuts if c.get("relevant")) / len(cuts)
        if share < min_relevant_share:
            issues.append(f"only {share:.0%} of cuts match their sentence (at least {min_relevant_share:.0%})")
    if any(not c.get("usable", True) for c in cuts):
        issues.append("a cut uses footage the filter rejects (posed people / unrelated people)")
    if scene_changes is not None and cuts and scene_changes < 0.3 * len(cuts):
        issues.append(f"only {scene_changes} visual changes for {len(cuts)} cuts (looks frozen)")
    return issues
