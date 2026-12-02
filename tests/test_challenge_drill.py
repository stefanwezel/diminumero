"""A classic drill sent as a friend challenge from its results page.

Someone finishes an ordinary number drill and presses "Challenge friends",
right under Try again on the results page: the friend gets the same numbers in
the same order, and the drill's score is already on the board as the one to
beat.
"""

import re
import time

import pytest
from itsdangerous import URLSafeSerializer

import app as app_module
import challenge
from app import app as flask_app
from config import QUESTIONS_PER_QUIZ
from languages import get_language_numbers
from models import ChallengeResult

SECRET = "test-secret-key"

QUIZ_PATHS = {
    "easy": "/{lang}/quiz/easy",
    "advanced": "/{lang}/quiz/advanced",
    "hardcore": "/{lang}/quiz/hardcore",
    "audio": "/{lang}/listen",
}


@pytest.fixture
def app():
    flask_app.config["TESTING"] = True
    flask_app.config["SECRET_KEY"] = SECRET
    return flask_app


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def friend(app):
    """A second, independent browser."""
    return app.test_client()


def _start(client, lang="es", mode="advanced"):
    if mode == "audio":
        response = client.post(f"/{lang}/listen/start", data={"magnitude_level": "1"})
    else:
        response = client.post(
            f"/{lang}/start", data={"mode": mode, "magnitude_level": "1"}
        )
    assert response.status_code == 302


def _answer_all(client, wrong=(), skip_at=None, stop_after=None):
    """Answer the running round's questions as they come; return them in order.

    `wrong` are the indices answered wrongly. At `skip_at`, the question is
    first cleared with an empty answer, which shows another in its place.
    `stop_after` answers only that many. Returns the (number, word) of every
    question answered, and the last response.
    """
    answered = []
    response = None
    total = stop_after if stop_after is not None else QUESTIONS_PER_QUIZ
    for i in range(total):
        with client.session_transaction() as sess:
            mode, lang = sess["mode"], sess["learn_language"]
        path = QUIZ_PATHS[mode].format(lang=lang)
        if i == skip_at:
            assert client.get(path).status_code == 200
            client.post(path, data={"answer": ""})
        assert client.get(path).status_code == 200
        with client.session_transaction() as sess:
            number, word = sess["current_number"], sess["correct_answer"]
        answered.append((number, word))
        if mode == "audio":
            answer = "999999999" if i in wrong else str(number)
        else:
            answer = "definitely wrong" if i in wrong else word
        response = client.post(path, data={"answer": answer})
    return answered, response


def _drill(client, lang="es", mode="advanced", **kwargs):
    """Play a whole classic drill; return its answered numbers, in order."""
    _start(client, lang, mode)
    answered, response = _answer_all(client, **kwargs)
    assert response.location.endswith(f"/{lang}/results")
    return [number for number, _ in answered]


def _send(client, lang="es", **form):
    """Press Create challenge on the results page; return the result page's URL."""
    response = client.post(f"/{lang}/results/challenge", data=form)
    assert response.status_code in (302, 303)
    assert re.search(r"/challenge/[^/]+/result$", response.location)
    return response.location


def _token(url):
    return url.rsplit("/challenge/", 1)[1].split("/")[0]


def _decode(url):
    return challenge.Challenge.decode(_token(url), SECRET)


def _link(url):
    return re.sub(r"/result$", "", url)


def _scores(url):
    seed = _decode(url).seed
    with flask_app.app_context():
        rows = ChallengeResult.query.filter_by(seed=seed).order_by(ChallengeResult.id)
        return [(r.name, r.score, r.seconds) for r in rows]


def _actions(html):
    """The results page's buttons: Try again, then Learn and Back."""
    return html.split('class="results-actions"')[1].split('class="feedback-section"')[0]


