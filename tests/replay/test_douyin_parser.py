"""Replay tests for the Douyin parsers.

Every fixture is parsed and asserted field by field. Coverage alone proves
nothing here: a test that walks every branch without asserting values passes
while the parser silently drops half the payload, which is the exact failure
``docs/design/13-testing.md`` is written against.
"""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

import pytest

from dtk.core.errors import (
    ErrorCode,
    InvalidParam,
    UnsupportedContent,
    UpstreamChanged,
    UpstreamRiskControl,
)
from dtk.core.types import ContentKind, Platform
from dtk.models import AuthorStats, ContentStats
from dtk.platforms.douyin import ADAPTER, endpoints, parser
from tests.replay.support import FETCHED_AT, load, nulled, without

PLATFORM = "douyin"

SEC_UID = "MS4wLjABAAAA_SYNTHETIC_DOUYIN_AUTHOR_0001"
NORMAL_ID = "7000000000000000001"
ALBUM_ID = "7000000000000000002"
DELETED_ID = "7000000000000000003"
PRIVATE_ID = "7000000000000000004"
LONG_ID = "7000000000000000005"
LIVE_ID = "7000000000000000006"

AVATAR = (
    "https://p3-pc-sign.example-cdn.invalid/aweme/1080x1080/douyin-avatar/synthetic-author-01.jpeg"
)


def fixture(name: str) -> dict:
    return load(PLATFORM, name)


# --------------------------------------------------------------------------
# Content detail: the happy path, asserted exhaustively
# --------------------------------------------------------------------------


def test_content_model_has_no_unasserted_fields() -> None:
    """Guard: adding a Content field must force these tests to be updated."""
    from dtk.models import Content

    assert set(Content.model_fields) == {
        "platform",
        "content_id",
        "kind",
        "web_url",
        "title",
        "description",
        "created_at",
        "duration_ms",
        "is_deleted",
        "is_private",
        "author",
        "stats",
        "media",
        "music",
        "tags",
        "location",
        "fetched_at",
        "raw",
    }


def test_video_normal_every_field() -> None:
    payload = fixture("video_normal")
    content = parser.parse_content(payload, fetched_at=FETCHED_AT)

    assert content.platform is Platform.DOUYIN
    assert content.content_id == NORMAL_ID
    assert content.kind is ContentKind.VIDEO
    assert content.web_url == f"https://www.douyin.com/video/{NORMAL_ID}"
    # Douyin has one desc field: first line is the title, the whole text is the
    # description.
    assert content.title == "Sunrise over the harbour"
    assert content.description == (
        "Sunrise over the harbour\nShot on a very cold morning #sunrise #harbour"
    )
    assert content.created_at == datetime(2024, 5, 20, 10, 13, 20, tzinfo=UTC)
    assert content.duration_ms == 15320
    assert content.is_deleted is False
    assert content.is_private is False
    assert content.tags == ["sunrise", "harbour"]
    assert content.location == "Synthetic Harbour Lookout"
    assert content.fetched_at == FETCHED_AT
    assert content.raw == payload["aweme_detail"]

    author = content.author
    assert author.platform is Platform.DOUYIN
    # The stable key is sec_uid, never the rotating numeric uid.
    assert author.uid == SEC_UID
    assert author.unique_id == "synthetic_creator"
    assert author.nickname == "Synthetic Creator"
    assert author.signature == "Fixture account for tests. Not a real person."
    assert author.avatar is not None
    assert author.avatar.url == AVATAR
    assert len(author.avatar.urls) == 2
    assert author.avatar.width == 720
    assert author.avatar.height == 720
    assert author.web_url == f"https://www.douyin.com/user/{SEC_UID}"
    assert author.verified is False
    assert author.stats == AuthorStats(
        follower_count=128400,
        following_count=42,
        content_count=213,
        total_digg=3894512,
    )
    # Nested authors do not duplicate the payload; only a standalone profile
    # parse carries raw.
    assert author.raw is None

    assert content.stats == ContentStats(
        # Douyin's web API always reports 0 plays. That is a placeholder, not a
        # measurement, so it normalizes to None.
        play_count=None,
        digg_count=98230,
        comment_count=1284,
        share_count=3020,
        collect_count=5121,
    )

    media = content.media
    assert [cover.url for cover in media.covers] == [
        "https://p3-pc-sign.example-cdn.invalid/tos-cn-p-0015/synthetic-normal-01-cover.jpeg",
        "https://p3-pc-sign.example-cdn.invalid/tos-cn-p-0015/synthetic-normal-01-origin-cover.jpeg",
        "https://p3-pc-sign.example-cdn.invalid/tos-cn-p-0015/synthetic-normal-01-dynamic-cover.webp",
    ]
    assert media.images == []
    assert media.video is not None
    assert media.video.url == (
        "https://v3-web.example-cdn.invalid/video/tos/cn/synthetic-normal-01/?ratio=1080p&a=6383"
    )
    # Every CDN mirror is kept: downloads go browser-to-CDN, so a client with
    # one dead link has nowhere to fall back to.
    assert len(media.video.urls) == 2
    assert media.video.width == 1080
    assert media.video.height == 1920
    assert media.video.format == "mp4"
    assert media.video.size_bytes == 4183220
    assert media.video.watermark is False
    # douyinvod.com answers 403 without it (#829), and a caller has to know.
    assert media.access.referer == "https://www.douyin.com/"
    assert media.access.session_bound is False
    assert media.video.bitrate is None

    assert [(s.bitrate, s.width, s.watermark) for s in media.streams] == [
        (2185330, 1080, False),
        (1120450, 720, False),
        (None, 1080, True),
    ]
    assert media.streams[-1].size_bytes == 4519880

    assert content.music is not None
    assert content.music.music_id == "6800000000000000001"
    assert content.music.title == "original sound - Synthetic Creator"
    assert content.music.author == "Synthetic Creator"
    assert content.music.duration_ms == 15000
    assert content.music.play_url == (
        "https://sf-web.example-cdn.invalid/obj/synthetic-music-01.mp3"
    )
    assert content.music.cover is not None


