"""Turning a pasted link into an endpoint call.

Both POST /api/v1/parse and the MCP parse_url tool queue the logical endpoint
"parse", which names only a URL. Without this resolution step every "just give
it a link" path fails with "unknown endpoint", which is the single most likely
thing a first-time user tries.

Expanding the short link is also the one request the service makes before it
has an identity, and therefore the one place an address the platform's own
requests never use could reach it. The tests from :class:`TestEgress` down pin
it to the exits those requests have.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from dtk.core.config import Config
from dtk.core.crypto import Cipher
from dtk.core.errors import (
    IdentityPoolExhausted,
    Internal,
    InvalidParam,
    InvalidUrl,
    NotConfigured,
    UnsupportedContent,
)
from dtk.core.types import IdentityState, Platform
from dtk.db.models import Proxy
from dtk.db.repositories import IdentityExit
from dtk.urls import identify
from dtk.worker import parsing, registry
from dtk.worker.main import TaskRun, TaskWorker
from dtk.worker.parsing import plan, to_call

DOUYIN_VIDEO = "https://www.douyin.com/video/7372484719365098803"
TIKTOK_VIDEO = "https://www.tiktok.com/@someone/video/7372484719365098803"
DOUYIN_USER = "https://www.douyin.com/user/MS4wLjABAAAA_synthetic_sec_uid"
SHORT_LINK = "https://v.douyin.com/abc123/"
TIKTOK_SHORT_LINK = "https://vm.tiktok.com/ZSabc123/"
#: Credentials in the authority, so a test can assert they never come back out.
PROXY_URL = "http://pool:s3cr3t@egress.example:8080"
SECRET_KEY = "unit-test-secret-key-0123456789abcdef"


async def no_redirect(_url: str) -> str | None:
    return None


class TestDispatch:
    @pytest.mark.parametrize(
        ("url", "endpoint", "param", "value"),
        [
            (DOUYIN_VIDEO, "douyin.content_detail", "content_id", "7372484719365098803"),
            (TIKTOK_VIDEO, "tiktok.content_detail", "content_id", "7372484719365098803"),
            (DOUYIN_USER, "douyin.author_profile", "author_id", "MS4wLjABAAAA_synthetic_sec_uid"),
        ],
    )
    async def test_maps_a_link_onto_a_registered_endpoint(self, url, endpoint, param, value):
        got_endpoint, params = await plan(url, no_redirect)
        assert got_endpoint == endpoint
        assert params == {param: value}

    async def test_every_produced_endpoint_actually_exists(self):
        """The mapping is only useful if the worker can run what it names."""
        from dtk.worker.registry import ENDPOINTS

        for url in (DOUYIN_VIDEO, TIKTOK_VIDEO, DOUYIN_USER):
            endpoint, _ = await plan(url, no_redirect)
            assert endpoint in ENDPOINTS, f"{endpoint} is not a registered endpoint"

    async def test_produced_params_satisfy_the_endpoint(self):
        from dtk.worker.registry import definition_for

        for url in (DOUYIN_VIDEO, DOUYIN_USER):
            endpoint, params = await plan(url, no_redirect)
            definition = definition_for(endpoint)
            assert set(definition.required) <= set(params), (
                f"{endpoint} needs {definition.required}, parse produced {sorted(params)}"
            )


class TestRefusals:
    async def test_an_unrecognised_host_is_refused(self):
        with pytest.raises(InvalidUrl):
            await plan("https://example.com/whatever", no_redirect)

    async def test_a_supported_host_with_no_identifier_is_refused(self):
        with pytest.raises((InvalidUrl, UnsupportedContent)):
            await plan("https://www.douyin.com/", no_redirect)

    async def test_an_unsupported_resource_kind_says_so(self):
        """A search page is a recognised link /parse does not serve - the
        search endpoints take a keyword - and the caller should be told that
        rather than 'invalid URL'. This used a live room until /live existed."""
        search = identify("https://www.douyin.com/search/cat")
        assert search.platform is not None
        with pytest.raises(UnsupportedContent):
            await plan("https://www.douyin.com/search/cat", no_redirect)

    async def test_a_live_link_is_answered_with_its_room(self):
        endpoint, params = await plan("https://live.douyin.com/123456789", no_redirect)
        assert endpoint == "douyin.live_room"
        assert params == {"room_id": "123456789"}


class TestExpansion:
    async def test_a_short_link_is_followed_then_re_identified(self):
        # The fetcher returns the next hop, or None when there is no further
        # redirect. Returning the same target forever is a loop, and the URL
        # layer correctly refuses it.
        # Matched on the token rather than the exact string: the URL layer
        # normalizes before handing the link to the fetcher, so an equality
        # check here would silently test nothing.
        async def fetcher(url: str) -> str | None:
            return DOUYIN_VIDEO if "abc123" in url else None

        endpoint, params = await plan("https://v.douyin.com/abc123/", fetcher)
        assert endpoint == "douyin.content_detail"
        assert params == {"content_id": "7372484719365098803"}

    async def test_a_short_link_that_leaves_the_allowlist_is_refused(self):
        """A short link cannot be checked before it is followed, so the target
        is checked after every hop. This is the SSRF case that matters."""

        async def fetcher(url: str) -> str | None:
            return "http://169.254.169.254/latest/meta-data/" if "v.douyin" in url else None

        with pytest.raises(InvalidUrl):
            await plan("https://v.douyin.com/abc123/", fetcher)

    async def test_a_dead_short_link_is_refused_not_hung(self):
        async def fetcher(_url: str) -> str | None:
            return None

        with pytest.raises((InvalidUrl, UnsupportedContent)):
            await plan("https://v.douyin.com/abc123/", fetcher)


def test_to_call_is_pure():
    endpoint, params = to_call(identify(DOUYIN_VIDEO))
    assert endpoint == "douyin.content_detail"
    assert params == {"content_id": "7372484719365098803"}


@pytest.mark.parametrize(
    ("link", "endpoint", "music_id"),
    [
        (
            "https://www.douyin.com/music/7661456186985761599",
            "douyin.music_detail",
            "7661456186985761599",
        ),
        (
            "https://www.tiktok.com/music/original-sound-7686730447438514957",
            "tiktok.music_detail",
            "7686730447438514957",
        ),
    ],
)
def test_a_music_link_is_answered_with_the_sound(link: str, endpoint: str, music_id: str):
    assert to_call(identify(link)) == (endpoint, {"music_id": music_id})


@pytest.mark.parametrize(
    ("link", "endpoint", "params"),
    [
        (
            "https://www.douyin.com/hashtag/1592544802272436",
            "douyin.hashtag_detail",
            {"hashtag_id": "1592544802272436"},
        ),
        ("https://www.tiktok.com/tag/hibachi", "tiktok.hashtag_detail", {"name": "hibachi"}),
        # The case that made the name explicit: an all-digit hashtag is a
        # name, and sent as an id it is hashtag number 2024 instead.
        ("https://www.tiktok.com/tag/2024", "tiktok.hashtag_detail", {"name": "2024"}),
    ],
)
def test_a_hashtag_link_is_answered_with_the_hashtag(link: str, endpoint: str, params: dict):
    assert to_call(identify(link)) == (endpoint, params)


class TestCompletingANamedLink:
    """A short link to a TikTok tag, handed to an endpoint that names itself."""

    @staticmethod
    async def to_tag(url: str) -> str | None:
        return "https://www.tiktok.com/tag/2024" if "/t/" in url else None

    async def test_the_detail_gets_the_name(self):
        endpoint, filled = await parsing.complete(
            "tiktok.hashtag_detail", {"url": "https://www.tiktok.com/t/ZTabcdef/"}, self.to_tag
        )
        assert (endpoint, filled) == ("tiktok.hashtag_detail", {"name": "2024"})

    async def test_the_list_by_number_refuses_it_by_name(self):
        with pytest.raises(InvalidParam) as caught:
            await parsing.complete(
                "tiktok.hashtag_posts", {"url": "https://www.tiktok.com/t/ZTabcdef/"}, self.to_tag
            )
        assert caught.value.details["reason"] == "named_resource"


def test_a_reflow_link_is_answered_with_the_broadcast_it_names():
    """What a Douyin app share link expands to: the broadcast, by its own id,
    which live.douyin.com/<web_rid> does not take."""
    endpoint, params = to_call(
        identify("https://webcast.amemv.com/douyin/webcast/reflow/7318296342189919011?u_code=x")
    )
    assert endpoint == "douyin.live_room_by_id"
    assert params == {"live_id": "7318296342189919011"}


class TestCompletingAShareLinkToALiveRoom:
    """``/douyin/live?url=<v.douyin.com link>``: the route cannot tell before
    the hop which of the two ways the link names its room."""

    @staticmethod
    async def to_reflow(url: str) -> str | None:
        if "v.douyin.com" in url:
            return "https://webcast.amemv.com/douyin/webcast/reflow/7318296342189919011"
        return None

    @staticmethod
    async def to_room(url: str) -> str | None:
        return "https://live.douyin.com/615171448842" if "v.douyin.com" in url else None

    async def test_a_link_to_a_broadcast_moves_the_call_to_the_endpoint_that_takes_one(self):
        endpoint, params = await parsing.complete(
            "douyin.live_room",
            {"room_id": None, "url": "https://v.douyin.com/AbCdEf1/", "include_raw": True},
            self.to_reflow,
        )
        assert endpoint == "douyin.live_room_by_id"
        assert params == {"live_id": "7318296342189919011", "include_raw": True}

    async def test_a_link_to_a_room_stays_where_it_was_sent(self):
        endpoint, params = await parsing.complete(
            "douyin.live_room",
            {"room_id": None, "url": "https://v.douyin.com/AbCdEf1/"},
            self.to_room,
        )
        assert (endpoint, params) == ("douyin.live_room", {"room_id": "615171448842"})

    async def test_another_endpoint_still_refuses_the_wrong_kind_of_link(self):
        with pytest.raises(InvalidParam) as caught:
            await parsing.complete(
                "douyin.content_detail",
                {"url": "https://v.douyin.com/AbCdEf1/"},
                self.to_reflow,
            )
        assert caught.value.details["reason"] == "wrong_resource"


@pytest.mark.parametrize(
    "link",
    [
        DOUYIN_VIDEO,
        "https://www.douyin.com/user/MS4wLjABAAAAexample",
        TIKTOK_VIDEO,
        "https://www.tiktok.com/@someone",
        "https://www.tiktok.com/@someone/collection/Folder-7372484719365098803",
        "https://www.douyin.com/music/7661456186985761599",
        "https://www.tiktok.com/music/original-sound-7686730447438514957",
        "https://www.douyin.com/hashtag/1592544802272436",
        "https://www.tiktok.com/tag/hibachi",
        "https://live.douyin.com/615171448842",
        "https://www.tiktok.com/@ventisfit/live",
        "https://webcast.amemv.com/douyin/webcast/reflow/7318296342189919011",
    ],
)
def test_every_link_kind_lands_on_an_endpoint_that_exists(link: str):
    endpoint, _ = to_call(identify(link))
    assert endpoint in registry.ENDPOINTS


# --------------------------------------------------------------------------
# expanding through the pool
# --------------------------------------------------------------------------


def fake_client(
    monkeypatch: Any,
    hops: dict[str, str] | None = None,
    *,
    error: Exception | None = None,
    unreachable: dict[str | None, Exception] | None = None,
) -> list[dict[str, Any]]:
    """Stand in for ``httpx.AsyncClient``; collect how each one was built.

    Expansion is the only part of this module that opens a socket, so the
    arguments the client is built with are what say which address the hop would
    have left from. ``hops`` maps a token in the requested URL to the Location
    the response carries; ``unreachable`` maps a proxy to what leaving through
    it raises.
    """
    built: list[dict[str, Any]] = []
    routes = hops or {}

    class _Stream:
        def __init__(self, url: str) -> None:
            location = next((to for token, to in routes.items() if token in url), None)
            self.status_code = 302 if location else 200
            self.headers = {"location": location} if location else {}

        async def __aenter__(self) -> _Stream:
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

    class _Client:
        def __init__(self, **kwargs: Any) -> None:
            built.append(kwargs)
            self.proxy = kwargs["proxy"]

        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

        def stream(self, _method: str, url: str, **_kwargs: Any) -> _Stream:
            failure = error or (unreachable or {}).get(self.proxy)
            if failure is not None:
                raise failure
            return _Stream(url)

    monkeypatch.setattr(parsing.httpx, "AsyncClient", _Client)
    return built


class CountingEgress:
    """An ExitSource that also reports what it was asked for."""

    def __init__(self, *exits: str | None) -> None:
        self.exits = list(exits) or [PROXY_URL]
        self.asked: list[tuple[Platform, str | None]] = []

    @property
    def calls(self) -> int:
        return len(self.asked)

    async def __call__(self, platform: Platform, identity_id: str | None) -> list[str | None]:
        self.asked.append((platform, identity_id))
        return self.exits


class TestEgress:
    """Doc 08: the hop leaves from where the platform's own requests leave.

    It runs before an identity is chosen, so no layer below can make that
    guarantee on its behalf.
    """

    async def test_a_short_link_leaves_through_the_pool_proxy(self, monkeypatch):
        built = fake_client(monkeypatch, {"abc123": DOUYIN_VIDEO})

        endpoint, _ = await plan(SHORT_LINK, parsing.egress_fetcher(CountingEgress()))

        assert endpoint == "douyin.content_detail"
        assert built, "the expansion issued no request at all"
        assert [call["proxy"] for call in built] == [PROXY_URL] * len(built)

    async def test_the_hop_does_not_announce_the_http_library(self, monkeypatch):
        built = fake_client(monkeypatch, {"abc123": DOUYIN_VIDEO})

        await plan(SHORT_LINK, parsing.egress_fetcher(CountingEgress()))

        assert "Mozilla/" in built[0]["headers"]["User-Agent"]

    async def test_one_exit_serves_the_whole_chain(self, monkeypatch):
        """Two hops from two addresses would be a correlation of our own making."""
        built = fake_client(monkeypatch, {"abc123": DOUYIN_VIDEO})
        egress = CountingEgress()

        await plan(SHORT_LINK, parsing.egress_fetcher(egress))

        assert len(built) > 1, "the chain took a single hop; the test proves nothing"
        assert egress.calls == 1

    async def test_a_full_url_never_asks_for_an_exit(self, monkeypatch):
        """The lookup behind an egress is a database round trip. Only a hop pays it."""
        built = fake_client(monkeypatch)
        egress = CountingEgress()

        endpoint, _ = await plan(DOUYIN_VIDEO, parsing.egress_fetcher(egress))

        assert endpoint == "douyin.content_detail"
        assert egress.calls == 0
        assert built == []

    @pytest.mark.parametrize(
        "error",
        [
            httpx.ConnectError(f"connection to {PROXY_URL} refused"),
            # httpx rejects a proxy row saved without a scheme like this, with
            # the password unmasked because it never parsed the authority.
            ValueError(f"Unknown scheme for proxy URL URL('{PROXY_URL}')"),
        ],
        ids=["transport", "malformed_proxy"],
    )
    async def test_a_failed_hop_does_not_repeat_the_proxy_password(self, monkeypatch, error):
        fake_client(monkeypatch, error=error)

        with pytest.raises(Internal) as raised:
            await plan(SHORT_LINK, parsing.egress_fetcher(CountingEgress()))

        assert "s3cr3t" not in str(raised.value)
        assert "s3cr3t" not in str(raised.value.details)

    @pytest.mark.parametrize(
        ("link", "platform"),
        [
            (SHORT_LINK, Platform.DOUYIN),
            ("https://v.amemv.com/abc123/", Platform.DOUYIN),
            (TIKTOK_SHORT_LINK, Platform.TIKTOK),
            ("https://www.tiktok.com/t/ZTabc123/", Platform.TIKTOK),
        ],
    )
    async def test_the_exit_is_asked_for_by_the_short_links_platform(
        self, monkeypatch, link, platform
    ):
        """The host settles it before any hop is taken."""
        fake_client(monkeypatch, {"abc123": DOUYIN_VIDEO, "ZTabc123": TIKTOK_VIDEO})
        egress = CountingEgress()

        await parsing.egress_fetcher(egress)(link)

        assert egress.asked == [(platform, None)]

    async def test_a_url_on_no_platform_is_refused_before_an_exit_is_looked_up(self, monkeypatch):
        built = fake_client(monkeypatch)
        egress = CountingEgress()

        with pytest.raises(InvalidUrl):
            await parsing.egress_fetcher(egress)("https://example.com/abc123")

        assert (egress.calls, built) == (0, [])

    async def test_an_operators_extra_host_is_reached_from_the_same_exit(self, monkeypatch):
        """It belongs to no platform, so it has no exits of its own."""
        built = fake_client(
            monkeypatch, {"abc123": "https://cdn.example.com/r/1", "cdn.example": DOUYIN_VIDEO}
        )
        egress = CountingEgress()
        hosts = frozenset({"cdn.example.com"})

        await plan(SHORT_LINK, parsing.egress_fetcher(egress, extra_hosts=hosts), extra_hosts=hosts)

        assert [call["proxy"] for call in built] == [PROXY_URL] * 3
        assert egress.calls == 1

    async def test_a_chain_that_changes_platform_changes_exit(self, monkeypatch):
        """TikTok must not see the address only Douyin's requests use."""
        built = fake_client(monkeypatch, {"abc123": TIKTOK_VIDEO})
        exits = {Platform.DOUYIN: [None], Platform.TIKTOK: [PROXY_URL]}

        async def egress(platform: Platform, _identity_id: str | None) -> list[str | None]:
            return exits[platform]

        await plan(SHORT_LINK, parsing.egress_fetcher(egress))

        assert [call["proxy"] for call in built] == [None, PROXY_URL]


