"""Spanish verb conjugation through the test client, journey by journey.

Building a verb list (the JSON API and its no-script fallback), a practice
round with its hint and reveal, and the insights it leaves behind. The
browser side of the same paths is tests/e2e/test_conjugation.py; the German,
Italian and English sections are in their own files.
"""

import importlib.util
import json
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import _build_conjugation_hint, _conj_category, app as flask_app
from conjugation_config import conj_tenses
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
    # After a reveal, retyping the answer is the default, as with cards; the
    # page offers the click instead, and above its list, the cards' sorting.
    assert state(client)["reveal_mode"] == "type"
    page = client.get("/es/conjugate").get_data(as_text=True)
    for text in (
        'type="radio" name="reveal_mode" value="type" checked',
        'type="radio" name="reveal_mode" value="click"',
        'data-sort-store="diminumero:verb_sort"',
        'value="score_asc"',
    ):
        assert text in page, text
    start(client, reveal_mode="click")
    assert state(client)["reveal_mode"] == "click"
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
        # Under the matrix, each tense and pronoun by name with its ring.
        "By tense",
        "By pronoun",
    ):
        assert text in page, text
    # The data behind the matrix carries every tense.
    blob = re.search(r'id="conjugate-stats-data">(.*?)</script>', page, re.S)[1]
    data = json.loads(blob)
    tally = {t["key"]: t["times_practiced"] for t in data["tenses"]}
    assert tally["indicativo/futuro"] == 1 and tally[PRESENT] == 0
    futuro = next(t for t in data["tenses"] if t["key"] == "indicativo/futuro")
    assert (futuro["label"], futuro["sublabel"], futuro["score"]) == (
        "Futuro",
        "Future",
        0.0,
    )
    assert len(data["verbs"]) == 1 and any(p["optional"] for p in data["persons"])
    # By tense lists what was practised, though only the present is ticked.
    tenses = re.search(r'id="conjugate-scores-tenses">(.*?)</ul>', page, re.S)[1]
    assert "Futuro" in tenses and "Presente" not in tenses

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


FUTURE = "indicativo/futuro"
PERSONS = [0, 1, 2, 3, 5]  # vosotros is opt-in


def tally(tense, person, recent, practiced=None, correct=None, days=None):
    """One of the user's (tense, person) rows: `recent` is its window."""
    with flask_app.app_context():
        row = ConjugationStat(
            user_sub=SAMPLE_USER["sub"],
            lang="es",
            tense_key=tense,
            person_index=person,
            times_practiced=len(recent) if practiced is None else practiced,
            times_correct=recent.count("1") if correct is None else correct,
            recent_results=recent,
        )
        if days is not None:
            row.last_practiced_at = datetime.now(timezone.utc) - timedelta(days=days)
        db.session.add(row)
        db.session.commit()


def insights(client):
    page = client.get("/es/conjugate").get_data(as_text=True)
    blob = re.search(r'id="conjugate-stats-data">(.*?)</script>', page, re.S)[1]
    return json.loads(blob)


def tense_counts(page):
    """The matrix's tenses row as served: unpracticed, weak, needs work."""
    row = page.split('role="rowheader">Tenses to practice<')[1]
    return [int(n) for n in re.findall(r'conjugate-matrix-count">(\d+)<', row)[:3]]


def untried(page):
    """The tenses offered under "Tenses you haven't practiced yet"."""
    form = re.search(r'id="conjugate-untried-form">(.*?)</form>', page, re.S)
    return re.findall(r'name="tenses" value="([^"]+)"', form[1]) if form else []


def test_tenses_never_practised_are_shown_though_not_ticked(client):
    """Someone who had only drilled the present was told "0 unpracticed",
    because only the ticked tenses were counted, and the page ticks just the
    present on every visit."""
    every = [t["key"] for t in conj_tenses("es")]
    add_verb(SAMPLE_USER["sub"], "comer")
    login(client)
    assert untried(client.get("/es/conjugate").get_data(as_text=True)) == []

    start(client, tense=PRESENT)
    answer, _, _ = current(client)
    client.post("/es/conjugate/practice", data={"answer": answer})
    page = client.get("/es/conjugate").get_data(as_text=True)
    assert tense_counts(page) == [len(every) - 1, 0, 0]
    # By usefulness, below the folded insights, with a way to learn them first.
    assert untried(page) == [k for k in every if k != PRESENT]
    assert page.index("conjugate-untried-form") > page.index("conjugate-stats-data")
    assert 'href="/es/learn/conjugations"' in page

    # Pressing one starts a round on it alone, without vosotros; after its
    # first answer it has moved from the list to the insights, weak here.
    start(client, tense=FUTURE, include_vosotros="0")
    assert (state(client)["tenses"], state(client)["persons"]) == ([FUTURE], PERSONS)
    current(client)
    client.post("/es/conjugate/practice", data={"answer": "zzzwrong"})
    page = client.get("/es/conjugate").get_data(as_text=True)
    assert tense_counts(page) == [len(every) - 2, 1, 0]
    assert FUTURE not in untried(page)

    # Nothing left to try, nothing shown.
    for key in untried(page):
        tally(key, 0, "1")
    page = client.get("/es/conjugate").get_data(as_text=True)
    assert tense_counts(page) == [0, 1, 0]
    assert "conjugate-untried" not in page