class TestTheResultsPage:
    def test_a_finished_drill_offers_itself_right_under_try_again(self, client):
        _drill(client, wrong={2, 5})
        html = client.get("/es/results").get_data(as_text=True)
        actions = _actions(html)
        assert "data-challenge-drill" in actions
        assert '<summary class="btn-challenge-drill"' in actions
        assert 'action="/es/results/challenge"' in actions
        assert "with your 8/10 in 0:" in actions
        try_again = actions.index('class="btn-try-again"')
        offer = actions.index("data-challenge-drill")
        learn = actions.index('href="/es/learn"')
        assert try_again < offer < learn
        assert "css/challenge-button.css" in html and "js/challenge.js" in html
        # Not in the top bar: the landing page's pill isn't on this page.
        bar = html.split('class="top-controls"')[1].split('class="container"')[0]
        assert "challenge" not in bar

    @pytest.mark.parametrize("mode", ["easy", "hardcore", "audio"])
    def test_every_mode_offers_it(self, client, mode):
        _drill(client, mode=mode)
        html = client.get("/es/results").get_data(as_text=True)
        assert "data-challenge-drill" in _actions(html)

    def test_a_round_cut_short_has_nothing_to_send(self, client):
        _start(client)
        _answer_all(client, stop_after=4)
        # Exit lands on the results page part-way through.
        html = client.get("/es/results").get_data(as_text=True)
        assert "data-challenge-drill" not in html
        assert "challenge-button.css" not in html and "js/challenge.js" not in html
        response = client.post("/es/results/challenge", data={"name": "Alex"})
        assert response.location.endswith("/es/results")
        with flask_app.app_context():
            assert ChallengeResult.query.count() == 0

    def test_a_friend_challenges_own_round_never_offers_it(self, client):
        response = client.post(
            "/challenge",
            data={"lang": "es", "kind": "numbers", "difficulty": "advanced", "go": "1"},
        )
        assert response.status_code == 302
        _, last = _answer_all(client)
        result = client.get(last.location)
        assert "/challenge/" in result.location
        assert "data-challenge-drill" not in client.get(result.location).get_data(
            as_text=True
        )
        # What the results page would show now: nothing to send.
        html = client.get("/es/results").get_data(as_text=True)
        assert "data-challenge-drill" not in html
        response = client.post("/es/results/challenge")
        assert response.location.endswith("/es/results")

    def test_another_language_is_not_this_round(self, client):
        _drill(client)
        response = client.post("/fr/results/challenge")
        assert "/challenge/" not in response.location


