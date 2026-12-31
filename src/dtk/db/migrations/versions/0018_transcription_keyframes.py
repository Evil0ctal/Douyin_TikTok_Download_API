"""Add keyframes to a transcription: the settings asked for, the frames, the error.

Three columns, all nullable or defaulted, so an existing row reads exactly as it
did: a transcription made before this revision asked for no keyframes and has
none.

The in-flight index gains the keyframe settings, and that is the part that
matters. `ux_transcriptions_in_flight` is what stops a second live transcription
of the same file with the same settings; without the new column, a request that
asked for keyframes would join one that did not and come back with a transcript
and no frames - silently, because joining is the documented behaviour.

The options are compared as jsonb with NULL folded to an empty object, which is
the shape the other two nullable parts of that key already use. Off is NULL and
never `{}`, so the two cannot collide.

The downgrade restores the schema, not the data: frames already extracted are
derived files on a volume this migration cannot see, and they stay there.

Revision ID: 0018
Revises: 0017
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0018"
down_revision: str | Sequence[str] | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

IN_FLIGHT = "ux_transcriptions_in_flight"
LIVE = sa.text("state IN ('queued', 'running')")

#: Every column the index names, in the order it names them. Spelled once
#: because the upgrade and the downgrade both have to rebuild the same index.
_KEY = (
    "download_id",
    "source_sha256",
    "model",
    "normalization_requested",
    sa.text("COALESCE(normalizer, '')"),
    sa.text("COALESCE(normalization_failure_policy, '')"),
)
_KEYFRAMES = sa.text("COALESCE(keyframes_options, '{}'::jsonb)")


def _index(keyframes: bool) -> None:
    op.create_index(
        IN_FLIGHT,
        "transcriptions",
        [*_KEY, *([_KEYFRAMES] if keyframes else [])],
        unique=True,
        postgresql_where=LIVE,
    )


def upgrade() -> None:
    op.add_column(
        "transcriptions",
        sa.Column("keyframes_options", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.add_column(
        "transcriptions",
        sa.Column("keyframes", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.add_column("transcriptions", sa.Column("keyframes_error", sa.Text(), nullable=True))
    op.drop_index(IN_FLIGHT, table_name="transcriptions")
    _index(keyframes=True)


def downgrade() -> None:
    op.drop_index(IN_FLIGHT, table_name="transcriptions")
    _index(keyframes=False)
    op.drop_column("transcriptions", "keyframes_error")
    op.drop_column("transcriptions", "keyframes")
    op.drop_column("transcriptions", "keyframes_options")
