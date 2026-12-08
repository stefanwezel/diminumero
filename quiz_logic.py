"""Quiz logic for generating questions and validating answers."""

import random
import secrets
import time
from collections import Counter

# Seed random with high-resolution time and secrets
random.seed(secrets.randbits(128) ^ int(time.time() * 1000000))

# Decay factor per order of magnitude for each magnitude level.
# Level 1 reproduces the original 10x decay (mostly small numbers).
# Level 5 gives uniform weighting (all sizes equally likely).
MAGNITUDE_DECAY_FACTORS = {1: 10, 2: 5, 3: 3, 4: 2, 5: 1}


def _get_magnitude_band(num):
    """Return the order-of-magnitude band for a number (0-4)."""
    if num < 100:
        return 0
    elif num < 1000:
        return 1
    elif num < 10000:
        return 2
    elif num < 100000:
        return 3
    else:
        return 4


def spans_multiple_magnitudes(numbers_dict):
    """Whether a deck covers more than one order-of-magnitude band.

    A deck confined to one band (traditional Welsh, which stops around 100)
    gets identical weights at every magnitude level, so the dial that sets them
    has nothing to do and should not be shown.
    """
    return len({_get_magnitude_band(num) for num in numbers_dict}) > 1


def band_balance_weights(numbers, core):
    """{number: multiplier} that keeps each band of `numbers` as often asked as `core`.

    The magnitude dial weighs every number on its own, so a band's share of the
    questions grows with how many numbers it holds. Listening plays the deck
    plus recordings beyond it (every three-digit number, against the deck's
    200), and without this its default level would ask a three-digit number
    nearly every other question instead of one in six. Scaling each number by
    (core numbers in its band / all numbers in its band) gives every band the
    total weight the core alone gives it, at every dial level: more numbers to
    hear, the same mix of sizes. `core` is the part of `numbers` the drill deck
    has. A band with no core numbers keeps its plain weight. Numbers whose
    multiplier is 1 are left out, as get_random_question() reads a missing
    number as 1.
    """
    counts = Counter(_get_magnitude_band(num) for num in numbers)
    core_counts = Counter(_get_magnitude_band(num) for num in core)
    factors = {
        band: core_counts[band] / count
        for band, count in counts.items()
        if core_counts[band] and core_counts[band] != count
    }
    return {
        num: factors[band]
        for num in numbers
        if (band := _get_magnitude_band(num)) in factors
    }


def magnitude_weight(num, magnitude_level):
    """How likely the magnitude dial makes `num`, relative to a number under 100.

    The same formula `get_random_question()` applies, for a caller that draws
    with its own random generator (a friend challenge, whose draw has to be
    reproducible from a seed).
    """
    decay = MAGNITUDE_DECAY_FACTORS.get(magnitude_level, 10)
    return (1 / decay) ** _get_magnitude_band(num) if decay > 0 else 1.0


def get_random_question(
    numbers_dict, exclude_numbers=None, magnitude_level=1, usage_weights=None
):
    """
    Get a random number from the available numbers with weighted probability.
    The magnitude_level parameter (1-5) controls how aggressively larger numbers
    are down-weighted. Level 1 strongly favors small numbers; level 5 is uniform.

    Args:
        numbers_dict: Dictionary mapping numbers to their translations
        exclude_numbers: List of numbers to exclude (already asked in this session)
        magnitude_level: Integer 1-5 controlling large-number frequency
        usage_weights: Optional {number: multiplier} for a deck whose numbers
            are not used equally in the language itself (traditional Welsh
            drills dates hard and museum pieces rarely). Multiplied into the
            magnitude weight; a number the map omits keeps weight 1.0.

    Returns:
        Tuple of (number, correct_answer)
    """
    if exclude_numbers is None:
        exclude_numbers = []

    available_numbers = [
        num for num in numbers_dict.keys() if num not in exclude_numbers
    ]

    # If all numbers have been used, reset
    if not available_numbers:
        available_numbers = list(numbers_dict.keys())

    # Look up decay factor; invalid levels fall back to 10 (same as level 1)
    decay = MAGNITUDE_DECAY_FACTORS.get(magnitude_level, 10)

    # Calculate weights: weight = (1 / decay) ^ band, times how much this deck
    # says the number is worth asking at all.
    weights = []
    for num in available_numbers:
        band = _get_magnitude_band(num)
        weight = (1 / decay) ** band if decay > 0 else 1.0
        if usage_weights:
            weight *= usage_weights.get(num, 1.0)
        weights.append(weight)

    # A usage map that zeroes out everything still has to return a question:
    # fall back to the unweighted draw rather than raising on the learner.
    if sum(weights) <= 0:
        weights = None

    # Re-seed random with fresh entropy for each call
    random.seed(secrets.randbits(128))

    # Use random.choices for weighted selection
    number = random.choices(available_numbers, weights=weights, k=1)[0]
    return number, numbers_dict[number]


