"""Deleting stored media, from the route down to the sidecar's answer.

The integration tests own the database half of these two endpoints. What is
here is the seam to the sidecar: which directories it is asked to remove, and
what the caller is told when it refuses. The stub refuses what the real one
does (``safeSegment`` in docker/downloader/safety.go), because #854 was a
directory this side built and that side would never accept.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from fastapi import Request
from sqlalchemy import Update
from sqlalchemy.dialects import postgresql

from dtk import media
from dtk.api.deps import Principal
from dtk.api.routes import archive as archive_routes
from dtk.api.routes import downloads as download_routes
from dtk.api.routes.schemas import ArchiveDelete
from dtk.core.config import Config
from dtk.core.errors import DownloaderDown, Internal, InvalidParam
from dtk.core.types import Scope, UserRole
from dtk.db.models import ArchivedContent, MediaDownload
from dtk.i18n.messages import render_error
from dtk.media import DownloaderClient
from dtk.services import downloads
from dtk.worker.ops import OperationDeps, media_download

CONTENT_ID = "7408915107113127220"
AUTHOR_UID = "MS4wLjABAAAAexample"
PLACEHOLDER = downloads.pending_directory("douyin", CONTENT_ID)
STORED = f"douyin/{AUTHOR_UID}/{CONTENT_ID}"

CALLER = Principal(
    user_id=uuid.uuid4(),
    role=UserRole.OPERATOR,
    scopes=frozenset({Scope.MEDIA_WRITE}),
    api_key_id=uuid.uuid4(),
    rate_limit_per_min=None,
)

SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class Sidecar:
    """The files endpoint of the downloader, refusing what the real one refuses."""

    def __init__(self) -> None:
        self.asked: list[list[str]] = []
        #: Answer this instead: a status and the sidecar's sentence.
        self.failure: tuple[int, str] | None = None
        self.reachable = True

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if not self.reachable:
            raise httpx.ConnectError("connection refused")
        paths = json.loads(request.content)["paths"]
        self.asked.append(paths)
        if self.failure is not None:
            return httpx.Response(self.failure[0], json={"error": self.failure[1]})
        removed: list[str] = []
        for path in paths:
            for segment in path.split("/"):
                if not SEGMENT.match(segment):
                    error = f'unsafe path segment "{segment}"'
                    return httpx.Response(400, json={"error": error, "removed": removed})
            removed.append(path)
        return httpx.Response(200, json={"freed_bytes": 2048, "removed": removed})


@pytest.fixture
def sidecar(monkeypatch: pytest.MonkeyPatch) -> Sidecar:
    stub = Sidecar()

    def client(base_url: str, **_kwargs: Any) -> DownloaderClient:
        return DownloaderClient(
            base_url, client=httpx.AsyncClient(transport=httpx.MockTransport(stub))
        )

    monkeypatch.setattr(media, "DownloaderClient", client)
    return stub


def record(directory: str, *, state: str = "failed", pinned: bool = False) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        directory=directory,
        state=state,
        pinned=pinned,
        files_removed_at=None,
    )


class Session:
    """Answers the one select each of these routes runs, and counts commits."""

    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.commits = 0

    async def execute(self, _statement: Any) -> Any:
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: self.rows))

    async def commit(self) -> None:
        self.commits += 1


def request_for(rows: list[Any], *, downloader_url: str = "http://downloader:9100") -> Request:
    settings = SimpleNamespace(downloader_url=downloader_url, downloader_token="")
    return cast(
        Request,
        SimpleNamespace(
            state=SimpleNamespace(request_id=uuid.uuid4(), db=Session(rows)),
            app=SimpleNamespace(state=SimpleNamespace(settings=settings)),
        ),
    )


@pytest.fixture
def marked(monkeypatch: pytest.MonkeyPatch) -> list[uuid.UUID]:
    """The rows marked as having no files, in place of the UPDATE that does it."""
    ids: list[uuid.UUID] = []

    async def get(session: Any, download_id: uuid.UUID) -> Any:
        return next((row for row in session.rows if row.id == download_id), None)

    async def mark(_session: Any, chosen: Any) -> int:
        ids.extend(chosen)
        return len(chosen)

    monkeypatch.setattr(downloads, "get", get)
    monkeypatch.setattr(downloads, "mark_evicted", mark)
    return ids


@pytest.fixture
def forgotten(monkeypatch: pytest.MonkeyPatch) -> list[uuid.UUID]:
    """The download records that went with a deleted post."""
    ids: list[uuid.UUID] = []

    async def forget(_session: Any, chosen: Any) -> int:
        ids.extend(chosen)
        return len(chosen)

    async def remove(_session: Any, keys: Any) -> int:
        return len(keys)

    monkeypatch.setattr(downloads, "forget", forget)
    monkeypatch.setattr(archive_routes.archive, "remove", remove)
    return ids


async def delete_post(request: Request) -> dict[str, Any]:
    items = [{"platform": "douyin", "content_id": CONTENT_ID}]
    response = await archive_routes.delete_archived(
        request, ArchiveDelete.model_validate({"items": items}), principal=CALLER
    )
    return cast(dict[str, Any], json.loads(response.body)["data"])


async def delete_files(request: Request, row: Any) -> dict[str, Any]:
    response = await download_routes.delete_download_files(
        request, download_id=row.id, principal=CALLER
    )
    return cast(dict[str, Any], json.loads(response.body)["data"])


class TestADownloadThatNeverFetched:
    """#854: its directory is the placeholder, and nothing was ever written there."""

    async def test_deleting_it_succeeds_without_asking_the_sidecar(
        self, sidecar: Sidecar, marked: list[uuid.UUID]
    ) -> None:
        """Every attempt at the post shares the placeholder, so all are marked:
        an unmarked row keeps being offered for deletion by the console."""
        first, second = record(PLACEHOLDER), record(PLACEHOLDER, state="cancelled")
        request = request_for([first, second])

        body = await delete_files(request, second)

        assert body == {"download_id": str(second.id), "downloads": 2, "freed_bytes": 0}
        assert sidecar.asked == []
        assert marked == [first.id, second.id]
        assert request.state.db.commits == 1

    async def test_it_needs_no_downloader_to_reach_nothing(self, marked: list[uuid.UUID]) -> None:
        row = record(PLACEHOLDER)
        body = await delete_files(request_for([row], downloader_url=""), row)
        assert body["downloads"] == 1
        assert marked == [row.id]

    @pytest.mark.parametrize("other", [{"state": "queued"}, {"pinned": True}])
    async def test_a_live_or_pinned_attempt_still_refuses(
        self, sidecar: Sidecar, marked: list[uuid.UUID], other: dict[str, Any]
    ) -> None:
        """A queued one is about to be adopted into a real directory."""
        row = record(PLACEHOLDER)
        with pytest.raises(InvalidParam):
            await delete_files(request_for([row, record(PLACEHOLDER, **other)]), row)
        assert marked == []

    async def test_it_does_not_block_deleting_the_whole_post(
        self, sidecar: Sidecar, forgotten: list[uuid.UUID]
    ) -> None:
        """A failed first attempt beside a stored retry. The sidecar removes in
        order and stops at the first refusal, so the stored files went, the call
        answered "nothing was deleted", and the post could never be deleted."""
        failed, stored = record(PLACEHOLDER), record(STORED, state="done")

        body = await delete_post(request_for([failed, stored]))

        assert body == {"deleted": 1, "downloads_removed": 2, "freed_bytes": 2048}
        assert sidecar.asked == [[STORED]]
        # The record goes with the post whether or not it had files.
        assert forgotten == [failed.id, stored.id]


