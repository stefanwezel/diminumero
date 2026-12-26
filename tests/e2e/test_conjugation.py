"""Verb conjugation in a real browser: build a verb list, drill it, share it.

The manage page adds and removes verbs in place through its autocomplete and
popups, the drill checks answers live and offers a pattern hint, and a verb
challenge lets a friend with no account play the creator's verbs.
"""

import re
from datetime import datetime, timedelta, timezone

from playwright.sync_api import expect

from app import app as flask_app
from conjugation_config import person_label
from languages.es.conjugations import pool
from models import ConjugationStat, VerbCard, db

from .conftest import E2E_USER, OTHER_USER
from .helpers import eventually

PRESENT = "indicativo/presente"
FUTURE = "indicativo/futuro"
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
    # A sort chosen on an earlier visit, with nothing to sort yet.
    page.evaluate("localStorage.setItem('diminumero:verb_sort', 'score_asc')")
    page.reload()
    expect(page.locator("#conjugate-empty")).to_be_visible()
    sort = page.locator("#cards-sort-select")
    expect(sort).to_be_hidden()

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
    # The first verb brings the sort, as it was left, without a reload.
    expect(sort).to_be_visible()
    expect(sort).to_have_value("score_asc")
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


def test_the_insights_name_each_tense_and_the_verb_list_sorts(me):
    """What the cards page has, on the verbs page: each tense and pronoun by
    name with its ring, a recap that takes its round from the form, and a
    list that sorts by score and remembers it."""
    now = datetime.now(timezone.utc)
    with flask_app.app_context():
        for age, infinitive, recent in (
            (3, "hablar", "1" * 10),
            (2, "comer", "1" * 2 + "0" * 8),
            (1, "vivir", "1" * 9 + "0"),
        ):
            db.session.add(
                VerbCard(
                    user_sub=E2E_USER["sub"],
                    lang="es",
                    infinitive=infinitive,
                    times_practiced=len(recent),
                    times_correct=recent.count("1"),
                    recent_results=recent,
                    created_at=now - timedelta(days=age),
                )
            )
        for tense, recent in ((PRESENT, "1" * 10), (FUTURE, "0" * 4)):
            db.session.add(
                ConjugationStat(
                    user_sub=E2E_USER["sub"],
                    lang="es",
                    tense_key=tense,
                    person_index=0,
                    times_practiced=len(recent),
                    times_correct=recent.count("1"),
                    recent_results=recent,
                )
            )
        db.session.commit()
    me.login()
    page = me.page
    page.goto("/es/conjugate")

    # Newest first, until sorted by score; the choice sticks.
    names = page.locator("#conjugate-list .conjugate-list-infinitive")
    expect(names).to_have_text(["vivir", "comer", "hablar"])
    page.locator("#cards-sort-select").select_option("score_asc")
    expect(names).to_have_text(["comer", "vivir", "hablar"])
    page.reload()
    expect(page.locator("#cards-sort-select")).to_have_value("score_asc")
    expect(names).to_have_text(["comer", "vivir", "hablar"])

    # The insights list every practised tense, weakest first, though only the
    # present is ticked, and count the others; ticking one changes neither.
    page.locator(".conjugate-stats-summary").click()
    form = page.locator("#conjugate-practice-form")
    tenses = page.locator("#conjugate-scores-tenses .cards-dashboard-toplist-item")
    tense_row = page.locator("#conjugate-matrix [role=row]").nth(1)
    counts = tense_row.locator(".conjugate-matrix-count")
    for _ in range(2):
        expect(tenses.locator(".cards-dashboard-toplist-front")).to_have_text(
            ["Futuro", "Presente"]
        )
        expect(counts).to_have_text(["8", "1", "0"])
        form.locator("input[name=tenses][value='condicional/presente']").check()
    expect(tenses.first.locator(".cards-progress-text")).to_have_text("0%")
    expect(tenses.last.locator(".cards-progress-text")).to_have_text("100%")
    persons = page.locator("#conjugate-scores-persons .cards-dashboard-toplist-front")
    expect(persons).to_have_count(5)
    expect(persons.last).to_have_text("yo")  # the only one practised: 10/14
    form.locator("input[name=include_vosotros]").check()
    expect(persons).to_have_count(6)

    # A recap of the weak tense runs as long as the form says, and after a
    # reveal it moves on with a click when the form says so.
    form.locator("input[name=reveal_mode][value=click]").check()
    form.locator("input[name=count]").fill("3")
    tense_row.locator("[role=cell]").nth(1).get_by_role("button").click()
    expect(page).to_have_url(re.compile(r"/es/conjugate/practice$"))
    expect(page.locator(".progress-info")).to_contain_text("1 / 3")
    expect(page.locator(".conjugate-prompt-tense")).to_contain_text("Future")
    page.get_by_role("button", name="Reveal").click()
    expect(page.locator(".reveal-modal-answer")).to_be_visible()
    expect(page.locator("#revealInput")).to_have_count(0)
    page.locator(".reveal-modal-next").click()
    expect(page.locator(".progress-info")).to_contain_text("2 / 3")


