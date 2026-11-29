"""Index cards in a real browser: the deck edited in place, practised, shared.

/cards is the most script-heavy page on the site (add, edit and delete
without a reload, sorting, the dashboard fold, the share modal), and the
practice page checks answers live. All of it runs here against the database
the server writes, which the test then reads to see what really happened.
"""

import re

from playwright.sync_api import expect

from app import app as flask_app
from models import Card, VerbCard

from .conftest import E2E_USER, OTHER_USER
from .helpers import eventually


def cards_of(user):
    with flask_app.app_context():
        rows = Card.query.filter_by(user_sub=user["sub"]).order_by(Card.id).all()
        return [(c.front, c.back, c.times_practiced, c.times_correct) for c in rows]


def add_card(page, front, back):
    form = page.locator("#cards-create-form")
    form.locator("input[name=front]").fill(front)
    form.locator("input[name=back]").fill(back)
    form.locator("button[type=submit]").click()


def item(page, front):
    return page.locator(
        ".cards-list-item", has=page.locator(".cards-list-front", has_text=front)
    )


def edit_card(page, front, **sides):
    """Edit a card in place, through its row's Edit link."""
    card_id = item(page, front).get_attribute("data-card-id")
    row = page.locator(f".cards-list-item[data-card-id='{card_id}']")
    row.get_by_role("link", name="Edit").click()
    form = row.locator(".cards-inline-edit-form")
    expect(form.locator("input[name=front]")).to_be_focused()
    for side, value in sides.items():
        form.locator(f"input[name={side}]").fill(value)
    form.locator("button[type=submit]").click()
    expect(form).to_have_count(0)
    return row


def test_build_a_deck_in_place_and_practise_it(me):
    me.login()
    page = me.page
    page.goto("/cards")
    expect(page.locator(".cards-empty")).to_be_visible()

    # The first card reloads into the list view; the rest are added in place.
    add_card(page, "el perro", "the dog")
    expect(item(page, "el perro")).to_be_visible()
    add_card(page, "la casa", "the house")
    expect(item(page, "la casa")).to_be_visible()
    expect(page.locator("#cards-count")).to_have_text("(2)")
    url_before = page.url

    # A duplicate (after normalisation) is refused, and nothing is added.
    add_card(page, "El Perro", "the dog ")
    expect(page.locator(".toast, .cards-create-error").last).to_contain_text("already")
    expect(page.locator("#cards-count")).to_have_text("(2)")

    # A Spanish verb gets a badge and an "Add to conjugation" button.
    add_card(page, "comer", "to eat")
    verb = item(page, "comer")
    expect(verb.locator(".cards-verb-badge")).to_be_visible()
    verb.locator(".cards-verb-add-btn").click()
    expect(verb.locator(".cards-verb-add-btn")).to_have_count(0)
    eventually(lambda: [v.infinitive for v in VerbCard.query.all()], ["comer"])

    # Edit in place.
    house = edit_card(page, "la casa", back="the home")
    expect(house.locator(".cards-list-back")).to_have_text("the home")

    # Delete in place.
    item(page, "el perro").locator(".cards-list-btn-delete").click()
    expect(item(page, "el perro")).to_have_count(0)
    expect(page.locator("#cards-count")).to_have_text("(2)")
    assert page.url == url_before  # all of it without leaving the page

    eventually(
        lambda: cards_of(E2E_USER),
        [("la casa", "the home", 0, 0), ("comer", "to eat", 0, 0)],
    )

    # Practise them: the back is shown, the front is typed.
    page.locator("#cards-practice-form input[name=count]").fill("2")
    page.locator("#cards-practice-form button[type=submit]").click()
    expect(page).to_have_url(re.compile(r"/cards/practice$"))
    fronts = {"the home": "la casa", "to eat": "comer"}
    shown = page.locator(".cards-practice-prompt").inner_text()
    page.locator("#answerInput").press_sequentially(fronts[shown])
    expect(page.locator("#validationFeedback")).to_have_class(
        re.compile("feedback-complete")
    )
    page.wait_for_function(
        "shown => document.querySelector('.cards-practice-prompt')"
        " && document.querySelector('.cards-practice-prompt').innerText !== shown",
        arg=shown,
    )
    # The second one revealed, then typed out to continue.
    second = page.locator(".cards-practice-prompt").inner_text()
    page.get_by_role("button", name="Reveal").click()
    expect(page.locator(".reveal-modal-answer")).to_have_text(fronts[second])
    page.locator("#revealInput").press_sequentially(fronts[second])
    expect(page).to_have_url(re.compile(r"/cards/practice/results$"))
    expect(page.locator(".subtitle")).to_contain_text("1 / 2")

    practised = {front: (n, ok) for front, _, n, ok in cards_of(E2E_USER)}
    assert practised == {fronts[shown]: (1, 1), fronts[second]: (1, 0)}

    # The dashboard sorts the deck into weak and strong, and folds away.
    page.goto("/cards")
    panel = page.locator("#cards-dashboard-panel")
    expect(panel.get_by_role("heading", name="Weak (1)")).to_be_visible()
    expect(panel.get_by_role("heading", name="Strongest (1)")).to_be_visible()
    toggle = page.locator("#cards-dashboard-toggle")
    toggle.click()
    expect(toggle).to_have_attribute("aria-expanded", "false")
    expect(panel).to_be_hidden()

    # Sorting by score puts the card that was missed first, and sticks.
    page.locator("#cards-sort-select").select_option("score_asc")
    expect(page.locator(".cards-list-front").first).to_have_text(fronts[second])
    page.reload()
    expect(page.locator("#cards-sort-select")).to_have_value("score_asc")
    expect(page.locator(".cards-list-front").first).to_have_text(fronts[second])


def test_share_a_deck_and_a_friend_imports_it_without_duplicates(people):
    owner, friend = people(), people()
    owner.login()
    with flask_app.app_context():
        from models import db

        for front, back in [("uno", "one"), ("dos", "two"), ("tres", "three")]:
            db.session.add(Card(user_sub=E2E_USER["sub"], front=front, back=back))
        db.session.add(Card(user_sub=OTHER_USER["sub"], front="dos", back="two"))
        db.session.commit()

    page = owner.page
    page.goto("/cards")
    page.locator("#cards-share-btn").click()
    url_field = page.locator(".cards-share-modal-url")
    expect(url_field).to_be_focused()
    link = url_field.input_value()
    assert "/cards/import/" in link
    page.keyboard.press("Escape")
    expect(page.locator(".cards-share-modal")).to_have_count(0)

    # The owner edits after sharing; the link keeps the deck as it was.
    edited = edit_card(page, "uno", back="1")
    expect(edited.locator(".cards-list-back")).to_have_text("1")

    friend.login(OTHER_USER)
    f = friend.page
    f.goto(link)
    expect(f.locator(".cards-import-page")).to_contain_text("Ada")
    expect(f.locator(".cards-import-page")).to_contain_text("3")
    f.locator("form.cards-import-actions button[type=submit]").click()
    expect(f).to_have_url(re.compile(r"/cards$"))
    expect(f.locator("#cards-count")).to_have_text("(3)")
    assert sorted((a, b) for a, b, *_ in cards_of(OTHER_USER)) == [
        ("dos", "two"),
        ("tres", "three"),
        ("uno", "one"),
    ]
