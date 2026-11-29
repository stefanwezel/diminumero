"""The number drills through the test client, journey by journey.

Each test walks a path a learner takes (the landing page to a language's
menu, a whole round to its results, a revealed answer retyped) and checks
everything along the way, rather than one assertion per request. The browser
side of the same paths (the scripts) is tests/e2e/test_number_drills.py.
"""

import ast
import re
from pathlib import Path

import pytest

from app import app as flask_app
from config import QUESTIONS_PER_QUIZ
from languages.config import AVAILABLE_LANGUAGES

READY = sorted(code for code, info in AVAILABLE_LANGUAGES.items() if info.get("ready"))


@pytest.fixture
def app():
    flask_app.config["TESTING"] = True
    flask_app.config["SECRET_KEY"] = "test-secret-key"
    return flask_app


@pytest.fixture
def client(app):
    return app.test_client()


def html(response):
    return response.get_data(as_text=True)


def flashes(client):
    with client.session_transaction() as sess:
        return [category for category, _ in sess.get("_flashes", [])]


def test_landing_page_to_a_language_menu(client):
    page = html(client.get("/"))
    with client.session_transaction() as sess:
        assert sess["language"] == "en"
    # Every ready language goes straight to its number practice…
    for code in READY:
        assert f'href="/{code}/numbers"' in page, code
    # …and Spanish, which has all three, lists numbers, listening, verbs.
    corner = page.split('class="card-corner-actions"')[1].split("</div>")[0]
    assert corner.index("/es/numbers") < corner.index("/es/listening")
    assert corner.index("/es/listening") < corner.index("/es/conjugate")
    assert "Spanish, English, Italian and German verb conjugation" in page
    # The conjugation picker is for someone with an account.
    assert "conjugate-lang-modal" not in page
    with client.session_transaction() as sess:
        sess["user"] = {"sub": "auth0|user-1", "name": "Ada"}
    page = html(client.get("/"))
    assert "conjugate-lang-modal" in page
    for code in ("es", "en", "it", "de"):
        assert f"/{code}/conjugate" in page

    menu = html(client.get("/es"))
    for link in ("/es/numbers", "/es/learn", "/es/learn/conjugations"):
        assert link in menu

    # The number-practice page configures a drill; it doesn't start one.
    numbers = html(client.get("/es/numbers"))
    for mode in ("easy", "advanced", "hardcore"):
        assert f'name="mode" value="{mode}"' in numbers
    assert "magnitude-slider" in numbers and "magnitude-hidden-input" in numbers
    with client.session_transaction() as sess:
        assert "current_number" not in sess


@pytest.mark.parametrize(
    "path, says_so",
    [
        ("/klingon", True),
        ("/notalang/numbers", True),
        ("/invalid/learn", False),
        ("/invalid/results", False),
        # A quiz page with no round started.
        ("/es/quiz/easy", False),
        ("/es/quiz/advanced", False),
        ("/es/quiz/hardcore", False),
    ],
)
def test_nowhere_to_be_goes_back_to_the_start(client, path, says_so):
    response = client.get(path)
    assert response.status_code == 302
    assert response.location.endswith("/")
    assert ("error" in flashes(client)) is says_so


def test_start_reads_its_form_defensively(client):
    for level, stored in (("3", 3), (None, 1), ("abc", 1), ("9", 1)):
        data = {"mode": "easy"} | ({"magnitude_level": level} if level else {})
        assert client.post("/es/start", data=data).location.endswith("/es/quiz/easy")
        with client.session_transaction() as sess:
            assert sess["magnitude_level"] == stored
    assert client.post("/es/start", data={"mode": "nope"}).location.endswith("/es")
    assert client.post("/invalid/start", data={"mode": "easy"}).location.endswith("/")


@pytest.mark.parametrize(
    "mode, lang", [("easy", "en"), ("advanced", "es"), ("hardcore", "de")]
)
def test_a_whole_round_to_the_results(client, mode, lang):
    response = client.post(f"/{lang}/start", data={"mode": mode})
    assert response.location.endswith(f"/{lang}/quiz/{mode}")
    with client.session_transaction() as sess:
        assert (sess["mode"], sess["learn_language"]) == (mode, lang)
        assert (sess["score"], sess["total_questions"], sess["asked_numbers"]) == (
            0,
            0,
            [],
        )

    asked = []
    for question in range(QUESTIONS_PER_QUIZ):
        page = html(client.get(f"/{lang}/quiz/{mode}"))
        with client.session_transaction() as sess:
            number, answer = sess["current_number"], sess["correct_answer"]
            options = sess.get("current_options")
        assert f"{question + 1} / {QUESTIONS_PER_QUIZ}" in page
        assert f">{number}<" in page
        if mode == "easy":
            assert len(options) == 4 and answer in options
        # A reload shows the same question (and options), not a new one.
        client.get(f"/{lang}/quiz/{mode}")
        with client.session_transaction() as sess:
            assert sess["current_number"] == number
            assert sess.get("current_options") == options
        asked.append(number)

        right = question % 3 != 0
        reply = answer if right else "zzz"
        if right and mode != "easy":
            reply = f"  {answer.upper()} "  # typed answers are normalised
        response = client.post(f"/{lang}/quiz/{mode}", data={"answer": reply})
        if right and lang == "en":
            # flash_correct adds the "!"; the expression mustn't add another.
            assert "Correct! 🎉" in html(client.get(f"/{lang}/quiz/{mode}"))

    assert len(set(asked)) == QUESTIONS_PER_QUIZ
    assert response.location.endswith(f"/{lang}/results")
    results = html(client.get(f"/{lang}/results"))
    assert '<span class="score-number">6</span>' in results
    assert "60 %" in results


