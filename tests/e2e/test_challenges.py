"""Friend challenges between two (or three) separate browsers.

A challenge's whole point is what a second person sees when the first sends
them a link, so these tests use one browser profile per person: their own
cookies, their own localStorage. Nothing is shared between them but the link.
"""

import re

from playwright.sync_api import expect

from languages import get_language_numbers

from .helpers import play_easy

ES = get_language_numbers("es")
FR = get_language_numbers("fr")


def board(page):
    """The scoreboard as (name, score) rows, best first."""
    rows = page.locator(".challenge-scoreboard tbody tr")
    out = []
    for i in range(rows.count()):
        cells = rows.nth(i).locator("td").all_inner_texts()
        out.append((cells[1].replace(" you", "").strip(), cells[2].strip()))
    return out


def test_play_first_send_the_link_and_see_the_friend_on_the_board(people):
    alex, bea = people(), people()

    # Alex starts from the landing page's button.
    a = alex.page
    a.goto("/")
    a.get_by_role("link", name="Challenge a friend").click()
    expect(a).to_have_url(re.compile(r"/challenge$"))
    a.locator("input[name=lang][value=es]").check()
    a.locator("input[name=kind][value=numbers]").check()
    a.locator("input[name=difficulty][value=easy]").check()
    a.locator("#challenge-name").fill("Alex")
    expect(a.locator("#challenge-go-summary")).to_contain_text("Spanish")
    a.locator("#challenge-go").click()

    expect(a).to_have_url(re.compile(r"/es/quiz/easy$"))
    assert play_easy(a, ES, wrong={3}) == 10
    expect(a).to_have_url(re.compile(r"/challenge/[^/]+/result$"))
    expect(a.locator(".challenge-title")).to_have_text("You scored 9/10")
    expect(a.locator(".challenge-verdict")).to_contain_text("send it to a friend")
    expect(a.locator(".challenge-share .preset-share-title")).to_have_text(
        "Share the challenge with a friend"
    )
    link = a.locator("#challenge-share-url").input_value()
    assert "/result" not in link and "/share" not in link

    # Bea gets the link: an invitation naming Alex's score, nothing to send.
    b = bea.page
    b.goto(link)
    expect(b.locator(".challenge-title")).to_contain_text("Alex")
    assert board(b) == [("Alex", "9/10")]
    expect(b.locator("#challenge-share-url")).to_have_count(0)
    b.locator("#challenge-name").fill("Bea")
    b.get_by_role("button", name="Accept the challenge").click()
    assert play_easy(b, ES) == 10
    expect(b.locator(".challenge-title")).to_have_text("You scored 10/10")
    expect(b.locator(".challenge-verdict")).to_have_text("You're in first place!")
    expect(b.locator(".challenge-share .preset-share-title")).to_have_text(
        "Send your result back"
    )
    assert b.locator("#challenge-share-url").input_value() == link
    expect(b.locator(".challenge-scoreboard tr.is-you")).to_contain_text("Bea")

    # Back at Alex's: the same link now shows both, and offers a rematch.
    a.goto(link)
    assert board(a) == [("Bea", "10/10"), ("Alex", "9/10")]
    expect(a.locator(".challenge-submit")).to_have_text("Rematch")

    # A third person has never played: Accept, not Rematch.
    carla = people().page
    carla.goto(link)
    expect(carla.locator(".challenge-submit")).to_have_text("Accept the challenge")
    assert board(carla) == board(a)

    # The personal pages are Alex's alone; anyone else lands on the link.
    carla.goto(link + "/result")
    expect(carla).to_have_url(link)