def test_a_tense_the_users_verbs_lack_is_not_offered(client):
    """ "can" has no continuous: a button for it could only say that there is
    nothing to ask."""
    with flask_app.app_context():
        db.session.add(
            VerbCard(
                user_sub=SAMPLE_USER["sub"],
                lang="en",
                infinitive="can",
                times_practiced=1,
                recent_results="1",
            )
        )
        db.session.commit()
    login(client)
    offered = untried(client.get("/en/conjugate").get_data(as_text=True))
    assert "present-simple" in offered and "present-continuous" not in offered
    for key in offered:
        client.post("/en/conjugate/practice/start", data={"tenses": [key]})
        assert state(client)["tenses"] == [key]

    client.post("/api/verbs", json={"infinitive": "go", "lang": "en"})
    page = client.get("/en/conjugate").get_data(as_text=True)
    assert untried(page) == [t["key"] for t in conj_tenses("en")]


def test_a_tense_whose_verbs_were_removed_keeps_its_score_but_no_recap(client):
    """Practised with "go", which is gone: "can" has no continuous, so a recap
    of it could only come back saying there is nothing to ask."""
    login(client)
    client.post("/api/verbs", json={"infinitive": "can", "lang": "en"})
    go = client.post("/api/verbs", json={"infinitive": "go", "lang": "en"}).get_json()
    client.post("/en/conjugate/practice/start", data={"tenses": ["present-continuous"]})
    client.get("/en/conjugate/practice")
    client.post("/en/conjugate/practice", data={"answer": "zzzwrong"})
    # A miss on "can" too, so the insights are still there without "go".
    with flask_app.app_context():
        can = VerbCard.query.filter_by(infinitive="can").one()
        can.times_practiced = 1
        can.record_attempt(False)
        db.session.commit()
    page = client.get("/en/conjugate").get_data(as_text=True)
    assert tense_counts(page)[1] == 1

    assert client.delete(f"/api/verbs/{go['verb']['id']}").status_code == 200
    page = client.get("/en/conjugate").get_data(as_text=True)
    assert tense_counts(page)[1] == 0
    blob = re.search(r'id="conjugate-stats-data">(.*?)</script>', page, re.S)[1]
    tenses = {t["key"]: t for t in json.loads(blob)["tenses"]}
    assert not tenses["present-continuous"]["askable"]
    assert tenses["present-simple"]["askable"]
    scores = page.split('id="conjugate-scores-tenses"')[1].split("</ul>")[0]
    assert tenses["present-continuous"]["label"] in scores
    assert "present-continuous" not in untried(page)


def test_a_tense_is_scored_on_recent_attempts_like_a_verb(client):
    """Thirty early misses don't keep a tense weak once it is answered right,
    just as they wouldn't a card or a verb: the matrix's three rows (and the
    prioritized drill) all go by the last ten answers."""
    verb_id = add_verb(SAMPLE_USER["sub"], "comer")
    login(client)
    for person in PERSONS:
        tally(FUTURE, person, "1" * 10, practiced=40, correct=10)
        tally(PRESENT, person, "0" * 10, practiced=10, correct=0)
    with flask_app.app_context():
        verb = db.session.get(VerbCard, verb_id)
        verb.times_practiced, verb.recent_results = 100, "1" * 10
        db.session.commit()

    scores = {t["key"]: t["score"] for t in insights(client)["tenses"]}
    assert scores[FUTURE] == 1.0  # not the lifetime 25%
    assert scores[PRESENT] == 0.0
    persons = {p["index"]: p for p in insights(client)["persons"]}
    assert persons[0]["score"] == 0.5 and persons[0]["times_practiced"] == 50
    assert persons[4]["score"] is None  # vosotros was never asked

    # A miss goes into the window, which keeps ten answers.
    start(client, tense=FUTURE)
    _, tense, person = current(client)
    client.post("/es/conjugate/practice", data={"answer": "zzzwrong"})
    with flask_app.app_context():
        row = ConjugationStat.query.filter_by(
            tense_key=tense, person_index=person
        ).one()
        assert row.recent_results == "1" * 9 + "0" and row.score == 0.9
        assert (row.times_practiced, row.times_correct) == (41, 10)
        assert row.last_practiced_at is not None