class TestSendingIt:
    def test_the_score_to_beat_is_the_drills(self, client):
        answered = _drill(client, wrong={0, 7})
        with client.session_transaction() as sess:
            seconds = sess["quiz_seconds"]
        url = _send(client, name="Alex", name_offered="1")
        assert _scores(url) == [("Alex", 8, seconds)]
        ch = _decode(url)
        assert (ch.lang, ch.mode, ch.host) == ("es", "advanced", "Alex")
        assert list(ch.numbers) == answered and ch.system == ""

        html = client.get(url).get_data(as_text=True)
        assert "You scored 8/10" in html
        # Its maker is sending it out, and alone on the board.
        assert "Share the challenge with friends" in html
        assert "Now send it to friends and see who wins." in html
        share = re.search(r'id="challenge-share-url"[^>]*value="([^"]+)"', html)
        assert share.group(1).endswith(_link(url))

    def test_the_time_is_the_rounds_not_the_wait_after_it(self, client, monkeypatch):
        _drill(client)
        with client.session_transaction() as sess:
            seconds = sess["quiz_seconds"]
        # Ten minutes looking at the results page.
        later = time.time() + 600
        monkeypatch.setattr(app_module.time, "time", lambda: later)
        html = client.get("/es/results").get_data(as_text=True)
        assert f"in {challenge.format_seconds(seconds)} to beat" in html
        url = _send(client, name="Alex")
        assert _scores(url)[0][2] == seconds

    def test_a_last_answer_sent_twice_keeps_the_rounds_time(self, client, monkeypatch):
        _start(client)
        answered, _ = _answer_all(client)
        with client.session_transaction() as sess:
            seconds = sess["quiz_seconds"]
        later = time.time() + 600
        monkeypatch.setattr(app_module.time, "time", lambda: later)
        client.post("/es/quiz/advanced", data={"answer": answered[-1][1]})
        with client.session_transaction() as sess:
            assert sess["quiz_seconds"] == seconds

    def test_pressing_twice_makes_one_challenge(self, client):
        _drill(client)
        first = _send(client, name="Alex")
        response = client.post("/es/results/challenge", data={"name": "Alex"})
        assert response.location == first
        with flask_app.app_context():
            assert ChallengeResult.query.count() == 1
        # Back on the results page, the button now opens that challenge.
        actions = _actions(client.get("/es/results").get_data(as_text=True))
        assert "data-challenge-drill" not in actions
        link = re.search(r'<a href="([^"]+)" class="btn-challenge-drill"', actions)
        assert link.group(1) == first.removeprefix("http://localhost")
        assert "the link to send, and the scoreboard" in actions
        assert "js/challenge.js" not in client.get("/es/results").get_data(as_text=True)

    def test_its_result_outlives_a_verb_challenge_played_since(self, client):
        """A verb challenge leaves the drill's results page there, button and all."""
        _drill(client)
        sent = _send(client, name="Alex")
        verbs = ("ser", "estar", "tener", "hacer", "poder", "decir", "ir", "ver")
        token = challenge.Challenge(
            "es", "advanced", "abcdefgh", verbs=verbs, tenses=("indicativo/presente",)
        ).encode(SECRET)
        client.post(f"/challenge/{token}/start", data={"name": "Alex"})
        for _ in range(QUESTIONS_PER_QUIZ):
            client.get("/es/conjugate/practice")
            with client.session_transaction() as sess:
                answer = sess["conjugate_practice"]["current"]["correct_answer"]
            client.post("/es/conjugate/practice", data={"answer": answer})
        client.get("/es/conjugate/practice")
        verb_result = client.get("/es/conjugate/practice/results").location
        assert verb_result.endswith(f"/challenge/{token}/result")

        # Back on the drill's results page, its button still opens its result.
        actions = _actions(client.get("/es/results").get_data(as_text=True))
        link = re.search(r'<a href="([^"]+)" class="btn-challenge-drill"', actions)
        assert link.group(1) == sent.removeprefix("http://localhost")
        html = client.get(link.group(1)).get_data(as_text=True)
        assert "You scored 10/10" in html
        assert "Share the challenge with friends" in html
        # And the verb challenge's result is still its player's too.
        assert client.get(verb_result).status_code == 200
        with flask_app.app_context():
            assert ChallengeResult.query.count() == 2

    def test_a_drill_from_before_usage_tokens_has_nothing_to_send(self, client):
        """Without its token, nothing would keep a drill to one challenge."""
        _drill(client)
        with client.session_transaction() as sess:
            del sess["quiz_run"]
        assert "data-challenge-drill" not in client.get("/es/results").get_data(
            as_text=True
        )
        response = client.post("/es/results/challenge", data={"name": "Alex"})
        assert response.location.endswith("/es/results")
        with flask_app.app_context():
            assert ChallengeResult.query.count() == 0

    def test_two_presses_racing_make_one_challenge(self, client):
        # A double click without JS sends both before either response has set
        # the cookie: the second request carries the session as it was.
        _drill(client)
        with client.session_transaction() as sess:
            before = dict(sess)
            assert "player" not in (sess.get("challenge_me") or {})
        first = _send(client, name="Alex")
        with client.session_transaction() as sess:
            sess.clear()
            sess.update(before)
        assert _send(client, name="Alex") == first
        assert len(_scores(first)) == 1
        with flask_app.app_context():
            assert ChallengeResult.query.count() == 1

    def test_the_next_drill_is_a_round_of_its_own(self, client):
        _drill(client)
        first = _send(client, name="Alex")
        _drill(client)
        assert "data-challenge-drill" in client.get("/es/results").get_data(
            as_text=True
        )
        second = _send(client, name="Alex")
        assert _decode(second).seed != _decode(first).seed

    def test_it_is_the_senders_own_so_their_page_goes_to_the_link(self, client):
        _drill(client)
        url = _send(client, name="Alex")
        token = _token(url)
        response = client.get(f"/challenge/{token}/share")
        assert response.location.endswith(f"/challenge/{token}")
        # Opening the link: the invitation, which offers them a rematch.
        html = client.get(f"/challenge/{token}").get_data(as_text=True)
        assert "Alex scored 10/10. Can you beat it?" in html
        assert "Rematch" in html

    def test_a_score_that_cannot_be_stored_still_shows_the_result(
        self, client, monkeypatch
    ):
        _drill(client)

        def broken(*args, **kwargs):
            raise RuntimeError("database down")

        monkeypatch.setattr(app_module, "_record_challenge_score", broken)
        url = _send(client, name="Alex")
        html = client.get(url).get_data(as_text=True)
        assert "Your score couldn&#39;t be saved" in html
        assert "You scored 10/10" in html