class OneDownload(Session):
    """One stored row that the real UPDATEs apply to, and the post it is of.

    The writers are not stubbed here because which columns they set is the
    question. Conditions are not evaluated: there is only the one row.
    """

    def __init__(self, row: MediaDownload, post: ArchivedContent) -> None:
        super().__init__([row])
        self.post = post

    async def get(self, model: Any, _key: Any, **_kwargs: Any) -> Any:
        return self.post if model is ArchivedContent else self.rows[0]

    async def flush(self) -> None:
        return None

    async def execute(self, statement: Any) -> Any:
        if not isinstance(statement, Update):
            return await super().execute(statement)
        compiled = statement.compile(dialect=postgresql.dialect())
        assignments, _, _ = str(compiled).partition(" WHERE ")
        for column, value in re.findall(r"(\w+)=(now\(\)|%\(\w+\)s)", assignments):
            now = value == "now()"
            setattr(self.rows[0], column, datetime.now(UTC) if now else compiled.params[column])
        return SimpleNamespace(rowcount=1)


class Transfer:
    """The jobs half of the downloader: takes one job and stores its video."""

    configured = True

    async def submit(self, _payload: dict[str, Any]) -> None:
        return None

    async def job(self, _job_id: str) -> dict[str, Any]:
        item = {"name": "video.mp4", "kind": "video", "state": "done", "bytes": 2048}
        return {"state": "done", "bytes_total": 2048, "items": [item]}


