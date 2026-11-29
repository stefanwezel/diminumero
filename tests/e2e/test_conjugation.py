"""Verb conjugation in a real browser: build a verb list, drill it, share it.

The manage page adds and removes verbs in place through its autocomplete and
popups, the drill checks answers live and offers a pattern hint, and a verb
challenge lets a friend with no account play the creator's verbs.
"""

import re

from playwright.sync_api import expect

from app import app as flask_app
from conjugation_config import person_label
from languages.es.conjugations import pool
from models import ConjugationStat, VerbCard, db

from .conftest import E2E_USER, OTHER_USER
from .helpers import eventually

PRESENT = "indicativo/presente"
PERSONS = {person_label("es", i): i for i in range(6)}


def expected(page):
    """The right answer for the prompt on the page (present tense only)."""
    verb = page.locator(".conjugate-prompt-verb").inner_text().strip()
    person = PERSONS[page.locator(".conjugate-prompt-pronoun").inner_text().strip()]
    return pool.get_verb_forms(verb)[PRESENT][person]


def answered(page):
    return int(re.search(r"/\s*(\d+)", page.locator(".score-display").inner_text())[1])


def give(verbs):
    with flask_app.app_context():
        for verb in verbs:
            db.session.add(
                VerbCard(user_sub=E2E_USER["sub"], lang="es", infinitive=verb)
            )
        db.session.commit()


def test_add_verbs_and_drill_them_with_live_feedback(me):
    me.login()
    page = me.page
    page.goto("/es/conjugate")
    expect(page.locator("#conjugate-empty")).to_be_visible()

    # Autocomplete suggests from the pool; arrow keys and Enter pick one.
    field = page.locator("#conjugate-verb-input")
    field.press_sequentially("habl")
    suggestions = page.locator("#conjugate-suggestions .conjugate-suggestion")
    expect(suggestions.first).to_have_text("hablar")
    field.press("ArrowDown")
    field.press("Enter")
    expect(field).to_have_value("hablar")
    page.locator("#conjugate-add-btn").click()
    expect(page.locator("#conjugate-list")).to_contain_text("hablar")
    expect(page.locator("#conjugate-count")).to_have_text("(1)")
    # An owned verb is no longer suggested.
    field.press_sequentially("habl")
    expect(suggestions.filter(has_text=re.compile(r"^hablar$"))).to_have_count(0)
    field.fill("")

    # A verb the pool doesn't know is refused with a popup, not added.
    field.fill("blorpear")
    page.locator("#conjugate-add-btn").click()
    expect(page.locator("#conjugate-popup")).to_be_visible()
    page.locator("#conjugate-popup-close").click()
    expect(page.locator("#conjugate-popup")).to_be_hidden()

    field.fill("vivir")
    page.locator("#conjugate-add-btn").click()
    expect(page.locator("#conjugate-count")).to_have_text("(2)")
    eventually(
        lambda: sorted(v.infinitive for v in VerbCard.query.all()), ["hablar", "vivir"]
    )

    # The practice settings appear once there is something to practise.
    page.reload()
    # Drill the present tense only, four questions.
    form = page.locator("#conjugate-practice-form")
    for box in form.locator("input[name=tenses]").all():
        box.set_checked(box.get_attribute("value") == PRESENT)
    form.locator("input[name=count]").fill("4")
    form.locator("button[type=submit]").first.click()
    expect(page).to_have_url(re.compile(r"/es/conjugate/practice$"))

    # 1: typed right, letter by letter; the drill moves on by itself.
    answer = expected(page)
    page.locator("#answerInput").press_sequentially(answer)
    expect(page.locator("#validationFeedback")).to_have_class(
        re.compile("feedback-complete")
    )
    expect(page.locator(".score-display")).to_contain_text("1 / 1")

    # 2: a wrong letter shows at once.
    answer = expected(page)
    page.locator("#answerInput").press_sequentially(answer[:-1] + "x")
    expect(page.locator("#validationFeedback .word-incorrect")).to_have_count(1)
    page.locator("#answerInput").press("Enter")
    expect(page.locator(".score-display")).to_contain_text("1 / 2")

    # 3: with the hint, a right answer is worth half a point.
    page.locator("#hintBtn").click()
    expect(page.locator("#hintPanel")).to_be_visible()
    page.locator("#answerInput").press_sequentially(expected(page))
    expect(page.locator(".score-display")).to_contain_text("1.5 / 3")

    # 4: revealed, then retyped to finish.
    page.get_by_role("button", name="Reveal").click()
    page.locator("#revealInput").press_sequentially(
        page.locator(".reveal-modal-answer").inner_text()
    )
    expect(page).to_have_url(re.compile(r"/es/conjugate/practice/results$"))

    with flask_app.app_context():
        practised = sum(v.times_practiced for v in VerbCard.query.all())
        stats = ConjugationStat.query.filter_by(lang="es", tense_key=PRESENT).all()
        assert practised == 4
        assert sum(s.times_practiced for s in stats) == 4

    # The insights now rank what to practise.
    page.goto("/es/conjugate")
    page.locator(".conjugate-stats-summary").click()
    expect(page.locator("#conjugate-matrix")).to_be_visible()
    expect(page.locator(".conjugate-stats-overall-sub")).to_contain_text("/4)")

    # Removing a verb works in place too.
    row = page.locator(".conjugate-list-item", has_text="vivir")
    row.locator("button[type=submit]").click()
    expect(row).to_have_count(0)
    expect(page.locator("#conjugate-count")).to_have_text("(1)")