def test_image_album() -> None:
    content = parser.parse_content(fixture("video_image_album"), fetched_at=FETCHED_AT)

    assert content.content_id == ALBUM_ID
    assert content.kind is ContentKind.IMAGE_ALBUM
    # Albums live under /note/, not /video/.
    assert content.web_url == f"https://www.douyin.com/note/{ALBUM_ID}"
    assert content.title == "Six frames from the market"
    # An album has no duration; the contract says None, not 0.
    assert content.duration_ms is None
    assert content.media.video is None
    assert content.media.streams == []
    assert len(content.media.images) == 3
    assert content.media.images[0].url == (
        "https://p3-pc-sign.example-cdn.invalid/tos-cn-i-0813/synthetic-album-1.jpeg"
    )
    assert content.media.images[0].urls == [
        "https://p3-pc-sign.example-cdn.invalid/tos-cn-i-0813/synthetic-album-1.jpeg",
        "https://p9-pc-sign.example-cdn.invalid/tos-cn-i-0813/synthetic-album-1.jpeg",
    ]
    assert content.media.images[0].width == 1440
    assert content.media.images[0].height == 1920
    assert len(content.media.covers) == 3
    assert content.tags == ["filmphotography", "market"]
    assert content.location is None


def test_a_live_photo_slide_carries_its_clip() -> None:
    """#792: the clip behind each live photo was reachable only through
    ``include_raw``, which multiplies the response for one field.

    The fixture mixes two live slides around a still, because the clip hangs
    off the slide and not the post: the still in the middle keeps ``None``.
    """
    content = parser.parse_content(fixture("video_live_photo"), fetched_at=FETCHED_AT)

    assert content.kind is ContentKind.IMAGE_ALBUM
    assert content.web_url == f"https://www.douyin.com/note/{LIVE_ID}"
    # The post-level `video` of a post of slides plays its music. It is not a
    # clip and must not turn the album into a video.
    assert content.media.video is None
    assert content.media.streams == []
    assert content.duration_ms is None

    first, still, third = content.media.images
    assert first.video is not None
    clip = "tos-cn-ve-15/synthetic-live-clip-1/?a=6383"
    assert first.video.url == f"https://v5-dy-o.example-cdn.invalid/video/tos/cn/{clip}"
    assert first.video.urls == [
        f"https://v5-dy-o.example-cdn.invalid/video/tos/cn/{clip}",
        f"https://v3-dy-o.example-cdn.invalid/video/tos/cn/{clip}",
        "https://www.example-cdn.invalid/aweme/v1/play/?video_id=v0300fg10000synthetic000live1",
    ]
    assert (first.video.width, first.video.height) == (720, 1280)
    assert first.video.size_bytes == 620001
    assert first.video.watermark is False
    # The still is untouched beside it: its own picture at its own size.
    assert first.url.endswith("synthetic-live-1~tplv-dy-aweme-images:q75.webp")
    assert (first.width, first.height) == (1080, 1920)

    assert still.video is None
    assert still.url.endswith("synthetic-live-2~tplv-dy-aweme-images:q75.webp")
    assert third.video is not None
    assert "synthetic-live-clip-3" in third.video.url


def test_an_album_of_stills_has_no_clips() -> None:
    content = parser.parse_content(fixture("video_image_album"), fetched_at=FETCHED_AT)
    assert [image.video for image in content.media.images] == [None, None, None]


def test_a_clip_slide_without_a_picture_shows_its_clips_cover() -> None:
    """#847: an album can hold video clips beside its stills.

    A clip slide is ``clip_type: 4``, with the clip under its own ``video`` the
    way a live photo's is. Most also carry a picture; some send ``uri: ""`` and
    ``url_list: []``, and the clip's cover is then the slide's only picture.
    That empty list failed every list of posts that held one.
    """
    content = parser.parse_content(fixture("video_mixed_album"), fetched_at=FETCHED_AT)

    assert content.kind is ContentKind.IMAGE_ALBUM
    assert content.media.video is None
    first, second, still = content.media.images

    assert first.url == (
        "https://p3-pc-sign.example-cdn.invalid/tos-cn-p-0015/"
        "synthetic-mixed-cover-1~tplv-dy-resize-origshort-autoq-75:330.jpeg"
    )
    assert len(first.urls) == 2
    assert (first.width, first.height) == (720, 1280)
    assert first.video is not None
    assert "synthetic-mixed-clip-1" in first.video.url
    assert first.video.size_bytes == 1724001

    # A picture of its own wins over the cover.
    assert second.url.endswith("synthetic-mixed-2~tplv-dy-aweme-images:q75.webp")
    assert second.video is not None
    assert "synthetic-mixed-clip-2" in second.video.url

    assert still.video is None
    assert (still.width, still.height) == (1440, 2537)


