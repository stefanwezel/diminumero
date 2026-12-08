# Adding Listening Exercises to diminumero

This guide explains how to enable the **Listening** quiz for a language. The
Listening quiz plays a pre-generated MP3 of a number and asks the user to type the
digits back.

Related guides:
- [ADD_NUMBERS.md](ADD_NUMBERS.md) — add a new language's number deck first (a prerequisite).
- [ADD_LEARNING_MATERIALS.md](ADD_LEARNING_MATERIALS.md) — add a Learn/tutorial page.

## Overview

Listening mode (`mode == "audio"`) is gated by two things:

1. The `has_audio_mode: True` flag on the language's entry in `languages/config.py`.
2. The MP3s that actually exist under `static/audio/<lang_code>/`.

The route never trusts the deck blindly — it intersects the numbers Listening
may play (`get_listening_numbers()` in `languages/listening.py`: the number deck,
plus the numbers a language is recorded for beyond it) with
`_available_audio_numbers()` (the MP3s actually present on disk), so a
half-generated deck still works. It lists the directory once per process, so
restart the dev server after generating clips. Both the index language cards and
`mode_selection()` consult `get_languages_with_audio_mode()` to decide whether to
surface the "New · Listening" sticker.

Audio is synthesized with ElevenLabs' `eleven_turbo_v2_5` cloud model by the
PEP-723 script `tools/generate_audio.py`. Synthesis happens in the cloud — no local
model is downloaded, so an API key is required and each call uses ElevenLabs
credits. Languages currently shipping audio: **es, de, fr, en** (about 2,700 MP3s
each: the deck and the numbers recorded beyond it, below) and **ja, pt, sv, da**
(1,000 each, the deck).

## Prerequisites

The target language must already be registered in `languages/config.py` with
`'ready': True` and a populated `languages/<lang_code>/numbers.py`. If you want to
add a new language entirely, see [ADD_NUMBERS.md](ADD_NUMBERS.md) first.

You also need an ElevenLabs API key in `.env` as `API_KEY_11_LABS` (loaded with
python-dotenv).

## Steps to Add Listening Exercises

### 1. Add a Voice Pool

In `tools/generate_audio.py`, add a `VOICE_POOLS` entry for your code — a list of
ElevenLabs voice IDs. Each number is voiced by a speaker drawn at random from this
list, so a deck mixes voices instead of using one speaker. Repeating an ID biases
the draw toward that voice.

```python
VOICE_POOLS = {
    ...
    "xx": ["voiceId1", "voiceId2", "voiceId2", "voiceId3"],
}
```

Pick voices that natively speak the target language so the pronunciation is
correct.

### 2. Generate the MP3s

Run the script with your language code:

```bash
uv run tools/generate_audio.py --lang xx
```

Each number in `languages/xx/numbers.py` except 0 is synthesized with the
`eleven_turbo_v2_5` model at `mp3_44100_64` (~64 kbps mono) and written to
`static/audio/xx/<n>.mp3`. Zero is skipped because having no `0.mp3` is what keeps
it out of Listening mode. The language code is sent as `language_code`, because a
bare number word gives the model too little text to detect the language from and
many are words elsewhere (Danish `fire` is 4), so the pool's key must be a code
the model accepts. Useful flags:

| Flag | Description |
|------|-------------|
| (none) | Skips files that already exist |
| `--force` | Re-render everything |
| `--only <n> [<n> …]` | Synthesize only these numbers |
| `--limit <n>` | Cap the run (quick test batch) |
| `--dry-run` | Count the missing clips and their characters; no API calls |
| `--max-credits <n>` | Stop once the run has spent this many credits |

Each clip costs credits. The script adds up what ElevenLabs reports per request
(its `character-cost` response header) and prints the running total; in December
2026 the turbo model cost about 1 credit per 10 characters, and the account
dashboard matched the header. Run `--dry-run` first and pass `--max-credits` on a
big run.

Then listen to them: `uv run tools/review_audio.py` opens a local page that
plays each clip with its number and word, one keypress per verdict (J fine, F
flag, or Auto to play clip after clip and only press F). "Suspicious first"
brings forward clips that are long for their word, usually trailing silence or
extra speech. It prints the command that re-records the flagged ones:
`uv run tools/generate_audio.py --lang xx --force --only 355 1658`. A rate limit or server error is retried, and a clip is written under a
temporary name first, so a run you stop leaves no half-written MP3 behind.