class TestTryingAnotherExit:
    """A request that never left is safe to send from the platform's next exit."""

    @pytest.mark.parametrize(
        "error",
        [
            httpx.ConnectError("EndOfStream"),
            httpx.ConnectTimeout("timed out"),
            httpx.ProxyError("403 Forbidden"),
            ValueError("Unknown scheme for proxy URL"),
        ],
        ids=lambda error: type(error).__name__,
    )
    async def test_an_exit_that_cannot_connect_gives_way_to_the_next(self, monkeypatch, error):
        built = fake_client(
            monkeypatch, {"abc123": DOUYIN_VIDEO}, unreachable={"http://a.example:1": error}
        )
        egress = CountingEgress("http://a.example:1", "http://b.example:2")

        endpoint, _ = await plan(SHORT_LINK, parsing.egress_fetcher(egress))

        assert endpoint == "douyin.content_detail"
        # The rest of the chain stays on the exit that worked.
        assert [call["proxy"] for call in built] == [
            "http://a.example:1",
            "http://b.example:2",
            "http://b.example:2",
        ]
        assert egress.calls == 1

    async def test_a_request_that_may_have_arrived_is_not_repeated(self, monkeypatch):
        """Asking for one share code from two exits ties the two together."""
        built = fake_client(
            monkeypatch, unreachable={"http://a.example:1": httpx.ReadTimeout("no answer")}
        )
        egress = CountingEgress("http://a.example:1", "http://b.example:2")

        with pytest.raises(Internal):
            await plan(SHORT_LINK, parsing.egress_fetcher(egress))

        assert len(built) == 1

    async def test_a_later_hop_never_changes_exit(self, monkeypatch):
        """The platform has already seen this link from the first one."""
        failing = fake_client(monkeypatch, {"abc123": DOUYIN_VIDEO})
        egress = CountingEgress("http://a.example:1", "http://b.example:2")
        fetcher = parsing.egress_fetcher(egress)
        assert await fetcher(SHORT_LINK) == DOUYIN_VIDEO
        assert len(failing) == 1

        built = fake_client(monkeypatch, error=httpx.ConnectError("refused"))
        with pytest.raises(Internal):
            await fetcher(DOUYIN_VIDEO)

        assert [call["proxy"] for call in built] == ["http://a.example:1"]

    async def test_every_exit_failing_reports_the_expansion_and_stops(self, monkeypatch):
        built = fake_client(monkeypatch, error=httpx.ConnectError(f"via {PROXY_URL}"))
        egress = CountingEgress("http://a.example:1", PROXY_URL)

        with pytest.raises(Internal) as raised:
            await plan(SHORT_LINK, parsing.egress_fetcher(egress))

        assert raised.value.details["reason"] == "expand_failed"
        assert "s3cr3t" not in str(raised.value)
        assert len(built) == 2