def test_feedback_expressions_leave_the_exclamation_mark_to_the_flash():
    for code, info in AVAILABLE_LANGUAGES.items():
        assert not info["feedback_expression"].endswith("!"), code


def test_a_revealed_answer_must_be_retyped_before_moving_on(client):
    client.post("/es/start", data={"mode": "advanced"})
    client.get("/es/quiz/advanced")
    page = html(
        client.post("/es/quiz/advanced", data={"reveal": "1"}, follow_redirects=True)
    )
    with client.session_transaction() as sess:
        answer = sess["correct_answer"]
        assert sess["current_revealed"] is True
        assert (sess["score"], sess["total_questions"]) == (0, 1)
    assert f'data-correct-answer="{answer}"' in page

    # The server holds the line even without the page's script.
    client.post("/es/quiz/advanced", data={"next": "1", "answer": "zzz"})
    with client.session_transaction() as sess:
        assert sess["current_revealed"] is True and sess["correct_answer"] == answer
    client.post("/es/quiz/advanced", data={"next": "1", "answer": answer})
    with client.session_transaction() as sess:
        assert sess["current_revealed"] is False and "current_number" not in sess
        assert (sess["score"], sess["total_questions"]) == (0, 1)


def test_set_language_switches_and_ignores_the_unknown(client):
    for code in ("de", "en", "invalid"):
        assert client.get(f"/set_language/{code}").status_code == 302
        with client.session_transaction() as sess:
            assert sess["language"] == ("en" if code == "invalid" else code)


def test_learn_pages(client):
    assert client.get("/es/learn").status_code == 200
    assert "-ar" in html(client.get("/es/learn/conjugations"))
    assert "Präteritum" in html(client.get("/de/learn/conjugations"))
    # French has no conjugation materials: back to its menu.
    response = client.get("/fr/learn/conjugations")
    assert response.status_code == 302 and response.location.endswith("/fr")
    # The page is titled in the UI language, about the language taught.
    with client.session_transaction() as sess:
        sess["language"] = "it"
    assert "Impara la coniugazione dei verbi tedeschi" in html(
        client.get("/de/learn/conjugations")
    )


def test_the_info_pages(client):
    imprint = html(client.get("/imprint"))
    assert "Wezel" in imprint and "Tübingen" in imprint
    for path in ("/privacy", "/about"):
        assert client.get(path).status_code == 200


class TestFilesAtTheSiteRoot:
    """Browsers ask for these unprompted, so they must not act like a bad language.

    `/<lang_code>` answers an unknown code with a message and a redirect, and the
    rewritten session cookie can undo a request running alongside it.
    """

    def test_favicon_is_the_real_icon(self, client):
        response = client.get("/favicon.ico")
        assert response.status_code == 200
        assert response.mimetype in ("image/x-icon", "image/vnd.microsoft.icon")
        assert response.data == Path("static/favicon.ico").read_bytes()

    @pytest.mark.parametrize(
        "path, status",
        [
            ("/favicon.ico", 200),
            ("/apple-touch-icon.png", 404),
            ("/apple-touch-icon-precomposed.png", 404),
            ("/browserconfig.xml", 404),
        ],
    )
    def test_leaves_an_existing_session_alone(self, client, path, status):
        client.get("/")
        response = client.get(path)
        assert response.status_code == status
        assert "Set-Cookie" not in response.headers
        assert flashes(client) == []


def test_every_flash_category_has_a_toast_style():
    """A category with no rule renders as bare text over the page."""
    tree = ast.parse(Path("app.py").read_text(encoding="utf-8"))
    categories = {
        node.args[1].value if len(node.args) > 1 else "message"
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "flash"
    }
    assert {"success", "error", "info"} <= categories
    for stylesheet in ("style.css", "style-classic.css"):
        css = Path("static/css", stylesheet).read_text(encoding="utf-8")
        for category in categories:
            assert re.search(rf"\.toast-{category} \{{", css), (stylesheet, category)
