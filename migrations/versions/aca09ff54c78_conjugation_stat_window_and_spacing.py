"""give conjugation_stats a recent-results window and a last-practiced time

Scores tenses and pronouns the way cards and verbs are scored (the last ten
attempts, not the lifetime ratio) and gives the prioritized drill a spacing
signal for them.

Revision ID: aca09ff54c78
Revises: 2a8c273f8d0b
Create Date: 2026-12-14 10:00:00.000000

"""

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "aca09ff54c78"
down_revision = "2a8c273f8d0b"
branch_labels = None
depends_on = None


WINDOW_SIZE = 10


def _category(score):
    """The insights' categories (app._conj_category): weak below 0.5, needs
    work below 0.8, strong from there."""
    return 0 if score < 0.5 else 1 if score < 0.8 else 2


def backfill_window(practiced, correct):
    """A window of min(10, practiced) results with the lifetime ratio of "1"s,
    as near as tenths allow, in the lifetime ratio's category.

    Rounding to the nearest tenth alone can carry a ratio over a line: 49/100
    would read 5/10 (weak to needs work), 15/20 would read 8/10 (needs work to
    strong, and off the insights). When it does, the count steps back toward
    the ratio, which a single step always undoes.
    """
    window = min(WINDOW_SIZE, practiced)
    ratio = correct / practiced
    ones = max(0, min(window, round(ratio * window)))
    while ones > 0 and _category(ones / window) > _category(ratio):
        ones -= 1
    while ones < window and _category(ones / window) < _category(ratio):
        ones += 1
    return "1" * ones + "0" * (window - ones)


def upgrade():
    with op.batch_alter_table("conjugation_stats", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "recent_results",
                sa.String(length=10),
                server_default="",
                nullable=False,
            )
        )
        batch_op.add_column(
            sa.Column("last_practiced_at", sa.DateTime(), nullable=True)
        )

    # Backfill the window from the lifetime counters, as the cards migration
    # did (ddf4f587fb5f), so nobody's tenses jump category on deploy: there is
    # no per-attempt history, so the window is min(10, practiced) long with the
    # lifetime ratio of "1"s, kept in its category (backfill_window). Unlike a
    # card's, a stat row is written by nothing but an attempt, so its
    # updated_at is an honest last-practiced time.
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT id, times_practiced, times_correct, updated_at "
            "FROM conjugation_stats WHERE times_practiced > 0"
        )
    ).fetchall()
    for row in rows:
        bind.execute(
            sa.text(
                "UPDATE conjugation_stats "
                "SET recent_results = :r, last_practiced_at = :t WHERE id = :id"
            ),
            {
                "r": backfill_window(row.times_practiced, row.times_correct),
                "t": row.updated_at,
                "id": row.id,
            },
        )


def downgrade():
    with op.batch_alter_table("conjugation_stats", schema=None) as batch_op:
        batch_op.drop_column("last_practiced_at")
        batch_op.drop_column("recent_results")
