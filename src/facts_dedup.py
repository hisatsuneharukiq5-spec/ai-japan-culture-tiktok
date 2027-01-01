"""Is this Short about something the channel already covered? (Facts & Wonders)

The title check only stops identical titles, and comparing `topic` strings misses
"Glass sponge lifespan" vs "Monorhaphis chuni glass sponge" or two gut videos three
days apart (2026-12-22/25). Here every video becomes a small key:

  entity     the creature / organ / object / event, without words like "lifespan"
  place      the named place the video is about
  body_part  gut, skin, eye ... (human-body videos only)
  numbers    the title's numbers with their unit, e.g. (11000, "year")

Rules (days are in config_facts):
  hard: same entity or same place                         -> never posted again within 30 days
  soft: same body part, or same unit and close number     -> avoided for 14 days, but allowed when
                                                             nothing else is left, so posting never stops
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

# Words that describe an entity without naming it.
_MODIFIERS = set("""
the a an of and or in on at to for from with by its is are was this that your our human humans body animal animals
creature creatures species facts fact amazing incredible shocking surprising science secret secrets record records
lifespan life longevity age ageless aging ageing oldest old immortal immortality regeneration regrowth renewal
lining strength speed size weight living alive hidden giant ancient deep sea ocean underwater cave eruption
experiment phenomenon effect system antarctic arctic tiny huge world worlds earth earths
""".split())

# Words too common in this channel's titles to say what a video is about.
_TITLE_NOISE = _MODIFIERS | set("""
can could will has have had been be not never ever still yet only just over under than more most less every
one two three you how why what when where did does do know people real reason year years day days hour hours
million billion trillion percent times time long longer bigger than them they it into own almost really itself
around away inside without water light shorts live lives lived survive survives found biggest longest largest
mind blowing insane crazy people
""".split())

_BODY_PARTS = {
    "gut": r"gut|intestin\w*|bowels?|microbiome|stomach|digestive",
    "skin": r"skin|epidermis",
    "hair": r"hair|hairs",
    "brain": r"brains?|neurons?",
    "eye": r"eyes?|retina|cornea|tears",
    "ear": r"ears?|cochlea|hearing",
    "nose": r"nose|smell|sneeze\w*",
    "lung": r"lungs?|alveoli",
    "liver": r"liver",
    "kidney": r"kidneys?",
    "tooth": r"tooth|teeth|enamel",
    "tongue": r"tongue|taste buds?",
    "bone": r"bones?|skeleton|femur",
    "heart": r"heart|heartbeats?",
    "blood": r"blood|arter(?:y|ies)|veins?",
    "muscle": r"muscles?",
    "dna": r"dna|genome",
    "finger": r"fingerprints?|fingers?|fingernails?|nails?",
}
BODY_THEME = "the human body"

_SCALE = {"thousand": 1e3, "million": 1e6, "billion": 1e9, "trillion": 1e12}
_UNITS = {
    "year": r"years?(?:-old)?|yrs?", "day": r"days?", "hour": r"hours?|hrs?", "minute": r"minutes?|mins?",
    "second": r"seconds?|secs?", "km": r"km|kilomet(?:er|re)s?", "km/h": r"km/h|kph|kmh", "m": r"m|met(?:er|re)s?",
    "mile": r"miles?", "%": r"%|percent", "liter": r"lit(?:er|re)s?", "gram": r"grams?|g",
    "kg": r"kg|kilograms?", "ton": r"tons?|tonnes?", "degree": r"°\s?[cf]?|degrees?",
}
_NUMBER = re.compile(
    r"(?<![\w.,])(\d[\d,]*(?:\.\d+)?)[\s-]*(?:(thousand|million|billion|trillion)[\s-]*)?("
    + "|".join(f"(?:{p})" for p in sorted(_UNITS.values(), key=len, reverse=True)) + r")(?![a-z/])",
    re.IGNORECASE,
)

# Too broad to say "this place was already covered".
_BROAD_PLACES = set("""
earth africa antarctica asia europe oceania australia america space sea ocean pacific atlantic indian arctic
north south east west northern southern eastern western central
""".split())


def _stem(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def _words(text: str, drop: set[str]) -> set[str]:
    words = re.findall(r"[a-z0-9]+", re.sub(r"['’]s\b", "", (text or "").lower()))
    return {_stem(w) for w in words if len(w) > 2 and not w.isdigit() and w not in drop and _stem(w) not in drop}


def _unit(raw: str) -> str:
    raw = (raw or "").strip().lower()
    return next((name for name, p in _UNITS.items() if re.fullmatch(p, raw)), "")


def title_numbers(title: str) -> list[tuple[float, str]]:
    """Numbers with a unit. "Only 5% of people know this" is a title template, not a fact."""
    text = re.sub(r"\d[\d.]*% of people\b", " ", title or "", flags=re.IGNORECASE)
    found: list[tuple[float, str]] = []
    for value, scale, unit in _NUMBER.findall(text):
        item = (float(value.replace(",", "")) * _SCALE.get(scale.lower(), 1), _unit(unit))
        if item[1] and item not in found:
            found.append(item)
    return found


def _body_part(text: str) -> str:
    low = (text or "").lower()
    return next((name for name, p in _BODY_PARTS.items() if re.search(rf"\b(?:{p})\b", low)), "")


def make_key(row: dict[str, Any]) -> dict[str, Any]:
    """The key of a registry row, a generated script, or a bare channel title.

    `entity` and `place` come from the model when there are any (2027-01 on); older rows
    only have `topic` ("Jupiter: size, mass ..."), and videos read from the channel only a title.
    """
    title, topic = str(row.get("title") or ""), str(row.get("topic") or "")
    names = [str(row.get("entity") or ""), re.split(r"[:(]", topic)[0]]
    entities = [w for w in (_words(n, _MODIFIERS) for n in names) if w]
    place = _words(str(row.get("place") or "").split(",")[0], _MODIFIERS | _BROAD_PLACES)
    body = ""
    if (row.get("theme") or "") == BODY_THEME:
        body = _body_part(f"{row.get('entity') or ''} {topic}") or _body_part(title)
    elif not row.get("theme") and re.search(r"\b(your|human)\b", f"{title} {topic}".lower()):
        body = _body_part(f"{title} {topic}")
    return {
        "entities": entities,
        "place": place,
        "body_part": body,
        "numbers": title_numbers(title),
        "title_words": _words(title, _TITLE_NOISE),
        "title_only": not topic and not row.get("entity"),
    }


def _overlap(a: set[str], b: set[str]) -> bool:
    """Most of the shorter name is in the longer one (greenland shark != whale shark)."""
    return bool(a and b) and len(a & b) / min(len(a), len(b)) >= 0.6


def _same_thing(new: dict[str, Any], old: dict[str, Any]) -> str:
    if old["title_only"]:  # a video the registry never recorded: only its title is known
        said = old["title_words"]
        if any(len(e & said) >= min(2, len(e)) for e in new["entities"]) or len(new["title_words"] & said) >= 2:
            return "same subject as an unrecorded upload"
        return ""
    for e in new["entities"]:
        if any(_overlap(e, o) for o in old["entities"]):
            return "same entity"
    if _overlap(new["place"], old["place"]):
        return "same place"
    if any(_overlap(new["place"], o) for o in old["entities"]) or any(_overlap(e, old["place"]) for e in new["entities"]):
        return "same place"
    return ""


def _close_number(a: list[tuple[float, str]], b: list[tuple[float, str]], tolerance: float) -> str:
    for x, ux in a:
        for y, uy in b:
            if ux == uy and abs(x - y) <= tolerance * max(x, y):
                return f"{x:g} ~ {y:g} {ux}"
    return ""


def created_at(row: dict[str, Any]) -> datetime | None:
    """Naive UTC (the registry is written on GitHub's UTC runners)."""
    try:
        value = datetime.fromisoformat(str(row.get("created_at", "")).replace("Z", "+00:00"))
    except ValueError:
        return None
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


def find_conflict(
    candidate: dict[str, Any],
    rows: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    hard_days: int = 30,
    soft_days: int = 14,
    tolerance: float = 0.10,
) -> dict[str, Any] | None:
    """The uploaded video that `candidate` repeats: {"level": "hard"|"soft", "reason", "row"}.

    A hard conflict wins over a soft one.
    """
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    new = make_key(candidate)
    soft: dict[str, Any] | None = None
    for row in reversed(rows):
        made = created_at(row)
        if made is None or made < now - timedelta(days=hard_days):
            continue
        old = make_key(row)
        reason = _same_thing(new, old)
        if reason:
            return {"level": "hard", "reason": reason, "row": row}
        if soft or made < now - timedelta(days=soft_days):
            continue
        if new["body_part"] and new["body_part"] == old["body_part"]:
            soft = {"level": "soft", "reason": f"same body part: {new['body_part']}", "row": row}
            continue
        number = _close_number(new["numbers"], old["numbers"], tolerance)
        if number:
            soft = {"level": "soft", "reason": f"close number: {number}", "row": row}
    return soft


def avoid_notes(rows: list[dict[str, Any]], *, now: datetime | None = None, soft_days: int = 14) -> str:
    """Prompt lines naming the body parts and title numbers used lately."""
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    parts: list[str] = []
    numbers: list[str] = []
    for row in reversed(rows):
        made = created_at(row)
        if made is None or made < now - timedelta(days=soft_days):
            continue
        key = make_key(row)
        if key["body_part"] and key["body_part"] not in parts:
            parts.append(key["body_part"])
        for value, unit in key["numbers"]:
            text = f"{value:,.0f} {unit}" if value == int(value) else f"{value:,} {unit}"
            if text not in numbers:
                numbers.append(text)
    lines = []
    if parts:
        lines.append(f"- Body parts used in the last {soft_days} days, pick another one: {', '.join(parts)}")
    if numbers:
        lines.append(f"- Do not build the title on a number close to one of these (used lately): {', '.join(numbers)}")
    return "\n".join(lines)


def missing_from_registry(uploads: list[dict[str, Any]], rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Channel uploads the registry does not know (its push failed), oldest first."""
    known = {str(r.get("video_id")) for r in rows if r.get("video_id")}
    missing = [u for u in uploads if u.get("video_id") and u["video_id"] not in known]
    return sorted(missing, key=lambda u: str(u.get("created_at", "")))
