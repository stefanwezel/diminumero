# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "elevenlabs",
#   "python-dotenv",
# ]
# ///
"""
Generate pronunciation MP3s for the numbers the Listening quiz plays.

For the chosen language (--lang, default "es"), every number Listening may ask
(languages/listening.py: the deck in languages/<lang>/numbers.py, plus the
numbers in languages/<lang>/numbers_listening.json for a language recorded
beyond its deck) is synthesized with ElevenLabs' eleven_turbo_v2_5 cloud model
and written to static/audio/<lang>/<n>.mp3 at mp3_44100_64 (~64 kbps mono). No
local model is downloaded; synthesis happens in the cloud, so an API key is
required.

Set API_KEY_11_LABS in .env (loaded via python-dotenv). Each number is voiced
by a speaker drawn at random from the language's VOICE_POOLS entry, so the
generated deck mixes voices instead of using a single speaker.

Every clip costs credits. ElevenLabs reports what each request was billed in
its character-cost header; the run adds those up, prints the total, and
--max-credits stops it once the total reaches a cap. (In December 2026 that was
about 1 credit per 10 characters, which the account dashboard matched.)

Usage:
    uv run tools/generate_audio.py                    # Spanish, generate everything (skips existing)
    uv run tools/generate_audio.py --lang ja          # Japanese deck
    uv run tools/generate_audio.py --dry-run          # what a run would record, and how many characters
    uv run tools/generate_audio.py --max-credits 5000 # stop once 5000 credits are spent
    uv run tools/generate_audio.py --force            # re-render even if file exists
    uv run tools/generate_audio.py --only 42          # synthesize just one number
    uv run tools/generate_audio.py --only 355 1658 --force   # re-record clips a review flagged
    uv run tools/generate_audio.py --limit 10         # cap the run for quick testing
"""

import argparse
import os
import random
import sys
import time
from pathlib import Path

from dotenv import load_dotenv
from elevenlabs.client import ElevenLabs
from elevenlabs.core.api_error import ApiError

REPO_ROOT = Path(__file__).resolve().parent.parent

MODEL_ID = "eleven_turbo_v2_5"
OUTPUT_FORMAT = "mp3_44100_64"