class TestADeletedDownloadWhoseTaskStillRuns:
    """Cancelling settles the row and not the task, which may be queued or
    waiting on the fetch. The row could be deleted in between, and the run then
    stored files under a row that said they were gone: no delete, post delete or
    sweep looks at such a row again, so the bytes stayed for good.
    """

    @pytest.mark.parametrize("archived", [False, True])
    async def test_the_files_it_stores_can_be_deleted(
        self, sidecar: Sidecar, archived: bool
    ) -> None:
        row = MediaDownload(
            id=uuid.uuid4(),
            platform="douyin",
            content_id=CONTENT_ID,
            author_uid=AUTHOR_UID if archived else "",
            directory=STORED if archived else PLACEHOLDER,
            state="cancelled",
            pinned=False,
        )
        post = ArchivedContent(
            platform="douyin",
            content_id=CONTENT_ID,
            author_uid=AUTHOR_UID,
            kind="video",
            media={"video": {"url": "https://v26-web.douyinvod.com/video.mp4"}},
            last_seen_at=datetime.now(UTC),
        )
        request = request_for([row])
        session = request.state.db = OneDownload(row, post)
        await delete_files(request, row)
        assert row.files_removed_at is not None
        sidecar.asked.clear()

        deps = SimpleNamespace(config=Config.defaults, downloader=Transfer(), fetch=None)
        await media_download.run(
            cast(OperationDeps, deps), cast(Any, session), {"download_id": str(row.id)}
        )

        assert (row.state, row.directory, row.bytes_total) == ("done", STORED, 2048)
        assert row.files_removed_at is None
        assert await downloads.directories_for(cast(Any, session), [("douyin", CONTENT_ID)]) == (
            [STORED],
            [row.id],
        )
        body = await delete_files(request, row)
        assert body["freed_bytes"] == 2048
        assert sidecar.asked == [[STORED]]

    async def test_a_row_that_started_meanwhile_is_not_marked(self) -> None:
        """The same row by the other order: the run starts while the sidecar is
        still removing the directory, after the delete saw nothing running."""
        statements: list[Any] = []

        class Recorder:
            async def execute(self, statement: Any) -> Any:
                statements.append(statement)
                return SimpleNamespace(rowcount=0)

        await downloads.mark_evicted(cast(Any, Recorder()), [uuid.uuid4()])

        (statement,) = statements
        compiled = statement.compile(dialect=postgresql.dialect())
        assert "media_downloads.state NOT IN" in str(compiled)
        assert list(downloads.LIVE_STATES) in list(compiled.params.values())


class TestWhatTheCallerIsTold:
    async def test_a_refusal_is_not_reported_as_silence(
        self, sidecar: Sidecar, marked: list[uuid.UUID]
    ) -> None:
        """Calling it silence sends the operator to restart a healthy container."""
        sidecar.failure = (401, "unauthorized")
        row = record(STORED, state="done")

        with pytest.raises(Internal) as caught:
            await delete_files(request_for([row]), row)

        assert caught.value.details == {"cause": "downloader_refused", "refusal": "unauthorized"}
        for language in ("en", "zh"):
            assert "unauthorized" in render_error(caught.value, language)
        assert marked == []

    async def test_the_same_goes_for_deleting_a_post(
        self, sidecar: Sidecar, forgotten: list[uuid.UUID]
    ) -> None:
        sidecar.failure = (401, "unauthorized")
        with pytest.raises(Internal) as caught:
            await delete_post(request_for([record(STORED, state="done")]))
        assert caught.value.details["cause"] == "downloader_refused"
        assert forgotten == []

    async def test_silence_still_is(self, sidecar: Sidecar, marked: list[uuid.UUID]) -> None:
        sidecar.reachable = False
        row = record(STORED, state="done")
        with pytest.raises(DownloaderDown):
            await delete_files(request_for([row]), row)
        assert marked == []

    async def test_a_server_error_is_a_service_that_is_down(
        self, sidecar: Sidecar, marked: list[uuid.UUID]
    ) -> None:
        sidecar.failure = (502, "bad gateway")
        row = record(STORED, state="done")
        with pytest.raises(DownloaderDown):
            await delete_files(request_for([row]), row)
        assert marked == []
