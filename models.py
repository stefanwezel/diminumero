"""SQLAlchemy models for diminumero."""

from datetime import datetime, timezone

from flask_sqlalchemy import SQLAlchemy

db = SQLAlchemy()

SCORE_WINDOW_SIZE = 10


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Card(db.Model):
    """A user-owned vocabulary index card.

    Belongs to an Auth0 user via `user_sub` (the OIDC `sub` claim).
    Both sides are free-form text — no per-card language tag — and
    answer comparison is normalized via quiz_logic.normalize_text.
    """

    __tablename__ = "cards"

    id = db.Column(db.Integer, primary_key=True)
    user_sub = db.Column(db.String(255), nullable=False, index=True)
    front = db.Column(db.Text, nullable=False)
    back = db.Column(db.Text, nullable=False)
    times_practiced = db.Column(
        db.Integer, nullable=False, default=0, server_default="0"
    )
    times_correct = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    recent_results = db.Column(
        db.String(SCORE_WINDOW_SIZE),
        nullable=False,
        default="",
        server_default="",
    )
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
    updated_at = db.Column(
        db.DateTime, nullable=False, default=_utcnow, onupdate=_utcnow
    )
    # Set only by record_attempt, so it means "last drilled" — unlike
    # updated_at, which any edit to the row also bumps. NULL means never
    # practiced, or practiced before this column existed; the sampler
    # treats both as "no spacing signal", not as infinitely stale.
    last_practiced_at = db.Column(db.DateTime, nullable=True)

    @property
    def score(self) -> float | None:
        history = self.recent_results or ""
        if not history:
            return None
        return history.count("1") / len(history)

    def record_attempt(self, correct: bool) -> None:
        history = (self.recent_results or "") + ("1" if correct else "0")
        self.recent_results = history[-SCORE_WINDOW_SIZE:]
        self.last_practiced_at = _utcnow()

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "front": self.front,
            "back": self.back,
            "times_practiced": self.times_practiced,
            "times_correct": self.times_correct,
            "score": self.score,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class VerbCard(db.Model):
    """A verb a user has added to their conjugation-practice pool.

    Holds only the infinitive and its language — the conjugations live in the
    committed global pool (languages/<lang>/conjugations.json), validated at add
    time. Scoring mirrors `Card`: a 10-char `recent_results` window plus lifetime
    counters, used to bias the practice sampler toward weak/unpracticed verbs.
    """

    __tablename__ = "verb_cards"

    id = db.Column(db.Integer, primary_key=True)
    user_sub = db.Column(db.String(255), nullable=False, index=True)
    lang = db.Column(db.String(8), nullable=False, default="es", server_default="es")
    infinitive = db.Column(db.String(64), nullable=False)
    times_practiced = db.Column(
        db.Integer, nullable=False, default=0, server_default="0"
    )
    times_correct = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    recent_results = db.Column(
        db.String(SCORE_WINDOW_SIZE),
        nullable=False,
        default="",
        server_default="",
    )
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
    updated_at = db.Column(
        db.DateTime, nullable=False, default=_utcnow, onupdate=_utcnow
    )
    # Set only by record_attempt, so it means "last drilled" — unlike
    # updated_at, which any edit to the row also bumps. NULL means never
    # practiced, or practiced before this column existed; the sampler
    # treats both as "no spacing signal", not as infinitely stale.
    last_practiced_at = db.Column(db.DateTime, nullable=True)

    @property
    def score(self) -> float | None:
        history = self.recent_results or ""
        if not history:
            return None
        return history.count("1") / len(history)

    def record_attempt(self, correct: bool) -> None:
        history = (self.recent_results or "") + ("1" if correct else "0")
        self.recent_results = history[-SCORE_WINDOW_SIZE:]
        self.last_practiced_at = _utcnow()

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "lang": self.lang,
            "infinitive": self.infinitive,
            "times_practiced": self.times_practiced,
            "times_correct": self.times_correct,
            "score": self.score,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class ConjugationStat(db.Model):
    """Per-(tense, person) practice tally for a user's verb-conjugation drills.

    `VerbCard` already scores each verb; this table adds the other two
    dimensions so the /conjugate dashboard can show which tenses and which
    pronouns a user should practice, and the prioritized drill can ask them
    more often. One row per (user_sub, lang, tense_key, person_index), across
    every verb. Scored like `Card`: lifetime counters, plus the 10-attempt
    `recent_results` window that `score` reads, so a tense learnt late stops
    counting as weak, and `last_practiced_at` for the sampler's spacing.
    """

    __tablename__ = "conjugation_stats"
    __table_args__ = (
        db.UniqueConstraint(
            "user_sub", "lang", "tense_key", "person_index", name="uq_conjstat_dim"
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_sub = db.Column(db.String(255), nullable=False, index=True)
    lang = db.Column(db.String(8), nullable=False, default="es", server_default="es")
    tense_key = db.Column(db.String(64), nullable=False)
    person_index = db.Column(db.Integer, nullable=False)
    times_practiced = db.Column(
        db.Integer, nullable=False, default=0, server_default="0"
    )
    times_correct = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    recent_results = db.Column(
        db.String(SCORE_WINDOW_SIZE),
        nullable=False,
        default="",
        server_default="",
    )
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
    updated_at = db.Column(
        db.DateTime, nullable=False, default=_utcnow, onupdate=_utcnow
    )
    last_practiced_at = db.Column(db.DateTime, nullable=True)

    @property
    def score(self) -> float | None:
        history = self.recent_results or ""
        if not history:
            return None
        return history.count("1") / len(history)

    def record_attempt(self, correct: bool) -> None:
        history = (self.recent_results or "") + ("1" if correct else "0")
        self.recent_results = history[-SCORE_WINDOW_SIZE:]
        self.last_practiced_at = _utcnow()


class DeckShare(db.Model):
    """A shareable snapshot of one user's deck.

    Created on demand when a user clicks "Share". The snapshot of
    (front, back) pairs is frozen at creation time so the recipient
    sees the deck as it existed when shared — later edits or deletes
    by the owner don't affect what gets imported.
    """

    __tablename__ = "deck_shares"

    id = db.Column(db.Integer, primary_key=True)
    token = db.Column(db.String(64), nullable=False, unique=True, index=True)
    owner_sub = db.Column(db.String(255), nullable=False, index=True)
    owner_name = db.Column(db.String(255), nullable=True)
    cards_json = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)

    @property
    def cards(self) -> list[dict]:
        import json as _json

        try:
            data = _json.loads(self.cards_json or "[]")
        except ValueError:
            return []
        return [c for c in data if isinstance(c, dict) and "front" in c and "back" in c]


class QuizRun(db.Model):
    """One number drill that someone answered, for counting real use.

    Written on the drill's first answered question and stamped `finished_at`
    when its last answer is in; see quiz_stats.py for why "answered" rather
    than "opened". Nothing here identifies a person: `token` is random, minted
    per drill and kept in that drill's session only so that a resubmitted
    answer can't count the same drill twice.
    """

    __tablename__ = "quiz_runs"

    id = db.Column(db.Integer, primary_key=True)
    token = db.Column(db.String(32), nullable=False, unique=True)
    lang = db.Column(db.String(8), nullable=False)
    # The session's mode, so the Listening drill is stored as "audio".
    mode = db.Column(db.String(16), nullable=False)
    number_system = db.Column(db.String(32), nullable=True)
    # "form" (a Start button) or "link" (a shared drill preset URL).
    source = db.Column(db.String(8), nullable=False)
    started_at = db.Column(db.DateTime, nullable=False, default=_utcnow, index=True)
    finished_at = db.Column(db.DateTime, nullable=True)


class ChallengeResult(db.Model):
    """One finished round of a friend challenge, on that challenge's scoreboard.

    Keyed by the challenge's seed, which is random and minted once per
    challenge, so every link to it (whenever it was copied, whoever played
    from it) shows the same scores. The name is whatever the player typed,
    cleaned by challenge.clean_name(), and may be empty.

    `player` is what makes it one row per player rather than one per round: a
    hash of a random value kept in that browser's session, the challenge's
    seed and the name, so playing again under the same name replaces the
    earlier score when it is better, and a double-submitted last answer can't
    add a second row. It is different for every challenge, so it can't tie one
    person's rows together, and nothing else about the player is kept: no
    user, no IP. NULL only on rows from before the column. Rows older than
    CHALLENGE_SCORE_DAYS are neither shown nor kept, which the privacy policy
    promises.
    """

    __tablename__ = "challenge_results"
    __table_args__ = (
        db.Index("uq_challenge_results_player", "seed", "player", unique=True),
    )

    id = db.Column(db.Integer, primary_key=True)
    seed = db.Column(db.String(16), nullable=False, index=True)
    player = db.Column(db.String(32), nullable=True)
    name = db.Column(db.String(32), nullable=False, default="")
    score = db.Column(db.Integer, nullable=False)
    seconds = db.Column(db.Integer, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow, index=True)


class PollResponse(db.Model):
    """A single submission of the in-app feedback poll.

    `user_sub` is nullable — anonymous visitors may also respond.
    """

    __tablename__ = "poll_responses"

    id = db.Column(db.Integer, primary_key=True)
    user_sub = db.Column(db.String(255), nullable=True, index=True)
    color_scheme_pref = db.Column(db.String(16), nullable=False)
    cards_aware = db.Column(db.String(16), nullable=False)
    device = db.Column(db.String(16), nullable=False)
    freeform = db.Column(db.Text, nullable=True)
    user_agent = db.Column(db.String(512), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=_utcnow)