@pytest.mark.parametrize(
    "change",
    [
        lambda p: without(p, "aweme_detail.images[0].video"),
        lambda p: without(p, "aweme_detail.images[0].video.cover"),
        lambda p: nulled(p, "aweme_detail.images[0].video.cover.url_list"),
    ],
)
def test_a_slide_with_no_picture_anywhere_still_raises(
    change: Callable[[dict[str, Any]], dict[str, Any]],
) -> None:
    """The cover is a fallback for a clip, not a licence to drop a slide."""
    with pytest.raises(UpstreamChanged) as excinfo:
        parser.parse_content(change(fixture("video_mixed_album")), fetched_at=FETCHED_AT)
    assert excinfo.value.path == "aweme_detail.images[0].url_list"


@pytest.mark.parametrize(
    ("change", "path"),
    [
        (lambda p: without(p, "aweme_detail.images[2].video"), "aweme_detail.images[2].video"),
        (lambda p: nulled(p, "aweme_detail.images[2].video"), "aweme_detail.images[2].video"),
        (
            lambda p: without(p, "aweme_detail.images[2].video.play_addr"),
            "aweme_detail.images[2].video.play_addr",
        ),
        (
            lambda p: nulled(p, "aweme_detail.images[2].video.play_addr.url_list"),
            "aweme_detail.images[2].video.play_addr.url_list",
        ),
    ],
)
def test_a_live_slide_without_its_clip_raises(
    change: Callable[[dict[str, Any]], dict[str, Any]], path: str
) -> None:
    """A slide that says it is live and has no clip is a changed shape.

    Returning the still alone is the half answer #792 was about, and it is
    the kind that goes unnoticed: the album still parses, it just stops moving.
    """
    with pytest.raises(UpstreamChanged) as excinfo:
        parser.parse_content(change(fixture("video_live_photo")), fetched_at=FETCHED_AT)
    assert excinfo.value.path == path


def test_a_private_live_album_parses_without_its_clips() -> None:
    """Restricted posts lose their media, clips included, and that is no change."""
    payload = without(fixture("video_live_photo"), "aweme_detail.images[0].video")
    payload["aweme_detail"]["status"]["private_status"] = 1
    content = parser.parse_content(payload, fetched_at=FETCHED_AT)
    assert content.is_private is True
    assert content.media.images[0].video is None


def test_deleted_video_parses_instead_of_raising() -> None:
    """A withdrawn post loses its media URLs but is still a real answer.

    Requiring media here would report 'the platform changed' every time someone
    looks up a deleted video, and send users to file a bug report.
    """
    content = parser.parse_content(fixture("video_deleted"), fetched_at=FETCHED_AT)

    assert content.content_id == DELETED_ID
    assert content.is_deleted is True
    assert content.is_private is False
    assert content.title == ""
    assert content.description == ""
    assert content.media.video is None
    assert content.media.streams == []
    assert content.media.images == []
    assert len(content.media.covers) == 1
    # Duration 0 on a deleted post is a placeholder, not a zero-length video.
    assert content.duration_ms is None
    assert content.stats == ContentStats(
        play_count=None,
        digg_count=0,
        comment_count=0,
        share_count=0,
        collect_count=0,
    )
    # The abbreviated author in this response carries no counters at all.
    assert content.author.stats is None
    assert content.music is None


def test_private_video_parses_instead_of_raising() -> None:
    content = parser.parse_content(fixture("video_private"), fetched_at=FETCHED_AT)

    assert content.content_id == PRIVATE_ID
    assert content.is_private is True
    assert content.is_deleted is False
    assert content.media.video is None
    assert content.duration_ms == 8100
    assert content.stats.digg_count == 2


def test_long_description_with_emoji_and_hashtags() -> None:
    content = parser.parse_content(fixture("video_long_desc"), fetched_at=FETCHED_AT)

    assert content.content_id == LONG_ID
    assert content.title == "Day 12 of the road trip \U0001f305\U0001f697"
    assert content.description.startswith("Day 12 of the road trip")
    assert content.description.endswith("#dayinthelife")
    assert "\n" in content.description
    assert "☕️" in content.description
    # Hashtags come from text_extra, in order, without the leading '#'.
    assert content.tags == [
        "roadtrip",
        "vanlife",
        "sunrise",
        "coffee",
        "travel",
        "dayinthelife",
    ]
    assert content.duration_ms == 183000


# --------------------------------------------------------------------------
# Author profile
# --------------------------------------------------------------------------


def test_user_profile() -> None:
    payload = fixture("user_profile")
    author = parser.parse_author(payload)

    assert author.platform is Platform.DOUYIN
    assert author.uid == SEC_UID
    assert author.unique_id == "synthetic_creator"
    assert author.nickname == "Synthetic Creator"
    assert author.signature == "Fixture account for tests. Not a real person."
    assert author.avatar is not None and author.avatar.url == AVATAR
    assert author.web_url == f"https://www.douyin.com/user/{SEC_UID}"
    assert author.verified is False
    assert author.stats == AuthorStats(
        follower_count=128400,
        following_count=42,
        content_count=213,
        total_digg=3894512,
    )
    # A standalone profile parse keeps the payload for later re-derivation.
    assert author.raw == payload["user"]


def test_unique_id_falls_back_to_short_id() -> None:
    payload = fixture("user_profile")
    payload["user"]["unique_id"] = ""
    author = parser.parse_author(payload)
    assert author.unique_id == "88881111"


def test_custom_verify_marks_the_author_verified() -> None:
    payload = fixture("user_profile")
    payload["user"]["custom_verify"] = "Synthetic verified badge"
    assert parser.parse_author(payload).verified is True