class TestTheName:
    def _login(self, client, **user):
        with client.session_transaction() as sess:
            sess["user"] = {"sub": "auth0|player", **user}

    def _field(self, html):
        return re.search(r'<input[^>]*id="challenge-drill-name"[^>]*>', html).group(0)

    def test_the_field_shows_the_name_the_score_goes_under(self, client):
        self._login(client, given_name="Stefan", name="Stefan Wezel")
        _drill(client)
        html = client.get("/es/results").get_data(as_text=True)
        field = self._field(html)
        assert 'value="Stefan"' in field and "data-name-suggested" in field
        assert 'data-login-name="Stefan"' in field
        assert 'name="name_offered"' in html
        url = _send(client, name="Stefan", name_offered="1")
        assert _scores(url)[0][0] == "Stefan"

    def test_emptying_it_sends_the_round_anonymously_and_is_remembered(self, client):
        self._login(client, given_name="Stefan")
        _drill(client)
        url = _send(client, name="", name_offered="1")
        assert _scores(url)[0][0] == "" and _decode(url).host == ""
        with client.session_transaction() as sess:
            assert sess["challenge_me"]["anonymous"] is True
        _drill(client)
        html = client.get("/es/results").get_data(as_text=True)
        assert 'value=""' in self._field(html)

    def test_nobody_logged_in_gets_an_empty_field(self, client):
        _drill(client)
        html = client.get("/es/results").get_data(as_text=True)
        assert 'value=""' in self._field(html)
        assert 'name="name_offered"' not in html

    def test_a_name_given_once_is_offered_next_time(self, client):
        _drill(client)
        _send(client, name="Alex")
        _drill(client)
        html = client.get("/es/results").get_data(as_text=True)
        assert 'value="Alex"' in self._field(html)


class TestTheFriendsRound:
    def _accept(self, friend, url, name="Bea"):
        response = friend.post(f"/challenge/{_token(url)}/start", data={"name": name})
        assert response.status_code == 302

    @pytest.mark.parametrize("mode", ["easy", "advanced", "hardcore", "audio"])
    def test_a_friend_plays_the_same_numbers_in_the_same_order(
        self, client, friend, mode
    ):
        answered = _drill(client, mode=mode, wrong={4})
        url = _send(client, name="Alex")
        self._accept(friend, url)
        asked, last = _answer_all(friend)
        assert [number for number, _ in asked] == answered
        result = friend.get(last.location).location
        assert result.endswith("/result")
        assert sorted(_scores(url))[0][:2] == ("Alex", 9)
        assert ("Bea", 10) in [row[:2] for row in _scores(url)]

    def test_a_question_cleared_without_an_answer_is_not_in_the_round(
        self, client, friend
    ):
        _start(client)
        answered, _ = _answer_all(client, skip_at=3)
        with client.session_transaction() as sess:
            assert len(sess["asked_numbers"]) == QUESTIONS_PER_QUIZ + 1
        url = _send(client, name="Alex")
        assert list(_decode(url).numbers) == [number for number, _ in answered]
        self._accept(friend, url)
        asked, _ = _answer_all(friend)
        assert asked == answered

    def test_a_shared_preset_round_is_one_too(self, client, friend):
        # A teacher's link narrows the drill to 1-20; the challenge doesn't
        # need the range, since it carries the numbers.
        assert client.get("/es/numbers?mode=advanced&range=1-20").status_code == 200
        answered, response = _answer_all(client)
        assert response.location.endswith("/es/results")
        assert all(1 <= number <= 20 for number, _ in answered)
        url = _send(client, name="Teacher")
        self._accept(friend, url)
        asked, _ = _answer_all(friend)
        assert asked == answered

    def test_the_friend_plays_it_as_a_challenge(self, client, friend):
        _drill(client)
        url = _send(client, name="Alex")
        self._accept(friend, url)
        with friend.session_transaction() as sess:
            assert sess["quiz_source"] == "chal"
            # No list of the numbers to come in the player's session.
            assert set(sess["challenge"]) == {"token", "seed", "sender", "name"}
            assert sess["answered_numbers"] == []
        _answer_all(friend)
        with friend.session_transaction() as sess:
            assert sess["answered_numbers"] == []

    def test_easy_options_are_the_same_for_every_friend(self, client, friend, app):
        _drill(client, mode="easy")
        url = _send(client, name="Alex")
        options = []
        for player in (friend, app.test_client()):
            self._accept(player, url)
            path = "/es/quiz/easy"
            player.get(path)
            with player.session_transaction() as sess:
                options.append(sess["current_options"])
        assert options[0] == options[1]


