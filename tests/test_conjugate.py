"""Spanish verb conjugation through the test client, journey by journey.

Building a verb list (the JSON API and its no-script fallback), a practice
round with its hint and reveal, and the insights it leaves behind. The
browser side of the same paths is tests/e2e/test_conjugation.py; the German,
Italian and English sections are in their own files.
"""

import json
import re
import unicodedata

import pytest

from app import _build_conjugation_hint, app as flask_app
from languages.es import conjugations as es_conjugations
from models import ConjugationStat, VerbCard, db

PRESENT = "indicativo/presente"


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


def add_verb(user_sub, infinitive):
    with flask_app.app_context():
        verb = VerbCard(user_sub=user_sub, infinitive=infinitive)
        db.session.add(verb)
        db.session.commit()
        return verb.id


def verbs(user=SAMPLE_USER):
    with flask_app.app_context():
        rows = VerbCard.query.filter_by(user_sub=user["sub"]).order_by(VerbCard.id)
        return [v.infinitive for v in rows]


def state(client):
    with client.session_transaction() as sess:
        return sess.get("conjugate_practice")


def start(client, tense=PRESENT, difficulty="advanced", **extra):
    return client.post(
        "/es/conjugate/practice/start",
        data={"tenses": [tense], "difficulty": difficulty, "count": "10", **extra},
    )


def current(client):
    """Show the next question; its right answer, tense and person."""
    client.get("/es/conjugate/practice")
    question = state(client)["current"]
    return question["correct_answer"], question["tense_key"], question["person_index"]


def test_building_a_verb_list(client):
    response = client.get("/es/conjugate")
    assert response.status_code == 302 and response.location.endswith("/login")
    login(client)
    page = client.get("/es/conjugate").get_data(as_text=True)
    assert "Conjugate" in page
    # The Start shortcut submits a practice form there isn't yet.
    assert 'form="conjugate-practice-form"' not in page

    for verb in ("comer", "hablar", "ser", "tener"):
        assert es_conjugations.verb_exists(verb), verb
    added = client.post("/api/verbs", json={"infinitive": "  Comer "}).get_json()
    assert added["ok"] and added["verb"]["infinitive"] == "comer"
    assert client.post("/api/verbs", json={"infinitive": "comer"}).get_json()[
        "duplicate"
    ]
    refused = client.post("/api/verbs", json={"infinitive": "xyzzyfoo"})
    assert refused.status_code == 400 and refused.get_json()["unsupported"] is True
    empty = client.post("/api/verbs", json={"infinitive": "   "})
    assert empty.status_code == 400 and empty.get_json().get("unsupported") is None

    # The form the page falls back to without its script: a redirect, not JSON.
    for verb in ("hablar", "Hablar", "xyzzyfoo"):
        response = client.post("/es/conjugate/add", data={"infinitive": verb})
        assert response.status_code == 302
        assert response.location.endswith("/es/conjugate")
    assert verbs() == ["comer", "hablar"]

    # Autocomplete leaves out what's already on the list.
    assert "hablar" not in client.get("/api/verbs/search?q=habl").get_json()["results"]
    assert client.get("/api/verbs/search?q=").get_json()["results"] == []
    client.delete(f"/api/verbs/{add_verb(SAMPLE_USER['sub'], 'vivir')}")
    assert "vivir" in client.get("/api/verbs/search?q=viv").get_json()["results"]

    page = client.get("/es/conjugate").get_data(as_text=True)
    assert page.index('form="conjugate-practice-form"') < page.index(
        'id="conjugate-practice-form"'
    )
    assert "Your insights" not in page  # nothing practised yet

    theirs = add_verb(OTHER_USER["sub"], "hablar")
    assert client.delete(f"/api/verbs/{theirs}").status_code == 404
    assert verbs(OTHER_USER) == ["hablar"]


def test_starting_a_round(client):
    login(client)
    assert start(client).location.endswith("/es/conjugate")  # no verbs
    add_verb(SAMPLE_USER["sub"], "comer")
    assert client.post("/es/conjugate/practice/start", data={}).location.endswith(
        "/es/conjugate"
    )  # no tenses
    response = start(client, count="5")
    assert response.location.endswith("/es/conjugate/practice")
    assert state(client)["tenses"] == [PRESENT]
    assert 4 not in state(client)["persons"]  # vosotros is opt-in
    start(client, include_vosotros="1")
    assert 4 in state(client)["persons"]
    # A recap names verbs, and only one's own count.
    with client.session_transaction() as sess:
        sess.pop("conjugate_practice")
    response = start(client, verb_ids=["999999"])
    assert response.location.endswith("/es/conjugate")
    assert state(client) is None


