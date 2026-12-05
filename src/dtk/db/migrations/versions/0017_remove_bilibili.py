"""Take Bilibili out of the database, and the download part it brought.

The platform is gone from the code, and what an instance collected from it has
nowhere left to go: no adapter reads its identities, no route serves its rows,
and a ``bilibili:read`` left on a key is a scope the enum can no longer parse.
So everything keyed to it is deleted here rather than left for each reader to
step around. Media files already on disk are not touched: they are the
operator's, and this migration cannot see the volume.

``media_downloads.part`` existed for Bilibili alone - no other platform uploads
a video in parts - so it goes too, and the in-flight index returns to one live
download per post, as it was before 0014. Every row that ever carried a part
was a Bilibili one and is deleted above it, so the narrower index cannot meet
two live parts of one post.

The downgrade restores the schema, not the data.

Revision ID: 0017
Revises: 0016
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017"
down_revision: str | Sequence[str] | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PLATFORM = "bilibili"
SCOPE = "bilibili:read"

PLATFORM_CHECK = "ck_identities_platform"
IN_FLIGHT = "ux_media_downloads_in_flight"
PART_CHECK = "ck_media_downloads_part"
LIVE = sa.text("state IN ('queued', 'running')")

#: Every table with a platform column. Transcriptions before downloads, which
#: they point at; content_snapshots is compressed after a week, and TimescaleDB
#: deletes from compressed chunks in place.
_PLATFORM_TABLES: tuple[str, ...] = (
    "request_log",
    "content_snapshots",
    "transcriptions",
    "media_downloads",
    "collection_items",
    "watchlist",
    "archived_contents",
    "archived_authors",
)


def _run(sql: str, **params: str) -> None:
    # Bound rather than inlined: text() reads `:read` in the scope as a bind
    # parameter of its own.
    op.execute(sa.text(sql).bindparams(**params))


def upgrade() -> None:
    # The events first: they carry no platform, only the identity they are about.
    _run(
        "DELETE FROM identity_events WHERE identity_id IN "
        "(SELECT id FROM identities WHERE platform = :platform)",
        platform=PLATFORM,
    )
    _run("DELETE FROM identities WHERE platform = :platform", platform=PLATFORM)
    for table in _PLATFORM_TABLES:
        _run(f"DELETE FROM {table} WHERE platform = :platform", platform=PLATFORM)
    _run("DELETE FROM tasks WHERE endpoint LIKE :prefix", prefix=f"{PLATFORM}.%")
    # Cast, because asyncpg binds a str as varchar and scopes is text[].
    _run(
        "UPDATE api_keys SET scopes = array_remove(scopes, CAST(:scope AS text)) "
        "WHERE CAST(:scope AS text) = ANY(scopes)",
        scope=SCOPE,
    )
    _run("DELETE FROM settings WHERE key LIKE :prefix", prefix=f"pool.{PLATFORM}.%")

    op.drop_constraint(PLATFORM_CHECK, "identities", type_="check")
    op.create_check_constraint(PLATFORM_CHECK, "identities", "platform IN ('douyin','tiktok')")

    op.drop_index(IN_FLIGHT, table_name="media_downloads")
    op.drop_constraint(PART_CHECK, "media_downloads", type_="check")
    op.drop_column("media_downloads", "part")
    op.create_index(
        IN_FLIGHT,
        "media_downloads",
        ["platform", "content_id"],
        unique=True,
        postgresql_where=LIVE,
    )


def downgrade() -> None:
    op.drop_index(IN_FLIGHT, table_name="media_downloads")
    op.add_column("media_downloads", sa.Column("part", sa.Integer(), nullable=True))
    op.create_check_constraint(PART_CHECK, "media_downloads", "part IS NULL OR part > 1")
    op.create_index(
        IN_FLIGHT,
        "media_downloads",
        ["platform", "content_id", sa.text("COALESCE(part, 1)")],
        unique=True,
        postgresql_where=LIVE,
    )

    op.drop_constraint(PLATFORM_CHECK, "identities", type_="check")
    op.create_check_constraint(
        PLATFORM_CHECK, "identities", "platform IN ('douyin','tiktok','bilibili')"
    )