class SocksProxy:
    """A SOCKS5 proxy that hears the greeting and never answers it: it goes
    silent, or ``hangs_up``. Real sockets, because the fault is httpcore's."""

    def __init__(self, *, hangs_up: bool = False) -> None:
        self.hangs_up = hangs_up
        self.connections = 0
        self.released = asyncio.Event()

    async def __aenter__(self) -> SocksProxy:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.url = f"socks5://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *exc: object) -> None:
        self._server.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        try:
            await reader.read(64)
            if not self.hangs_up:
                await reader.read()
        finally:
            self.released.set()
            writer.close()


class TestASocksProxyThatNeverAnswers:
    """httpcore reads the SOCKS handshake with no timeout, and reports a proxy
    that closes during it with an error httpx does not translate."""

    async def test_silence_ends_the_hop_and_releases_the_connection(self):
        """``?proxy=`` lets a caller name this proxy, and each hop it held was a
        worker slot gone until the worker restarted."""
        async with SocksProxy() as proxy, asyncio.timeout(5):
            with pytest.raises(Internal) as raised:
                await parsing.redirect_fetcher(proxy_url=proxy.url, timeout=0.25)(SHORT_LINK)
            # Cancelling the read is not enough to close the socket under it.
            await proxy.released.wait()

        assert raised.value.details["reason"] == "expand_failed"

    async def test_silence_is_not_retried_from_another_exit(self):
        """The deadline covers the whole hop, so it does not say how far it got."""
        async with SocksProxy() as silent, SocksProxy() as other, asyncio.timeout(5):
            fetcher = parsing.egress_fetcher(CountingEgress(silent.url, other.url), timeout=0.25)
            with pytest.raises(Internal):
                await fetcher(SHORT_LINK)

        assert (silent.connections, other.connections) == (1, 0)

    async def test_a_password_socks_cannot_carry_is_an_expansion_failure(self):
        """socksio packs its length into one byte and lets the OverflowError out."""

        async def wants_a_password(reader, writer):
            await reader.read(64)
            writer.write(b"\x05\x02")
            await reader.read()
            writer.close()

        server = await asyncio.start_server(wants_a_password, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with server, asyncio.timeout(5):
            with pytest.raises(Internal) as raised:
                await parsing.redirect_fetcher(
                    proxy_url=f"socks5://user:{'x' * 300}@127.0.0.1:{port}", timeout=0.25
                )(SHORT_LINK)

        assert raised.value.details["reason"] == "expand_failed"
        assert isinstance(raised.value.__cause__, OverflowError)

    async def test_hanging_up_mid_handshake_gives_way_to_the_next_exit(self):
        """The link is only sent once the handshake is over."""
        async with (
            SocksProxy(hangs_up=True) as first,
            SocksProxy(hangs_up=True) as second,
            asyncio.timeout(5),
        ):
            with pytest.raises(Internal) as raised:
                await parsing.egress_fetcher(CountingEgress(first.url, second.url))(SHORT_LINK)

        assert raised.value.details["reason"] == "expand_failed"
        assert (first.connections, second.connections) == (1, 1)


def a_worker(egress: parsing.ExitSource | None = None) -> TaskWorker:
    """A worker holding only the parts endpoint resolution touches."""
    return TaskWorker(
        fetch=None,  # type: ignore[arg-type]
        store=None,  # type: ignore[arg-type]
        config=Config.defaults(),
        egress=egress,
    )


def a_parse_run(url: str) -> TaskRun:
    return TaskRun(id=uuid.uuid4(), endpoint=TaskWorker.PARSE_ENDPOINT, params={"url": url})


class TestWorkerPath:
    """What the production worker actually does, since nothing injects a fetcher."""

    async def test_the_worker_expands_through_its_egress(self, monkeypatch):
        built = fake_client(monkeypatch, {"abc123": DOUYIN_VIDEO})

        endpoint, params = await a_worker(CountingEgress())._resolve_endpoint(
            a_parse_run(SHORT_LINK)
        )

        assert endpoint == "douyin.content_detail"
        assert params == {"content_id": "7372484719365098803"}
        assert [call["proxy"] for call in built] == [PROXY_URL] * len(built)

    async def test_a_worker_without_an_egress_refuses_to_expand(self, monkeypatch):
        """Fail closed: a wiring mistake must not become a request from this host."""
        built = fake_client(monkeypatch, {"abc123": DOUYIN_VIDEO})

        with pytest.raises(NotConfigured):
            await a_worker()._resolve_endpoint(a_parse_run(SHORT_LINK))

        assert built == []

    @pytest.mark.parametrize("endpoint", [TaskWorker.PARSE_ENDPOINT, "douyin.content_detail"])
    async def test_a_callers_own_proxy_carries_the_hop_too(self, monkeypatch, endpoint):
        """The request will leave from it. The hop used to leave from the pool
        while the caller believed all of it went through their proxy."""
        built = fake_client(monkeypatch, {"abc123": DOUYIN_VIDEO})
        egress = CountingEgress(None)
        run = a_run(endpoint, url=SHORT_LINK, proxy="http://203.0.113.7:8080")

        await a_worker(egress)._resolve_endpoint(run)

        assert {call["proxy"] for call in built} == {"http://203.0.113.7:8080"}
        assert egress.calls == 0

    async def test_a_callers_proxy_that_fails_is_not_swapped_for_ours(self, monkeypatch):
        built = fake_client(monkeypatch, error=httpx.ConnectError("refused"))
        egress = CountingEgress(None)

        with pytest.raises(Internal):
            await a_worker(egress)._resolve_endpoint(
                a_run(TaskWorker.PARSE_ENDPOINT, url=SHORT_LINK, proxy="http://203.0.113.7:8080")
            )

        assert len(built) == 1
        assert egress.calls == 0

    async def test_a_pinned_identity_is_named_to_the_egress(self, monkeypatch):
        fake_client(monkeypatch, {"abc123": DOUYIN_VIDEO})
        egress = CountingEgress()
        pin = str(uuid.uuid4())

        await a_worker(egress)._resolve_endpoint(
            a_run(TaskWorker.PARSE_ENDPOINT, url=SHORT_LINK, identity=pin)
        )

        assert egress.asked == [(Platform.DOUYIN, pin)]

    async def test_a_worker_without_an_egress_still_parses_a_full_url(self, monkeypatch):
        built = fake_client(monkeypatch)

        endpoint, _ = await a_worker()._resolve_endpoint(a_parse_run(DOUYIN_VIDEO))

        assert endpoint == "douyin.content_detail"
        assert built == []


# --------------------------------------------------------------------------
# a link sent to an endpoint that names itself
# --------------------------------------------------------------------------


def a_run(endpoint: str, **params: Any) -> TaskRun:
    return TaskRun(id=uuid.uuid4(), endpoint=endpoint, params=params)


class TestLinkOnANamedEndpoint:
    """Issue #767: ``/douyin/video?url=https://v.douyin.com/...`` never worked.

    The route cannot see through a short link without a network call, so it
    forwards the link and leaves the id empty, and promises the worker will
    expand it. Only ``parse`` ever did. Every other endpoint reached the
    registry holding a ``url`` it drops as an envelope parameter, and the
    caller got "missing required parameter(s) ...: content_id" for a link the
    docs said was fine.
    """

    async def test_a_post_endpoint_gets_the_id_behind_a_short_link(self, monkeypatch):
        fake_client(monkeypatch, {"abc123": DOUYIN_VIDEO})
        run = a_run(
            "douyin.content_detail",
            aweme_id=None,
            url="https://v.douyin.com/abc123",
            include_raw=True,
        )

        endpoint, params = await a_worker(CountingEgress())._resolve_endpoint(run)

        assert endpoint == "douyin.content_detail"
        assert params == {"content_id": "7372484719365098803", "include_raw": True}
        # The step that used to fail.
        registry.resolve(endpoint, params, Config.defaults())

    async def test_comments_take_the_same_link(self, monkeypatch):
        fake_client(monkeypatch, {"abc123": DOUYIN_VIDEO})
        run = a_run("douyin.comments", aweme_id=None, url="https://v.douyin.com/abc123", count=20)

        _, params = await a_worker(CountingEgress())._resolve_endpoint(run)

        assert params == {"content_id": "7372484719365098803", "count": 20}

    async def test_an_author_endpoint_gets_the_author_behind_a_short_link(self, monkeypatch):
        fake_client(monkeypatch, {"abc123": DOUYIN_USER})
        run = a_run("douyin.author_posts", sec_user_id=None, url="https://v.douyin.com/abc123")

        _, params = await a_worker(CountingEgress())._resolve_endpoint(run)

        assert params == {"author_id": "MS4wLjABAAAA_synthetic_sec_uid"}

    async def test_a_tiktok_profile_link_hands_on_its_handle(self, monkeypatch):
        """TikTok profile links carry only ``/@handle``; turning that into the
        stable id is ``_resolve_author_handle``'s job, which runs next."""
        fake_client(monkeypatch, {"ZSabc": "https://www.tiktok.com/@some.one"})
        run = a_run("tiktok.author_posts", sec_user_id=None, url="https://vm.tiktok.com/ZSabc")

        _, params = await a_worker(CountingEgress())._resolve_endpoint(run)

        assert params == {"author_id": "some.one"}

    async def test_the_expansion_leaves_through_the_pool(self, monkeypatch):
        """Same egress rule as parse: the hop never leaves from this host."""
        built = fake_client(monkeypatch, {"abc123": DOUYIN_VIDEO})
        run = a_run("douyin.content_detail", aweme_id=None, url=SHORT_LINK)

        await a_worker(CountingEgress())._resolve_endpoint(run)

        assert built
        assert [call["proxy"] for call in built] == [PROXY_URL] * len(built)

    async def test_without_an_egress_it_fails_closed(self, monkeypatch):
        built = fake_client(monkeypatch, {"abc123": DOUYIN_VIDEO})
        run = a_run("douyin.content_detail", aweme_id=None, url=SHORT_LINK)

        with pytest.raises(NotConfigured):
            await a_worker()._resolve_endpoint(run)

        assert built == []

    async def test_a_link_to_an_author_sent_for_a_post_is_named(self, monkeypatch):
        """Was the same "missing content_id", which blamed the caller's id."""
        fake_client(monkeypatch, {"abc123": DOUYIN_USER})
        run = a_run("douyin.content_detail", aweme_id=None, url=SHORT_LINK)

        with pytest.raises(InvalidParam) as raised:
            await a_worker(CountingEgress())._resolve_endpoint(run)

        assert raised.value.details == {
            "field": "url",
            "reason": "wrong_resource",
            "resource": "user",
            "expected": "video",
        }

    async def test_a_full_link_of_the_wrong_kind_costs_no_request(self, monkeypatch):
        built = fake_client(monkeypatch)
        egress = CountingEgress()
        run = a_run("douyin.content_detail", aweme_id=None, url=DOUYIN_USER)

        with pytest.raises(InvalidParam):
            await a_worker(egress)._resolve_endpoint(run)

        assert built == []
        assert egress.calls == 0

    async def test_a_link_that_lands_on_the_other_platform_is_refused(self, monkeypatch):
        fake_client(monkeypatch, {"abc123": TIKTOK_VIDEO})
        run = a_run("douyin.content_detail", aweme_id=None, url=SHORT_LINK)

        with pytest.raises(InvalidUrl) as raised:
            await a_worker(CountingEgress())._resolve_endpoint(run)

        assert raised.value.details["reason"] == "platform_mismatch"

    async def test_a_callers_own_id_wins_over_the_link(self, monkeypatch):
        """The route forwards both when the caller sent an id and a short link.

        This is the one shape that worked before the fix, so it is the one the
        fix must not touch: no expansion, and the params go on as they came.
        """
        built = fake_client(monkeypatch, {"abc123": DOUYIN_VIDEO})
        egress = CountingEgress()
        run = a_run("douyin.content_detail", aweme_id="7000000000000000001", url=SHORT_LINK)

        endpoint, params = await a_worker(egress)._resolve_endpoint(run)

        assert (endpoint, params) == (run.endpoint, run.params)
        assert built == []
        assert egress.calls == 0

    async def test_an_id_the_route_already_extracted_is_left_alone(self, monkeypatch):
        built = fake_client(monkeypatch)
        egress = CountingEgress()
        run = a_run("douyin.content_detail", aweme_id="7372484719365098803", url=None)

        endpoint, params = await a_worker(egress)._resolve_endpoint(run)

        assert (endpoint, params) == (run.endpoint, run.params)
        assert built == []
        assert egress.calls == 0


# --------------------------------------------------------------------------
# choosing the exit
# --------------------------------------------------------------------------


def a_proxy(url: str, *, cipher: Cipher, healthy: bool = True) -> Proxy:
    row_id = uuid.uuid4()
    return Proxy(id=row_id, url_encrypted=cipher.encrypt(url, aad=str(row_id)), healthy=healthy)


class FakeSession:
    """Answers the two queries behind an exit with fixed rows, and counts them.

    ``identities`` is what ``IdentityRepository.list_exits`` reads, ``proxies``
    what ``ProxyRepository.list_all`` does.
    """

    def __init__(
        self,
        identities: list[IdentityExit] | None = None,
        *,
        proxies: list[Proxy] | None = None,
    ) -> None:
        self.identities = identities or []
        self.proxies = proxies or []
        self.queries = 0

    async def execute(self, _statement: Any) -> Any:
        self.queries += 1
        return SimpleNamespace(all=lambda: list(self.identities))

    async def scalars(self, _statement: Any) -> Any:
        self.queries += 1
        return SimpleNamespace(all=lambda: list(self.proxies))


def session_factory_for(session: FakeSession) -> Any:
    @asynccontextmanager
    async def factory() -> Any:
        yield session

    return factory


def an_identity(
    proxy: Proxy | None = None,
    *,
    state: IdentityState = IdentityState.ACTIVE,
    rotation: list[str] | None = None,
) -> IdentityExit:
    """Where one identity's requests leave from; no proxy is the host itself.

    ``rotation`` is ``Identity.rotation_endpoints``: every endpoint, only the
    listed ones, or none for an identity reserved for requests that name it.
    """
    return IdentityExit(uuid.uuid4(), state.value, rotation, proxy)


class TestPlatformExits:
    """The hop may only leave from an exit the platform's requests already use."""

    cipher = Cipher(SECRET_KEY)

    def proxy(self, name: str, *, healthy: bool = True, cipher: Cipher | None = None) -> Proxy:
        return a_proxy(f"http://{name}.example:1", cipher=cipher or self.cipher, healthy=healthy)

    async def exits(
        self, session: FakeSession, *, identity_id: str | None = None
    ) -> list[str | None]:
        return list(
            await parsing.platform_exits(
                session, self.cipher, Platform.DOUYIN, identity_id=identity_id
            )
        )

    async def test_unbound_identities_expand_from_the_host_whatever_the_proxies(self):
        """Issue #855: three healthy proxies that cannot reach Douyin, and eight
        Douyin identities fetching directly. Every short link was sent to a proxy."""
        session = FakeSession(
            [an_identity() for _ in range(8)],
            proxies=[self.proxy(name) for name in ("a", "b", "c")],
        )

        for _ in range(20):
            assert await self.exits(session) == [None]

    async def test_bound_identities_never_expand_from_the_host(self):
        bound = [an_identity(self.proxy("a")), an_identity(self.proxy("b"))]
        session = FakeSession(bound, proxies=[self.proxy("unused")])

        for _ in range(20):
            assert sorted(await self.exits(session)) == [
                "http://a.example:1",
                "http://b.example:1",
            ]

    async def test_a_mixed_pool_leaves_from_either_and_tries_each_once(self):
        """Drawn by identity, as rotation is: seven of eight sit on one exit."""
        shared = self.proxy("a")
        session = FakeSession([an_identity(shared) for _ in range(7)] + [an_identity()])

        first = []
        for _ in range(200):
            exits = await self.exits(session)
            assert sorted(exits, key=str) == [None, "http://a.example:1"]
            first.append(exits[0])

        assert set(first) == {None, "http://a.example:1"}
        assert first.count(None) < 100

    async def test_no_more_exits_than_one_fetch_would_try(self):
        session = FakeSession([an_identity(self.proxy(f"p{n}")) for n in range(10)])

        assert len(await self.exits(session)) == parsing.EXPAND_MAX_EXITS

    async def test_an_unhealthy_proxy_is_never_chosen(self):
        session = FakeSession(
            [an_identity(self.proxy("down", healthy=False)), an_identity(self.proxy("up"))]
        )

        for _ in range(20):
            assert await self.exits(session) == ["http://up.example:1"]

    async def test_every_bound_proxy_down_leaves_no_exit_rather_than_a_new_one(self):
        """Not the host, and not a healthy proxy no identity of the platform uses."""
        session = FakeSession(
            [an_identity(self.proxy("down", healthy=False))], proxies=[self.proxy("unused")]
        )

        assert await self.exits(session) == []

    async def test_a_proxy_from_another_secret_key_is_skipped(self):
        stale = Cipher("a-different-secret-key-0123456789abcdef")
        session = FakeSession(
            [an_identity(self.proxy("stale", cipher=stale)), an_identity(self.proxy("ok"))]
        )

        for _ in range(20):
            assert await self.exits(session) == ["http://ok.example:1"]

    async def test_an_identity_out_of_rotation_does_not_lend_its_exit(self):
        """An account kept for the requests that name it stays off the rest."""
        for kept_from in ([], ["douyin.author_posts"]):
            session = FakeSession(
                [an_identity(rotation=kept_from), an_identity(self.proxy("guest"))]
            )
            for _ in range(20):
                assert await self.exits(session) == ["http://guest.example:1"]

    async def test_a_pool_limited_to_some_endpoints_still_lends_its_exits(self):
        """Unpinned requests do leave from there, and proxies nobody uses may
        not reach the platform (#855)."""
        session = FakeSession(
            [an_identity(rotation=["douyin.author_posts"])], proxies=[self.proxy("unused")]
        )

        for _ in range(20):
            assert await self.exits(session) == [None]

    async def test_a_pool_of_reserved_identities_is_one_with_no_identities(self):
        """No unpinned request leaves from them, so no unpinned link does either:
        not from the host behind the unbound one, nor from the bound one's proxy."""
        own = self.proxy("own")
        session = FakeSession(
            [an_identity(rotation=[]), an_identity(own, rotation=[])],
            proxies=[own, self.proxy("spare"), self.proxy("down", healthy=False)],
        )

        for _ in range(20):
            assert await self.exits(session) == ["http://spare.example:1"]

    async def test_a_reserved_identitys_proxy_is_lent_when_no_other_is_healthy(self):
        own = self.proxy("own")
        session = FakeSession(
            [an_identity(rotation=[]), an_identity(own, rotation=[])],
            proxies=[own, self.proxy("down", healthy=False)],
        )

        assert await self.exits(session) == ["http://own.example:1"]

    async def test_reserved_identities_and_no_proxies_expand_from_the_host(self):
        """There is no other exit, and the platform has already been shown it."""
        assert await self.exits(FakeSession([an_identity(rotation=[])])) == [None]

    async def test_a_resting_identitys_exit_is_used_only_when_none_is_ready(self):
        resting = an_identity(state=IdentityState.COOLING)
        ready = an_identity(self.proxy("ready"), state=IdentityState.DEGRADED)

        for _ in range(20):
            assert await self.exits(FakeSession([resting, ready])) == ["http://ready.example:1"]
        assert await self.exits(FakeSession([resting])) == [None]

    async def test_a_pinned_identity_answers_with_its_own_exit(self):
        """The request can only leave from there, so the hop does too."""
        reserved = an_identity(self.proxy("own"), rotation=[], state=IdentityState.COOLING)
        session = FakeSession([reserved, an_identity(), an_identity(self.proxy("guest"))])

        for _ in range(20):
            assert await self.exits(session, identity_id=str(reserved.identity_id)) == [
                "http://own.example:1"
            ]

    async def test_a_pinned_identitys_proxy_is_used_while_marked_unhealthy(self):
        """The pinned request goes through it whatever the prober last said."""
        pinned = an_identity(self.proxy("own", healthy=False))
        session = FakeSession([pinned, an_identity(self.proxy("guest"))])

        assert await self.exits(session, identity_id=str(pinned.identity_id)) == [
            "http://own.example:1"
        ]

    @pytest.mark.parametrize("spell", [str.upper, lambda pin: pin.replace("-", "")])
    async def test_a_pin_is_a_uuid_however_it_is_spelled(self, spell):
        """``dtk fetch`` accepts these too, and lost the pin without a word."""
        pinned = an_identity(self.proxy("own"))
        session = FakeSession([pinned, an_identity(self.proxy("guest"))])

        assert await self.exits(session, identity_id=spell(str(pinned.identity_id))) == [
            "http://own.example:1"
        ]

    async def test_a_pin_that_is_no_uuid_is_refused_rather_than_ignored(self):
        with pytest.raises(InvalidParam):
            await self.exits(FakeSession([an_identity()]), identity_id="0a1b2c3d")

    async def test_a_pin_on_another_platform_expands_as_if_unpinned(self):
        """The scheduler refuses the pair by name, which says more than this could."""
        session = FakeSession([an_identity(self.proxy("a"))])

        assert await self.exits(session, identity_id=str(uuid.uuid4())) == ["http://a.example:1"]

    async def test_the_usual_answer_costs_one_query(self):
        session = FakeSession([an_identity()])

        await self.exits(session)

        assert session.queries == 1


class TestExitsBeforeAnyIdentity:
    """A platform nobody has minted for has shown nothing yet."""

    cipher = Cipher(SECRET_KEY)

    async def exits(self, *proxies: Proxy) -> list[str | None]:
        session = FakeSession(proxies=list(proxies))
        return list(await parsing.platform_exits(session, self.cipher, Platform.DOUYIN))

    async def test_no_proxies_configured_expands_directly(self):
        """The host is the only exit there is, and the one a mint would use."""
        assert await self.exits() == [None]

    async def test_it_rotates_over_the_healthy_proxies_and_never_the_host(self):
        """A single expander address would be a fingerprint of its own.

        Twenty draws over two proxies: all-same is a one-in-half-a-million
        coincidence, which is a fair price for catching a fixed choice.
        """
        rows = [
            a_proxy("http://a.example:1", cipher=self.cipher),
            a_proxy("http://b.example:2", cipher=self.cipher),
            a_proxy("http://down.example:3", cipher=self.cipher, healthy=False),
        ]

        draws = [await self.exits(*rows) for _ in range(20)]

        assert {draw[0] for draw in draws} == {"http://a.example:1", "http://b.example:2"}
        assert all(len(draw) == 2 for draw in draws)

    async def test_every_proxy_down_leaves_no_exit_rather_than_the_host(self):
        assert await self.exits(a_proxy(PROXY_URL, cipher=self.cipher, healthy=False)) == []


class TestPoolEgress:
    cipher = Cipher(SECRET_KEY)

    async def test_it_opens_its_own_session(self):
        session = FakeSession([an_identity(a_proxy(PROXY_URL, cipher=self.cipher))])
        egress = parsing.PoolEgress(self.cipher, session_factory=session_factory_for(session))

        assert await egress(Platform.DOUYIN, None) == [PROXY_URL]

    async def test_having_no_exit_is_refused_rather_than_leaked(self, monkeypatch):
        built = fake_client(monkeypatch, {"abc123": DOUYIN_VIDEO})
        down = a_proxy(PROXY_URL, cipher=self.cipher, healthy=False)
        session = FakeSession([an_identity(down)])
        egress = parsing.PoolEgress(self.cipher, session_factory=session_factory_for(session))

        with pytest.raises(IdentityPoolExhausted) as raised:
            await plan(SHORT_LINK, parsing.egress_fetcher(egress))

        assert raised.value.retry_after
        assert raised.value.details == {"reason": "no_healthy_egress", "platform": "douyin"}
        assert built == []

    async def test_a_direct_pool_beside_proxies_expands_the_link(self, monkeypatch):
        """Issue #855 end to end: proxies that refuse Douyin, identities that do not use them."""
        built = fake_client(
            monkeypatch,
            {"abc123": DOUYIN_VIDEO},
            unreachable={PROXY_URL: httpx.ConnectError("EndOfStream")},
        )
        session = FakeSession([an_identity()], proxies=[a_proxy(PROXY_URL, cipher=self.cipher)])
        egress = parsing.PoolEgress(self.cipher, session_factory=session_factory_for(session))

        endpoint, _ = await a_worker(egress)._resolve_endpoint(a_parse_run(SHORT_LINK))

        assert endpoint == "douyin.content_detail"
        assert {call["proxy"] for call in built} == {None}