def test_a_round_scores_attempts_on_the_verb_and_the_tense(client):
    verb_id = add_verb(SAMPLE_USER["sub"], "comer")
    login(client)
    start(client, tense="indicativo/pretérito-perfecto-simple")

    # 1. Right, typed without accents ("comio" for "comió").
    answer, tense, person = current(client)
    ascii_answer = "".join(
        c
        for c in unicodedata.normalize("NFD", answer)
        if unicodedata.category(c) != "Mn"
    )
    assert (
        client.post("/es/conjugate/practice", data={"answer": ascii_answer}).status_code
        == 302
    )
    assert (state(client)["score"], state(client)["total"]) == (1, 1)
    with flask_app.app_context():
        verb = db.session.get(VerbCard, verb_id)
        assert (verb.times_practiced, verb.times_correct, verb.score) == (1, 1, 1.0)
        stat = ConjugationStat.query.filter_by(
            user_sub=SAMPLE_USER["sub"], tense_key=tense, person_index=person
        ).one()
        assert (stat.times_practiced, stat.times_correct, stat.score) == (1, 1, 1.0)

    # 2. Wrong: an attempt, no point.
    current(client)
    client.post("/es/conjugate/practice", data={"answer": "zzzwrong"})
    assert (state(client)["score"], state(client)["total"]) == (1, 2)

    # 3. Revealed, then the retyped answer arrives without Next (a script's
    # form.submit() drops the button): it must not count twice or move on.
    answer, _, _ = current(client)
    client.post("/es/conjugate/practice", data={"reveal": "1"})
    assert state(client)["current_revealed"] is True
    client.post("/es/conjugate/practice", data={"answer": answer})
    assert state(client)["total"] == 3 and state(client)["current"] is not None
    client.post("/es/conjugate/practice", data={"answer": answer, "next": "1"})
    assert state(client)["total"] == 3 and state(client)["current"] is None
    assert state(client)["score"] == 1
    with flask_app.app_context():
        verb = db.session.get(VerbCard, verb_id)
        assert (verb.times_practiced, verb.times_correct) == (3, 1)


def test_the_hint_costs_half_a_point_and_counts_as_a_miss(client):
    verb_id = add_verb(SAMPLE_USER["sub"], "comer")
    login(client)
    start(client)
    answer, tense, person = current(client)
    client.post("/es/conjugate/practice", data={"answer": answer, "hint_used": "1"})
    assert (state(client)["score"], state(client)["total"]) == (0.5, 1)
    with flask_app.app_context():
        verb = db.session.get(VerbCard, verb_id)
        assert (verb.times_practiced, verb.times_correct) == (1, 0)
        assert verb.recent_results.endswith("0")
        stat = ConjugationStat.query.filter_by(
            tense_key=tense, person_index=person
        ).one()
        assert (stat.times_practiced, stat.times_correct) == (1, 0)

    answer, _, _ = current(client)
    client.post("/es/conjugate/practice", data={"answer": answer, "hint_used": "0"})
    assert state(client)["score"] == 1.5
    # Hardcore has no hint, so a claimed one changes nothing.
    start(client, difficulty="hardcore")
    answer, _, _ = current(client)
    client.post("/es/conjugate/practice", data={"answer": answer, "hint_used": "1"})
    assert state(client)["score"] == 1


def test_the_hint_shows_the_model_verbs_for_the_person_asked():
    hint = _build_conjugation_hint("es", PRESENT, 1, "en")
    assert hint["blurb"]
    assert [m["infinitive"] for m in hint["models"]] == ["hablar", "comer", "vivir"]
    assert all(len(m["forms"]) == 6 for m in hint["models"])
    assert [p["highlight"] for p in hint["persons"]] == [False, True] + [False] * 4
    # The imperative has no "yo" form.
    hint = _build_conjugation_hint("es", "imperativo/afirmativo", 0, "en")
    assert hint["models"][0]["forms"][0] is None


def test_live_feedback_is_for_an_advanced_round_only(client):
    add_verb(SAMPLE_USER["sub"], "comer")
    login(client)
    assert (
        client.post("/api/conjugate/validate", json={"input": "x"}).status_code == 400
    )
    start(client)
    current(client)
    response = client.post("/api/conjugate/validate", json={"input": "x"})
    assert response.status_code == 200 and "words" in response.get_json()
    start(client, difficulty="hardcore")
    current(client)
    assert (
        client.post("/api/conjugate/validate", json={"input": "x"}).status_code == 400
    )


def test_insights_after_practice_and_a_recap_from_them(client):
    verb_id = add_verb(SAMPLE_USER["sub"], "comer")
    login(client)
    start(client, tense="indicativo/futuro")
    _, tense, person = current(client)
    client.post("/es/conjugate/practice", data={"answer": "zzzwrong"})

    page = client.get("/es/conjugate").get_data(as_text=True)
    for text in (
        "Your insights",
        "Tenses to practice",
        "Pronouns to practice",
        "conjugate-matrix",
        "Unpracticed",
        "Needs work",
        'name="verb_ids"',
        'name="persons"',
    ):
        assert text in page, text
    # The matrix is drawn for the default selection, but its data carries every
    # tense, so the page can redraw it for any other.
    blob = re.search(r'id="conjugate-stats-data">(.*?)</script>', page, re.S)[1]
    data = json.loads(blob)
    tally = {t["key"]: t["practiced"] for t in data["tenses"]}
    assert tally["indicativo/futuro"] == 1 and tally[PRESENT] == 0
    assert len(data["verbs"]) == 1 and any(p["optional"] for p in data["persons"])

    # A recap button practises exactly that verb, tense and person.
    client.post(
        "/es/conjugate/practice/start",
        data={
            "tenses": [tense],
            "verb_ids": [str(verb_id)],
            "persons": [str(person)],
            "difficulty": "advanced",
        },
    )
    recap = state(client)
    assert (recap["verb_ids"], recap["persons"], recap["tenses"]) == (
        [verb_id],
        [person],
        [tense],
    )