def test_a_verb_challenge_is_played_by_a_friend_without_an_account(people):
    maker, friend, other = people(), people(), people()
    give(["hablar", "comer", "vivir", "ser", "tener"])
    maker.login()
    page = maker.page
    page.goto("/es/conjugate")
    form = page.locator("#conjugate-practice-form")
    for box in form.locator("input[name=tenses]").all():
        box.set_checked(box.get_attribute("value") == PRESENT)
    page.locator(".conjugate-challenge-btn").click()

    # The conjugate page's button lands on the sender's page.
    expect(page).to_have_url(re.compile(r"/challenge/[^/]+/share$"))
    link = page.locator("#challenge-share-url").input_value()
    expect(page.locator(".challenge-page")).to_contain_text("hablar")

    # A friend with no account plays it: no hint in a challenge.
    f = friend.page
    f.goto(link)
    f.locator("#challenge-name").fill("Kim")
    f.get_by_role("button", name="Accept the challenge").click()
    expect(f).to_have_url(re.compile(r"/es/conjugate/practice$"))
    expect(f.locator("#hintBtn")).to_have_count(0)
    while "/conjugate/practice" in f.url and "/results" not in f.url:
        done = answered(f)
        f.locator("#answerInput").press_sequentially(expected(f))
        f.wait_for_function(
            "done => !document.querySelector('.score-display')"
            " || !document.querySelector('.score-display').innerText"
            ".includes('/ ' + done)",
            arg=done,
        )
    expect(f).to_have_url(link + "/result")
    expect(f.locator(".challenge-title")).to_have_text("You scored 10/10")
    # Playing added nothing to anyone's list.
    with flask_app.app_context():
        assert VerbCard.query.filter(VerbCard.user_sub != E2E_USER["sub"]).count() == 0

    # Someone logged in can take the verbs on, all at once.
    other.login(OTHER_USER)
    o = other.page
    o.goto(link)
    o.get_by_role("button", name=re.compile(r"Add all to my verbs \(5\)")).click()
    expect(o).to_have_url(link)
    with flask_app.app_context():
        mine = VerbCard.query.filter_by(user_sub=OTHER_USER["sub"]).all()
        assert sorted(v.infinitive for v in mine) == sorted(
            ["hablar", "comer", "vivir", "ser", "tener"]
        )
