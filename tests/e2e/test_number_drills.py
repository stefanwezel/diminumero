"""Number drills in a real browser, from the language menu to the results page.

Each test plays the way a learner does: it reads the prompt off the page and
answers from the deck the app serves, so every mode's own script (the easy
mode's keyboard shortcuts, advanced mode's live word feedback and auto-submit,
hardcore's client-side check, listening's numpad, pjax and autoplay, the
reveal-and-retype gate) runs for real.
"""

import re

from playwright.sync_api import expect

from languages import get_language_numbers

from .helpers import answer_easy, hold_flash_messages, prompt

ES = get_language_numbers("es")
DE = get_language_numbers("de")


def test_easy_drill_from_the_landing_page_to_a_perfect_score(page):
    page.goto("/")
    page.locator("a[href='/es/numbers']").first.click()
    expect(page).to_have_url(re.compile(r"/es/numbers$"))
    page.locator("form:has(input[name=mode][value=easy]) button").click()
    expect(page).to_have_url(re.compile(r"/es/quiz/easy$"))

    for question in range(10):
        expect(page.locator(".progress-info")).to_contain_text(f"{question + 1} / 10")
        answer = ES[prompt(page)]
        options = page.locator(".option-btn")
        texts = [t.strip() for t in options.all_inner_texts()]
        assert len(texts) == 4 and len(set(texts)) == 4 and answer in texts
        if question == 0:
            # quiz.js: the keys 1-4 pick an option.
            page.keyboard.press(str(texts.index(answer) + 1))
        else:
            options.nth(texts.index(answer)).click()
        page.wait_for_load_state()

    expect(page).to_have_url(re.compile(r"/es/results$"))
    expect(page.locator(".final-score .score-number")).to_have_text("10")
    expect(page.locator("#perfect-splash")).to_be_visible()


def test_a_wrong_easy_answer_says_what_was_right(page):
    page.goto("/es/numbers")
    page.locator("form:has(input[name=mode][value=easy]) button").click()
    answer = ES[prompt(page)]
    hold_flash_messages(page)
    answer_easy(page, ES, right=False)
    expect(page.locator(".toast").first).to_contain_text(answer)
    expect(page.locator(".score-display")).to_contain_text("0 / 1")


def test_advanced_feedback_goes_word_by_word_and_submits_itself(page):
    page.goto("/es/numbers?mode=advanced&range=31-39")
    number = prompt(page)
    words = ES[number].split()
    assert len(words) == 3  # treinta y uno … treinta y nueve

    field = page.locator("#answerInput")
    expect(field).to_be_focused()
    field.press_sequentially(f"{words[0]} o")
    feedback = page.locator("#validationFeedback")
    expect(feedback).to_have_class(re.compile("feedback-error"))
    expect(feedback.locator(".word-correct")).to_have_text(words[0])
    expect(feedback.locator(".word-incorrect")).to_have_text("o")

    field.fill("")
    field.press_sequentially(f"{words[0]} {words[1]} {words[2][:2]}")
    expect(feedback).to_have_class(re.compile("feedback-progress"))
    expect(feedback.locator(".word-incomplete")).to_have_text(words[2][:2])

    field.press_sequentially(words[2][2:])
    expect(feedback).to_have_class(re.compile("feedback-complete"))
    # quiz_advanced.js submits a complete answer on its own.
    expect(page.locator(".score-display")).to_contain_text("1 / 1")
    expect(page.locator(".progress-info")).to_contain_text("2 / 10")


def test_german_compounds_are_checked_part_by_part(page):
    # 51-59: every answer is a compound with an umlaut (einundfünfzig).
    page.goto("/de/numbers?mode=advanced&range=51-59")
    number = prompt(page)
    answer = DE[number]
    assert "und" in answer and "ü" in answer
    unit_and = answer[: answer.index("und") + 3]

    field = page.locator("#answerInput")
    field.press_sequentially(unit_and)
    feedback = page.locator("#validationFeedback")
    expect(feedback).to_have_class(re.compile("feedback-progress"))
    expect(feedback.locator(".word-incorrect")).to_have_count(0)

    # The live check knows where the compound went wrong, and ASCII for the
    # umlaut is accepted (normalize_text).
    field.press_sequentially("zzz")
    expect(feedback).to_have_class(re.compile("feedback-error"))
    field.fill("")
    field.press_sequentially(answer.replace("ü", "ue"))
    expect(page.locator(".score-display")).to_contain_text("1 / 1")


