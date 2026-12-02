"""Site-wide behaviour that lives in the browser: theme, UI language, the
reference pages' self-test, printable worksheets and the verb-import checklist.
"""

import re

from playwright.sync_api import expect

from app import app as flask_app
from languages import get_language_numbers
from models import Card, VerbCard, db

from .conftest import E2E_USER
from .helpers import eventually, prompt


def verbs():
    return [v.infinitive for v in VerbCard.query.order_by(VerbCard.id)]


FR = get_language_numbers("fr")


def test_the_theme_choice_is_applied_before_the_first_paint(page):
    page.goto("/")
    sheet = page.locator("#theme-stylesheet")
    expect(sheet).to_have_attribute("href", re.compile(r"/css/style\.css"))
    page.locator("#themeToggleBtn").click()
    expect(sheet).to_have_attribute("href", re.compile(r"style-classic\.css"))

    # Every later page is written with the chosen stylesheet in its <head>,
    # not switched after it has painted once.
    page.goto("/about")
    head_href = page.evaluate(
        "() => document.getElementById('theme-stylesheet').getAttribute('href')"
    )
    assert "style-classic.css" in head_href
    page.locator("#themeToggleBtn").click()
    page.reload()
    expect(sheet).to_have_attribute("href", re.compile(r"/css/style\.css"))


def test_the_ui_language_follows_the_switcher_and_the_links(page):
    page.goto("/")
    page.locator("#langGlobeBtn").click()
    page.locator(".lang-option", has_text="Deutsch").click()
    expect(page).to_have_url(re.compile(r"\?hl=de$"))
    expect(page.locator("html")).to_have_attribute("lang", "de")

    # A plain link on a German page keeps German, cookies or not.
    page.locator("a[href^='/fr']").first.click()
    expect(page.locator("html")).to_have_attribute("lang", "de")

    # Mid-drill, switching language keeps the question being asked.
    page.goto("/fr/numbers?mode=advanced")
    number = prompt(page)
    page.locator("#langGlobeBtn").click()
    page.locator(".lang-option", has_text="Español").click()
    expect(page.locator("html")).to_have_attribute("lang", "es")
    expect(page).to_have_url(re.compile(r"/fr/quiz/advanced$"))
    assert prompt(page) == number


def test_a_reference_page_tests_you_from_its_own_table(page):
    page.goto("/fr/numbers/1-100")
    quiz = page.locator("[data-ref-quiz]")
    expect(quiz).to_be_visible()  # hidden until the script runs

    def ask():
        return int(quiz.locator("[data-ref-quiz-prompt]").inner_text())

    field = quiz.locator("[data-ref-quiz-input]")
    feedback = quiz.locator("[data-ref-quiz-feedback]")
    first = ask()
    assert (
        page.locator(f".ref-word[data-q='{first}']").first.inner_text().strip()
        == FR[first]
    )
    field.fill(FR[first])
    field.press("Enter")
    expect(feedback).to_have_class(re.compile("is-correct"))
    field.press("Enter")  # Next

    second = ask()
    field.fill("pas du tout")
    field.press("Enter")
    expect(feedback).to_have_class(re.compile("is-wrong"))
    expect(feedback).to_contain_text(FR[second])
    expect(quiz.locator("[data-ref-quiz-score]")).to_contain_text("1")

    # Listening: the prompt is a clip, the answer digits.
    quiz.locator("[data-ref-quiz-mode=listen]").click()
    expect(quiz.locator("[data-ref-quiz-prompt]")).to_have_text("")
    expect(quiz.locator("[data-ref-quiz-replay]")).to_be_visible()


def test_the_thousand_page_looks_numbers_up_and_prints_everything(page):
    page.goto("/fr/numbers/1-1000")
    lookup = page.locator("[data-ref-lookup]")
    lookup.locator("[data-ref-lookup-input]").fill("1.000")
    lookup.locator("[data-ref-lookup-input]").press("Enter")
    expect(lookup.locator("[data-ref-lookup-result] strong")).to_have_text("mille")
    lookup.locator("[data-ref-lookup-input]").fill("1001")
    lookup.locator("[data-ref-lookup-input]").press("Enter")
    expect(lookup.locator("[data-ref-lookup-result] strong")).to_have_count(0)

    closed = page.locator("[data-ref-page] details:not([open])")
    shut = closed.count()
    assert shut > 0
    page.evaluate("() => window.dispatchEvent(new Event('beforeprint'))")
    expect(closed).to_have_count(0)
    page.evaluate("() => window.dispatchEvent(new Event('afterprint'))")
    expect(closed).to_have_count(shut)


def test_a_teacher_prints_a_worksheet_and_can_reprint_it(page):
    page.goto("/fr/numbers")
    # Folded on the practice screen, like the share builder above it.
    page.locator(".preset-share-fold summary", has_text="Printable worksheet").click()
    page.locator("a[href='/fr/worksheet']").click()
    form = page.locator("form.preset-share")
    form.locator("input[name=direction][value=words_to_digits]").check()
    form.locator("#worksheet-count").fill("12")
    form.locator("input[name=min]").fill("1")
    form.locator("input[name=max]").fill("50")
    form.locator("button[type=submit]").click()

    items = page.locator(".ws-items .ws-item-prompt")
    expect(items).to_have_count(12)
    words = items.all_inner_texts()
    by_word = {w: n for n, w in FR.items() if n <= 50}
    assert all(w in by_word for w in words)
    key = page.locator(".ws-key .ws-key-digits").all_inner_texts()
    assert [int(k) for k in key] == [by_word[w] for w in words]

    # The URL is the sheet: opening it again prints the same one.
    sheet_url = page.url
    assert "seed=" in sheet_url
    page.goto(sheet_url)
    assert page.locator(".ws-items .ws-item-prompt").all_inner_texts() == words


def test_verbs_found_on_index_cards_are_imported_only_once_ticked(me):
    me.login()
    with flask_app.app_context():
        for front, back in [
            ("comer", "to eat"),
            ("vivir", "to live"),
            ("casa", "house"),
        ]:
            db.session.add(Card(user_sub=E2E_USER["sub"], front=front, back=back))
        db.session.commit()

    page = me.page
    page.goto("/cards")
    button = page.locator("#cards-verbs-import-all")
    expect(button).to_contain_text("2")
    button.click()
    modal = page.locator("#verb-import-modal")
    expect(modal).to_be_visible()
    rows = modal.locator("#verb-import-list li")
    expect(rows).to_have_count(2)
    modal.locator("#verb-import-list li", has_text="vivir").locator("input").uncheck()
    modal.locator("#verb-import-confirm").click()
    expect(modal).to_be_hidden()
    expect(button).to_contain_text("1")
    eventually(verbs, ["comer"])

    # Escape closes the checklist and adds nothing. The value already matches,
    # so polling it can't see an import; watch for the request instead. Opening
    # the list again asks the server for it, after anything Escape sent.
    posts = []
    page.on(
        "request",
        lambda r: posts.append(r) if r.method == "POST" else None,
    )
    button.click()
    expect(modal).to_be_visible()
    page.keyboard.press("Escape")
    expect(modal).to_be_hidden()
    button.click()
    # Visible again means the new list has arrived: the old rows stay in the
    # hidden modal until it does, and an Escape before that closes nothing.
    expect(modal).to_be_visible()
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text("vivir")
    page.keyboard.press("Escape")
    expect(modal).to_be_hidden()
    assert posts == []
    eventually(verbs, ["comer"])
