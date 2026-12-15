# Background music for Facts & Wonders

Each video picks one track at random (not one of the last three videos' tracks),
levels it, fades it in and out, and lowers it while the narration speaks.
With no tracks, a soft generated chord is used.

## Where the tracks live

**Not in this repository.** This repository is public, and YouTube Audio Library
tracks may only be used inside videos, never shared as files. Audio files here are
blocked by `.gitignore`.

The tracks live in the private repository `<owner>/facts-bgm`. The Facts workflow
fetches it into `assets/bgm/library/` before each run (token: the
`BGM_REPO_TOKEN` secret, or `GH_PAT` when that one is not set). If the fetch fails,
the video still goes out with the generated chord.

For a local run, put tracks in `assets/bgm/` (they stay out of git).

## Which tracks

- **YouTube Audio Library** (YouTube Studio → Audio Library → Music), filtered to
  **Attribution not required**. Tracks downloaded from the Audio Library are not
  claimed through Content ID.
- Not tracks that need attribution, and not "free" music from other sites:
  Content ID can still claim it.
- Calm or curious instrumentals (Ambient or Cinematic; moods Calm, Bright or
  Inspirational), 1–3 minutes, no vocals. 10–15 tracks.

Keep a note of where each file came from in `SOURCES.md` in `facts-bgm`.
