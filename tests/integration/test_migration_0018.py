"""0018 adds the keyframe columns and widens the in-flight index to name them.

Run against a throwaway database of its own, migrated to 0017 and seeded there,
because the shared one is already at the head: the step under test rebuilds the
unique index that decides when two requests are the same request, and it has to
meet the rows an instance on 0017 really holds.

The index is the part worth a test of its own. Without the new column in its
key, a request that asked for keyframes would join a live transcription that
did not, and come back with a transcript and no frames - silently, because
joining is the documented behaviour.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from dtk.db import migrate
from tests.integration.conftest import TEST_DATABASE_URL

pytestmark = pytest.mark.integration

DATABASE = "dtk_migration_0018"
DOWNLOAD = uuid.uuid4()
DIGEST = "b" * 64

#: One live transcription of one downloaded file, as an instance on 0017 holds
#: it: no keyframe columns exist yet, so it is a request that asked for none.
SEED: tuple[str, ...] = (
    "INSERT INTO media_downloads "
    "(id, platform, content_id, author_uid, directory, state) VALUES "
    "(:download, 'douyin', '7408915107113127220', 'MS4wLjABAAAAseed', "
    "'douyin/MS4wLjABAAAAseed/7408915107113127220', 'done')",
    "INSERT INTO transcriptions "
    "(download_id, platform, content_id, state, model, source_name, source_sha256, source_bytes) "
    "VALUES (:download, 'douyin', '7408915107113127220', 'running', 'm', 'video.mp4', :digest, 1024)",
)

LIVE = (
    "INSERT INTO transcriptions "
    "(download_id, platform, content_id, state, model, source_name, source_sha256, source_bytes, "
    "keyframes_options) VALUES "
    "(:download, 'douyin', '7408915107113127220', 'running', 'm', 'video.mp4', :digest, 1024, "
    "CAST(:options AS jsonb))"
)

COLUMNS = (
    "SELECT count(*) FROM information_schema.columns "
    "WHERE table_name = 'transcriptions' AND column_name = :column"
)


@pytest_asyncio.fixture
async def throwaway() -> AsyncIterator[str]:
    """A database of this test's own on the fixture server, dropped afterwards."""
    admin = create_async_engine(TEST_DATABASE_URL, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    try:
        async with admin.connect() as conn:
            await conn.execute(text(f"DROP DATABASE IF EXISTS {DATABASE} WITH (FORCE)"))
            await conn.execute(text(f"CREATE DATABASE {DATABASE}"))
    except Exception as exc:
        await admin.dispose()
        pytest.skip(f"test PostgreSQL unavailable ({exc}); run `make fixtures-up`")
    try:
        yield (
            make_url(TEST_DATABASE_URL).set(database=DATABASE).render_as_string(hide_password=False)
        )
    finally:
        async with admin.connect() as conn:
            await conn.execute(text(f"DROP DATABASE IF EXISTS {DATABASE} WITH (FORCE)"))
        await admin.dispose()


async def _migrate(url: str, revision: str) -> None:
    # migrate.upgrade starts an event loop of its own inside env.py.
    await asyncio.to_thread(migrate.upgrade, url, revision)


async def _count(engine: AsyncEngine, sql: str, **params: object) -> int:
    async with engine.connect() as conn:
        return int((await conn.execute(text(sql), params)).scalar_one())


async def _live(engine: AsyncEngine, options: str | None) -> None:
    async with engine.begin() as conn:
        await conn.execute(text(LIVE), {"download": DOWNLOAD, "digest": DIGEST, "options": options})


async def test_a_row_from_0017_reads_as_one_that_asked_for_nothing(throwaway: str) -> None:
    await _migrate(throwaway, "0017")
    engine = create_async_engine(throwaway, poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(SEED[0]), {"download": DOWNLOAD, "digest": DIGEST})
            await conn.execute(text(SEED[1]), {"download": DOWNLOAD, "digest": DIGEST})

        await _migrate(throwaway, "0018")

        for column in ("keyframes_options", "keyframes", "keyframes_error"):
            assert await _count(engine, COLUMNS, column=column) == 1, column
        async with engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT keyframes_options, keyframes, keyframes_error, text "
                        "FROM transcriptions"
                    )
                )
            ).one()
        assert row.keyframes_options is None
        assert row.keyframes is None
        assert row.keyframes_error is None
        assert row.text is None
    finally:
        await engine.dispose()


async def test_a_request_for_frames_is_not_the_same_request_as_one_without(
    throwaway: str,
) -> None:
    """The index names the settings, so the two live jobs can stand side by side."""
    await _migrate(throwaway, "0018")
    engine = create_async_engine(throwaway, poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(SEED[0]), {"download": DOWNLOAD, "digest": DIGEST})

        await _live(engine, None)
        await _live(engine, '{"max_frames": 32}')

        assert await _count(engine, "SELECT count(*) FROM transcriptions") == 2
        # The same settings twice is still one request, and still refused.
        with pytest.raises(IntegrityError):
            await _live(engine, '{"max_frames": 32}')
        # So is off twice, which is what folding NULL to '{}' is for.
        with pytest.raises(IntegrityError):
            await _live(engine, None)
    finally:
        await engine.dispose()


async def test_the_downgrade_restores_the_schema(throwaway: str) -> None:
    """The schema, not the data: frames already extracted stay on their volume."""
    await _migrate(throwaway, "0018")
    await asyncio.to_thread(migrate.downgrade, throwaway, "0017")
    engine = create_async_engine(throwaway, poolclass=NullPool)
    try:
        for column in ("keyframes_options", "keyframes", "keyframes_error"):
            assert await _count(engine, COLUMNS, column=column) == 0, column
        async with engine.connect() as conn:
            index = (
                await conn.execute(
                    text("SELECT indexdef FROM pg_indexes WHERE indexname = :name"),
                    {"name": "ux_transcriptions_in_flight"},
                )
            ).scalar_one()
        assert "keyframes" not in index
        # And a database back on 0017 still takes a transcription.
        async with engine.begin() as conn:
            await conn.execute(text(SEED[0]), {"download": DOWNLOAD, "digest": DIGEST})
            await conn.execute(text(SEED[1]), {"download": DOWNLOAD, "digest": DIGEST})
    finally:
        await engine.dispose()