# --------------------------------------------------------------------------
# Author post list
# --------------------------------------------------------------------------


def test_user_posts_page1() -> None:
    page = parser.parse_author_posts(fixture("user_posts_page1"), fetched_at=FETCHED_AT)

    assert [item.content_id for item in page.items] == [NORMAL_ID, ALBUM_ID]
    assert [item.kind for item in page.items] == [
        ContentKind.VIDEO,
        ContentKind.IMAGE_ALBUM,
    ]
    # The cursor is Douyin's max_cursor timestamp, stringified and opaque.
    assert page.cursor == "1716300000000"
    assert page.has_more is True
    assert all(item.fetched_at == FETCHED_AT for item in page.items)


def test_last_post_page_has_no_cursor() -> None:
    payload = fixture("user_posts_page1")
    payload["has_more"] = 0
    page = parser.parse_author_posts(payload, fetched_at=FETCHED_AT)
    assert page.has_more is False
    assert page.cursor is None


def test_empty_post_list_is_not_risk_control() -> None:
    """A creator with no posts is a legitimate answer, not a block."""
    payload = fixture("user_posts_page1")
    payload["aweme_list"] = []
    payload["has_more"] = 0
    page = parser.parse_author_posts(payload, fetched_at=FETCHED_AT)
    assert page.items == []
    assert page.has_more is False


# --------------------------------------------------------------------------
# Comments
# --------------------------------------------------------------------------


def test_comments_with_replies() -> None:
    page = parser.parse_comments(fixture("comments_with_replies"))

    assert page.has_more is True
    assert page.cursor == "20"
    assert len(page.items) == 2

    first = page.items[0]
    assert first.platform is Platform.DOUYIN
    assert first.comment_id == "7000000000000001001"
    assert first.content_id == NORMAL_ID
    # reply_id "0" means top level, which normalizes to None.
    assert first.parent_id is None
    assert first.text == "That sunrise is unreal."
    assert first.created_at == datetime(2024, 5, 20, 10, 30, 0, tzinfo=UTC)
    assert first.digg_count == 420
    assert first.reply_count == 2
    assert first.is_author_liked is True
    assert first.is_pinned is True
    assert first.author.uid == "MS4wLjABAAAA_SYNTHETIC_DOUYIN_VIEWER_0010"
    assert first.author.unique_id == "synthetic_viewer_a"
    assert first.author.nickname == "Synthetic Viewer A"
    assert first.author.stats is None

    second = page.items[1]
    assert second.comment_id == "7000000000000001002"
    assert second.is_pinned is False
    assert second.is_author_liked is False
    assert second.reply_count == 0
    assert second.digg_count == 3


def test_inline_reply_previews_are_available_separately() -> None:
    """The reply previews are real data, but not part of the comment page.

    Folding them into ``items`` would duplicate whatever the reply endpoint
    returns on the next call.
    """
    payload = fixture("comments_with_replies")
    assert [c.comment_id for c in parser.parse_comments(payload).items] == [
        "7000000000000001001",
        "7000000000000001002",
    ]
    previews = parser.parse_reply_previews(payload)
    assert [c.comment_id for c in previews] == [
        "7000000000000001101",
        "7000000000000001102",
    ]
    assert all(c.parent_id == "7000000000000001001" for c in previews)
    assert previews[1].author.uid == SEC_UID
    assert previews[1].is_author_liked is True


def test_comment_replies_page() -> None:
    page = parser.parse_comment_replies(
        fixture("comment_replies_page1"),
        content_id=NORMAL_ID,
        parent_id="7000000000000001001",
    )

    assert page.has_more is False
    assert page.cursor is None
    assert [c.comment_id for c in page.items] == [
        "7000000000000001101",
        "7000000000000001102",
    ]
    assert all(c.parent_id == "7000000000000001001" for c in page.items)
    assert all(c.content_id == NORMAL_ID for c in page.items)
    assert page.items[0].created_at == datetime(2024, 5, 20, 10, 53, 20, tzinfo=UTC)


def test_comment_falls_back_to_the_caller_supplied_content_id() -> None:
    payload = fixture("comment_replies_page1")
    for comment in payload["comments"]:
        del comment["aweme_id"]
    page = parser.parse_comment_replies(payload, content_id=NORMAL_ID)
    assert all(c.content_id == NORMAL_ID for c in page.items)


def test_comment_without_any_content_id_raises() -> None:
    payload = fixture("comment_replies_page1")
    for comment in payload["comments"]:
        del comment["aweme_id"]
    with pytest.raises(UpstreamChanged) as excinfo:
        parser.parse_comment_replies(payload)
    assert excinfo.value.path == "comments[0].aweme_id"


# --------------------------------------------------------------------------
# Risk control: a block is not a schema change
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "signal"),
    [
        ("risk_control_empty", "empty:aweme_detail"),
        ("risk_control_captcha", "status_code:10000"),
    ],
)
def test_risk_control_is_reported_as_risk_control(name: str, signal: str) -> None:
    payload = fixture(name)
    assert parser.detect_risk_control(payload) == signal
    with pytest.raises(UpstreamRiskControl) as excinfo:
        parser.parse_content(payload, fetched_at=FETCHED_AT)
    # Retryable, unlike UPSTREAM_CHANGED. Conflating the two is what made V4
    # users retry forever on real bugs.
    assert excinfo.value.code is ErrorCode.UPSTREAM_RISK_CONTROL
    assert excinfo.value.retryable is True
    assert excinfo.value.details["signal"] == signal


