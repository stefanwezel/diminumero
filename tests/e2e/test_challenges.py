"""Friend challenges between two (or three) separate browsers.

A challenge's whole point is what a second person sees when the first sends
them a link, so these tests use one browser profile per person: their own
cookies, their own localStorage. Nothing is shared between them but the link.
"""

import re

from playwright.sync_api import expect

from languages import get_language_numbers

from .helpers import answer_easy, play_easy, prompt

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
    a.get_by_role("link", name="Challenge friends").click()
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
    expect(a.locator(".challenge-verdict")).to_contain_text("send it to friends")
    expect(a.locator(".challenge-share .preset-share-title")).to_have_text(
        "Share the challenge with friends"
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


# Headless Chromium has no share sheet: this one records what it is given.
FAKE_SHARE_SHEET = """
    navigator.share = function (data) {
        window.sharedWith = data;
        return Promise.resolve();
    };
"""


def make_a_challenge_to_share(page):
    page.goto("/challenge?lang=es")
    page.locator("input[name=kind][value=numbers]").check()
    page.locator("#challenge-share-first").click()
    expect(page).to_have_url(re.compile(r"/challenge/[^/]+/share$"))


def test_the_link_is_sent_with_one_button_share_on_a_phone_copy_elsewhere(people):
    """Two buttons that both send the link (Share and Copy link) left people
    on a phone wondering which to press. A phone gets its share sheet, which
    has a Copy of its own; a computer gets Copy link, even when its browser
    could open a share dialog too."""
    phone = people(
        is_mobile=True, has_touch=True, viewport={"width": 390, "height": 844}
    )
    phone.context.add_init_script(FAKE_SHARE_SHEET)
    phone.context.grant_permissions(["clipboard-read", "clipboard-write"])
    page = phone.page
    make_a_challenge_to_share(page)
    share = page.locator("#challenge-share-native")
    expect(share).to_be_visible()
    expect(share).to_be_focused()
    expect(page.locator("#challenge-share-copy")).to_be_hidden()
    share.click()
    link = page.locator("#challenge-share-url").input_value()
    page.wait_for_function("window.sharedWith !== undefined")
    assert page.evaluate("window.sharedWith.url") == link

    # Closing the sheet does nothing. A sheet that can't open hands over to
    # Copy link, with the keyboard on it: the copy tried on the way may be
    # refused (the tap went to the sheet), so a button to press must be left.
    # (In a function body: an expression that is a function, evaluate calls.)
    page.evaluate(
        "() => { navigator.share = () =>"
        " Promise.reject(new DOMException('', 'AbortError')); }"
    )
    share.click()
    expect(share).to_have_text("Share")
    expect(share).to_be_visible()
    page.evaluate(
        "() => { navigator.share = () =>"
        " Promise.reject(new DOMException('', 'NotAllowedError')); }"
    )
    share.click()
    copy = page.locator("#challenge-share-copy")
    expect(copy).to_be_visible()
    expect(copy).to_be_focused()
    expect(share).to_be_hidden()
    page.evaluate("navigator.clipboard.writeText('')")
    copy.click()
    expect(copy).to_have_text("Copied!")
    assert page.evaluate("navigator.clipboard.readText()") == link

    computer = people()
    computer.context.add_init_script(FAKE_SHARE_SHEET)
    page = computer.page
    make_a_challenge_to_share(page)
    copy = page.locator("#challenge-share-copy")
    expect(copy).to_be_visible()
    expect(copy).to_be_focused()
    expect(page.locator("#challenge-share-native")).to_be_hidden()
    copy.click()
    expect(copy).to_have_text("Copied!")
    assert page.evaluate("window.sharedWith === undefined")
    # A second tap while it says so: the label still comes back, and stays.
    # (Polling alone could catch it between the two taps' timers.)
    copy.click()
    page.wait_for_timeout(1800)
    expect(copy).to_have_text("Copy link")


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
    expect(page.locator("#challenge-share-native")).to_be_hidden()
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


def _play_easy_noting_prompts(page, wrong=()):
    """Answer a whole easy round in Spanish; return its numbers in order."""
    numbers = []
    while "/quiz/easy" in page.url:
        numbers.append(prompt(page))
        answer_easy(page, ES, right=len(numbers) - 1 not in wrong)
    return numbers


def test_a_finished_drill_is_sent_from_its_results_page(people):
    alex, bea = people(), people()

    # Alex plays an ordinary drill, nothing to do with challenges.
    a = alex.page
    a.goto("/es/numbers")
    a.locator("form:has(input[name=mode][value=easy]) button").click()
    expect(a).to_have_url(re.compile(r"/es/quiz/easy$"))
    played = _play_easy_noting_prompts(a, wrong={2})
    expect(a).to_have_url(re.compile(r"/es/results$"))

    # Under Try again, as wide as it, a button that opens a small panel.
    try_again = a.locator(".results-actions .btn-try-again")
    button = a.locator(".results-actions summary.btn-challenge-drill")
    panel = a.locator(".challenge-drill-panel")
    expect(a.locator(".top-controls .btn-challenge")).to_have_count(0)
    expect(button).to_be_visible()
    above, below = try_again.bounding_box(), button.bounding_box()
    assert below["y"] > above["y"] + above["height"] - 1
    assert abs(below["width"] - above["width"]) < 2
    assert abs(below["height"] - above["height"]) < 8
    expect(panel).to_be_hidden()
    button.click()
    expect(panel).to_be_visible()
    expect(panel).to_contain_text("with your 9/10 in")
    button.click()
    expect(panel).to_be_hidden()
    button.click()

    a.locator("#challenge-drill-name").fill("Alex")
    a.get_by_role("button", name="Create challenge").click()
    expect(a).to_have_url(re.compile(r"/challenge/[^/]+/result$"))
    expect(a.locator(".challenge-title")).to_have_text("You scored 9/10")
    expect(a.locator(".challenge-share .preset-share-title")).to_have_text(
        "Share the challenge with friends"
    )
    link = a.locator("#challenge-share-url").input_value()

    # Bea gets the link: Alex's score to beat, and the very same numbers.
    b = bea.page
    b.goto(link)
    expect(b.locator(".challenge-title")).to_contain_text("Alex scored 9/10")
    assert board(b) == [("Alex", "9/10")]
    b.locator("#challenge-name").fill("Bea")
    b.get_by_role("button", name="Accept the challenge").click()
    expect(b).to_have_url(re.compile(r"/es/quiz/easy$"))
    assert _play_easy_noting_prompts(b) == played
    expect(b.locator(".challenge-title")).to_have_text("You scored 10/10")

    a.goto(link)
    assert board(a) == [("Bea", "10/10"), ("Alex", "9/10")]

    # The drill's results page now opens that challenge, not a second one,
    # from a link in the same place and as wide as the button was.
    a.goto("/es/results")
    sent = a.locator(".results-actions a.btn-challenge-drill")
    above, below = try_again.bounding_box(), sent.bounding_box()
    assert below["y"] > above["y"] + above["height"] - 1
    assert abs(below["width"] - above["width"]) < 2
    assert abs(below["height"] - above["height"]) < 8
    learn = a.locator(".results-actions a[href$='/learn']").bounding_box()
    assert learn["y"] > below["y"] + below["height"] - 1
    sent.click()
    expect(a).to_have_url(re.compile(r"/challenge/[^/]+/result$"))
    assert a.locator("#challenge-share-url").input_value() == link


def test_create_challenge_works_again_after_a_press_that_never_arrived(page):
    page.goto("/es/numbers")
    page.locator("form:has(input[name=mode][value=easy]) button").click()
    expect(page).to_have_url(re.compile(r"/es/quiz/easy$"))
    _play_easy_noting_prompts(page)
    expect(page).to_have_url(re.compile(r"/es/results$"))
    page.locator(".results-actions summary.btn-challenge-drill").click()
    create = page.get_by_role("button", name="Create challenge")

    # The first press is stopped on its way (the stop button, a dropped
    # connection): the results page stays, and no pageshow is to come.
    sent = []

    def stop(route):
        sent.append(route.request.url)
        route.abort("aborted")

    page.route("**/es/results/challenge", stop)
    with page.expect_event("requestfailed"):
        create.click()
    expect(page).to_have_url(re.compile(r"/es/results$"))
    # A second tap straight away is still taken for the first one's.
    create.click()
    page.wait_for_timeout(300)
    assert len(sent) == 1

    # A little later the button works again.
    page.unroute("**/es/results/challenge")
    page.wait_for_timeout(3000)
    create.click()
    expect(page).to_have_url(re.compile(r"/challenge/[^/]+/result$"))


def test_share_a_quiz_on_traditional_welsh_makes_a_traditional_challenge(people):
    """The config screen's system goes to the form, which names it, keeps it to
    Welsh, and remembers it, but never over a system the screen asked for."""
    teacher = people()
    page = teacher.page
    page.goto("/cy/numbers?system=traditional")
    page.locator(".share-quiz summary").click()
    page.locator(".share-quiz a").click()
    expect(page).to_have_url(re.compile(r"/challenge\?.*system=traditional"))
    summary = page.locator("#challenge-go-summary")
    expect(page.locator("input[name=system_cy][value=traditional]")).to_be_checked()
    expect(summary).to_contain_text("Ugeiniol")

    # Spanish has one system: no choice, and the summary drops it.
    page.locator("label.challenge-lang:has(input[value=es])").click()
    expect(page.locator("#challenge-system")).to_be_hidden()
    expect(summary).not_to_contain_text("Ugeiniol")
    page.locator("label.challenge-lang:has(input[value=cy])").click()
    expect(page.locator("#challenge-system")).to_be_visible()
    expect(summary).to_contain_text("Ugeiniol")

    page.locator("#challenge-share-first").click()
    expect(page).to_have_url(re.compile(r"/challenge/[^/]+/share$"))
    expect(page.locator(".container")).to_contain_text("Ugeiniol")

    # The browser remembers it, over the system the session drills in…
    fresh = teacher.new_page()
    fresh.goto("/cy?system=decimal")
    fresh.goto("/challenge")
    expect(fresh.locator("input[name=system_cy][value=traditional]")).to_be_checked()
    # …but Share a quiz on decimal Welsh asks for decimal, and gets it.
    fresh.goto("/cy/numbers?system=decimal")
    fresh.locator(".share-quiz summary").click()
    fresh.locator(".share-quiz a").click()
    expect(fresh.locator("input[name=system_cy][value=decimal]")).to_be_checked()
    expect(fresh.locator("#challenge-go-summary")).not_to_contain_text("Ugeiniol")