class TestARevealedQuestion:
    """A revealed question is answered once, however the page sends it again."""

    REVEAL_MODES = ["advanced", "hardcore", "audio"]

    def _mount(self, client, mode):
        _start(client, mode=mode)
        path = QUIZ_PATHS[mode].format(lang="es")
        assert client.get(path).status_code == 200
        with client.session_transaction() as sess:
            return path, sess["current_number"], sess["correct_answer"]

    @pytest.mark.parametrize("mode", REVEAL_MODES)
    def test_a_second_reveal_counts_nothing(self, client, mode):
        path, number, _ = self._mount(client, mode)
        # A double tap, or Back and Reveal again.
        client.post(path, data={"reveal": "1"})
        client.post(path, data={"reveal": "1"})
        with client.session_transaction() as sess:
            assert sess["total_questions"] == 1
            assert sess["answered_numbers"] == [number]
            assert sess["current_number"] == number

    @pytest.mark.parametrize("mode", REVEAL_MODES)
    def test_an_answer_from_before_the_reveal_counts_nothing(self, client, mode):
        path, number, word = self._mount(client, mode)
        client.post(path, data={"reveal": "1"})
        # Back to the page before the reveal, and its answer form sent.
        client.post(path, data={"answer": str(number) if mode == "audio" else word})
        with client.session_transaction() as sess:
            assert sess["total_questions"] == 1
            assert sess["score"] == 0
            assert sess["answered_numbers"] == [number]
            assert sess["current_revealed"] is True

    def test_a_reveal_with_no_question_counts_nothing(self, client):
        _start(client)
        client.post("/es/quiz/advanced", data={"reveal": "1"})
        with client.session_transaction() as sess:
            assert sess["total_questions"] == 0
            assert sess["answered_numbers"] == []
            assert not sess.get("current_revealed")

    def test_a_round_of_double_reveals_sends_each_number_once(self, client, friend):
        _start(client)
        path = "/es/quiz/advanced"
        answered = []
        for _ in range(QUESTIONS_PER_QUIZ):
            client.get(path)
            with client.session_transaction() as sess:
                number, word = sess["current_number"], sess["correct_answer"]
            answered.append(number)
            client.post(path, data={"reveal": "1"})
            client.post(path, data={"reveal": "1"})
            response = client.post(path, data={"next": "1", "answer": word})
        assert response.location.endswith("/es/results")
        url = _send(client, name="Alex")
        assert list(_decode(url).numbers) == answered
        friend.post(f"/challenge/{_token(url)}/start", data={"name": "Bea"})
        asked, _ = _answer_all(friend)
        assert [number for number, _ in asked] == answered


class TestWelshTraditional:
    def test_a_traditional_round_is_sent_in_traditional(self, client, friend):
        assert client.get("/cy/numbers?system=traditional").status_code == 200
        answered = _drill(client, lang="cy")
        url = _send(client, lang="cy", name="Alex")
        ch = _decode(url)
        assert ch.system == "traditional" and list(ch.numbers) == answered

        html = friend.get(_link(url)).get_data(as_text=True)
        assert "Ugeiniol" in html
        friend.post(f"/challenge/{_token(url)}/start", data={"name": "Bea"})
        asked, _ = _answer_all(friend)
        traditional = get_language_numbers("cy", "traditional")
        assert asked == [(n, traditional[n]) for n in answered]
        # The friend's own choice of system is never touched.
        with friend.session_transaction() as sess:
            assert sess.get("number_system") == "decimal"

    @pytest.mark.parametrize(
        "switch", ["/cy/numbers?system=decimal", "/cy?system=decimal"]
    )
    def test_a_system_chosen_after_the_round_is_not_the_rounds(self, client, switch):
        # The config screen and the menu's pills choose the next drill's system
        # without ending this one, whose results page Back still reaches.
        assert client.get("/cy/numbers?system=traditional").status_code == 200
        answered = _drill(client, lang="cy")
        assert client.get(switch).status_code == 200
        with client.session_transaction() as sess:
            assert sess["number_system"] == "decimal"
        assert client.get("/cy/results").status_code == 200
        url = _send(client, lang="cy", name="Alex")
        ch = _decode(url)
        assert ch.system == "traditional" and list(ch.numbers) == answered

    def test_a_system_chosen_mid_round_waits_for_the_next(self, client):
        assert client.get("/cy/numbers?system=traditional").status_code == 200
        _start(client, lang="cy")
        first, _ = _answer_all(client, stop_after=3)
        assert client.get("/cy?system=decimal").status_code == 200
        rest, response = _answer_all(client, stop_after=QUESTIONS_PER_QUIZ - 3)
        assert response.location.endswith("/cy/results")
        traditional = get_language_numbers("cy", "traditional")
        assert all(word == traditional[number] for number, word in first + rest)
        assert _decode(_send(client, lang="cy", name="Alex")).system == "traditional"
        # The choice is kept for the drill after it.
        _start(client, lang="cy")
        with client.session_transaction() as sess:
            assert sess["drill_system"] == "decimal"

    def test_a_decimal_round_carries_no_system(self, client):
        _drill(client, lang="cy")
        url = _send(client, lang="cy", name="Alex")
        ch = _decode(url)
        assert ch.system == ""
        payload = URLSafeSerializer(SECRET, salt=challenge.TOKEN_SALT).loads(
            _token(url)
        )
        assert "sy" not in payload

    def test_a_system_that_is_not_ready_is_a_friendly_404(self, client):
        numbers = tuple(range(1, QUESTIONS_PER_QUIZ + 1))
        token = challenge.Challenge(
            "cy", "advanced", "abcdefgh", numbers=numbers, system="vigesimal"
        ).encode(SECRET)
        assert client.get(f"/challenge/{token}").status_code == 404