def generate_multiple_choice(numbers_dict, correct_number, correct_answer, rng=None):
    """
    Generate 4 multiple choice options with one correct answer.
    Uses secrets module for cryptographically secure randomization.

    Args:
        numbers_dict: Dictionary mapping numbers to their translations
        correct_number: The number being tested
        correct_answer: The correct translation
        rng: Optional seeded `random.Random`. Given one, the distractors and
            their order come from it, so the same seed always produces the
            same options (both players of a friend challenge see one question).
            Omitted, the options are drawn with `secrets` as always.

    Returns:
        List of 4 options (strings) in truly random order
    """
    digit_length = len(str(correct_number))

    # Filter numbers with same digit length (exclude correct number)
    same_magnitude_numbers = [
        (num, answer)
        for num, answer in numbers_dict.items()
        if num != correct_number and len(str(num)) == digit_length
    ]

    # Extract only answers
    wrong_answers = [answer for num, answer in same_magnitude_numbers]

    # A sparse deck may not have three numbers of the same digit length — a
    # deck capped at 100 has exactly one three-digit number — which would leave
    # the question with fewer than four options. Top up from the rest of the
    # deck so the shape of the question never depends on how full the deck is.
    if len(wrong_answers) < 3:
        wrong_answers += [
            answer
            for num, answer in numbers_dict.items()
            if num != correct_number and len(str(num)) != digit_length
        ]

    if rng is not None:
        options = [correct_answer] + rng.sample(
            wrong_answers, min(3, len(wrong_answers))
        )
        rng.shuffle(options)
        return options

    # Use secrets for cryptographically secure random selection
    selected_wrong = []
    wrong_answers_copy = wrong_answers.copy()
    for _ in range(min(3, len(wrong_answers))):
        idx = secrets.randbelow(len(wrong_answers_copy))
        selected_wrong.append(wrong_answers_copy.pop(idx))

    # Combine correct and wrong answers
    all_options = [correct_answer] + selected_wrong

    # Use secrets module for truly random shuffling with extra entropy
    # Add multiple shuffle passes to eliminate any patterns
    for shuffle_round in range(3):  # Multiple shuffle rounds for extra randomness
        for i in range(len(all_options) - 1, 0, -1):
            # Add extra entropy by XOR with time
            entropy = secrets.randbits(32) ^ (int(time.time() * 1000000) % (2**32))
            j = entropy % (i + 1)
            all_options[i], all_options[j] = all_options[j], all_options[i]

    return all_options


def check_answer(user_answer, correct_answer):
    """
    Check if the user's answer is correct.

    Args:
        user_answer: The answer selected by the user
        correct_answer: The correct Spanish translation

    Returns:
        Boolean indicating if answer is correct
    """
    return user_answer == correct_answer


def normalize_text(text):
    """
    Normalize text for comparison by:
    - Converting to lowercase
    - Removing extra spaces
    - Handling German umlauts and ß (ü→ue, ö→oe, ä→ae, ß→ss)
    - Optionally handling accent variations

    Args:
        text: Text to normalize

    Returns:
        Normalized text
    """
    import unicodedata

    # Convert to lowercase
    text = text.lower().strip()

    # Replace German umlauts and ß with ASCII equivalents
    # This allows users to type "fuenf" for "fünf", "oe" for "ö", etc.
    german_replacements = {
        "ü": "ue",
        "ö": "oe",
        "ä": "ae",
        "ß": "ss",
    }
    for umlaut, replacement in german_replacements.items():
        text = text.replace(umlaut, replacement)

    # Replace Turkish dotless-i with ASCII i (not decomposed by NFD)
    text = text.replace("ı", "i")

    # Remove extra spaces between words
    text = " ".join(text.split())

    # Normalize accents (convert to base form)
    text = unicodedata.normalize("NFD", text)
    text = "".join(char for char in text if unicodedata.category(char) != "Mn")

    return text