def test_hardcore_gives_no_hints_and_takes_only_the_whole_answer(page):
    page.goto("/es/numbers?mode=hardcore&range=1-15")
    number = prompt(page)
    field = page.locator("#answerInput")
    field.press_sequentially(ES[number][:-1])
    expect(page.locator("#validationFeedback")).to_have_count(0)
    field.press("Enter")  # an incomplete answer isn't submitted
    expect(page.locator(".progress-info")).to_contain_text("1 / 10")
    expect(field).not_to_have_class(re.compile("input-correct"))

    field.press_sequentially(ES[number][-1])
    expect(page.locator(".score-display")).to_contain_text("1 / 1")


def test_reveal_shows_the_answer_and_its_note_and_insists_on_retyping(page):
    page.goto("/es/numbers?mode=advanced&range=16-29")
    number = prompt(page)
    page.get_by_role("button", name="Reveal").click()

    modal = page.locator(".reveal-modal")
    expect(modal.locator(".reveal-modal-answer")).to_have_text(ES[number])
    # A revealed question counts as asked, and as wrong.
    expect(page.locator(".score-display")).to_contain_text("0 / 1")

    # The 16-29 note is shown beside the answer, behind its lightbulb.
    toggle = modal.locator(".number-notes-toggle")
    expect(toggle).to_have_attribute("aria-expanded", "false")
    toggle.click()
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(modal.locator(".number-notes-panel")).to_contain_text("single words")
    page.keyboard.press("Escape")
    expect(toggle).to_have_attribute("aria-expanded", "false")

    # Next does nothing until the answer has been typed.
    modal.locator(".reveal-modal-next").click()
    expect(page.locator("#revealInput")).to_have_class(re.compile("input-incorrect"))
    expect(modal).to_be_visible()

    page.locator("#revealInput").press_sequentially(ES[number])
    expect(page.locator(".progress-info")).to_contain_text("2 / 10")
    expect(page.locator(".score-display")).to_contain_text("0 / 1")


def test_exit_part_way_ends_on_the_results_page(page):
    page.goto("/es/numbers?mode=easy")
    answer_easy(page, ES)
    page.get_by_role("button", name="Exit").click()
    expect(page).to_have_url(re.compile(r"/es/results\??$"))
    expect(page.locator(".final-score .score-number")).to_have_text("1")


def test_listening_round_plays_each_clip_and_keeps_one_history_entry(page):
    page.goto("/es")
    page.goto("/es/listening")
    page.locator("form[data-listen-pjax] button[type=submit]").click()
    audio = page.locator("#audio-el")
    expect(audio).to_be_attached()
    # quiz_listen.js swapped the quiz in without a page load…
    expect(page).to_have_url(re.compile(r"/es/listen$"))

    def heard():
        src = audio.get_attribute("src")
        return int(re.search(r"/(\d+)\.mp3", src).group(1))

    # …and started the clip itself, with nothing clicked on this page. The
    # script is the only thing that starts a clip: an `autoplay` attribute
    # raced it, and the rewind restarted the number mid-word. It waits for the
    # buffer that `preload` fills.
    assert audio.get_attribute("autoplay") is None
    assert audio.get_attribute("preload") == "auto"
    page.wait_for_function(
        "() => { const a = document.getElementById('audio-el');"
        " return a && (a.currentTime > 0 || !a.paused); }"
    )

    first = heard()
    page.keyboard.type(str(first))
    expect(page.locator("#numpadDisplay")).to_have_text(str(first))
    page.keyboard.press("Backspace")
    expect(page.locator("#numpadDisplay")).to_have_text(str(first)[:-1] or " ")
    page.keyboard.type(str(first)[-1])
    page.keyboard.press("Enter")
    expect(page.locator(".score-display")).to_contain_text("1 / 1")

    # The numpad works as well as the keyboard; Reveal then Next moves on.
    second = heard()
    assert second != first
    page.get_by_role("button", name="Reveal").click()
    expect(page.locator(".reveal-modal-answer")).to_have_text(str(second))
    page.locator(".reveal-modal-next").click()
    expect(page.locator(".progress-info")).to_contain_text("3 / 10")

    third = heard()
    for digit in str(third):
        page.locator(f".numpad-btn[data-digit='{digit}']").click()
    page.locator("#numpadSubmit").click()
    expect(page.locator(".score-display")).to_contain_text("2 / 3")

    # One Back step leaves the whole round, to where it was configured.
    page.go_back()
    expect(page).to_have_url(re.compile(r"/es/listening$"))


