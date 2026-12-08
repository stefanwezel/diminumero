"""Tests for the Listening overview screen.

Listening used to have no configuration surface at all: the menu tile posted
straight into a drill, so the magnitude dial was whatever the number screen
had last set and a listening round could not be shared. /<lang>/listening is
the listening twin of /<lang>/numbers — same preset-link contract, minus the
mode picker, because the mode here is listening.
"""

import html
import re
from urllib.parse import parse_qs, urlsplit

import app as app_module
import challenge
import pytest
import quiz_logic
from app import app as flask_app
from app import _available_audio_numbers
from config import QUESTIONS_PER_QUIZ
from flask import session
from languages import get_language_numbers, get_languages_with_audio_mode
from languages.listening import get_listening_numbers
from tools import generate_listening_numbers, generate_number_reference


@pytest.fixture
def app():
    """Create application for testing."""
    flask_app.config["TESTING"] = True
    flask_app.config["SECRET_KEY"] = "test-secret-key"
    return flask_app


@pytest.fixture
def client(app):
    """Create test client."""
    return app.test_client()


class TestOverviewPage:
    def test_renders_the_config_screen_not_a_drill(self, client):
        response = client.get("/es/listening")
        assert response.status_code == 200
        data = response.data.decode("utf-8")

        assert "/es/listen/start" in data
        # No question is mounted: the page configures a drill, it isn't one.
        assert "<audio" not in data
        with client.session_transaction() as sess:
            assert "current_number" not in sess

    def test_has_the_magnitude_dial(self, client):
        data = client.get("/es/listening").data.decode("utf-8")
        assert 'id="magnitude-slider"' in data
        assert "magnitude-hidden-input" in data

    def test_share_a_quiz_opens_a_listening_challenge(self, client):
        """Folded by default, as on the number screen, and no link builder."""
        data = client.get("/es/listening").data.decode("utf-8")
        fold = re.search(
            r'<details class="preset-share preset-share-fold share-quiz"[^>]*>', data
        )
        assert fold and not re.search(r"\bopen\b", fold.group(0))
        box = data.split('preset-share-fold share-quiz"')[1].split("</details>")[0]
        href = html.unescape(re.search(r'<a href="([^"]+)"', box).group(1))
        assert urlsplit(href).path == "/challenge"
        assert parse_qs(urlsplit(href).query) == {"lang": ["es"], "kind": ["listening"]}
        assert "preset_link.js" not in data
        assert 'name="range"' not in data

    def test_is_indexable(self, client):
        data = client.get("/es/listening").data.decode("utf-8")
        assert "noindex" not in data

    def test_listed_in_the_sitemap(self, client):
        data = client.get("/sitemap.xml").data.decode("utf-8")
        assert "https://diminumero.com/es/listening" in data
        assert "https://diminumero.com/cy/listening" not in data


class TestAvailability:
    def test_language_without_audio_is_sent_back_to_its_menu(self, client):
        response = client.get("/it/listening")
        assert response.status_code == 302
        assert response.headers["Location"].endswith("/it")

    def test_unknown_language_goes_home(self, client):
        response = client.get("/xx/listening")
        assert response.status_code == 302
        assert response.headers["Location"] == "/"

    def test_menu_tile_opens_the_overview(self, client):
        """The tile used to POST straight into a round."""
        data = client.get("/es").data.decode("utf-8")
        assert 'href="/es/listening"' in data
        assert 'action="/es/listen/start"' not in data

    def test_landing_page_ear_opens_the_overview(self, client):
        """The ear badge on a language card used to POST straight into a round,
        so the drill it started was whatever the last session had configured."""
        data = client.get("/").data.decode("utf-8")
        assert 'href="/es/listening"' in data
        assert 'action="/es/listen/start"' not in data

    def test_quiz_without_a_session_lands_on_the_overview(self, client):
        response = client.get("/es/listen")
        assert response.status_code == 302
        assert response.headers["Location"].endswith("/es/listening")


