"""What the background jobs make of a post TikTok withholds from a guest (#858).

A stub in place of the post says nothing about whether the post exists, so the
availability sweep must not file it as gone, and a download of it has to name
the login it needs instead of "retry" or "not archived".
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from dtk.core.config import Config
from dtk.core.errors import IdentityLoginRequired
from dtk.worker.ops import archive_sweep, media_download
from tests.replay.support import load

CONTENT_ID = "7100000000000000006"


class StubFetch:
    """Answers every read with the classified stub, through the real parser."""

    async def fetch(self, *_args: Any, parse: Any, **_kwargs: Any) -> Any:
        parse(load("tiktok", "video_classified"))
        raise AssertionError("the stub parsed")


def deps() -> Any:
    return SimpleNamespace(
        config=Config.defaults,
        fetch=StubFetch(),
        downloader=SimpleNamespace(configured=True),
    )


async def test_the_availability_sweep_reaches_no_verdict() -> None:
    row = SimpleNamespace(platform="tiktok", content_id=CONTENT_ID)

    verdict, failure, halt = await archive_sweep._check(deps(), None, row)  # type: ignore[arg-type]

    assert verdict is None
    assert failure == f"{CONTENT_ID}: IDENTITY_LOGIN_REQUIRED"
    assert halt is False


@pytest.mark.parametrize(
    "archived",
    [None, SimpleNamespace(platform="tiktok", kind="video", media={"covers": []})],
    ids=["never archived", "archived without its video"],
)
async def test_a_download_with_nothing_to_fall_back_on_says_why(
    monkeypatch: pytest.MonkeyPatch, archived: Any
) -> None:
    download = SimpleNamespace(id=uuid.uuid4(), platform="tiktok", content_id=CONTENT_ID)
    reasons: list[str] = []

    async def stored(*_args: Any) -> Any:
        return archived

    async def queued(*_args: Any) -> Any:
        return download

    async def fail(_session: Any, _download_id: Any, reason: str) -> None:
        reasons.append(reason)

    monkeypatch.setattr(media_download.archive, "get", stored)
    monkeypatch.setattr(media_download.downloads, "get", queued)
    monkeypatch.setattr(media_download.downloads, "fail", fail)

    with pytest.raises(IdentityLoginRequired) as excinfo:
        await media_download.run(deps(), None, {"download_id": str(download.id)})  # type: ignore[arg-type]

    assert reasons == [str(excinfo.value)]
    assert "a valid login" in reasons[0]


async def test_archived_links_are_still_tried(monkeypatch: pytest.MonkeyPatch) -> None:
    """A photo post's slides open for anyone, whoever fetched them."""
    row = SimpleNamespace(platform="tiktok", kind="image_album", media={"images": [{"url": "x"}]})

    async def stored(*_args: Any) -> Any:
        return row

    monkeypatch.setattr(media_download.archive, "get", stored)
    download = SimpleNamespace(id=uuid.uuid4(), platform="tiktok", content_id=CONTENT_ID)

    source = await media_download._content(deps(), None, download, Config.defaults())  # type: ignore[arg-type]

    assert source.row is row
