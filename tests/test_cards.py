"""Index cards through the test client: the deck, its practice, sharing.

Journeys, each checking a whole path: a deck managed without JavaScript, the
JSON API the page's script calls, a practice round, a revealed card retyped,
the dashboard's recaps, a deck shared and imported. The browser side of the
same paths is tests/e2e/test_cards.py; what stays here is what the browser
can't see: whose cards a request may touch, what the database ends up
holding, and the sampler's behaviour at deck scale.
"""

from datetime import datetime, timedelta, timezone

import pytest

from app import _build_cards_dashboard_stats, _days_since, app as flask_app
from models import Card, DeckShare, db


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv("AUTH0_DOMAIN", "test-tenant.eu.auth0.com")
    monkeypatch.setenv("AUTH0_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("AUTH0_CLIENT_SECRET", "test-client-secret")
    flask_app.config["TESTING"] = True
    flask_app.config["SECRET_KEY"] = "test-secret-key"
    return flask_app


@pytest.fixture
def client(app):
    return app.test_client()


SAMPLE_USER = {"sub": "auth0|user-1", "name": "Ada", "email": "ada@example.com"}
OTHER_USER = {"sub": "auth0|user-2", "name": "Grace", "email": "grace@example.com"}


def login(client, user=SAMPLE_USER):
    with client.session_transaction() as sess:
        sess["user"] = user


def make_card(user_sub, front, back, recent_results=None):
    """A card, optionally with a practice history (lands it in a bucket)."""
    with flask_app.app_context():
        card = Card(user_sub=user_sub, front=front, back=back)
        if recent_results is not None:
            card.recent_results = recent_results
            card.times_practiced = len(recent_results)
            card.times_correct = recent_results.count("1")
        db.session.add(card)
        db.session.commit()
        return card.id


def deck(user=SAMPLE_USER):
    with flask_app.app_context():
        cards = Card.query.filter_by(user_sub=user["sub"]).order_by(Card.id)
        return [(c.front, c.back) for c in cards]


def card(card_id):
    with flask_app.app_context():
        return db.session.get(Card, card_id)


def practice(client):
    with client.session_transaction() as sess:
        return sess.get("card_practice")


def html(response):
    return response.get_data(as_text=True)


def test_a_deck_managed_without_javascript(client):
    """The forms the page falls back to: add, refuse, edit, delete."""
    login(client)
    page = html(client.get("/cards"))
    assert "added any cards" in page
    for absent in ("cards-sort-select", "cards-share-btn", "cards-dashboard-toggle"):
        assert absent not in page

    assert (
        client.post("/cards", data={"front": "silla", "back": "chair"}).status_code
        == 302
    )
    client.post("/cards", data={"front": "", "back": "table"})
    page = html(
        client.post(
            "/cards", data={"front": " Silla ", "back": "Chair"}, follow_redirects=True
        )
    )
    assert "already in your deck" in page
    client.post("/cards", data={"front": "mesa", "back": "table"})
    assert deck() == [("silla", "chair"), ("mesa", "table")]

    with flask_app.app_context():
        mesa, silla = (
            Card.query.filter_by(front=f).one().id for f in ("mesa", "silla")
        )
    # Editing into another card's sides is refused…
    page = html(
        client.post(
            f"/cards/{mesa}/edit",
            data={"front": "silla", "back": "chair"},
            follow_redirects=True,
        )
    )
    assert "Another card already matches" in page
    # …editing a card into (a normalised copy of) itself is not.
    client.post(f"/cards/{mesa}/edit", data={"front": "  Mesa ", "back": "desk"})
    client.post(f"/cards/{silla}/delete")
    assert deck() == [("Mesa", "desk")]

    page = html(client.get("/cards"))
    for control in (
        'id="cards-sort-select"',
        'value="score_asc"',
        "data-created-at=",
        'id="cards-share-btn"',
        'aria-controls="cards-dashboard-panel"',
    ):
        assert control in page


def test_the_json_api_behind_the_page(client):
    login(client)
    created = client.post(
        "/api/cards", json={"front": "silla", "back": "chair"}
    ).get_json()
    assert created["ok"] and created["card"]["front"] == "silla"
    # cards.js stamps the new row with it, so the sorter can place it.
    assert isinstance(created["card"]["id"], int) and created["card"]["created_at"]
    card_id = created["card"]["id"]

    duplicate = client.post(
        "/api/cards", json={"front": "  Silla", "back": "Chair "}
    ).get_json()
    assert duplicate["duplicate"] is True and duplicate["card"]["id"] == card_id
    response = client.post("/api/cards", json={"front": "", "back": "chair"})
    assert response.status_code == 400 and response.get_json()["error"]

    other = client.post(
        "/api/cards", json={"front": "mesa", "back": "table"}
    ).get_json()["card"]["id"]
    updated = client.patch(
        f"/api/cards/{card_id}", json={"front": "silla", "back": "seat"}
    ).get_json()
    assert updated["card"]["back"] == "seat"
    clash = client.patch(
        f"/api/cards/{other}", json={"front": "silla", "back": "seat"}
    ).get_json()
    assert clash["duplicate"] is True and clash["card"]["back"] == "table"
    assert (
        client.patch(
            f"/api/cards/{other}", json={"front": "mesa", "back": ""}
        ).status_code
        == 400
    )

    assert client.delete(f"/api/cards/{other}").get_json() == {"ok": True}
    assert deck() == [("silla", "seat")]
    # An edit is not practice (updated_at's onupdate would have said so).
    assert card(card_id).last_practiced_at is None


@pytest.mark.parametrize(
    "method, path",
    [
        ("post", "/cards/{id}/edit"),
        ("post", "/cards/{id}/delete"),
        ("patch", "/api/cards/{id}"),
        ("delete", "/api/cards/{id}"),
    ],
)
def test_nobody_touches_another_users_card(client, method, path):
    theirs = make_card(OTHER_USER["sub"], "secret", "hidden")
    url = path.format(id=theirs)
    data = {"front": "hacked", "back": "hacked"}
    kwargs = {"json": data} if path.startswith("/api") else {"data": data}

    response = getattr(client, method)(url, **kwargs)
    assert response.status_code == 302 and response.location.endswith("/login")
    login(client)
    assert getattr(client, method)(url, **kwargs).status_code == 404
    assert deck(OTHER_USER) == [("secret", "hidden")]
    # And their cards appear nowhere of ours: the list, practice, a share.
    make_card(SAMPLE_USER["sub"], "mine", "MINE")
    assert "secret" not in html(client.get("/cards"))
    client.post("/cards/practice/start", data={"direction": "front_to_back"})
    client.get("/cards/practice")
    assert card(practice(client)["current_card_id"]).front == "mine"
    client.post("/api/cards/share")
    with flask_app.app_context():
        assert [c["front"] for c in DeckShare.query.one().cards] == ["mine"]


def answer_current(client, wrong=False, **extra):
    state = practice(client)
    current = card(state["current_card_id"])
    right = current.back if state["current_prompt_side"] == "front" else current.front
    client.post("/cards/practice", data={"answer": "nope" if wrong else right, **extra})
    return current.id


def test_a_practice_round_scores_each_card(client):
    login(client)
    assert client.post("/cards/practice/start", data={}).location.endswith("/cards")
    ids = [make_card(SAMPLE_USER["sub"], f"front{i}", f"back{i}") for i in range(5)]
    client.post(
        "/cards/practice/start", data={"direction": "front_to_back", "count": "3"}
    )
    assert practice(client)["count"] == 3

    asked = []
    for question in range(3):
        assert client.get("/cards/practice").status_code == 200
        asked.append(answer_current(client, wrong=question == 1))
    assert client.get("/cards/practice").location.endswith("/cards/practice/results")
    assert "2 / 3" in html(client.get("/cards/practice/results"))

    assert len(set(asked)) == 3 and set(asked) <= set(ids)
    right, wrong, third = (card(i) for i in asked)
    assert (right.times_practiced, right.times_correct, right.recent_results) == (
        1,
        1,
        "1",
    )
    assert (wrong.times_practiced, wrong.times_correct, wrong.recent_results) == (
        1,
        0,
        "0",
    )
    assert (third.times_practiced, third.times_correct, third.recent_results) == (
        1,
        1,
        "1",
    )
    assert right.last_practiced_at is not None
    assert _days_since(right.last_practiced_at) < 0.01


def test_practice_settings_are_read_defensively(client):
    make_card(SAMPLE_USER["sub"], "mesa", "table")
    login(client)
    for form, expected in [
        (
            {},
            {
                "count": 10,
                "sampling_mode": "prioritized",
                "difficulty": "advanced",
                "reveal_mode": "type",
            },
        ),
        (
            {"count": "999", "sampling_mode": "nonsense", "difficulty": "nope"},
            {"count": 100, "sampling_mode": "prioritized", "difficulty": "advanced"},
        ),
        (
            {"count": "0", "sampling_mode": "random", "difficulty": "hardcore"},
            {"count": 1, "sampling_mode": "random", "difficulty": "hardcore"},
        ),
    ]:
        client.post(
            "/cards/practice/start", data={"direction": "front_to_back", **form}
        )
        assert {k: practice(client)[k] for k in expected} == expected

    # Hardcore checks in the browser, so the page carries the answer; and the
    # live-feedback API, which would leak it word by word, is closed.
    page = html(client.get("/cards/practice"))
    assert (
        'data-difficulty="hardcore"' in page and 'data-correct-answer="table"' in page
    )
    assert client.post("/api/cards/validate", json={"input": "tab"}).status_code == 400
    client.post("/cards/practice/start", data={"direction": "front_to_back"})
    page = html(client.get("/cards/practice"))
    assert 'data-difficulty="advanced"' in page and "data-correct-answer" not in page


def test_live_feedback_needs_a_round_and_follows_the_best_sibling(client):
    """Two cards can share a prompt ("sometimes" → a veces / algunas veces)."""
    login(client)
    assert client.post("/api/cards/validate", json={"input": "x"}).status_code == 400
    make_card(SAMPLE_USER["sub"], "sometimes", "a veces")
    make_card(SAMPLE_USER["sub"], "Sometimes", "algunas veces")
    client.post("/cards/practice/start", data={"direction": "front_to_back"})
    client.get("/cards/practice")
    for typed in ("a ve", "algun"):
        words = client.post("/api/cards/validate", json={"input": typed}).get_json()[
            "words"
        ]
        assert all(w["status"] in ("correct", "incomplete") for w in words), typed


@pytest.mark.parametrize(
    "direction, cards, typed, right",
    [
        (
            "front_to_back",
            [("sometimes", "a veces"), ("sometimes", "algunas veces")],
            "algunas veces",
            True,
        ),
        (
            "front_to_back",
            [("Sometimes", "a veces"), ("sometimes", "algunas veces")],
            "Algunas Veces",
            True,
        ),
        ("back_to_front", [("morning", "day"), ("noon", "day")], "noon", True),
        (
            "front_to_back",
            [("sometimes", "a veces"), ("sometimes", "algunas veces")],
            "nunca",
            False,
        ),
        ("front_to_back", [("mesa", "table")], "chair", False),
    ],
)
def test_a_siblings_answer_counts_for_the_card_asked(
    client, direction, cards, typed, right
):
    asked, *siblings = (make_card(SAMPLE_USER["sub"], f, b) for f, b in cards)
    login(client)
    client.post("/cards/practice/start", data={"direction": direction})
    client.get("/cards/practice")
    with client.session_transaction() as sess:
        state = dict(sess["card_practice"])
        state.update(
            current_card_id=asked,
            current_revealed=False,
            current_prompt_side="front" if direction == "front_to_back" else "back",
        )
        sess["card_practice"] = state
    client.post("/cards/practice", data={"answer": typed})
    assert card(asked).recent_results == ("1" if right else "0")
    assert all(card(s).times_practiced == 0 for s in siblings)


def test_reveal_then_next_in_click_mode(client):
    make_card(SAMPLE_USER["sub"], "mesa", "tablecloth-distinct-answer")
    login(client)
    client.post(
        "/cards/practice/start",
        data={"direction": "front_to_back", "reveal_mode": "click"},
    )
    client.get("/cards/practice")
    pinned = practice(client)["current_card_id"]
    client.post("/cards/practice", data={"reveal": "1"})
    state = practice(client)
    # Counted as an attempt (and a wrong one), with the card still on screen.
    assert (state["current_revealed"], state["current_card_id"]) == (True, pinned)
    assert (state["total"], state["score"]) == (1, 0) and pinned not in state[
        "asked_ids"
    ]
    assert (card(pinned).times_practiced, card(pinned).recent_results) == (1, "0")

    page = html(client.get("/cards/practice"))
    assert "tablecloth-distinct-answer" in page and 'name="next"' in page
    assert 'id="answerInput"' not in page and 'name="reveal"' not in page
    client.post("/cards/practice", data={"next": "1"})
    state = practice(client)
    assert state["current_revealed"] is False and pinned in state["asked_ids"]
    assert "0 / 1" in html(client.get("/cards/practice/results"))


def test_reveal_in_type_mode_waits_for_the_answer_once(client):
    make_card(SAMPLE_USER["sub"], "mesa", "table")
    login(client)
    client.post("/cards/practice/start", data={"direction": "front_to_back"})
    client.get("/cards/practice")
    pinned = practice(client)["current_card_id"]
    client.post("/cards/practice", data={"reveal": "1"})
    page = html(client.get("/cards/practice"))
    assert 'id="revealInput"' in page and "cards_practice_reveal.js" in page

    # Next blank or wrong, or the retyped answer without Next (a script's
    # form.submit() drops the button): none advances or counts twice.
    for data in ({"next": "1"}, {"next": "1", "answer": "wrong"}, {"answer": "table"}):
        client.post("/cards/practice", data=data)
        state = practice(client)
        assert (state["current_revealed"], state["current_card_id"]) == (
            True,
            pinned,
        ), data
        assert (state["total"], state["score"]) == (1, 0), data
    client.post("/cards/practice", data={"next": "1", "answer": "table"})
    state = practice(client)
    assert state["current_revealed"] is False and state["current_card_id"] is None
    assert (state["total"], state["score"]) == (1, 0) and pinned in state["asked_ids"]


def test_the_score_is_a_rolling_window_of_ten(client):
    card_id = make_card(SAMPLE_USER["sub"], "mesa", "table")
    assert card(card_id).score is None and card(card_id).to_dict()["score"] is None
    login(client)

    def one_round(wrong=False):
        # A round asks a card once, so each attempt is a round of its own.
        client.post("/cards/practice/start", data={"direction": "front_to_back"})
        client.get("/cards/practice")
        answer_current(client, wrong=wrong)
        # A deck smaller than the round ends the round early.
        assert client.get("/cards/practice").location.endswith("/results")
        client.get("/cards/practice/results")

    one_round()
    one_round(wrong=True)
    assert card(card_id).recent_results == "10"
    assert card(card_id).score == pytest.approx(0.5)
    # Ten right in a row: back to 100%, however it went before; the lifetime
    # counts keep counting past the window.
    for _ in range(10):
        one_round()
    practised = card(card_id)
    assert practised.recent_results == "1" * 10
    assert practised.to_dict() | {"id": 0, "created_at": 0} == {
        "id": 0,
        "front": "mesa",
        "back": "table",
        "created_at": 0,
        "times_practiced": 12,
        "times_correct": 11,
        "score": 1.0,
    }


def test_the_dashboard_sorts_the_deck_into_recaps(client):
    login(client)
    make_card(SAMPLE_USER["sub"], "mesa", "table")
    page = html(client.get("/cards"))
    assert (
        "cards-dashboard-empty-hint" in page and "cards-dashboard-toplists" not in page
    )
    panel = page[page.index('id="cards-dashboard-panel"') :]
    assert " hidden" not in panel[: panel.index(">")]  # open by default

    make_card(SAMPLE_USER["sub"], "noche", "night", "0000000000")  # weak
    make_card(SAMPLE_USER["sub"], "<b>x</b>", "tag", "0000000000")  # weak
    make_card(SAMPLE_USER["sub"], "examen", "exam", "1111100000")  # needs work (50%)
    make_card(SAMPLE_USER["sub"], "libro", "book", "1111111111")  # strong
    page = html(client.get("/cards"))
    assert "&lt;b&gt;x&lt;/b&gt;" in page and "<b>x</b>" not in page
    weak = page.split("cards-dashboard-toplist-weak", 1)[1].split("</ul>", 1)[0]
    assert "noche" in weak and "examen" not in weak and "libro" not in weak
    # New comes first; with every earlier section present, Strongest is left out.
    for recap in ("new", "weak", "needs_work"):
        assert f'name="recap" value="{recap}"' in page
    assert page.index('value="new"') < page.index('value="weak"')
    assert 'value="strongest"' not in page

    with flask_app.app_context():
        mesa = Card.query.filter_by(front="mesa").one()
        mesa.record_attempt(True)
        db.session.commit()
    page = html(client.get("/cards"))
    assert 'name="recap" value="strongest"' in page
    assert page.count('class="cards-dashboard-recap-form"') == 3


def test_dashboard_buckets_and_lists():
    rows = [
        "0000000000",
        "1000000000",
        "1110000000",
        "1111100000",
        "1111111100",
        "1111111111",
        "",
    ]
    cards = [
        Card(
            user_sub="u",
            front=f"c{i}",
            back="b",
            recent_results=r,
            times_practiced=len(r),
            times_correct=r.count("1"),
        )
        for i, r in enumerate(rows)
    ]
    stats = _build_cards_dashboard_stats(cards)
    assert stats["buckets"] == {"weak": 3, "medium": 1, "strong": 2, "unpracticed": 1}
    assert sorted(c.score for c in stats["weak_cards"]) == [0.0, 0.1, 0.3]
    assert [c.score for c in stats["needs_work"]] == [0.5]
    assert sorted(c.score for c in stats["strongest"]) == [0.8, 1.0]
    assert [c.front for c in stats["new_cards"]] == ["c6"]


@pytest.mark.parametrize(
    "form, pool, count, weak_only",
    [
        ({"weak_only": "1"}, "weak", 2, True),
        ({"recap": "weak"}, "weak", 2, True),
        ({"recap": "new", "count": "1"}, "new", 1, False),
        ({"recap": "needs_work", "count": "1"}, "medium", 1, False),
        ({"recap": "weakest"}, "medium", 2, False),  # an older name for it
        ({"recap": "strongest", "count": "50"}, "strong", 2, False),
    ],
)
def test_a_recap_practises_exactly_its_section(client, form, pool, count, weak_only):
    ids = {
        "new": [make_card(SAMPLE_USER["sub"], f"n{i}", "x") for i in range(2)],
        "weak": [
            make_card(SAMPLE_USER["sub"], f"w{i}", "x", "0000000000") for i in range(2)
        ],
        "medium": [
            make_card(SAMPLE_USER["sub"], f"m{i}", "x", r)
            for i, r in enumerate(["1111100000", "1111111000"])
        ],
        "strong": [
            make_card(SAMPLE_USER["sub"], f"s{i}", "x", r)
            for i, r in enumerate(["1111111100", "1111111111"])
        ],
    }
    login(client)
    client.post("/cards/practice/start", data={"direction": "back_to_front", **form})
    state = practice(client)
    assert state["count"] == count  # clamped to the pool, or as asked
    assert bool(state.get("weak_only")) is weak_only
    if "recap" in form:
        assert state["sampling_mode"] == "random"
        assert sorted(state["allowed_card_ids"]) == sorted(ids[pool])
    client.get("/cards/practice")
    assert practice(client)["current_card_id"] in ids[pool]


@pytest.mark.parametrize(
    "form", [{"weak_only": "1"}, {"recap": "new"}, {"recap": "needs_work"}]
)
def test_an_empty_recap_starts_nothing(client, form):
    make_card(SAMPLE_USER["sub"], "libro", "book", "1111111111")
    if form != {"recap": "new"}:
        make_card(SAMPLE_USER["sub"], "untouched", "card")  # not weak, just new
    login(client)
    response = client.post(
        "/cards/practice/start", data={"direction": "back_to_front", **form}
    )
    assert response.location.endswith("/cards")
    assert practice(client) is None


def test_sharing_a_deck_and_importing_it(client):
    assert client.post("/api/cards/share").location.endswith("/login")
    login(client)
    response = client.post("/api/cards/share")
    assert response.status_code == 400 and response.get_json()["ok"] is False

    uno = make_card(SAMPLE_USER["sub"], "uno", "one")
    make_card(SAMPLE_USER["sub"], "dos", "two")
    make_card(SAMPLE_USER["sub"], "dos", "two")  # a duplicate within the deck
    shared = client.post("/api/cards/share").get_json()
    assert shared["ok"] and "/cards/import/" in shared["url"]
    token = shared["url"].rsplit("/", 1)[1]
    # The snapshot is taken now; later edits don't reach it.
    client.patch(f"/api/cards/{uno}", json={"front": "uno", "back": "ONE!"})
    with flask_app.app_context():
        share = DeckShare.query.one()
        assert (share.owner_sub, share.owner_name) == (SAMPLE_USER["sub"], "Ada")
        assert ("uno", "one") in {(c["front"], c["back"]) for c in share.cards}

    # A friend not logged in is sent to log in, and remembered.
    friend = flask_app.test_client()
    assert friend.get(f"/cards/import/{token}").location.endswith("/login")
    with friend.session_transaction() as sess:
        assert sess["pending_import_token"] == token
    assert friend.post(f"/cards/import/{token}").location.endswith("/login")

    login(friend, OTHER_USER)
    make_card(OTHER_USER["sub"], " Uno ", "One")  # theirs already, normalised
    preview = html(friend.get(f"/cards/import/{token}"))
    assert "Ada" in preview
    assert friend.post(f"/cards/import/{token}").location.endswith("/cards")
    assert sorted(deck(OTHER_USER)) == [(" Uno ", "One"), ("dos", "two")]

    assert friend.get("/cards/import/does-not-exist").status_code == 404
    assert friend.post("/cards/import/does-not-exist").location.endswith("/cards")
    assert len(deck(OTHER_USER)) == 2


class TestPrioritizedSamplingAtDeckScale:
    """Deck-composition regressions.

    A two-card test passes under any sane weighting; the failure it cannot
    see is aggregate: when 90% of a deck is mastered, a weighting with
    too high a floor spends most of a round on cards the user already knows,
    because the mastered *majority* wins on headcount. These drive a whole
    round through the real session state, at realistic deck sizes.
    """

    @staticmethod
    def _seed(user_sub, specs):
        """specs: list of (label, count, score, times_practiced, days_since).

        Returns {card_id: label}. `days_since=None` leaves last_practiced_at
        NULL, which is what a row migrated from before the column looks like.
        """
        labels = {}
        with flask_app.app_context():
            for label, count, score, practiced, days in specs:
                for i in range(count):
                    card = Card(
                        user_sub=user_sub,
                        front=f"{label}-{i}-front",
                        back=f"{label}-{i}-back",
                    )
                    card.times_practiced = practiced
                    card.times_correct = int(round(score * practiced))
                    # recent_results is what `score` actually reads.
                    ones = int(round(score * 10))
                    card.recent_results = "1" * ones + "0" * (10 - ones)
                    if days is not None:
                        card.last_practiced_at = datetime.now(timezone.utc) - timedelta(
                            days=days
                        )
                    db.session.add(card)
                    db.session.flush()
                    labels[card.id] = label
            db.session.commit()
        return labels

    @staticmethod
    def _run_rounds(labels, rounds=60, count=10):
        """Draw `rounds` full sessions, returning each label's share of the
        questions asked. Sampling is without replacement within a round, which
        is exactly what _load_next_card's asked_ids enforces."""
        from flask import session as flask_session

        from app import _load_next_card

        tally = {}
        for _ in range(rounds):
            state = {
                "direction": "front_to_back",
                "sampling_mode": "prioritized",
                "asked_ids": [],
                "current_card_id": None,
            }
            for _ in range(count):
                with flask_app.test_request_context():
                    flask_session["user"] = SAMPLE_USER
                    card = _load_next_card(state)
                assert card is not None
                tally[labels[card.id]] = tally.get(labels[card.id], 0) + 1
                state["asked_ids"].append(card.id)
                state["current_card_id"] = None
        total = sum(tally.values())
        return {k: v / total for k, v in tally.items()}

    def test_mastered_majority_does_not_dominate_a_round(self, client):
        """50 mastered + 15 weak cards, all seen equally recently.

        The weak pool is larger than the round, so nothing forces mastered
        cards into the round and the measured share is all weighting. The old
        linear form gave the mastered 77% of the deck ~36% of the questions;
        squaring the score term takes that to ~24%.

        (A deck with fewer weak cards than the round length cannot show this:
        with 5 weak cards in a 10-question round, mastered cards take 50% no
        matter how the weighting is tuned.)
        """
        labels = self._seed(
            SAMPLE_USER["sub"],
            [
                ("mastered", 50, 1.0, 30, 1.0),
                ("weak", 15, 0.2, 10, 1.0),
            ],
        )
        share = self._run_rounds(labels)
        assert share["mastered"] < 0.30, (
            f"mastered cards took {share['mastered']:.1%} of the round "
            "(expected ~24%); the mastered majority is dominating again"
        )

    def test_weak_cards_beat_mastered_ones_per_card(self, client):
        """Equal thirds: the per-card ordering must be strict, not just the
        aggregate. Guards against a change that fixes the headcount problem by
        flattening the score signal."""
        labels = self._seed(
            SAMPLE_USER["sub"],
            [
                ("mastered", 10, 1.0, 10, 1.0),
                ("mid", 10, 0.7, 10, 1.0),
                ("weak", 10, 0.2, 10, 1.0),
            ],
        )
        share = self._run_rounds(labels)
        assert share["weak"] > share["mid"] > share["mastered"], (
            f"expected weak > mid > mastered, got {share}"
        )

    def test_a_card_seen_once_outranks_a_veteran_with_the_same_score(self, client):
        """The scarcity term: without it a card answered right once weighs
        the same as a 50-attempt veteran and effectively never resurfaces.
        Weights ~0.30 against ~0.05, so expect the rookies to take ~85%."""
        labels = self._seed(
            SAMPLE_USER["sub"],
            [
                ("veteran", 20, 1.0, 50, 1.0),
                ("rookie", 20, 1.0, 1, 1.0),
            ],
        )
        share = self._run_rounds(labels)
        assert share["rookie"] > 0.65, f"rookies took only {share['rookie']:.1%}"

    def test_stale_mastered_card_outranks_a_freshly_seen_one(self, client):
        """Same score, same practice count, different last-seen date.

        This is the spacing term: with an all-mastered deck the score and
        scarcity terms are identical for every card, so recency is the only
        thing left to order them by. Without it the two classes would split
        in proportion to their headcount (40:15, i.e. 73%/27%).
        """
        labels = self._seed(
            SAMPLE_USER["sub"],
            [
                ("fresh", 40, 1.0, 30, 0.0),
                ("stale", 15, 1.0, 30, 20.0),
            ],
        )
        share = self._run_rounds(labels)
        # 15 stale of 55 cards: headcount alone gives them 27%, which is also
        # what the old weighting gave them. Expect ~56%.
        assert share["stale"] > 0.45, (
            f"stale cards took only {share['stale']:.1%} of the round; "
            "the spacing multiplier is not being applied"
        )

    def test_never_practiced_card_is_not_treated_as_stale(self, client):
        """A NULL last_practiced_at is 'no signal', not 'infinitely stale'.

        Rows migrated from before the column exist in this state, and so does
        every brand-new card. They must not silently receive the maximum
        spacing boost on top of an already-maximal base weight.
        """
        from app import _spacing_multiplier

        with flask_app.app_context():
            card = Card(user_sub=SAMPLE_USER["sub"], front="f", back="b")
            db.session.add(card)
            db.session.commit()
            assert card.last_practiced_at is None
            assert _spacing_multiplier(card) == 1.0