def test_healthy_payloads_carry_no_risk_signal() -> None:
    for name in ("video_normal", "user_profile", "user_posts_page1", "comments_with_replies"):
        assert parser.detect_risk_control(fixture(name)) is None


def test_deleted_video_is_not_mistaken_for_risk_control() -> None:
    """Cooling an identity because a video was deleted is the worst outcome."""
    assert parser.detect_risk_control(fixture("video_deleted")) is None


# --------------------------------------------------------------------------
# Truncated responses: UpstreamChanged with the exact missing path
# --------------------------------------------------------------------------

_CONTENT_REQUIRED = [
    "aweme_detail",
    "aweme_detail.aweme_id",
    "aweme_detail.desc",
    "aweme_detail.status",
    "aweme_detail.statistics",
    "aweme_detail.author",
    "aweme_detail.author.sec_uid",
    "aweme_detail.author.nickname",
    "aweme_detail.video.play_addr",
]


@pytest.mark.parametrize("path", _CONTENT_REQUIRED)
def test_missing_content_field_raises_with_path(path: str) -> None:
    payload = fixture("video_normal")
    with pytest.raises(UpstreamChanged) as excinfo:
        parser.parse_content(without(payload, path), fetched_at=FETCHED_AT)
    assert excinfo.value.path == path
    assert excinfo.value.code is ErrorCode.UPSTREAM_CHANGED
    # A schema change is a project bug: retrying cannot help.
    assert excinfo.value.retryable is False
    assert excinfo.value.details["path"] == path


@pytest.mark.parametrize("path", [p for p in _CONTENT_REQUIRED if p != "aweme_detail"])
def test_nulled_content_field_raises_with_path(path: str) -> None:
    """A nulled field is as broken as a dropped one."""
    payload = fixture("video_normal")
    with pytest.raises(UpstreamChanged) as excinfo:
        parser.parse_content(nulled(payload, path), fetched_at=FETCHED_AT)
    assert excinfo.value.path == path


def test_missing_video_block_reports_the_video_path() -> None:
    payload = without(fixture("video_normal"), "aweme_detail.video")
    with pytest.raises(UpstreamChanged) as excinfo:
        parser.parse_content(payload, fetched_at=FETCHED_AT)
    assert excinfo.value.path == "aweme_detail.video"


def test_album_with_an_unreadable_image_raises() -> None:
    payload = fixture("video_image_album")
    payload["aweme_detail"]["images"][1]["url_list"] = []
    with pytest.raises(UpstreamChanged) as excinfo:
        parser.parse_content(payload, fetched_at=FETCHED_AT)
    assert excinfo.value.path == "aweme_detail.images[1].url_list"


@pytest.mark.parametrize("path", ["user", "user.sec_uid", "user.nickname"])
def test_missing_author_field_raises_with_path(path: str) -> None:
    payload = fixture("user_profile")
    if path == "user":
        # An emptied user object is a block, not a schema change; drop the key
        # entirely to test the structural path.
        del payload["user"]
        with pytest.raises(UpstreamChanged) as excinfo:
            parser.parse_author(payload)
        assert excinfo.value.path == "user"
        return
    with pytest.raises(UpstreamChanged) as excinfo:
        parser.parse_author(without(payload, path))
    assert excinfo.value.path == path


@pytest.mark.parametrize("path", ["aweme_list", "has_more"])
def test_missing_post_list_field_raises_with_path(path: str) -> None:
    payload = fixture("user_posts_page1")
    with pytest.raises(UpstreamChanged) as excinfo:
        parser.parse_author_posts(without(payload, path), fetched_at=FETCHED_AT)
    assert excinfo.value.path == path


def test_post_list_claiming_more_without_a_cursor_raises() -> None:
    payload = without(fixture("user_posts_page1"), "max_cursor")
    with pytest.raises(UpstreamChanged) as excinfo:
        parser.parse_author_posts(payload, fetched_at=FETCHED_AT)
    assert excinfo.value.path == "max_cursor"


def test_broken_item_inside_a_post_list_reports_its_index() -> None:
    payload = without(fixture("user_posts_page1"), "aweme_list[1].aweme_id")
    with pytest.raises(UpstreamChanged) as excinfo:
        parser.parse_author_posts(payload, fetched_at=FETCHED_AT)
    assert excinfo.value.path == "aweme_list[1].aweme_id"


@pytest.mark.parametrize(
    "path",
    ["comments", "has_more", "comments[0].cid", "comments[0].text", "comments[0].user"],
)
def test_missing_comment_field_raises_with_path(path: str) -> None:
    payload = fixture("comments_with_replies")
    with pytest.raises(UpstreamChanged) as excinfo:
        parser.parse_comments(without(payload, path))
    assert excinfo.value.path == path


def test_a_null_item_in_the_post_list_is_reported_not_skipped() -> None:
    """A page that quietly comes back one item short is silent degradation."""
    payload = fixture("user_posts_page1")
    payload["aweme_list"].insert(1, None)
    with pytest.raises(UpstreamChanged) as excinfo:
        parser.parse_author_posts(payload, fetched_at=FETCHED_AT)
    assert excinfo.value.path == "aweme_list[1]"


def test_a_post_with_no_visible_comments_is_an_empty_page() -> None:
    """Measured 2026-11-02 on a post its author had made visible to themselves
    only: the detail answered `filter_reason: status_audit_self_see`, the
    comment list this. It was read as a changed schema - a 502 the demo's users
    retried eleven times on one post."""
    page = parser.parse_comments(
        {
            "status_code": 0,
            "comments": None,
            "has_more": 0,
            "extra": {"now": 1793601868000, "fatal_item_ids": None, "scenes": None},
            "log_pb": {"impr_id": "202611021444287A4FE48558C358000B6C"},
            "comment_insert_bars": None,
        }
    )
    assert page.items == []
    assert page.has_more is False
    assert page.cursor is None