class TestShippedAudio:
    @pytest.mark.parametrize("lang_code", sorted(get_languages_with_audio_mode()))
    def test_every_listening_number_but_zero_has_a_clip(self, lang_code):
        """Zero stays out of a listening drill only because it has no MP3, and
        tools/generate_audio.py walks a deck that starts at 0. This also catches
        a regenerated deck whose new numbers were never voiced, and a clip left
        without a word (one Listening could never play)."""
        numbers = set(get_listening_numbers(lang_code))
        assert _available_audio_numbers(lang_code) == numbers - {0}

    @pytest.mark.parametrize("lang_code", sorted(get_languages_with_audio_mode()))
    def test_drill_plays_a_clip_in_its_own_language(self, client, lang_code):
        client.post(f"/{lang_code}/listen/start", data={"magnitude_level": "1"})
        html = client.get(f"/{lang_code}/listen").get_data(as_text=True)

        with client.session_transaction() as sess:
            assert f"/static/audio/{lang_code}/{sess['current_number']}.mp3" in html


class TestStartForm:
    def test_start_seeds_a_listening_session(self, client):
        client.post("/es/listen/start", data={"magnitude_level": "3"})
        with client.session_transaction() as sess:
            assert sess["mode"] == "audio"
            assert sess["magnitude_level"] == 3
            assert sess["learn_language"] == "es"

    def test_start_carries_the_range(self, client):
        """Try again after a quiz from a shared link with ?range= posts it."""
        client.post("/es/listen/start", data={"magnitude_level": "1", "range": "1-20"})
        with client.session_transaction() as sess:
            assert sess["number_range"] == [1, 20]

        client.get("/es/listen")
        with client.session_transaction() as sess:
            assert 1 <= sess["current_number"] <= 20

    def test_start_ignores_a_bad_range(self, client):
        client.post("/es/listen/start", data={"range": "nonsense"})
        with client.session_transaction() as sess:
            assert "number_range" not in sess
            assert sess["mode"] == "audio"


class TestSharedLinks:
    """A pasted /es/listening?range=…&magnitude=… lands in the drill itself."""

    def test_params_render_the_drill_in_this_response(self, client):
        response = client.get("/es/listening?magnitude=3")
        assert response.status_code == 200
        data = response.data.decode("utf-8")

        assert "<audio" in data
        assert "/es/listen" in data
        with client.session_transaction() as sess:
            assert sess["mode"] == "audio"
            assert sess["magnitude_level"] == 3
            assert sess["score"] == 0

    def test_range_narrows_the_drill_and_persists(self, client):
        client.get("/es/listening?range=1-20")
        with client.session_transaction() as sess:
            assert sess["number_range"] == [1, 20]
            assert 1 <= sess["current_number"] <= 20

        client.get("/es/listen")
        with client.session_transaction() as sess:
            assert all(1 <= n <= 20 for n in sess["asked_numbers"])

    def test_cold_client_with_no_session_gets_a_question(self, client):
        response = client.get("/es/listening?range=1-100&magnitude=2")
        assert response.status_code == 200
        assert "<audio" in response.data.decode("utf-8")

    def test_range_with_nothing_playable_falls_back_with_a_notice(self, client):
        """Syntactically fine, but no MP3 in it — the student still gets a
        drill rather than a player with nothing to play."""
        assert not [n for n in get_listening_numbers("es") if 2000001 <= n <= 2000100]
        response = client.get("/es/listening?range=2000001-2000100")
        assert response.status_code == 200
        data = response.data.decode("utf-8")

        with client.session_transaction() as sess:
            assert "number_range" not in sess
            assert sess["mode"] == "audio"
        assert "preset-notice" in data

    def test_garbage_magnitude_falls_back_with_a_notice(self, client):
        response = client.get("/es/listening?magnitude=nine")
        assert response.status_code == 200
        with client.session_transaction() as sess:
            assert sess["magnitude_level"] == 1
        assert "preset-notice" in response.data.decode("utf-8")

    def test_mode_alone_does_not_start_anything(self, client):
        """There is no mode to pick here, so `?mode=easy` is not a preset."""
        data = client.get("/es/listening?mode=easy").data.decode("utf-8")
        assert "/es/listen/start" in data
        assert "<audio" not in data

    def test_param_url_is_noindex_and_canonical(self, client):
        data = client.get("/es/listening?magnitude=2").data.decode("utf-8")
        assert '<meta name="robots" content="noindex, nofollow">' in data
        assert (
            '<link rel="canonical" href="https://diminumero.com/es/listening">' in data
        )

    def test_shared_drill_is_not_cacheable(self, client):
        response = client.get("/es/listening?magnitude=2")
        assert "no-store" in response.headers["Cache-Control"]

    def test_login_survives_a_shared_link(self, client):
        with client.session_transaction() as sess:
            sess["user"] = {"sub": "auth0|teacher-1", "name": "Ada"}

        client.get("/es/listening?magnitude=2")
        with client.session_transaction() as sess:
            assert sess["user"]["sub"] == "auth0|teacher-1"