class TestToken:
    NUMBERS = tuple(range(1, QUESTIONS_PER_QUIZ + 1))

    def _dumps(self, payload):
        return URLSafeSerializer(SECRET, salt=challenge.TOKEN_SALT).dumps(payload)

    def test_numbers_and_system_round_trip(self):
        ch = challenge.Challenge(
            "cy",
            "hardcore",
            "abcdefgh",
            "Alex",
            numbers=self.NUMBERS,
            system="traditional",
        )
        assert challenge.Challenge.decode(ch.encode(SECRET), SECRET) == ch
        listening = challenge.Challenge("es", "audio", "abcdefgh", numbers=self.NUMBERS)
        assert challenge.Challenge.decode(listening.encode(SECRET), SECRET) == listening

    def test_a_derived_seed_is_a_seed_only_the_key_can_make(self):
        seed = challenge.derived_seed(SECRET, "drill:abc")
        ch = challenge.Challenge("es", "advanced", seed, numbers=self.NUMBERS)
        assert challenge.Challenge.decode(ch.encode(SECRET), SECRET) == ch
        assert seed == challenge.derived_seed(SECRET.encode(), "drill:abc")
        assert seed != challenge.derived_seed("another key", "drill:abc")
        assert seed != challenge.derived_seed(SECRET, "drill:abd")
        token = challenge.derived_token(SECRET, "drill-player:abc")
        assert token == challenge.derived_token(SECRET, "drill-player:abc")
        assert len(token) == 16 and token != challenge.derived_token("x", "y")

    def test_a_narrow_range_may_repeat_a_number(self):
        numbers = (1, 2, 3, 1, 2, 3, 1, 2, 3, 1)
        ch = challenge.Challenge("es", "easy", "abcdefgh", numbers=numbers)
        assert challenge.Challenge.decode(ch.encode(SECRET), SECRET).numbers == numbers

    def test_only_the_shape_encode_writes_is_accepted(self):
        base = {"v": 1, "l": "es", "m": "a", "s": "abcdefgh"}
        ten = list(self.NUMBERS)
        for extra in [
            {"n": ten[:-1]},
            {"n": ten + [11]},
            {"n": [True] + ten[1:]},
            {"n": [-1] + ten[1:]},
            {"n": [challenge.NUMBER_MAX + 1] + ten[1:]},
            {"n": ["1"] + ten[1:]},
            {"n": "1,2,3"},
            {"n": ten, "vb": ["hablar"], "t": ["indicativo/presente"]},
            {"sy": "Traditional!"},
            {"sy": 3},
            {"sy": "x" * 40},
        ]:
            assert (
                challenge.Challenge.decode(self._dumps({**base, **extra}), SECRET)
                is None
            )
        # Listening's recordings are per number: no system.
        listening = {**base, "m": "l", "n": ten, "sy": "traditional"}
        assert challenge.Challenge.decode(self._dumps(listening), SECRET) is None

    def test_the_longest_token_fits(self):
        ch = challenge.Challenge(
            "es",
            "hardcore",
            "abcdefgh",
            "ж" * challenge.NAME_MAX,
            numbers=(challenge.NUMBER_MAX,) * QUESTIONS_PER_QUIZ,
            system="a" * 32,
        )
        token = ch.encode(SECRET)
        assert len(token) < challenge.TOKEN_MAX_LENGTH
        assert challenge.Challenge.decode(token, SECRET) == ch


def test_the_privacy_policy_says_a_sent_round_is_stored(client):
    html = client.get("/privacy").get_data(as_text=True)
    assert "or send a round you have just played as one" in html
