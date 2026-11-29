"""The quiz engine on its own: what only a unit test can see cheaply.

What a learner sees of these functions (four distinct options, word-by-word
feedback, an accented answer typed in ASCII) is covered by the journeys in
test_app.py and tests/e2e. What stays here is what a journey can't pin down:
the draw's statistics, the exact answer-checking rules as a table, and the
browser's copy of normalize_text() agreeing with this one.
"""

import json
import random
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import quiz_logic
from languages import get_language_numbers
from languages.config import AVAILABLE_LANGUAGES

NUMBERS = get_language_numbers("es")


def draws(n, **kwargs):
    numbers = kwargs.pop("numbers", NUMBERS)
    return [quiz_logic.get_random_question(numbers, **kwargs)[0] for _ in range(n)]


class TestDraw:
    def test_a_draw_is_a_deck_entry_and_skips_what_was_asked(self):
        number, answer = quiz_logic.get_random_question(NUMBERS)
        assert NUMBERS[number] == answer
        assert not set(draws(30, exclude_numbers=[1, 2, 3, 4, 5])) & {1, 2, 3, 4, 5}
        # Everything asked already: start again rather than fail.
        number, _ = quiz_logic.get_random_question(
            NUMBERS, exclude_numbers=list(NUMBERS)
        )
        assert number in NUMBERS

    def test_the_magnitude_dial(self):
        low = draws(300, magnitude_level=1)
        assert sum(n < 100 for n in low) > len(low) * 0.5
        assert any(n >= 1000 for n in draws(300, magnitude_level=5))
        # An out-of-range level falls back rather than failing.
        assert all(n in NUMBERS for n in draws(5, magnitude_level=99))
        assert quiz_logic.magnitude_weight(5, 1) == 1.0
        assert quiz_logic.magnitude_weight(500, 1) == pytest.approx(0.1)
        assert quiz_logic.magnitude_weight(5000, 5) == 1.0

    def test_usage_weights(self):
        """Traditional Welsh's: dates keep 1-31 in use, 39 is a museum piece."""
        pair = {1: "uno", 2: "dos"}
        assert set(draws(30, numbers=pair, usage_weights={1: 1.0, 2: 0.0})) == {1}
        # A partial map must not silently mute everything it forgot…
        assert set(draws(60, numbers=pair, usage_weights={1: 1.0})) == {1, 2}
        # …and a bad one costs the weighting, not the drill.
        assert draws(1, numbers=pair, usage_weights={1: 0.0, 2: 0.0})[0] in pair
        assert set(draws(60, numbers=pair)) == {1, 2}


def test_multiple_choice():
    sets = [
        quiz_logic.generate_multiple_choice(NUMBERS, 25, NUMBERS[25]) for _ in range(20)
    ]
    for options in sets:
        assert len(options) == len(set(options)) == 4
        assert NUMBERS[25] in options
        assert set(options) <= set(NUMBERS.values())
    assert len({options.index(NUMBERS[25]) for options in sets}) > 1

    # A seeded generator (a friend challenge) makes the same four, in order.
    seeded = [
        quiz_logic.generate_multiple_choice(
            NUMBERS, 25, NUMBERS[25], rng=random.Random(7)
        )
        for _ in range(2)
    ]
    assert seeded[0] == seeded[1]


@pytest.mark.parametrize(
    "typed, correct, easy, advanced",
    [
        ("cinco", "cinco", True, True),
        ("CINCO", "cinco", False, True),
        ("  cinco  ", "cinco", False, True),
        ("dieciseis", "dieciséis", False, True),
        ("Ciento Once", "ciento once", False, True),
        ("seis", "cinco", False, False),
        ("cien", "mil", False, False),
        ("fuenfundzwanzig", "fünfundzwanzig", False, True),
    ],
)
def test_answer_checking(typed, correct, easy, advanced):
    """Easy mode compares the option exactly; typed answers are normalised."""
    assert quiz_logic.check_answer(typed, correct) is easy
    assert quiz_logic.check_answer_advanced(typed, correct) is advanced


@pytest.mark.parametrize(
    "raw, normalized",
    [
        ("José", "jose"),
        ("veintidós", "veintidos"),
        ("HeLLo", "hello"),
        ("  hello    world  ", "hello world"),
        ("Größe", "groesse"),
        ("ÜBER", "ueber"),
        ("   ", ""),
    ],
)
def test_normalize_text(raw, normalized):
    assert quiz_logic.normalize_text(raw) == normalized


