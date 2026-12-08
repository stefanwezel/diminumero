# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""
Write out the numbers the Listening quiz may play beyond the drill deck.

    uv run tools/generate_listening_numbers.py

A drill deck is 0-100 and a random sample above it: 200 three-digit numbers,
300 four-digit ones, 200 five-digit ones and 200 from 100,000 to 10 million. For
Listening that sample was all there was, so a learner heard the same few hundred
large numbers, every one a random seven-digit monster and none of the round
amounts people actually say. This writes languages/<code>/numbers_listening.json
with the words for a wider spread, which tools/generate_audio.py then records.
Only the Listening quiz reads the file (languages/listening.py), so drills,
worksheets and number challenges are untouched.

The spread, the same numbers for every language here:

- every number from 101 to 999: after 1-99, what a learner hears most (prices,
  rooms, buses), and it gives every row of /<lang>/numbers/1-1000 a recording;
- round numbers at every magnitude, at two grains: every 50 up to 10,000, every
  500 up to 100,000, every 5,000 up to a million, and every 50,000 up to ten
  million. Amounts are said round ("two million five hundred thousand"), and a
  round number has the magnitude words on their own (mil, hunderttausend,
  millions), which a random seven-digit number buries;
- an even scatter of irregular four- and five-digit numbers, stepped by a prime
  so every ending comes up. No random draw: a sample from Python's random module
  could change with the Python version, and a different list would leave its
  recordings without words.

The whole spread is written, including the numbers the deck already has, so a
deck that redraws its sample can't drop a number from Listening. The forms come
from the same number_to_<language>() that built the deck, trusted on the same
check as tools/generate_number_reference.py: a generator that doesn't reproduce
every word of its committed deck aborts the run. Two numbers with one word would
be a question nobody can answer by ear, so that aborts it too.

Each language here costs ElevenLabs credits to record (about 1 credit per 10
characters on the turbo model), which is why the spread is listed here rather
than being every number there is, and why the list of languages is explicit.
"""

import sys
from pathlib import Path

try:  # imported as tools.generate_listening_numbers, as the tests do
    from tools.generate_number_reference import (
        load_deck,
        serialize,
        trusted_generator,
    )
except ModuleNotFoundError:  # run as a script, with tools/ on the path
    from generate_number_reference import load_deck, serialize, trusted_generator

ROOT = Path(__file__).resolve().parent.parent
LANGUAGES = ROOT / "languages"
FILENAME = "numbers_listening.json"

# The languages most people practise, recorded beyond their deck.
LISTENING_LANGUAGES = ("de", "en", "es", "fr")

# (first, last, step), both ends inclusive.
SPREAD = (
    (101, 999, 1),
    (1_000, 9_950, 50),
    (10_000, 99_500, 500),
    (100_000, 995_000, 5_000),
    (1_000_000, 10_000_000, 50_000),
    (1_013, 9_999, 43),
    (10_007, 99_999, 907),
)


def spread_numbers():
    """Every number in SPREAD, sorted."""
    numbers = set()
    for first, last, step in SPREAD:
        numbers.update(range(first, last + 1, step))
    return sorted(numbers)


def build(code):
    """{number: word} for every number in the spread.

    Raises SystemExit if the language has no generator, if the generator has
    drifted from the committed deck, or if two numbers would sound the same.
    """
    generator = trusted_generator(code)
    if generator is None:
        raise SystemExit(f"{code}: no generator, so nothing to record beyond the deck")

    forms = {number: generator(number) for number in spread_numbers()}
    words = {**forms, **load_deck(code)}
    if not all(words.values()):
        raise SystemExit(f"{code}: a blank word in the deck or the spread")
    by_word = {}
    for number, word in sorted(words.items()):
        by_word.setdefault(word, []).append(number)
    clashes = {word: numbers for word, numbers in by_word.items() if len(numbers) > 1}
    if clashes:
        raise SystemExit(f"{code}: numbers that share a word: {clashes}")
    return forms


def main():
    for code in LISTENING_LANGUAGES:
        forms = build(code)
        path = LANGUAGES / code / FILENAME
        path.write_text(serialize(forms), encoding="utf-8")
        print(f"{code}: wrote {len(forms)} forms to {path.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