# Per-language speaker pools, sampled at random per number. Duplicates are
# intentional: they bias the random draw toward those voices.
VOICE_POOLS = {
    "es": [
        "ckoC20vA7eZDdCGKkIRK",
        "n5Et1BZxBTTgPqtFr6AC",
        "n5Et1BZxBTTgPqtFr6AC",
        "n4GNpJP6Y2Nd09pDtetA",
        "nTkjq09AuYgsNR8E4sDe",
        "v4b4rQBhckrIsOHsrbub",
        "kVp3G6YINMUwOL7ROfIF",
        "kVp3G6YINMUwOL7ROfIF",
    ],
    "ja": [
        "IIUvcn96WSMnC5WxNypI",
        "MXKtCrra8fvlDUbfKUT1",
        "urE3OJfJRxJuk9kAMN0Y",
        "urE3OJfJRxJuk9kAMN0Y",
        "4oeIbMTUt5QeJy4ZX1FC",
        "G3EZ8O36A0x9lmeOtr0f",
        "pUgmTF2V1ptIKsYb6qON",
        "8PfKHL4nZToWC3pbz9U9",
    ],
    "fr": [
        "eOwAMwUJEGkP44SKOXIH",
        "OhWejZm6c7D8CIm5epRM",
        "F1toM6PcP54s45kOOAyV",
        "ZLI7yULK3cOkcZl6GABN",
        "HuLbOdhRlvQQN8oPP0AJ",
        "gidGFDFyCSnGFnZ9hK7l",
        "bts16wA7hWMfnlEIHuRo",
        "WQKwBV2Uzw1gSGr69N8I",
    ],
    "de": [
        "NE7AIW5DoJ7lUosXV2KR",
        "v3V1d2rk6528UrLKRuy8",
        "vmVmHDKBkkCgbLVIOJRb",
        "utkd5fchbspYG3Ld0zt0",
        "t6LrOJGOwJlvBxDA0qqG",
        "fBs1tCpaSMsPcbMkLQlk",
        "z8I6YkY1XGj4qPGtLHtU",
    ],
    "pt": [
        "GM2UA3fbsIaLHcswCDX9",
        "czvzJwIVS2asEKnthV40",
        "GnDrTQvdzZ7wqAKfLzVQ",
        "DMcOknq8n1B6XshFIJKJ",
        "DMcOknq8n1B6XshFIJKJ",
        "7iqXtOF3wl3pomwXFY7G",
        "tZ2oxQJXfOrGrN7iKnta",
    ],
    "sv": [
        "kPdGSxhZAqy4bmPAf9iJ",
        "4xkUqaR9MYOJHoaC1Nak",
        "UzJFCns81AYkRdrnw0ql",
        "1Iztu4UHnTb9SUjJcpS1",
        "tomkxGQGz4b1kE0EM722",
        "HqmZnnvy6tCQd8EGWKRT",
        "DSL3PSQNPbkOavwmnYl1",
    ],
    "en": [
        "BcIZ7kngidiArTkRyUAp",
        "2ajXGJNYBR0iNHpS4VZb",
        "sIak7pFapfSLCfctxdOu",
        "jRAAK67SEFE9m7ci5DhD",
        "GaCzJ7BKVn8XQp1mZYIn",
        "P4DhdyNCB4Nl6MA0sL45",
        "bD9maNcCuQQS75DGuteM",
        "xGlGKBuNUZYW7Vx2RHol",
        "rPMkKgdwgIwqv4fXgR6N",
        "8DzKSPdgEQPaK5vKG0Rs",
        "qSeXEcewz7tA0Q0qk9fH",
        "hU1ratPhBTZNviWitzAh",
    ],
    "da": [
        "KBeBDGz4Iy9bbBGnfjZq",
        "vwuB7LB3p3SJ4QCWFIY7",
        "dwnjYQ4toNcqZ7MYsbQA",
        "RBQdnLdc4yI3og0Z9TQL",
        "sL4FgENCDCmms8byozKz",
        "C43bq5qXRueL1cBQEOt3",
        "KLwMtB9otYg9CFf7AUWc",
        "uRJPrP7KGe5HRKmQQdYf",
    ],
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate number pronunciation MP3s via ElevenLabs.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--lang",
        default="es",
        choices=sorted(VOICE_POOLS),
        help="Language code to synthesize (default: es).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-render files even when they already exist.",
    )
    parser.add_argument(
        "--only",
        type=int,
        nargs="+",
        help="Synthesize only these numbers (each must be a listening number).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        help="Stop after generating this many files (useful for smoke tests).",
    )
    parser.add_argument(
        "--max-credits",
        type=int,
        help="Stop once the credits ElevenLabs reports for this run reach this many.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List what would be recorded, and its characters, without calling the API.",
    )
    return parser.parse_args()


# A rate limit (too many concurrent requests) or a server error is worth
# waiting out; anything else (a bad voice, no credits) is not.
RETRY_STATUSES = {429, 500, 502, 503, 504}
RETRY_DELAYS = (2, 5, 15, 30)