def test_no_comment_list_while_claiming_more_is_still_a_changed_schema() -> None:
    """Only the empty shape is relaxed. A page that says there is more and
    carries nothing would page for ever on nothing."""
    with pytest.raises(UpstreamChanged) as excinfo:
        parser.parse_comments({"status_code": 0, "comments": None, "has_more": 1, "cursor": 5})
    assert excinfo.value.path == "comments"


def test_a_null_comment_is_reported_not_skipped() -> None:
    payload = fixture("comments_with_replies")
    payload["comments"].append(None)
    with pytest.raises(UpstreamChanged) as excinfo:
        parser.parse_comments(payload)
    assert excinfo.value.path == "comments[2]"


def test_comment_page_claiming_more_with_a_zero_cursor_raises() -> None:
    """Cursor 0 means 'first page': handing it back would page for ever."""
    payload = fixture("comments_with_replies")
    payload["cursor"] = 0
    with pytest.raises(UpstreamChanged) as excinfo:
        parser.parse_comments(payload)
    assert excinfo.value.path == "cursor"


def test_music_without_a_playable_url_still_parses() -> None:
    """A play_url container with no url_list must not crash the parser."""
    payload = fixture("video_normal")
    payload["aweme_detail"]["music"]["play_url"] = {"uri": "synthetic-music-01"}
    content = parser.parse_content(payload, fetched_at=FETCHED_AT)
    assert content.music is not None
    assert content.music.play_url is None
    assert content.music.title == "original sound - Synthetic Creator"

    payload["aweme_detail"]["music"]["play_url"] = {"url_list": None}
    assert parser.parse_content(payload, fetched_at=FETCHED_AT).music is not None


def test_comment_page_claiming_more_without_a_cursor_raises() -> None:
    payload = without(fixture("comments_with_replies"), "cursor")
    with pytest.raises(UpstreamChanged) as excinfo:
        parser.parse_comments(payload)
    assert excinfo.value.path == "cursor"


# --------------------------------------------------------------------------
# Endpoint table and request building
# --------------------------------------------------------------------------


def test_endpoint_table_covers_the_p0_set() -> None:
    """Every capability the registry declares has a real endpoint behind it."""
    from dtk.worker.registry import P0_CAPABILITIES

    assert {f"douyin.{capability.value}" for capability in P0_CAPABILITIES} <= set(
        ADAPTER.endpoints.names()
    )


def test_build_content_detail_request() -> None:
    spec = ADAPTER.build_request(endpoints.CONTENT_DETAIL, aweme_id=NORMAL_ID)

    assert spec["method"] == "GET"
    assert spec["url"] == "https://www.douyin.com/aweme/v1/web/aweme/detail/"
    assert spec["params"]["aweme_id"] == NORMAL_ID
    assert spec["params"]["aid"] == "6383"
    assert spec["params"]["device_platform"] == "webapp"
    assert spec["headers"]["Referer"] == "https://www.douyin.com/"
    assert spec["body"] is None
    # Signature parameters belong to the signing layer, which owns the identity.
    assert "msToken" not in spec["params"]
    assert "a_bogus" not in spec["params"]


def test_build_author_posts_request_defaults_to_the_first_page() -> None:
    spec = ADAPTER.build_request(endpoints.AUTHOR_POSTS, sec_user_id=SEC_UID)
    assert spec["params"]["max_cursor"] == "0"
    assert spec["params"]["count"] == "20"
    assert spec["params"]["sec_user_id"] == SEC_UID


def test_build_author_posts_request_round_trips_an_opaque_cursor() -> None:
    page = parser.parse_author_posts(fixture("user_posts_page1"), fetched_at=FETCHED_AT)
    spec = ADAPTER.build_request(
        endpoints.AUTHOR_POSTS, sec_user_id=SEC_UID, cursor=page.cursor, count=50
    )
    assert spec["params"]["max_cursor"] == "1716300000000"
    assert spec["params"]["count"] == "50"


def test_build_comment_replies_request() -> None:
    spec = ADAPTER.build_request(
        endpoints.COMMENT_REPLIES, item_id=NORMAL_ID, comment_id="7000000000000001001"
    )
    assert spec["url"] == "https://www.douyin.com/aweme/v1/web/comment/list/reply/"
    assert spec["params"]["item_id"] == NORMAL_ID
    assert spec["params"]["comment_id"] == "7000000000000001001"
    assert spec["params"]["cursor"] == "0"


def test_missing_required_parameter_is_rejected() -> None:
    from dtk.core.errors import DtkError

    with pytest.raises(DtkError) as excinfo:
        ADAPTER.build_request(endpoints.CONTENT_DETAIL, aweme_id="  ")
    assert excinfo.value.code is ErrorCode.INVALID_PARAM
    assert excinfo.value.details["missing"] == ["aweme_id"]


def test_unknown_endpoint_is_rejected() -> None:
    from dtk.core.errors import DtkError

    with pytest.raises(DtkError) as excinfo:
        ADAPTER.build_request("douyin.does_not_exist")
    assert excinfo.value.code is ErrorCode.INVALID_PARAM