def test_the_window_backfill_keeps_every_tense_in_its_category():
    """The migration that gave tenses a window wrote one from the lifetime
    counts. Rounded to tenths alone, 49/100 would have gone from weak to needs
    work and 15/20 from needs work to strong (and off the insights)."""
    path = (
        Path(__file__).resolve().parent.parent
        / "migrations/versions/aca09ff54c78_conjugation_stat_window_and_spacing.py"
    )
    spec = importlib.util.spec_from_file_location("window_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    assert migration.backfill_window(100, 49) == "1" * 4 + "0" * 6
    assert migration.backfill_window(20, 15) == "1" * 7 + "0" * 3
    assert migration.backfill_window(7, 3) == "111" + "0" * 4  # exact below ten
    for practiced in range(1, 201):
        for correct in range(practiced + 1):
            window = migration.backfill_window(practiced, correct)
            ratio = correct / practiced
            assert len(window) == min(10, practiced)
            assert set(window) <= {"0", "1"}
            score = window.count("1") / len(window)
            assert _conj_category(score) == _conj_category(ratio), (practiced, correct)
            assert abs(score - ratio) <= 0.1 + 1e-9, (practiced, correct)


class TestPrioritizedTenseAndPerson:
    """The prioritized drill picks a verb by the verb's score, and then which
    tense and person to ask it in by that cell's tally across all verbs. Until
    it did, "Prioritize" leaned on weak verbs only, and a weak tense came up
    no more often than a mastered one.

    These draw whole rounds through the real session state, as the card
    sampler's deck-scale tests do, with five equally known verbs, so whatever
    separates the tenses is the cell weighting.
    """

    VERBS = ("comer", "hablar", "vivir", "beber", "vender")

    def _verbs(self):
        with flask_app.app_context():
            for infinitive in self.VERBS:
                verb = VerbCard(user_sub=SAMPLE_USER["sub"], infinitive=infinitive)
                verb.times_practiced, verb.recent_results = 20, "1" * 7 + "0" * 3
                db.session.add(verb)
            db.session.commit()

    @staticmethod
    def _shares(tenses, sampling_mode="prioritized", rounds=40, count=10):
        """Each tense's share of the questions asked over `rounds` rounds."""
        from flask import session as flask_session

        from app import _conj_asked_key, _load_next_conjugation

        asked_by_tense = {tense: 0 for tense in tenses}
        for _ in range(rounds):
            state = {
                "lang": "es",
                "tenses": tenses,
                "persons": PERSONS,
                "verb_ids": [],
                "sampling_mode": sampling_mode,
                "asked": [],
            }
            for _ in range(count):
                with flask_app.test_request_context():
                    flask_session["user"] = SAMPLE_USER
                    question = _load_next_conjugation(state)
                assert question is not None
                asked_by_tense[question["tense_key"]] += 1
                state["asked"].append(
                    _conj_asked_key(
                        tenses,
                        question["verb_id"],
                        question["tense_key"],
                        question["person_index"],
                    )
                )
        total = sum(asked_by_tense.values())
        return {tense: n / total for tense, n in asked_by_tense.items()}

    def test_a_weak_tense_is_asked_more_than_a_mastered_one(self):
        self._verbs()
        for person in PERSONS:
            tally(PRESENT, person, "1" * 10, practiced=60, days=0)
            tally(FUTURE, person, "0" * 3 + "1" * 2, days=0)
        shares = self._shares([PRESENT, FUTURE])
        # Each future cell weighs (0.6^2 + 1/36 + 0.05), ~0.44, a present one
        # ~0.05: about nine questions in ten.
        assert shares[FUTURE] > 0.8, shares
        # Random still asks both alike.
        shares = self._shares([PRESENT, FUTURE], sampling_mode="random")
        assert 0.35 < shares[FUTURE] < 0.65, shares

    def test_a_tense_never_asked_comes_first(self):
        """No row at all weighs most: no score, no attempts. Rows written on
        the very first answer would otherwise make a new tense the last to be
        practised in a deck that is going well."""
        self._verbs()
        for person in PERSONS:
            tally(PRESENT, person, "1" * 8 + "0" * 2, practiced=60, days=0)
        shares = self._shares([PRESENT, FUTURE])
        assert shares[FUTURE] > 0.85, shares

    def test_a_tense_unseen_for_a_fortnight_outranks_one_seen_today(self):
        """Two mastered tenses: spacing decides which one returns, as it does
        for cards."""
        self._verbs()
        for person in PERSONS:
            tally(PRESENT, person, "1" * 10, practiced=60, days=0)
            tally(FUTURE, person, "1" * 10, practiced=60, days=14)
        shares = self._shares([PRESENT, FUTURE])
        # Spacing is capped at 4x: about four questions in five.
        assert shares[FUTURE] > 0.65, shares