def test_a_listening_round_is_counted_though_it_never_loads_a_page(page):
    """quiz_listen.js swaps the drill in, so count.js never sees it load."""
    page.goto("/es/listening?hl=de")
    # count.js is blocked here; stand in for its count().
    page.evaluate(
        "() => { window.counted = [];"
        " window.goatcounter.count = function (v) { window.counted.push("
        "{path: v.path, title: v.title, referrer: v.referrer('https://x/')}); }; }"
    )
    page.locator("form[data-listen-pjax] button[type=submit]").click()
    audio = page.locator("#audio-el")
    expect(audio).to_be_attached()
    expect(page).to_have_url(re.compile(r"/es/listen$"))
    assert page.evaluate("window.counted") == [
        {
            "path": "/es/listen?hl=de",
            "title": "Hör & Tipp - Spanische Zahlen Quiz | diminumero",
            "referrer": "",
        }
    ]

    # The questions after the first stay on its path: nothing more to count.
    number = re.search(r"/(\d+)\.mp3", audio.get_attribute("src")).group(1)
    page.keyboard.type(number)
    page.keyboard.press("Enter")
    expect(page.locator(".score-display")).to_contain_text("1 / 1")
    assert len(page.evaluate("window.counted")) == 1


def test_sharing_a_quiz_is_a_challenge_and_old_links_still_work(people):
    teacher = people()
    page = teacher.page
    page.goto("/es/numbers")
    # Folded by default, like the worksheet box under it.
    share = page.locator(".share-quiz")
    worksheet = page.locator("a[href='/es/worksheet']")
    expect(share.locator("a")).to_be_hidden()
    expect(worksheet).to_be_hidden()
    share.locator("summary").click()
    expect(worksheet).to_be_hidden()

    # Sharing a quiz is a friend challenge, set to this language and to numbers.
    share.get_by_role("link", name="Challenge friends").click()
    expect(page).to_have_url(re.compile(r"/challenge\?(?=.*lang=es)(?=.*kind=numbers)"))
    expect(page.locator("input[name=lang][value=es]")).to_be_checked()
    expect(page.locator("input[name=kind][value=numbers]")).to_be_checked()

    # A link the old share builder made, already pasted into a course page,
    # still drops a student with no cookies straight into that quiz.
    student = people().page
    student.goto("/es/numbers?mode=hardcore&range=5-20&magnitude=3")
    assert 5 <= prompt(student) <= 20
    expect(student.locator("#answerInput")).to_have_attribute(
        "data-correct-answer", ES[prompt(student)]
    )


def test_welsh_learners_choose_the_traditional_system(page):
    traditional = get_language_numbers("cy", "traditional")
    decimal = get_language_numbers("cy")
    # The choice is made on the language menu's tile, and sticks.
    page.goto("/cy")
    page.locator(".menu-tile-system", has_text="Ugeiniol").click()
    expect(page).to_have_url(re.compile(r"/cy\?system=traditional$"))
    expect(page.locator(".menu-tile-system.active")).to_have_text("Ugeiniol")
    page.locator("a.menu-tile-stretch-link").click()
    expect(page.locator(".number-system-option.active")).to_contain_text("Ugeiniol")

    # Start asks in the system chosen there (hardcore shows what it expects).
    page.locator("form:has(input[name=mode][value=hardcore]) button").click()
    expect(page.locator("#answerInput")).to_have_attribute(
        "data-correct-answer", traditional[prompt(page)]
    )

    # A shared link can name the system too, with a range: 11-19, where the
    # two systems never agree.
    page.goto("/cy/numbers?mode=advanced&range=11-19&system=traditional")
    number = prompt(page)
    assert 11 <= number <= 19
    page.locator("#answerInput").press_sequentially(traditional[number])
    expect(page.locator(".score-display")).to_contain_text("1 / 1")

    # Right in the other system is not marked plainly wrong: it says which.
    number = prompt(page)
    hold_flash_messages(page)
    page.locator("#answerInput").fill(decimal[number])
    page.locator("#answerInput").press("Enter")
    expect(page.locator(".score-display")).to_contain_text("1 / 2")
    expect(page.locator(".toast", has_text=traditional[number])).to_have_count(1)
    expect(page.locator(".toast-info")).to_have_count(1)
