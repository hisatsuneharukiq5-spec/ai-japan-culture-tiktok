"""
Configuration for Facts & Wonders channel.
"""

import os

CHANNEL_NAME = "Facts & Wonders"
CHANNEL_ID = os.getenv("YOUTUBE_CHANNEL_ID_FACTS", "").strip()
YOUTUBE_API_KEY = os.getenv("YOUTUBE_API_KEY_FACTS")
LANGUAGE = "en"
# ── Voice ─────────────────────────────────────────────────────────────────
# Narration: Google Cloud TTS, Chirp 3 HD (key: GOOGLE_TTS_API_KEY secret).
# edge-tts (below) is the fallback when the key is missing, the monthly cap is
# reached or Google fails, so a video still goes out.
TTS_ENGINE = os.getenv("FACTS_TTS_ENGINE", "google").strip().lower() or "google"   # "google" or "edge"
# Voice list: https://docs.cloud.google.com/text-to-speech/docs/chirp3-hd
# Change it without code: GitHub repo > Settings > Secrets and variables > Actions > Variables > FACTS_GOOGLE_VOICE
GOOGLE_TTS_VOICE = os.getenv("FACTS_GOOGLE_VOICE", "").strip() or "en-US-Chirp3-HD-Zephyr"
GOOGLE_TTS_SPEAKING_RATE = float(os.getenv("FACTS_GOOGLE_RATE", "") or 1.1)
# The free tier is 1,000,000 characters a month; stop well short of it (~90 videos use ~75,000).
GOOGLE_TTS_MONTHLY_CHAR_LIMIT = 800_000
SENTENCE_GAP_SEC = 0.12
# edge-tts fallback voice
VOICE = "en-US-AriaNeural"
VOICE_RATE = "+20%"
VOICE_PITCH = "+0Hz"

# ── Captions: word-by-word karaoke ─────────────────────────────────────────
CAPTION_MAX_WORDS = 3
CAPTION_UPPERCASE = True

# ── Background music ───────────────────────────────────────────────────────
# YouTube Audio Library tracks ("Attribution not required"). They live in the
# private repo <owner>/facts-bgm (never in this public repo); the workflow fetches
# it into assets/bgm/library. One track per video, ducked under the voice.
# With no tracks the old generated chord is used. See assets/bgm/README.md.
BGM_DIR = "assets/bgm"
BGM_VOLUME = 0.30
TONE = "energetic, surprising, upbeat"
TOPIC_STYLE = "amazing facts, science, nature, space, human body"

# Words in the story beats (hook + reasons + twist); the CTA and the question come on top.
# No fixed padding: a short script gets more on-topic beats from the model instead.
SCRIPT_MIN_WORDS = 80
SCRIPT_MAX_WORDS = 120
DURATION_MIN_SEC = 38   # aim ~45 s; padding to 55-59 s with filler is gone
DURATION_MAX_SEC = 59
FPS = 30
RESOLUTION = "1080x1920"
# Cuts: a new shot every 2-4 s, at least 15 per video, each showing its sentence.
CLIP_DURATION_MIN = 2
CLIP_DURATION_MAX = 4
CLIP_COUNT_MIN = 15
CLIP_COUNT_MAX = 30
MIN_RELEVANT_CUT_SHARE = 0.8   # share of cuts whose footage matches the sentence

SHORTS_DESCRIPTION = "Amazing facts you never knew!\nNew facts every day."
SHORTS_HASHTAGS = [
    "#Facts",
    "#DidYouKnow",
    "#AmazingFacts",
    "#Science",
    "#Nature",
    "#Shorts",
]

HIGHLIGHT_WORDS = [
    "amazing",
    "incredible",
    "never",
    "only",
    "first",
    "largest",
    "smallest",
]

DEFAULT_PRIVACY = "public"

FACTS_SCHEDULER_TASK_NAME = "AIJapanFactsDaily"
FACTS_SCHEDULER_START_TIME = "03:00"

# Anthropic model order for script generation.
# You can override the first one via FACTS_ANTHROPIC_MODEL in .env.
# The model that answered is recorded per video (registry "model", [facts-quality] line).
ANTHROPIC_MODELS = [
    os.getenv("FACTS_ANTHROPIC_MODEL", "claude-sonnet-5-5").strip() or "claude-sonnet-5-5",
    "claude-sonnet-5-5",
    "claude-haiku-5-5",
]

