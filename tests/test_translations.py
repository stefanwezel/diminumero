"""UI translation coverage.

Nothing guarded this before: the locales were kept at parity by hand, and a
feature that adds keys to `en` and forgets one of the others would only show
up as English text on a German page, months later. So: complete locales must
be complete, the incomplete ones are declared as such in config.py, no locale
may carry a key `en` doesn't have, and no translation may lose a placeholder
(it would crash at format time).
"""

from config import PARTIAL_UI_LANGUAGES, SUPPORTED_UI_LANGUAGES
from translations import TRANSLATIONS

ENGLISH = TRANSLATIONS["en"]
COMPLETE_LOCALES = sorted(SUPPORTED_UI_LANGUAGES - PARTIAL_UI_LANGUAGES)


def test_each_locale_is_complete_or_declared_partial():
    problems = []
    for locale in sorted(SUPPORTED_UI_LANGUAGES):
        keys = set(TRANSLATIONS[locale])
        missing = set(ENGLISH) - keys
        if bool(missing) != (locale in PARTIAL_UI_LANGUAGES):
            problems.append(f"{locale}: missing {sorted(missing)[:10]}, partial?")
        extra = keys - set(ENGLISH)
        if extra:  # a key `en` doesn't have can never be reached
            problems.append(f"{locale}: keys English doesn't have: {sorted(extra)}")
    assert not problems, "\n".join(problems)


def test_translations_keep_their_placeholders():
    problems = []
    for locale in COMPLETE_LOCALES:
        for key, english in ENGLISH.items():
            translated = TRANSLATIONS[locale][key]
            if english.count("{}") != translated.count("{}"):
                problems.append(f"{locale}/{key}: placeholder count differs")
            if "LANGUAGE_NAME_PLACEHOLDER" in english and (
                "LANGUAGE_NAME_PLACEHOLDER" not in translated
            ):
                problems.append(f"{locale}/{key}: dropped LANGUAGE_NAME_PLACEHOLDER")
    assert not problems, "\n".join(problems)


def test_welsh_numeral_systems_keep_their_welsh_names():
    """A learner meeting the traditional system needs the Welsh word for it."""
    for locale in COMPLETE_LOCALES:
        assert TRANSLATIONS[locale]["number_system_name_cy_degol"] == "Degol"
        assert TRANSLATIONS[locale]["number_system_name_cy_ugeiniol"] == "Ugeiniol"


def test_the_range_notes_take_the_values_the_app_passes():
    """app.py formats these with (system, low, high) and (system, count, low, high).

    The placeholder check above only compares each locale with English, so
    English and every locale losing the count together would pass it, and a
    30-number deck would be described as covering its whole range.
    """
    for key, values in [
        ("number_system_partial_range_note", ("Ugeiniol", 21, 99)),
        ("number_system_sparse_note", ("Ugeiniol", 37, 21, 99)),
    ]:
        for locale in COMPLETE_LOCALES:
            text = TRANSLATIONS[locale][key]
            assert text.count("{}") == len(values), f"{locale}/{key}"
            rendered = text.format(*values)
            assert all(str(v) in rendered for v in values), f"{locale}/{key}"