def test_client_profile_is_injected_not_hardcoded() -> None:
    """Query fingerprint values must be able to follow the identity."""
    from dtk.platforms.base import ClientProfile

    profile = ClientProfile(screen_width=1366, screen_height=768, browser_language="en-GB")
    spec = ADAPTER.build_request(endpoints.CONTENT_DETAIL, aweme_id=NORMAL_ID, profile=profile)
    assert spec["params"]["screen_width"] == "1366"
    assert spec["params"]["screen_height"] == "768"
    assert spec["params"]["browser_language"] == "en-GB"


# --------------------------------------------------------------------------
# Bookmark folders
# --------------------------------------------------------------------------


#: The live `/aweme/v1/web/collects/list/` envelope, ids and names replaced.
#: Shape and types are verbatim: the id arrives twice (a JSON number that has
#: already lost precision, and `collects_id_str`), the cover is Douyin's
#: `url_list` container, and `status` is an int.
_COLLECTS_LIST = {
    "collects_list": [
        {
            "collects_id": 6910000000000000201,
            "collects_id_str": "6910000000000000201",
            "collects_name": "Test-Private",
            "collects_cover": {
                "uri": "image-cut-tos/synthetic-a",
                "url_list": ["https://p3-pc.example-cdn.invalid/obj/image-cut-tos/synthetic-a"],
            },
            "total_number": 1,
            "status": 0,
            "states": 1,
            "user_id": 6910000000000000900,
            "user_id_str": "redacted-user-id",
            "user_info": {"nickname": "redacted-nickname", "uid": "redacted-user-id"},
        },
        {
            "collects_id": 6910000000000000202,
            "collects_id_str": "6910000000000000202",
            "collects_name": "Test-Public",
            "collects_cover": {
                "uri": "image-cut-tos/synthetic-b",
                "url_list": ["https://p3-pc.example-cdn.invalid/obj/image-cut-tos/synthetic-b"],
            },
            "total_number": 1,
            "status": 1,
            "states": 1,
            "user_id": 6910000000000000900,
            "user_id_str": "redacted-user-id",
            "user_info": {"nickname": "redacted-nickname", "uid": "redacted-user-id"},
        },
    ],
    "cursor": 2,
    "has_more": False,
    "status_code": 0,
    "total_number": 2,
}


def test_build_author_collections_request_takes_no_author() -> None:
    """The absence is the assertion.

    `collects/list/` carries no user id and answers only about the session
    sending it. A builder that accepted a `sec_user_id` would let a caller ask
    a question this endpoint cannot answer, and get the operator's own folders
    back under a stranger's name.
    """
    spec = ADAPTER.build_request(endpoints.AUTHOR_COLLECTIONS)

    assert spec["url"] == "https://www.douyin.com/aweme/v1/web/collects/list/"
    assert spec["params"]["cursor"] == "0"
    assert "sec_user_id" not in spec["params"]


def test_douyin_collections_report_visibility_and_owner() -> None:
    page = ADAPTER.parse_author_collections(deepcopy(_COLLECTS_LIST))

    assert [c.name for c in page.items] == ["Test-Private", "Test-Public"]
    assert [c.is_public for c in page.items] == [False, True]
    assert page.has_more is False
    first = page.items[0]
    assert first.platform is Platform.DOUYIN
    assert first.collection_id == "6910000000000000201"
    assert first.item_count == 1
    assert first.owner_id == "redacted-user-id"
    assert first.owner_name == "redacted-nickname"
    assert first.cover is not None


def test_douyin_and_tiktok_read_the_same_status_field_differently() -> None:
    """Same key, opposite meaning for 1 - the trap this pins down.

    Douyin calls a folder public with status 1; TikTok calls it PRIVATE with
    status 1 and public with 3. Sharing one constant between the platforms
    would report a private folder as public, which is the worst direction an
    error here can go.
    """
    from dtk.platforms.douyin import parser as douyin_parser
    from dtk.platforms.tiktok import parser as tiktok_parser

    assert douyin_parser._STATUS_PUBLIC == 1
    assert tiktok_parser._STATUS_PRIVATE == 1
    assert tiktok_parser._STATUS_PUBLIC == 3


def test_an_unmeasured_status_is_unknown_not_private() -> None:
    payload = deepcopy(_COLLECTS_LIST)
    payload["collects_list"][0]["status"] = 99
    del payload["collects_list"][1]["status"]
    page = ADAPTER.parse_author_collections(payload)
    assert [c.is_public for c in page.items] == [None, None]


def test_an_account_with_no_folders_is_an_empty_page() -> None:
    """The answer from #790, verbatim apart from the log ids.

    An account that never made a folder gets `collects_list: null` beside
    `status_code: 0` and `total_number: 0`. That is a complete, successful
    answer, and it was reported to the caller as UPSTREAM_CHANGED - telling
    them Douyin had changed its schema when the account was simply empty.
    """
    page = ADAPTER.parse_author_collections(
        {
            "collects_list": None,
            "cursor": 0,
            "extra": {"fatal_item_ids": [], "logid": "redacted", "now": 1792222479000},
            "has_more": False,
            "log_pb": {"impr_id": "redacted"},
            "status_code": 0,
            "total_number": 0,
        }
    )

    assert page.items == []
    assert page.has_more is False
    assert page.cursor is None


def test_an_absent_folder_list_is_an_empty_page_too() -> None:
    page = ADAPTER.parse_author_collections({"has_more": False, "status_code": 0})
    assert page.items == []