def synthesize(client, voice_id, text, lang, out_path):
    """Write one clip and return the credits ElevenLabs billed for it.

    Raises ApiError once the retries are used up. The clip is written to a
    temporary name first, so a run stopped mid-download never leaves a partial
    MP3 that a later run would skip as done.
    """
    for delay in (*RETRY_DELAYS, None):
        try:
            with client.text_to_speech.with_raw_response.convert(
                voice_id=voice_id,
                # Terminal punctuation tells the model the utterance is done,
                # which avoids trailing noise/artifacts on bare short text.
                text=f"{text}.",
                model_id=MODEL_ID,
                output_format=OUTPUT_FORMAT,
                # A number word alone gives the model almost nothing to detect
                # the language from, and many are words elsewhere: Danish
                # "fire" (4) and "to" (2) would otherwise risk English readings.
                language_code=lang,
            ) as response:
                cost = response.headers.get("character-cost")
                partial = out_path.with_suffix(".part")
                with open(partial, "wb") as f:
                    for chunk in response.data:
                        f.write(chunk)
            partial.replace(out_path)
            # Without the header, count a credit per character: never less
            # than the turbo model is billed.
            return int(cost) if cost and cost.isdigit() else len(text) + 1
        except ApiError as exc:
            if delay is None or exc.status_code not in RETRY_STATUSES:
                raise
            print(f"  ({exc.status_code}, retrying in {delay}s)", file=sys.stderr)
            time.sleep(delay)


def main() -> None:
    args = parse_args()
    voice_ids = VOICE_POOLS[args.lang]
    out_dir = REPO_ROOT / "static" / "audio" / args.lang

    sys.path.insert(0, str(REPO_ROOT))
    from languages.listening import get_listening_numbers

    NUMBERS = get_listening_numbers(args.lang)

    if args.dry_run:
        wanted = set(args.only) if args.only is not None else set(NUMBERS) - {0}
        todo = sorted(
            (n, text)
            for n, text in NUMBERS.items()
            if n in wanted and (args.force or not (out_dir / f"{n}.mp3").exists())
        )
        characters = sum(len(text) + 1 for _, text in todo)
        print(f"{args.lang}: {len(todo)} clips to record, {characters} characters")
        return

    load_dotenv()
    api_key = os.getenv("API_KEY_11_LABS")
    if not api_key:
        print("[err] API_KEY_11_LABS not found in .env", file=sys.stderr)
        sys.exit(1)

    print(
        f"Synthesizing {args.lang} with ElevenLabs {MODEL_ID}, "
        f"sampling from {len(set(voice_ids))} voices..."
    )
    client = ElevenLabs(api_key=api_key)

    out_dir.mkdir(parents=True, exist_ok=True)

    if args.only is not None:
        unknown = [n for n in args.only if n not in NUMBERS]
        if unknown:
            print(f"[err] not listening numbers: {unknown}", file=sys.stderr)
            sys.exit(1)
        items = [(n, NUMBERS[n]) for n in dict.fromkeys(args.only)]
    else:
        # Every deck starts at 0, but Listening mode excludes zero by having no
        # 0.mp3 (see ADD_NUMBERS.md), so a full run must not create one.
        items = sorted((n, text) for n, text in NUMBERS.items() if n != 0)

    total = len(items)
    generated = 0
    skipped = 0
    failed = 0
    credits = 0

    for idx, (n, text) in enumerate(items, start=1):
        if args.limit is not None and generated >= args.limit:
            print(f"Hit --limit={args.limit}, stopping.")
            break
        if args.max_credits is not None and credits >= args.max_credits:
            print(f"Hit --max-credits={args.max_credits}, stopping.")
            break

        out_path = out_dir / f"{n}.mp3"
        if out_path.exists() and not args.force:
            skipped += 1
            continue

        voice_id = random.choice(voice_ids)
        try:
            cost = synthesize(client, voice_id, text, args.lang, out_path)
            credits += cost
            generated += 1
            print(
                f"[{idx}/{total}] {n} -> {out_path.name}  ({text}) [{voice_id}] "
                f"{cost} cr, {credits} so far",
                flush=True,
            )
        except ApiError as exc:
            failed += 1
            print(
                f"[{idx}/{total}] FAILED {n} ({text}): "
                f"API error ({exc.status_code}): {exc.body}",
                file=sys.stderr,
            )

    print()
    print(
        f"Done. generated={generated} skipped={skipped} failed={failed} "
        f"credits={credits}"
    )
    print(f"Output: {out_dir}")


if __name__ == "__main__":
    main()