Commit the generated MP3s — they are checked into the repo (the regeneration
output path is gitignored, but the committed files ship with the app).

### 3. Flip the Flag

Set `'has_audio_mode': True` on the language's entry in `languages/config.py`:

```python
'xx': {
    ...
    'has_audio_mode': True,
    ...
}
```

No `app.py` edits are needed — both the index language cards and
`mode_selection()` consult `get_languages_with_audio_mode()`, and the route
intersects the deck with the MP3s actually present.

### 4. (Optional) Record Beyond the Deck

A deck is 0-100 plus a random sample above it, so Listening on the deck alone
repeats the same few hundred large numbers, none of them round. Spanish, German,
French and English are recorded beyond it: every number from 101 to 999, round
amounts at every magnitude (every 50 up to 10,000, every 500 up to 100,000, every
5,000 up to a million, every 50,000 up to ten million) and an even scatter of
irregular four- and five-digit numbers. To add a language:

1. Add its code to `LISTENING_LANGUAGES` in `tools/generate_listening_numbers.py`
   and run `uv run tools/generate_listening_numbers.py`. It writes
   `languages/<code>/numbers_listening.json` from the language's
   `number_to_<language>()`, so the language needs a `generate_numbers.py` that
   reproduces its deck (the script aborts otherwise, and if two numbers would
   sound the same).
2. Run `uv run tools/generate_audio.py --lang <code> --dry-run`, then the real run
   with a `--max-credits` cap. The spread is about 1,700 clips and 50,000
   characters per language.

Only Listening plays these numbers: number drills, worksheets and number
challenges keep their deck. A Listening draw is band-balanced
(`quiz_logic.band_balance_weights()`), so each magnitude band is asked as often
as from the deck alone, and the recordings add variety rather than difficulty.
`tests/test_listening.py` fails until every number in the file has its clip.

## How Listening Mode Works

1. `mode_selection()` shows a Listening tile for languages with `has_audio_mode: True`,
   linking to the overview.
2. `/<lang_code>/listening` (GET) is the overview: the magnitude dial, the share-link
   builder and Start. Its range inputs are bounded by the *playable* deck (the number
   deck intersected with `_available_audio_numbers()`), so a shareable range can never
   ask for a number that has no MP3. With `?range=`/`?magnitude=` it renders the drill
   itself instead of the page, the same way `/<lang_code>/numbers` does.
3. `/<lang_code>/listen/start` (POST) initializes a Listening session from the
   overview's magnitude and range.
4. `/<lang_code>/listen` (GET/POST) plays the number's MP3 (`quiz_listen.js` handles
   autoplay with a small lag), accepts a typed digit answer, and supports
   reveal/next. Without a running listening session it redirects to the overview.
5. The answer is normalized to digits (`re.sub(r"\D", "", ...)`) and compared to the
   number.
6. After 10 questions the user lands on the results page, whose "Back to overview"
   returns to `/<lang_code>/listening`; the speed bonus reuses the advanced-mode time
   threshold (`SPEED_BONUS_TIME_ADVANCED`).

## Testing Checklist

- [ ] `VOICE_POOLS` entry added for the language code in `tools/generate_audio.py`
- [ ] MP3s generated under `static/audio/<lang_code>/` and committed
- [ ] If recorded beyond the deck: `numbers_listening.json` committed and every
      number in it has its clip (`uv run pytest tests/test_listening.py`)
- [ ] `has_audio_mode: True` set on the language's entry in `languages/config.py`
- [ ] "New · Listening" sticker appears on the index card and mode-selection page
- [ ] `/<lang_code>/listening` renders with the magnitude dial and the share builder
- [ ] Listening quiz autoplays, accepts digit answers, and reveal/next works
- [ ] A half-generated deck (only some MP3s present) still produces a valid quiz
- [ ] Clips reviewed by ear (`uv run tools/review_audio.py`) and flagged ones re-recorded
- [ ] Native speaker confirms the pronunciations are correct

## Questions?

Check the existing audio under `static/audio/es/` and the `VOICE_POOLS` entries in
`tools/generate_audio.py` for reference, or contact the maintainer.
