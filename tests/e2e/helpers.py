"""What a test needs to play a round the way a learner would."""

import re
import time

from playwright.sync_api import expect

from app import app as flask_app


def eventually(read, expected, timeout=5.0):
    """Poll `read()` (in an app context) until it returns `expected`.

    For the database behind a page that updates itself: the page can show a
    change before the request that stores it has been committed.
    """
    deadline = time.monotonic() + timeout
    while True:
        with flask_app.app_context():
            value = read()
        if value == expected or time.monotonic() > deadline:
            assert value == expected
            return
        time.sleep(0.05)


def hold_flash_messages(page):
    """Stop the page's clock, for this page and every page after it.

    quiz.js removes a flash message 3 s after its page loads, and a slow runner
    can take longer than that to reach the assertion. Everything after this
    must work without a timer: advanced mode's live check and auto-submit, for
    one, never fire, so submit with Enter.
    """
    page.clock.install()
    # A moment ahead of now: pausing in the past isn't allowed.
    page.clock.pause_at(time.time() * 1000 + 1000)


def prompt(page):
    """The number the drill is asking for."""
    return int(page.locator(".number-display").inner_text())


def asked(page):
    """How many questions the page says have been answered."""
    match = re.search(r"/\s*(\d+)\s*$", page.locator(".score-display").inner_text())
    return int(match.group(1))


def answer_easy(page, deck, right=True):
    """Pick the right option (or any wrong one) and wait for the next page."""
    done = asked(page)
    word = deck[prompt(page)]
    options = page.locator(".option-btn")
    texts = [t.strip() for t in options.all_inner_texts()]
    if right:
        options.nth(texts.index(word)).click()
    else:
        options.nth(next(i for i, t in enumerate(texts) if t != word)).click()
    page.wait_for_load_state()
    if "/quiz/" in page.url:
        expect(page.locator(".score-display")).to_contain_text(f"/ {done + 1}")


def play_easy(page, deck, wrong=()):
    """Answer a whole easy round, getting the question numbers in `wrong` wrong.

    Returns once the round has left the quiz page.
    """
    question = 0
    while "/quiz/easy" in page.url:
        answer_easy(page, deck, right=question not in wrong)
        question += 1
    return question