@pytest.mark.parametrize(
    "lang, typed, correct, statuses, complete",
    [
        ("es", "mil", "mil", ["correct"], True),
        ("es", "mil", "mil ciento once", ["correct"], False),
        ("es", "mil ci", "mil ciento once", ["correct", "incomplete"], False),
        ("es", "mil dos", "mil ciento once", ["correct", "incorrect"], False),
        ("es", "", "mil", [], False),
        # German compounds are checked part by part.
        ("de", "drei", "dreiundvierzig", ["correct"], False),
        (
            "de",
            "dreiundvi",
            "dreiundvierzig",
            ["correct", "correct", "incomplete"],
            False,
        ),
        ("de", "dreiundvierzig", "dreiundvierzig", ["correct"] * 3, True),
        (
            "de",
            "dreiundzw",
            "dreiundvierzig",
            ["correct", "correct", "incorrect"],
            False,
        ),
    ],
)
def test_live_feedback(lang, typed, correct, statuses, complete):
    result = quiz_logic.validate_partial_answer(typed, correct, lang)
    assert [w["status"] for w in result["words"]] == statuses
    assert result["is_complete"] is complete
    assert result["is_correct"] is complete


def test_every_ready_deck_is_clean():
    for code, info in AVAILABLE_LANGUAGES.items():
        if not info.get("ready"):
            continue
        deck = get_language_numbers(code)
        assert all(n in deck for n in range(0, 11)), code
        for number, word in deck.items():
            assert isinstance(number, int), (code, number)
            assert word and word == word.strip() and "  " not in word, (code, word)
    assert all(word == word.lower() for word in NUMBERS.values())
    # One canonical string per number: a few words legitimately repeat, most don't.
    assert len(set(NUMBERS.values())) / len(NUMBERS) > 0.95


class TestBrowserNormalizeText:
    """The browser checks answers too, and must agree with the server.

    Five copies of normalize_text() once lived in static/js and had drifted
    apart. There is now one, static/js/normalize_text.js.
    """

    STATIC_JS = Path(__file__).resolve().parent.parent / "static" / "js"
    TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
    SAMPLES = [
        "José",
        "  Dieciséis   y  VEINTIDÓS ",
        "fünfundzwanzig",
        "Größe",
        "ÜBER",
        "kırk iki",
        "İki",
        "quatre-vingt-dix",
        "trentatré",
        "dau ar bymtheg",
        # Devanagari vowel signs are nonspacing marks outside U+0300-U+036F,
        # which is where the old copies stopped looking.
        "शून्य",
        "एक सय",
        "",
    ]

    def test_there_is_one_copy_loaded_before_every_script_that_calls_it(self):
        defining = sorted(
            path.name
            for path in self.STATIC_JS.glob("*.js")
            if re.search(r"function normali[sz]e\w*\s*\(", path.read_text("utf-8"))
        )
        assert defining == ["normalize_text.js"]

        users = {
            path.name
            for path in self.STATIC_JS.glob("*.js")
            if path.name != "normalize_text.js"
            and "normalizeText(" in path.read_text("utf-8")
        }
        assert users
        script = re.compile(r"filename='js/([\w.]+)'")
        for template in self.TEMPLATES.glob("*.html"):
            names = script.findall(template.read_text("utf-8"))
            for index, name in enumerate(names):
                if name in users:
                    assert index and names[index - 1] == "normalize_text.js", (
                        f"{template.name}: {name} without normalize_text.js first"
                    )

    @pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
    def test_agrees_with_the_server(self):
        source = (self.STATIC_JS / "normalize_text.js").read_text("utf-8")
        program = (
            source
            + "\nconst samples = JSON.parse(process.argv[1]);"
            + "\nprocess.stdout.write(JSON.stringify(samples.map(normalizeText)));"
        )
        result = subprocess.run(
            ["node", "-e", program, json.dumps(self.SAMPLES)],
            capture_output=True,
            text=True,
            check=True,
        )
        assert json.loads(result.stdout) == [
            quiz_logic.normalize_text(sample) for sample in self.SAMPLES
        ]