def test_a_tense_never_practised_is_a_press_away(me):
    """Seen without opening the insights, and started on its own with the
    practice form's settings, whatever tense is ticked there."""
    with flask_app.app_context():
        db.session.add(
            VerbCard(
                user_sub=E2E_USER["sub"],
                lang="es",
                infinitive="comer",
                times_practiced=1,
                times_correct=1,
                recent_results="1",
            )
        )
        db.session.add(
            ConjugationStat(
                user_sub=E2E_USER["sub"],
                lang="es",
                tense_key=PRESENT,
                person_index=0,
                times_practiced=1,
                times_correct=1,
                recent_results="1",
            )
        )
        db.session.commit()
    me.login()
    page = me.page
    page.goto("/es/conjugate")
    buttons = page.locator("#conjugate-untried-form button")
    expect(page.locator("#conjugate-matrix")).to_be_hidden()
    expect(buttons).to_have_count(9)
    expect(buttons.first).to_be_visible()
    expect(buttons.first).to_contain_text("Next up")
    expect(buttons.first).to_contain_text("Pretérito indefinido")

    form = page.locator("#conjugate-practice-form")
    form.locator("input[name=difficulty][value=hardcore]").check()
    form.locator("input[name=sampling_mode][value=random]").check()
    form.locator("input[name=include_vosotros]").check()
    form.locator("input[name=count]").fill("6")
    with page.expect_request("**/es/conjugate/practice/start") as started:
        buttons.filter(has_text="Futuro").click()
    assert "sampling_mode=random" in started.value.post_data
    expect(page).to_have_url(re.compile(r"/es/conjugate/practice$"))
    expect(page.locator(".progress-info")).to_contain_text("1 / 6")
    expect(page.locator("#hintBtn")).to_have_count(0)  # hardcore
    # One verb, one tense, six questions: vosotros has to be among them.
    asked = set()
    for done in range(1, 7):
        expect(page.locator(".conjugate-prompt-tense")).to_contain_text("Future")
        asked.add(page.locator(".conjugate-prompt-pronoun").inner_text().strip())
        person = PERSONS[page.locator(".conjugate-prompt-pronoun").inner_text().strip()]
        page.locator("#answerInput").fill(pool.get_verb_forms("comer")[FUTURE][person])
        page.locator("#answerInput").press("Enter")
        if done < 6:
            expect(page.locator(".progress-info")).to_contain_text(f"{done + 1} / 6")
    assert asked == set(PERSONS)
    expect(page).to_have_url(re.compile(r"/es/conjugate/practice/results$"))

    page.goto("/es/conjugate")
    expect(buttons).to_have_count(8)
    expect(buttons.filter(has_text="Futuro")).to_have_count(0)


def test_a_tense_whose_verbs_were_removed_offers_no_recap(me):
    """The script redraws the matrix, so it has to leave the tense out too:
    "can" has no continuous, and the verb it was practised with is gone."""
    missed = {"times_practiced": 1, "recent_results": "0"}
    owner = {"user_sub": E2E_USER["sub"], "lang": "en"}
    with flask_app.app_context():
        db.session.add(VerbCard(infinitive="can", **owner, **missed))
        for tense in ("present-simple", "present-continuous"):
            db.session.add(
                ConjugationStat(tense_key=tense, person_index=0, **owner, **missed)
            )
        db.session.commit()
    me.login()
    page = me.page
    page.goto("/en/conjugate")
    page.locator(".conjugate-stats-summary").click()
    expect(page.locator("#conjugate-scores-tenses li")).to_have_count(2)
    weak = page.locator("#conjugate-matrix .conjugate-matrix-row").nth(1)
    weak = weak.locator(".conjugate-matrix-cell").nth(1)
    expect(weak.locator(".conjugate-matrix-count")).to_have_text("1")
    recap = weak.locator("input[name=tenses]")
    expect(recap).to_have_count(1)
    expect(recap).to_have_value("present-simple")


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