def test_a_present_folder_list_is_still_strict() -> None:
    """Tolerating null must not tolerate a malformed folder."""
    payload = deepcopy(_COLLECTS_LIST)
    del payload["collects_list"][0]["collects_id_str"]
    del payload["collects_list"][0]["collects_id"]
    with pytest.raises(UpstreamChanged) as excinfo:
        ADAPTER.parse_author_collections(payload)
    assert excinfo.value.path.startswith("collects_list[0].")


def test_build_collection_posts_request_uses_douyins_spelling() -> None:
    """`collects_id`, with the s. The canonical name is collection_id."""
    spec = ADAPTER.build_request(endpoints.COLLECTION_POSTS, collection_id="6910000000000000202")

    assert spec["url"] == "https://www.douyin.com/aweme/v1/web/collects/video/list/"
    assert spec["params"]["collects_id"] == "6910000000000000202"
    assert "collection_id" not in spec["params"]
    assert "collectionId" not in spec["params"]


def test_collection_posts_pages_by_cursor_not_max_cursor() -> None:
    """The reason this cannot reuse `parse_author_posts`.

    That parser demands `max_cursor` when `has_more` is set. This endpoint
    returns `cursor` and no `max_cursor` at all, so sharing it would have
    worked on every single-page folder and raised on the first one that needed
    a second page.
    """
    payload = {
        "aweme_list": [load(PLATFORM, "user_posts_page1")["aweme_list"][0]],
        "cursor": 10,
        "has_more": 1,
        "status_code": 0,
    }
    page = ADAPTER.parse_collection_posts(payload, fetched_at=FETCHED_AT)

    assert page.has_more is True
    assert page.cursor == "10"
    assert page.items and page.items[0].platform is Platform.DOUYIN

    with pytest.raises(UpstreamChanged):
        ADAPTER.parse_author_posts(payload, fetched_at=FETCHED_AT)


# --------------------------------------------------------------------------
# Bookmarks: POST listcollection (#790)
# --------------------------------------------------------------------------


def _listcollection(*, cursor: int, has_more: int) -> dict:
    """The envelope measured on POST listcollection, 2026-10-17, ids redacted.

    The items are this suite's own synthetic posts. The live answer was one
    account's bookmarks, which are nobody else's business and do not belong in
    a fixture; the envelope is what this endpoint adds, and it is all here.
    """
    return {
        "aweme_list": fixture("user_posts_page1")["aweme_list"],
        "cursor": cursor,
        "extra": {"fatal_item_ids": [], "logid": "redacted", "now": 1792303188000},
        "has_more": has_more,
        "invalid_item_count": 0,
        "invalid_item_text": "",
        "is_clear_invalid_item": 0,
        "log_pb": {"impr_id": "redacted"},
        "sec_uid": "redacted",
        "status_code": 0,
        "uid": "redacted",
    }


def test_build_author_bookmarks_request_is_a_form_post() -> None:
    """POST, with the page in the body and nowhere else.

    A GET is answered 404 "Unsupported path(Janus)", which is how this read as
    a retired endpoint for a while. The body is what the page sends, byte for
    byte and in its order, because a_bogus hashes it - checked against two
    captured signatures from the page itself.
    """
    spec = ADAPTER.build_request(endpoints.AUTHOR_BOOKMARKS, count=10, cursor="1792302641724339")

    assert spec["method"] == "POST"
    assert spec["url"] == "https://www.douyin.com/aweme/v1/web/aweme/listcollection/"
    assert spec["body"] == b"count=10&cursor=1792302641724339"
    assert spec["headers"]["Content-Type"] == "application/x-www-form-urlencoded; charset=UTF-8"
    assert "count" not in spec["params"]
    assert "cursor" not in spec["params"]
    assert spec["params"]["aid"] == "6383"
    # Measured: a POST with neither a Referer nor an Origin got 7 bytes back.
    assert spec["headers"]["Referer"].startswith("https://www.douyin.com/user/self")
    assert spec["headers"]["Origin"] == "https://www.douyin.com"


def test_build_author_bookmarks_request_defaults_to_the_first_page() -> None:
    spec = ADAPTER.build_request(endpoints.AUTHOR_BOOKMARKS)
    assert spec["body"] == b"count=20&cursor=0"


def test_author_bookmarks_cannot_be_pointed_at_anyone() -> None:
    """The endpoint answers about the session; an author would be ignored."""
    with pytest.raises(InvalidParam):
        ADAPTER.build_request(endpoints.AUTHOR_BOOKMARKS, sec_user_id=SEC_UID)


def test_bookmarks_page_by_cursor_through_the_registry() -> None:
    """Through the registry, because that is where the parser is chosen.

    Bookmarks went to `parse_author_posts` while only TikTok had them, and on
    Douyin that parser demands a `max_cursor` this envelope does not have - so
    every account with more than one page would have read as UPSTREAM_CHANGED.
    Measured on a 16-post account: 10, then 6 with `has_more: 0, cursor: 0`.
    """
    from dtk.worker.registry import ENDPOINTS

    definition = ENDPOINTS["douyin.author_bookmarks"]

    first = definition.parse(_listcollection(cursor=1792302641724339, has_more=1))
    assert first.has_more is True
    assert first.cursor == "1792302641724339"
    assert [item.platform for item in first.items] == [Platform.DOUYIN] * 2

    last = definition.parse(_listcollection(cursor=0, has_more=0))
    assert last.has_more is False
    assert last.cursor is None


def test_douyin_has_no_collection_detail() -> None:
    with pytest.raises(UnsupportedContent):
        ADAPTER.parse_collection_detail({})