def validate_partial_answer(user_input, correct_answer, lang_code="es"):
    """
    Validate user input against the correct answer with language-aware strategy.
    Returns detailed validation information for live feedback.

    Args:
        user_input: Current user input
        correct_answer: The correct answer
        lang_code: Language code to determine validation strategy

    Returns:
        Dictionary with validation details:
        {
            'is_complete': bool,
            'is_correct': bool,
            'words': [{'text': str, 'status': 'correct'|'incorrect'|'incomplete'}]
        }
    """
    from languages.config import get_validation_strategy, get_component_decomposer

    # Normalize both inputs
    normalized_input = normalize_text(user_input)
    normalized_correct = normalize_text(correct_answer)

    # Get validation strategy for this language
    strategy = get_validation_strategy(lang_code)

    if strategy == "component_based":
        # Component-based validation (e.g., German compound words)
        decomposer = get_component_decomposer(lang_code)

        if not decomposer:
            # Fallback to word-based if decomposer not available
            strategy = "word_based"
        else:
            # Decompose the correct answer into components
            components = decomposer(correct_answer)

            # Normalize components for matching
            normalized_components = [normalize_text(c) for c in components]

            # Build the full normalized answer by concatenating components
            full_normalized = "".join(normalized_components)

            # Track position in user input and component list
            word_validations = []
            input_pos = 0

            for i, (component, norm_component) in enumerate(
                zip(components, normalized_components)
            ):
                comp_len = len(norm_component)

                if input_pos >= len(normalized_input):
                    # User hasn't typed this component yet
                    break

                # Check if user input matches this component (fully or partially)
                remaining_input = normalized_input[input_pos:]

                if remaining_input.startswith(norm_component):
                    # Component fully matched
                    word_validations.append({"text": component, "status": "correct"})
                    input_pos += comp_len
                elif norm_component.startswith(remaining_input):
                    # Component partially matched (incomplete)
                    # Show what user has typed so far for this component
                    typed_length = len(remaining_input)
                    partial_text = component[:typed_length]  # Preserve original casing
                    word_validations.append(
                        {"text": partial_text, "status": "incomplete"}
                    )
                    input_pos += typed_length
                    break  # Stop here as user is still typing this component
                else:
                    # Check for partial match at start of component
                    match_len = 0
                    for j in range(min(len(remaining_input), comp_len)):
                        if remaining_input[j] == norm_component[j]:
                            match_len = j + 1
                        else:
                            break

                    if match_len > 0:
                        # Partial match - show correct part
                        word_validations.append(
                            {"text": component[:match_len], "status": "correct"}
                        )
                        input_pos += match_len

                        # Then show incorrect part
                        incorrect_len = min(
                            len(remaining_input) - match_len, comp_len - match_len
                        )
                        if incorrect_len > 0:
                            incorrect_text = user_input[
                                len(user_input)
                                - len(remaining_input)
                                + match_len : len(user_input)
                                - len(remaining_input)
                                + match_len
                                + incorrect_len
                            ]
                            word_validations.append(
                                {"text": incorrect_text, "status": "incorrect"}
                            )
                            input_pos += incorrect_len
                    else:
                        # No match at all - mark as incorrect
                        incorrect_text = user_input[
                            len(user_input) - len(remaining_input) :
                        ]
                        word_validations.append(
                            {"text": incorrect_text, "status": "incorrect"}
                        )
                        input_pos = len(normalized_input)
                    break

            # Check if answer is complete and correct
            is_complete = normalized_input == full_normalized
            is_correct = is_complete

            return {
                "is_complete": is_complete,
                "is_correct": is_correct,
                "words": word_validations,
                "expected_word_count": len(components),
                "current_word_count": len(word_validations),
            }

    # Word-based validation (default, e.g., Spanish)
    # Split into words
    input_words = normalized_input.split() if normalized_input else []
    correct_words = normalized_correct.split()

    # Build word-by-word validation
    word_validations = []

    for i, input_word in enumerate(input_words):
        if i < len(correct_words):
            correct_word = correct_words[i]

            if input_word == correct_word:
                # Word is correct
                word_validations.append({"text": input_word, "status": "correct"})
            elif correct_word.startswith(input_word):
                # Word is incomplete but on the right track
                word_validations.append({"text": input_word, "status": "incomplete"})
            else:
                # Word is incorrect
                word_validations.append({"text": input_word, "status": "incorrect"})
        else:
            # Extra word beyond the correct answer
            word_validations.append({"text": input_word, "status": "incorrect"})

    # Check if answer is complete and correct
    is_complete = len(input_words) == len(correct_words) and all(
        w["status"] == "correct" for w in word_validations
    )
    is_correct = normalized_input == normalized_correct

    return {
        "is_complete": is_complete,
        "is_correct": is_correct,
        "words": word_validations,
        "expected_word_count": len(correct_words),
        "current_word_count": len(input_words),
    }


def check_answer_advanced(user_answer, correct_answer):
    """
    Check if the user's typed answer is correct (for advanced mode).
    Uses normalization to handle spacing and accent variations.

    Args:
        user_answer: The answer typed by the user
        correct_answer: The correct Spanish translation

    Returns:
        Boolean indicating if answer is correct
    """
    return normalize_text(user_answer) == normalize_text(correct_answer)