class TestResultsBackToOverview:
    """The ask that started this: "back to overview" must return to the screen
    the round was configured on."""

    def test_listening_round_returns_to_the_listening_overview(self, client):
        client.post("/es/listen/start", data={"magnitude_level": "2"})
        data = client.get("/es/results").data.decode("utf-8")
        assert 'href="/es/listening"' in data
        assert 'href="/es/numbers"' not in data

    def test_number_round_still_returns_to_the_number_screen(self, client):
        client.post("/es/start", data={"mode": "easy"})
        data = client.get("/es/results").data.decode("utf-8")
        assert 'href="/es/numbers"' in data
        assert 'href="/es/listening"' not in data

    def test_try_again_keeps_the_range(self, client):
        client.get("/es/listening?range=1-20")
        data = client.get("/es/results").data.decode("utf-8")
        assert 'name="range" value="1-20"' in data


def _play_listening_round(client, lang="es"):
    """Answer a running listening round correctly; return its numbers, in order."""
    asked = []
    response = None
    for _ in range(QUESTIONS_PER_QUIZ):
        assert client.get(f"/{lang}/listen").status_code == 200
        with client.session_transaction() as sess:
            number = sess["current_number"]
        asked.append(number)
        response = client.post(f"/{lang}/listen", data={"answer": str(number)})
    return asked, response