# ── Themes ────────────────────────────────────────────────────────────────
# Each video picks a theme first, then one specific subject inside it.
# Body, immortal-creature and Earth videos got the most views on this channel
# (registry, 2026-12), so most videos come from these.
PRIORITY_THEMES = [
    "the human body",
    "immortal and ageless creatures",
    "secrets of the Earth",
]
# Share of videos taken from PRIORITY_THEMES (least recently used first);
# the rest explore SECONDARY_THEMES.
PRIORITY_THEME_SHARE = 0.8
SECONDARY_THEMES = [
    "space records",
    "animal superpowers",
    "ocean mysteries",
    "weird physics",
]
# The same subject (e.g. "immortal jellyfish") is not used again within this many days.
SUBJECT_REPEAT_BAN_DAYS = 30
# Avoided for this many days, but allowed when nothing else is left (src/facts_dedup.py):
# the same body part, or a title number with the same unit within CLOSE_NUMBER_TOLERANCE.
SOFT_REPEAT_BAN_DAYS = 14
CLOSE_NUMBER_TOLERANCE = 0.10

# ── Titles ────────────────────────────────────────────────────────────────
# Title shapes that worked on this channel. facts_brain.py ranks them from this
# channel's own top videos and writes the result to LEARNED_TITLE_TEMPLATES below.
PROVEN_TITLE_TEMPLATES = [
    "Your {body_part} {shocking_claim}! {emoji}",
    "{subject} {shocking_claim}! {emoji}",
    "The {creature} That {shocking_ability}! {emoji}",
    "Earth's {shocking_secret}! {emoji}",
    "The {adjective} {property} of {subject}! {emoji}",
]
# Never used: the two weakest title types on this channel (median 74 and 92 views,
# 2026-11/12). Checked on every generated title (case-insensitive regex).
BANNED_TITLE_PATTERNS = [
    r"\bis so cool\b",
    r"^why\b.*\bthan you think\b",
]

# FACTS_BRAIN_MANAGED_START
LEARNED_TOPIC_STYLE = "science, experiment, sciencefacts, human, ashusir, physics, never, didn"
LEARNED_TITLE_TEMPLATES = [
  "Your {body_part} {shocking_claim}! {emoji}",
  "{subject} {shocking_claim}! {emoji}",
  "Only {number}% of people know this about {topic}",
  "Earth's {shocking_secret}! {emoji}",
  "Did you know that {fact}?",
  "The {creature} That {shocking_ability}! {emoji}",
  "The real reason {topic} does this will shock you",
  "The {adjective} {property} of {subject}! {emoji}"
]
LEARNED_TOP_TITLES = [
  "Your Stomach Grows A New Lining Every 3 Days! 🤯",
  "Your Brain Eats Itself While You Sleep 🧠",
  "Giant Sequoias Are IMMORTAL Trees! 🌲",
  "Earth's Shocking Lightning Facts! ⚡🌍",
  "Your Stomach Acid Can DISSOLVE Metal! 🤯",
  "The Insane Speed of Voyager 1! 🚀",
  "The real reason a hammer and feather fall together will shock you",
  "Your Bones Are Stronger Than You Think!"
]
LEARNED_HOOK_PHRASES = [
  "This is SO cool",
  "What Is The Real Shape",
  "Never Do This | Science",
  "The Last Country Norway",
  "This can help make Artificial",
  "How Deep Do Humans Have",
  "How wound stitches really work",
  "How to Remove Ear Wax"
]
LEARNED_HASHTAGS = [
  "#shorts",
  "#facts",
  "#science",
  "#viral",
  "#trending",
  "#knowledge",
  "#education",
  "#sciencefacts",
  "#experiment",
  "#youtubeshorts",
  "#funny",
  "#physics",
  "#factsmine",
  "#memes",
  "#science experiments",
  "#didyouknow"
]
PREFERRED_POST_HOURS = [3, 4, 10, 12, 14]
# FACTS_BRAIN_MANAGED_END
