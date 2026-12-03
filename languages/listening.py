"""The numbers the Listening quiz may play: the deck, and recorded forms beyond it.

A drill deck holds 0-100 and a random sample above it, which is plenty to type
words for and thin to listen to. tools/generate_listening_numbers.py commits the
words for a wider spread (languages/<code>/numbers_listening.json: every
three-digit number, round amounts at every magnitude, a scatter of irregular
ones) and tools/generate_audio.py records them. Only Listening reads it: number
drills, worksheets and number challenges keep drawing from the deck alone.

A number here still plays only once its clip is on disk (the app intersects
with the MP3s, as it always has), so a language without the file, or with its
recordings half done, listens on exactly what it has. Nothing here builds a
number word at request time.
"""

import json
from functools import lru_cache
from pathlib import Path

from .config import get_default_number_system, get_language_numbers

_LANGUAGES_DIR = Path(__file__).resolve().parent
LISTENING_FILENAME = "numbers_listening.json"


@lru_cache(maxsize=None)
def _recorded_forms(lang_code):
    """The committed listening forms beyond the deck. Empty if there are none."""
    path = _LANGUAGES_DIR / lang_code / LISTENING_FILENAME
    if not path.is_file():
        return {}
    with path.open(encoding="utf-8") as handle:
        return {int(number): word for number, word in json.load(handle).items()}


def get_listening_numbers(lang_code, system=None):
    """{number: word} for every number a Listening drill in this system may ask.

    The deck, plus the committed listening forms when `system` is the default:
    those were generated in the default system, and a second system (traditional
    Welsh) has no recordings anyway. Where both have a number they agree, since
    the generator script refuses to write a file otherwise. A new dict, so a
    caller can't change the deck or the cached forms.

    Raises ValueError like get_language_numbers().
    """
    numbers = get_language_numbers(lang_code, system)
    if system and system != get_default_number_system(lang_code):
        return dict(numbers)
    return {**_recorded_forms(lang_code), **numbers}
