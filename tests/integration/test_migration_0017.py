"""0017 takes Bilibili out of a database that held it, and nothing else.

Run against a throwaway database of its own, migrated to 0016 and seeded there,
because the shared one is already at the head: the step under test deletes rows
and drops a column, and has to meet the rows an instance on 0016 really holds.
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

DATABASE = "dtk_migration_0017"
GONE = "bilibili"
KEPT = "douyin"

USER = uuid.uuid4()
KEY = uuid.uuid4()
GONE_IDENTITY = uuid.uuid4()
KEPT_IDENTITY = uuid.uuid4()
COLLECTION = uuid.uuid4()

#: What an instance on 0016 holds for both platforms, the one going and one
#: staying. Two live downloads of one Bilibili post, the first part and the
#: third, are the case only 0014's wider index allowed.
SEED: tuple[str, ...] = (
    "INSERT INTO users (id, username, password_hash) VALUES (:user, 'seed', 'x')",
    "INSERT INTO api_keys (id, user_id, name, prefix, key_hash, scopes) VALUES "
    "(:key, :user, 'seed', 'dtk_seed', 'x', ARRAY['douyin:read', 'bilibili:read', 'archive:read'])",
    "INSERT INTO identities (id, platform, cookies_encrypted, fingerprint, source) VALUES "
    "(:gone_identity, 'bilibili', decode('00', 'hex'), '{}', 'minted'), "
    "(:kept_identity, 'douyin', decode('00', 'hex'), '{}', 'minted')",
    "INSERT INTO identity_events (ts, identity_id, event) VALUES "
    "(now(), :gone_identity, 'minted'), (now(), :kept_identity, 'minted')",
    "INSERT INTO request_log (ts, request_id, platform, endpoint, outcome, duration_ms) VALUES "
    "(now(), gen_random_uuid(), 'bilibili', 'bilibili.content_detail', 'ok', 1), "
    "(now(), gen_random_uuid(), 'douyin', 'douyin.content_detail', 'ok', 1)",
    "INSERT INTO content_snapshots (ts, platform, content_type, content_id) VALUES "
    "(now(), 'bilibili', 'video', 'BV1xx411c7mD'), (now(), 'douyin', 'video', '7123456789012345678')",
    "INSERT INTO archived_authors (platform, uid, nickname, first_seen_at, last_seen_at) VALUES "
    "('bilibili', '946974', 'seed', now(), now()), ('douyin', 'MS4wLjABAAAAseed', 'seed', now(), now())",
    "INSERT INTO archived_contents "
    "(platform, content_id, kind, web_url, author_uid, first_seen_at, last_seen_at) VALUES "
    "('bilibili', 'BV1xx411c7mD', 'video', 'https://www.bilibili.com/video/BV1xx411c7mD', "
    "'946974', now(), now()), "
    "('douyin', '7123456789012345678', 'video', 'https://www.douyin.com/video/7123456789012345678', "
    "'MS4wLjABAAAAseed', now(), now())",
    "INSERT INTO media_downloads (platform, content_id, author_uid, directory, state, part) VALUES "
    "('bilibili', 'BV1xx411c7mD', '946974', 'bilibili/946974/BV1xx411c7mD', 'queued', NULL), "
    "('bilibili', 'BV1xx411c7mD', '946974', 'bilibili/946974/BV1xx411c7mD-p3', 'queued', 3), "
    "('douyin', '7123456789012345678', 'MS4wLjABAAAAseed', "
    "'douyin/MS4wLjABAAAAseed/7123456789012345678', 'queued', NULL)",
    "INSERT INTO transcriptions "
    "(platform, content_id, model, source_name, source_sha256, source_bytes) VALUES "
    "('bilibili', 'BV1xx411c7mD', 'm', 'video.mp4', 'x', 1), "
    "('douyin', '7123456789012345678', 'm', 'video.mp4', 'x', 1)",
    "INSERT INTO watchlist (platform, kind, target_id, interval_seconds) VALUES "
    "('bilibili', 'author', '946974', 3600), ('douyin', 'author', 'MS4wLjABAAAAseed', 3600)",
    "INSERT INTO collections (id, name) VALUES (:collection, 'seed')",
    "INSERT INTO collection_items (collection_id, platform, content_id) VALUES "
    "(:collection, 'bilibili', 'BV1xx411c7mD'), (:collection, 'douyin', '7123456789012345678')",
    "INSERT INTO tasks (endpoint, params) VALUES "
    "('bilibili.content_detail', '{}'), ('douyin.content_detail', '{}')",
    "INSERT INTO settings (key, value) VALUES "
    "('pool.bilibili.min_size', '0'), ('pool.douyin.min_size', '2')",
)

PLATFORM_TABLES: tuple[str, ...] = (
    "identities",
    "request_log",
    "content_snapshots",
    "archived_authors",
    "archived_contents",
    "media_downloads",
    "transcriptions",
    "watchlist",
    "collection_items",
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


async def test_bilibili_rows_go_and_the_other_platforms_stay(throwaway: str) -> None:
    await _migrate(throwaway, "0016")
    engine = create_async_engine(throwaway, poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            params = {
                "user": USER,
                "key": KEY,
                "gone_identity": GONE_IDENTITY,
                "kept_identity": KEPT_IDENTITY,
                "collection": COLLECTION,
            }
            for statement in SEED:
                await conn.execute(text(statement), params)

        await _migrate(throwaway, "0017")

        for table in PLATFORM_TABLES:
            sql = f"SELECT count(*) FROM {table} WHERE platform = :platform"
            assert await _count(engine, sql, platform=GONE) == 0, table
            assert await _count(engine, sql, platform=KEPT) == 1, table
        events = "SELECT count(*) FROM identity_events WHERE identity_id = :identity"
        assert await _count(engine, events, identity=GONE_IDENTITY) == 0
        assert await _count(engine, events, identity=KEPT_IDENTITY) == 1
        tasks = "SELECT count(*) FROM tasks WHERE endpoint LIKE :prefix"
        assert await _count(engine, tasks, prefix="bilibili.%") == 0
        assert await _count(engine, tasks, prefix="douyin.%") == 1
        settings = "SELECT count(*) FROM settings WHERE key = :key"
        assert await _count(engine, settings, key="pool.bilibili.min_size") == 0
        assert await _count(engine, settings, key="pool.douyin.min_size") == 1

        async with engine.connect() as conn:
            scopes = (
                await conn.execute(
                    text("SELECT scopes FROM api_keys WHERE id = :key"), {"key": KEY}
                )
            ).scalar_one()
            index = (
                await conn.execute(
                    text("SELECT indexdef FROM pg_indexes WHERE indexname = :name"),
                    {"name": "ux_media_downloads_in_flight"},
                )
            ).scalar_one()
        assert scopes == ["douyin:read", "archive:read"]
        assert "(platform, content_id)" in index
        assert "COALESCE" not in index
        part = (
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_name = 'media_downloads' AND column_name = 'part'"
        )
        assert await _count(engine, part) == 0

        with pytest.raises(IntegrityError):
            async with engine.begin() as conn:
                await conn.execute(
                    text(
                        "INSERT INTO identities (platform, cookies_encrypted, fingerprint, source) "
                        "VALUES ('bilibili', decode('00', 'hex'), '{}', 'minted')"
                    )
                )
    finally:
        await engine.dispose()


async def test_the_downgrade_restores_the_schema(throwaway: str) -> None:
    """The schema, not the data: a downgrade cannot bring deleted rows back."""
    await _migrate(throwaway, "0017")
    await asyncio.to_thread(migrate.downgrade, throwaway, "0016")
    engine = create_async_engine(throwaway, poolclass=NullPool)
    try:
        part = (
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_name = 'media_downloads' AND column_name = 'part'"
        )
        assert await _count(engine, part) == 1
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO identities (platform, cookies_encrypted, fingerprint, source) "
                    "VALUES ('bilibili', decode('00', 'hex'), '{}', 'minted')"
                )
            )
    finally:
        await engine.dispose()