class TestRecordedBeyondTheDeck:
    """es, de, fr and en are recorded beyond their drill deck: every three-digit
    number, round amounts at every magnitude and a scatter of irregular ones.
    Only Listening plays them, with the deck's mix of sizes."""

    @pytest.mark.parametrize("code", generate_listening_numbers.LISTENING_LANGUAGES)
    def test_committed_file_matches_the_generator(self, code):
        """Also the drift check: build() aborts if a deck and generator disagree."""
        path = generate_listening_numbers.LANGUAGES / code / "numbers_listening.json"
        forms = generate_listening_numbers.build(code)
        assert path.read_text(encoding="utf-8") == (
            generate_listening_numbers.serialize(forms)
        )

    def test_only_the_listed_languages_have_a_file(self):
        """A file costs credits to record; an unlisted one would go stale."""
        have = {
            path.parent.name
            for path in generate_listening_numbers.LANGUAGES.glob(
                "*/numbers_listening.json"
            )
        }
        assert have == set(generate_listening_numbers.LISTENING_LANGUAGES)

    def test_the_spread(self):
        numbers = set(generate_listening_numbers.spread_numbers())
        assert set(range(101, 1000)) <= numbers
        assert {1_500, 25_000, 250_000, 2_500_000, 10_000_000} <= numbers
        # Irregular ones, with every ending.
        assert {n % 10 for n in numbers if 1_000 < n < 10_000 and n % 50} == set(
            range(10)
        )

    def test_a_generator_that_drifted_from_its_deck_aborts(self, monkeypatch):
        deck = dict(generate_number_reference.load_deck("es"))
        deck[42] = "not forty-two"
        monkeypatch.setattr(generate_number_reference, "load_deck", lambda code: deck)
        with pytest.raises(SystemExit, match="no longer reproduces"):
            generate_listening_numbers.build("es")

    def test_two_numbers_that_sound_the_same_abort(self, monkeypatch):
        """A question nobody can answer by ear."""
        deck = {**generate_number_reference.load_deck("es"), 7: "quinientos"}
        monkeypatch.setattr(generate_listening_numbers, "load_deck", lambda code: deck)
        with pytest.raises(SystemExit, match="share a word"):
            generate_listening_numbers.build("es")

    def test_number_drills_keep_their_deck(self):
        assert 500 not in get_language_numbers("es")
        assert get_listening_numbers("es")[500] == "quinientos"
        assert get_listening_numbers("de")[2_500_000] == (
            get_language_numbers("de").get(2_500_000)
            or generate_number_reference.load_generator("de")(2_500_000)
        )

    def test_other_languages_and_systems_listen_on_their_deck(self):
        assert get_listening_numbers("ja") == get_language_numbers("ja")
        assert get_listening_numbers("cy", "traditional") == get_language_numbers(
            "cy", "traditional"
        )

    def test_a_shared_range_only_the_recordings_cover(self, client):
        """The deck has three numbers in 500-520, too few for a drill."""
        deck = get_language_numbers("es")
        assert len([n for n in deck if 500 <= n <= 520]) < 4
        client.get("/es/listening?range=500-520")
        with client.session_transaction() as sess:
            assert sess["number_range"] == [500, 520]
        asked, response = _play_listening_round(client)
        assert response.location.endswith("/es/results")
        assert all(500 <= n <= 520 for n in asked)
        assert [n for n in asked if n not in deck]
        with client.session_transaction() as sess:
            assert sess["score"] == QUESTIONS_PER_QUIZ

    def test_a_friend_hears_the_same_recorded_numbers(self, client, app):
        friend = app.test_client()
        client.get("/es/listening?range=500-520")
        asked, _ = _play_listening_round(client)
        response = client.post("/es/results/challenge", data={"name": "Alex"})
        token = response.location.rsplit("/challenge/", 1)[1].split("/")[0]

        friend.post(f"/challenge/{token}/start", data={"name": "Bea"})
        theirs, response = _play_listening_round(friend)
        assert theirs == asked
        assert [n for n in theirs if n not in get_language_numbers("es")]
        # The last answer goes to the results route, which ends the challenge.
        result = friend.get(response.location).location
        assert result.endswith(f"/challenge/{token}/result")

    @pytest.mark.parametrize("level", range(1, 6))
    def test_every_band_is_asked_as_often_as_from_the_deck_alone(self, level):
        """More numbers to hear, the same mix of sizes, at every dial level."""
        pool = get_listening_numbers("es")
        core = [n for n in pool if n in get_language_numbers("es")]
        weights = quiz_logic.band_balance_weights(pool, core)

        def by_band(numbers, extra):
            totals = [0.0] * 5
            for n in numbers:
                band = quiz_logic._get_magnitude_band(n)
                totals[band] += quiz_logic.magnitude_weight(n, level) * extra.get(
                    n, 1.0
                )
            return totals

        assert by_band(pool, weights) == pytest.approx(by_band(core, {}))
        # Without it, the default level would ask a three-digit number about
        # half the time instead of one in six.
        unbalanced = by_band(pool, {})
        if level == 1:
            assert unbalanced[1] / sum(unbalanced) > 0.4
            assert by_band(core, {})[1] / sum(by_band(core, {})) < 0.2

    def test_a_listening_drill_draws_with_the_balance(self):
        pool = app_module._playable_audio_numbers("es", get_listening_numbers("es"))
        deck = get_language_numbers("es")
        with flask_app.test_request_context():
            session["learn_language"] = "es"
            session["mode"] = "audio"
            assert app_module._session_usage_weights(
                "es", pool
            ) == quiz_logic.band_balance_weights(pool, [n for n in pool if n in deck])
            session["mode"] = "advanced"
            assert app_module._session_usage_weights("es", deck) is None

    def test_a_listening_challenge_draws_with_the_balance(self):
        ch = challenge.Challenge("es", "audio", "abcdefgh")
        with flask_app.test_request_context():
            _, pool = app_module._challenge_deck(ch)
            planned = app_module._challenge_numbers(
                {"token": ch.encode(flask_app.secret_key)}
            )
        deck = get_language_numbers("es")
        weights = quiz_logic.band_balance_weights(pool, [n for n in pool if n in deck])
        assert weights
        assert planned == challenge.draw_numbers(
            pool, "abcdefgh", "audio", weights=weights
        )