def test_the_form_remembers_its_settings_and_share_puts_the_link_first(people):
    maker = people()
    page = maker.page
    page.goto("/challenge?lang=fr")
    expect(page.locator("input[name=lang][value=fr]")).to_be_checked()
    # Nothing remembered yet: Surprise me.
    expect(page.locator("input[name=kind][value=surprise]")).to_be_checked()
    page.locator("input[name=kind][value=numbers]").check()
    page.locator("input[name=difficulty][value=advanced]").check()
    page.locator("#challenge-name").fill("Noor")
    page.locator("#challenge-share-first").click()

    expect(page).to_have_url(re.compile(r"/challenge/[^/]+/share$"))
    expect(page.locator(".challenge-title")).to_have_text("Your challenge is ready")
    # Arrived by Share: the link comes before Start, with the keyboard on Copy.
    share = page.locator(".challenge-share")
    start = page.locator("form.challenge-start")
    assert share.bounding_box()["y"] < start.bounding_box()["y"]
    expect(page.locator("#challenge-share-copy")).to_be_focused()
    link = page.locator("#challenge-share-url").input_value()

    # Reloading it is no longer "just arrived": Start is first again.
    page.reload()
    assert start.bounding_box()["y"] < share.bounding_box()["y"]

    # The browser (not the session) remembers the settings for next time,
    # even in a fresh tab of the same profile.
    fresh = maker.new_page()
    fresh.goto("/challenge")
    expect(fresh.locator("input[name=lang][value=fr]")).to_be_checked()
    expect(fresh.locator("input[name=kind][value=numbers]")).to_be_checked()
    expect(fresh.locator("input[name=difficulty][value=advanced]")).to_be_checked()
    expect(fresh.locator("#challenge-name")).to_have_value("Noor")
    # …but a language asked for in the URL wins over the remembered one.
    fresh.goto("/challenge?lang=es")
    expect(fresh.locator("input[name=lang][value=es]")).to_be_checked()

    # The maker plays from their sender's page and is the board's first row.
    page.locator(".challenge-submit").click()
    expect(page).to_have_url(re.compile(r"/fr/quiz/advanced$"))
    for question in range(10):
        expect(page.locator(".progress-info")).to_contain_text(f"{question + 1} / 10")
        number = int(page.locator(".number-display").inner_text())
        # quiz_advanced.js submits a complete answer on its own; pressing Enter
        # too could post it a second time, against the next question.
        page.locator("#answerInput").fill(FR[number])
    expect(page).to_have_url(link + "/result")
    expect(page.locator(".challenge-title")).to_have_text("You scored 10/10")


def test_a_listening_challenge_autoplays_and_back_returns_to_its_page(people):
    page = people().page
    page.goto("/challenge?lang=es&kind=listening")
    expect(page.locator("input[name=kind][value=listening]")).to_be_checked()
    page.locator("#challenge-share-first").click()
    link = page.locator("#challenge-share-url").input_value()

    friend = people().page
    friend.goto(link)
    friend.locator(".challenge-submit").click()
    # Entered through quiz_listen.js's pjax, so the first clip plays itself.
    expect(friend).to_have_url(re.compile(r"/es/listen$"))
    friend.wait_for_function(
        "() => { const a = document.getElementById('audio-el');"
        " return a && (a.currentTime > 0 || !a.paused); }"
    )
    src = friend.locator("#audio-el").get_attribute("src")
    friend.keyboard.type(re.search(r"/(\d+)\.mp3", src).group(1))
    friend.keyboard.press("Enter")
    expect(friend.locator(".score-display")).to_contain_text("1 / 1")

    friend.go_back()
    expect(friend).to_have_url(link)


def test_surprise_me_starts_a_round_the_server_was_told_about(page):
    page.goto("/challenge?lang=fr")
    expect(page.locator("input[name=kind][value=surprise]")).to_be_checked()
    page.locator("#challenge-go").click()
    # French has recordings, so either round is possible; either way it's a
    # real round of the kind the form picked, with the radio left on Surprise.
    expect(page).to_have_url(re.compile(r"/fr/(quiz/(easy|advanced|hardcore)|listen)$"))
    page.go_back()
    expect(page.locator("input[name=kind][value=surprise]")).to_be_checked()


def test_exit_before_answering_scores_nothing(people):
    page = people().page
    page.goto("/challenge?lang=es&kind=numbers&difficulty=easy")
    page.locator("#challenge-share-first").click()
    link = page.locator("#challenge-share-url").input_value()

    friend = people().page
    friend.goto(link)
    friend.locator(".challenge-submit").click()
    friend.get_by_role("button", name="Exit").click()
    expect(friend).to_have_url(link)
    expect(friend.locator(".challenge-scoreboard")).to_have_count(0)
