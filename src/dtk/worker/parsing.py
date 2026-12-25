"""Turning a pasted link into a concrete endpoint call.

``POST /api/v1/parse`` and the MCP ``parse_url`` tool both exist so a caller can
hand over whatever they copied and get a result, without first working out which
of ten endpoints applies. That convenience has to be paid for somewhere, and
this is where: expand the short link, decide what the link points at, and map it
onto one of the endpoints the worker already knows how to run.

Expansion is the security-sensitive half, and in two ways. A short link cannot
be validated before it is followed - that is the whole point of it - so the
target is checked against the allowlist after every hop, never before, and the
hop count is bounded. It is also an outbound request like any other, so it
leaves from where the platform's own requests leave: expanding from one address
and then fetching the content from another hands the platform both addresses
*and* the fact that they belong together, which is precisely the correlation the
pool exists to prevent. See docs/design/08-security.md and
docs/design/02-identity-pool.md.
"""

from __future__ import annotations

import asyncio
import random
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Final

import httpx
from socksio.exceptions import ProtocolError as SocksProtocolError

from dtk.core.crypto import Cipher
from dtk.core.db import session_scope
from dtk.core.errors import (
    DtkError,
    IdentityPoolExhausted,
    Internal,
    InvalidParam,
    InvalidUrl,
    NotConfigured,
    UnsupportedContent,
)
from dtk.core.logging import get_logger
from dtk.core.types import Platform
from dtk.db.models import Proxy
from dtk.db.repositories import SCHEDULABLE_STATES, IdentityRepository, ProxyRepository
from dtk.urls import (
    MAX_REDIRECTS,
    RedirectFetcher,
    ResourceKind,
    UrlKind,
    identify,
    is_allowed_host,
    resolve,
)
from dtk.worker import registry

log = get_logger(__name__)

EXPAND_TIMEOUT_SECONDS = 10.0

#: How long a whole hop may take, in multiples of the timeout that bounds each
#: step of it. Not every step has one: httpcore reads a SOCKS proxy's handshake
#: without, so a proxy that accepted and went silent held a worker slot for good,
#: and ``?proxy=`` lets a caller name one. More than 1, so that a connection
#: timing out is still reported as that and may give way to another exit.
EXPAND_DEADLINE_FACTOR: Final = 2

#: How long a caller is asked to wait when every egress is unhealthy. The proxy
#: prober sweeps on roughly this interval, so it is the soonest the answer can
#: honestly change.
EXPAND_RETRY_AFTER_SECONDS = 300

#: How many exits one short link may be tried from. The number of identities one
#: fetch may try (``dtk.services.fetch.MAX_TRANSPORT_ATTEMPTS``), so a link gives
#: up no sooner than the request it leads to would.
EXPAND_MAX_EXITS: Final = 3

#: The expansion hop carries no cookie and no signature, so the User-Agent is
#: the only thing the shortener has to go on. ``python-httpx/x.y`` is both a
#: giveaway and a reason to be answered differently than a phone would be.
EXPAND_HEADERS: Final[dict[str, str]] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
    )
}

#: Statuses that mean "there is another hop". Anything else settles the chain.
_REDIRECT_STATUSES: Final = frozenset({301, 302, 303, 307, 308})

#: What a hop raises when the request never went out: no connection, a proxy that
#: refused the tunnel or closed during the SOCKS handshake, or a proxy URL that
#: cannot be used (ValueError, or OverflowError for a SOCKS password over 255
#: bytes). Not the deadline's TimeoutError, which does not say how far the hop
#: had got.
_NEVER_SENT: Final = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.ProxyError,
    SocksProtocolError,
    ValueError,
    OverflowError,
)

#: Yields the proxy URLs one expansion may leave from, in the order to try them,
#: with ``None`` for the host's own address; empty when there is no exit to use.
#: Asked with the platform of the link and the identity the caller pinned, if
#: any. Async because the answer comes from the database.
ExitSource = Callable[[Platform, str | None], Awaitable[Sequence[str | None]]]

#: Resource kinds that map onto a P0 endpoint. Everything else is refused with a
#: code the caller can act on rather than a generic failure.
_ENDPOINT_BY_RESOURCE: dict[ResourceKind, str] = {
    ResourceKind.VIDEO: "content_detail",
    ResourceKind.USER: "author_profile",
    # TikTok only, and that is enforced by the URL layer rather than here: a
    # Douyin /collection/ link is a MIX, because Douyin's word for an author's
    # own series is the same word. Nothing produces a Douyin COLLECTION, so
    # nothing reaches douyin.collection_detail, which does not exist.
    ResourceKind.COLLECTION: "collection_detail",
    ResourceKind.MUSIC: "music_detail",
    ResourceKind.CHALLENGE: "hashtag_detail",
    ResourceKind.LIVE: "live_room",
    # A reflow link, which is what a Douyin app share link expands to: it
    # names the broadcast, not the room's web_rid.
    ResourceKind.LIVE_ROOM: "live_room_by_id",
}

#: The kinds of link /parse turns into a call. `dtk fetch` reads it too, so the
#: two entry points refuse the same links rather than each keeping a list.
LINKED_RESOURCES: Final[frozenset[ResourceKind]] = frozenset(_ENDPOINT_BY_RESOURCE)

#: Links whose "id" is a name, and the parameter that takes the name.
#:
#: A TikTok tag link is ``/tag/<name>``. Handing that name over as the hashtag
#: id sent ``#2024`` to TikTok as hashtag number 2024 - a different hashtag, or
#: none - because the only way left to tell the two apart was whether the text
#: was all digits. The link already says which it is, so it is read here.
NAMED_BY_LINK: Final[Mapping[tuple[Platform, ResourceKind], str]] = {
    (Platform.TIKTOK, ResourceKind.CHALLENGE): registry.HASHTAG_NAME,
}

#: The canonical parameter each endpoint expects the resolved id under.
_PARAM_BY_RESOURCE: dict[ResourceKind, str] = {
    ResourceKind.VIDEO: "content_id",
    ResourceKind.USER: "author_id",
    ResourceKind.COLLECTION: "collection_id",
    ResourceKind.MUSIC: "music_id",
    # A TikTok tag link carries the name, not a number; see HASHTAG_ID.
    ResourceKind.CHALLENGE: "hashtag_id",
    # A TikTok /@handle/live link carries the handle, which is what its room
    # is asked by.
    ResourceKind.LIVE: "room_id",
    ResourceKind.LIVE_ROOM: registry.LIVE_ID,
}


def redirect_fetcher(
    *,
    proxy_url: str | None = None,
    timeout: float = EXPAND_TIMEOUT_SECONDS,
    extra_hosts: frozenset[str] = frozenset(),
) -> RedirectFetcher:
    """Build a fetcher that reveals one hop at a time, through ``proxy_url``.

    Redirects are deliberately not followed by the client: each Location is
    handed back so the allowlist runs against it before anything else is
    requested. Letting httpx chase the chain itself would mean the first
    off-allowlist host had already been contacted by the time we looked.

    ``extra_hosts`` has to match what :func:`dtk.urls.expand` was given: this
    check guards the caller that hands over an unvalidated URL, and a narrower
    list here would refuse the very hop the operator allowlisted.
    """

    async def fetch(url: str) -> str | None:
        if not is_allowed_host(url, extra_hosts=extra_hosts):
            raise InvalidUrl(
                "the link points outside the supported platforms",
                details={"url": url},
            )
        opened: list[Any] = []

        async def keep(event: str, info: Mapping[str, Any]) -> None:
            if event.endswith(".connect_tcp.complete"):
                opened.append(info["return_value"])

        try:
            async with (
                asyncio.timeout(timeout * EXPAND_DEADLINE_FACTOR),
                httpx.AsyncClient(
                    follow_redirects=False,
                    proxy=proxy_url,
                    timeout=timeout,
                    headers=EXPAND_HEADERS,
                ) as client,
                # Streamed, because the hop that settles a chain is a real
                # content page: the headers answer the question, and the body
                # would be a megabyte of HTML pulled through a metered egress.
                client.stream("GET", url, extensions={"trace": keep}) as response,
            ):
                if response.status_code not in _REDIRECT_STATUSES:
                    return None
                return response.headers.get("location") or None
        except (
            httpx.HTTPError,
            SocksProtocolError,
            TimeoutError,
            ValueError,
            OverflowError,
        ) as exc:
            # The type, never the message: an httpx error quotes the URL it
            # failed on, and a proxy URL carries a password. ValueError belongs
            # here for the same reason - a proxy row saved without a scheme is
            # rejected by httpx with the whole credential in the message, and
            # letting that escape would print it in the worker's traceback.
            log.warning("parse.expand_failed", error=type(exc).__name__)
            raise Internal(
                "the short link could not be followed",
                details={"reason": "expand_failed"},
            ) from exc
        finally:
            # httpcore closes only a connection it finished making. One cut off
            # mid-handshake would stay open for as long as the proxy likes.
            for stream in opened:
                await stream.aclose()

    return fetch


def egress_fetcher(
    egress: ExitSource,
    *,
    identity_id: str | None = None,
    timeout: float = EXPAND_TIMEOUT_SECONDS,
    extra_hosts: frozenset[str] = frozenset(),
) -> RedirectFetcher:
    """A fetcher that binds itself to one of the platform's exits on its first hop.

    Once per link rather than once per hop: a chain whose hops leave from two
    different exits is a correlation we would be creating ourselves. Lazily,
    because most parses are of a full URL that never takes a hop at all, and the
    lookup behind ``egress`` is a database round trip that has no business on
    that path.

    An exit that cannot connect gives way to the platform's next one, because a
    healthy proxy is only one that reached the prober's target: it may have no
    route to this platform. Only while nothing has been sent, though - once the
    platform may have seen the link, asking again from a second exit is that same
    correlation.

    ``identity_id`` is the identity the caller pinned the request to.
    """
    bound: RedirectFetcher | None = None
    bound_for: Platform | None = None

    async def fetch(url: str) -> str | None:
        nonlocal bound, bound_for
        platform = identify(url, extra_hosts=extra_hosts).platform
        # An operator's extra host belongs to no platform and has no exits of its
        # own. Another platform does, and must not be shown this one's.
        if bound is not None and platform in (None, bound_for):
            return await bound(url)
        if platform is None:
            raise InvalidUrl(
                "the link points outside the supported platforms",
                details={"url": url},
            )

        unreachable: DtkError | None = None
        for proxy_url in await egress(platform, identity_id):
            candidate = redirect_fetcher(
                proxy_url=proxy_url, timeout=timeout, extra_hosts=extra_hosts
            )
            try:
                location = await candidate(url)
            except DtkError as exc:
                if not isinstance(exc.__cause__, _NEVER_SENT):
                    raise
                unreachable = exc
                continue
            bound, bound_for = candidate, platform
            return location
        raise unreachable or IdentityPoolExhausted(
            "no healthy proxy is available to expand the link",
            retry_after=EXPAND_RETRY_AFTER_SECONDS,
            details={"reason": "no_healthy_egress", "platform": platform.value},
        )

    return fetch


async def platform_exits(
    session: Any, cipher: Cipher, platform: Platform, *, identity_id: str | None = None
) -> list[str | None]:
    """The exits one expansion for ``platform`` may leave from, in random order.

    Those its identities already have: the proxy each is bound to, or this
    host's address for one bound to none. Any healthy proxy used to do, and a
    pool whose Douyin identities fetch directly sent every Douyin link through
    proxies that could not reach Douyin (#855).

    An exit, and deliberately not a leased identity: which one will serve the
    request is not known until the link says what it points at, and a lease taken
    here would spend a real request's quota, cool a real identity when the
    shortener is slow, and add the scheduler's wait to every short-link parse. A
    pinned identity is known, and the request can leave from nowhere else, even
    through a proxy marked unhealthy.

    Drawn from the identities rotation could use now, falling back to those
    limited to some endpoints or resting, but not to a reserved one: an account
    kept for the requests that name it must not have its address tied to everybody
    else's links. ``pool.<platform>.direct_egress`` is not read - it decides where
    identities are minted, and an unbound one sends its requests from this host
    whatever it says.

    A platform with no identities, or only reserved ones, gets any healthy proxy -
    a reserved identity's only when no other is healthy - and the host's address
    only on a deployment with no proxies at all. Empty means every exit is a proxy
    that is down: neither the host nor some other proxy may stand in, since the
    platform has not been shown either.
    """
    try:
        pin = uuid.UUID(identity_id) if identity_id else None
    except ValueError:
        raise InvalidParam(f"not an identity id: {identity_id}") from None
    identities = await IdentityRepository(session).list_exits(platform)
    pinned = [e for e in identities if e.identity_id == pin]
    exits = (
        pinned
        or [e for e in identities if e.rotation_endpoints is None]
        or [e for e in identities if e.rotation_endpoints]
    )
    exits = [e for e in exits if e.state in SCHEDULABLE_STATES] or exits
    # One entry per identity, so an exit is drawn as often as rotation uses it.
    rows: list[Proxy | None] = [e.proxy for e in exits]
    if not rows:
        proxies = await ProxyRepository(session).list_all()
        reserved = {e.proxy.id for e in identities if e.proxy}
        spare = [row for row in proxies if row.healthy and row.id not in reserved]
        rows = list(spare or proxies) or [None]
    random.shuffle(rows)

    urls: list[str | None] = []
    for row in {row.id if row else None: row for row in rows}.values():
        if len(urls) == EXPAND_MAX_EXITS:
            break
        if row is None:
            urls.append(None)
        elif (row.healthy or pinned) and (url := _decrypt(cipher, row)) is not None:
            urls.append(url)
    log.debug("parse.expand_exits", platform=platform.value, exits=len(urls), direct=None in urls)
    return urls


def _decrypt(cipher: Cipher, row: Proxy) -> str | None:
    try:
        return cipher.decrypt(row.url_encrypted, aad=str(row.id))
    except Exception:
        # Encrypted under a different secret key. Skipping the row beats failing
        # a parse that the next proxy would have served.
        log.warning("parse.expand_egress_undecryptable", proxy_id=str(row.id))
        return None


class PoolEgress:
    """:data:`ExitSource` over the identity pool, with its own session.

    The worker resolves the endpoint before it opens the session the fetch runs
    in, so this one cannot borrow it.
    """

    __slots__ = ("_cipher", "_session_factory")

    def __init__(
        self, cipher: Cipher, *, session_factory: Callable[[], Any] = session_scope
    ) -> None:
        self._cipher = cipher
        self._session_factory = session_factory

    async def __call__(self, platform: Platform, identity_id: str | None) -> list[str | None]:
        async with self._session_factory() as session:
            return await platform_exits(session, self._cipher, platform, identity_id=identity_id)


async def no_egress(_platform: Platform, _identity_id: str | None) -> list[str | None]:
    """The default :data:`ExitSource`: refuse rather than leave from the host.

    A worker assembled without an egress still parses full URLs, since those
    take no hop. Only a short link reaches here, and answering it from this
    host's public address may be the leak the module docstring is about, so the
    wiring mistake is reported instead of quietly worked around.
    """
    raise NotConfigured(
        "short-link expansion has no egress configured",
        details={"reason": "no_expand_egress"},
    )


async def resolve_link(
    url: str, fetcher: Any, *, extra_hosts: frozenset[str] = frozenset()
) -> UrlKind:
    """Expand and identify, or raise with a code the caller can branch on."""
    identified = await resolve(url, fetcher, max_hops=MAX_REDIRECTS, extra_hosts=extra_hosts)
    if identified.platform is None:
        raise InvalidUrl(
            "the URL was not recognized as a supported Douyin or TikTok link",
            details={"url": url},
        )
    if identified.resource not in _ENDPOINT_BY_RESOURCE:
        raise UnsupportedContent(
            f"links of this kind are not supported yet: {identified.resource.value}",
            details={"resource": identified.resource.value},
        )
    if not identified.resource_id:
        raise InvalidUrl(
            "the link is recognized but carries no identifier",
            details={"url": url, "resource": identified.resource.value},
        )
    return identified


def to_call(identified: UrlKind) -> tuple[str, dict[str, Any]]:
    """Map an identified link onto ``(endpoint_name, canonical_params)``."""
    platform = identified.platform
    if platform is None:  # pragma: no cover - resolve_link already refused this
        raise InvalidUrl("the link carries no platform", details={"url": identified.original})
    capability = _ENDPOINT_BY_RESOURCE[identified.resource]
    param = NAMED_BY_LINK.get(
        (platform, identified.resource), _PARAM_BY_RESOURCE[identified.resource]
    )
    return f"{platform.value}.{capability}", {param: identified.resource_id}


async def plan(
    url: str, fetcher: Any, *, extra_hosts: frozenset[str] = frozenset()
) -> tuple[str, dict[str, Any]]:
    """The whole journey: a pasted link in, an endpoint call out.

    ``extra_hosts`` is ``security.url_allowlist``, and it only ever lets a
    redirect hop through: an entry names no platform, so a chain that ends on
    one is refused here as unrecognized rather than turned into a call.
    """
    identified = await resolve_link(url, fetcher, extra_hosts=extra_hosts)
    endpoint, params = to_call(identified)
    log.info(
        "parse.resolved",
        platform=identified.platform.value if identified.platform else None,
        resource=identified.resource.value,
        endpoint=endpoint,
        expanded=identified.url != identified.original,
    )
    return endpoint, params


#: The ids a link can stand in for on an endpoint that already names itself,
#: and what the link has to turn out to be. A comment reply takes a post and a
#: comment; only the post has a link, so only the post is here.
_RESOURCE_BY_PARAM: Final[dict[str, ResourceKind]] = {
    registry.CONTENT_ID: ResourceKind.VIDEO,
    registry.MUSIC_ID: ResourceKind.MUSIC,
    registry.HASHTAG_ID: ResourceKind.CHALLENGE,
    registry.ROOM_ID: ResourceKind.LIVE,
    registry.LIVE_ID: ResourceKind.LIVE_ROOM,
    registry.AUTHOR_ID: ResourceKind.USER,
}


#: A link that turns out, once followed, to name what a sibling endpoint is
#: asked by. ``/douyin/live?url=<v.douyin.com link>`` is the case: the route
#: cannot know before the hop whether the share link opens a room by its
#: web_rid or a broadcast by its own id, and an app's share link is the second
#: - refusing it as "not a live room" would refuse the link the app hands out.
_ANSWERED_BY_SIBLING: Final[
    Mapping[tuple[registry.Capability, ResourceKind], registry.Capability]
] = {
    (registry.Capability.LIVE_ROOM, ResourceKind.LIVE_ROOM): registry.Capability.LIVE_ROOM_BY_ID,
}


def _holds(params: Mapping[str, Any], canonical: str) -> bool:
    """Whether ``params`` already carries ``canonical``, under any alias."""
    return any(
        value not in (None, "") and registry.ALIASES.get(key, key) == canonical
        for key, value in params.items()
    )


async def complete(
    endpoint: str,
    params: Mapping[str, Any],
    fetcher: RedirectFetcher,
    *,
    extra_hosts: frozenset[str] = frozenset(),
) -> tuple[str, dict[str, Any]]:
    """Fill in the id ``endpoint`` keys on from the link it was handed instead.

    The content routes accept ``url`` in place of an id, and a short link gives
    up its id only by being followed - a network call the API does not make. So
    the route forwards the link with the id left empty, and the expansion
    happens here, from the same exits as :func:`plan`.

    Only ``parse`` used to do this. Every other endpoint reached the registry
    holding a ``url`` it drops as an envelope parameter, and
    ``/douyin/video?url=https://v.douyin.com/...`` - the link the docstring
    named as working - failed on "missing content_id" (issue #767).

    A caller's own id wins over the link, as it does at the route. A full link
    is identified without a request; only a short link costs one.

    Returns the endpoint with the parameters, because the link can decide the
    endpoint too: see ``_ANSWERED_BY_SIBLING``.
    """
    definition = registry.definition_for(endpoint)
    url = str(params.get("url") or "").strip()
    wanted = next((name for name in _RESOURCE_BY_PARAM if name in definition.accepts), None)
    if not url or wanted is None or _holds(params, wanted):
        return endpoint, dict(params)

    identified = await resolve(url, fetcher, max_hops=MAX_REDIRECTS, extra_hosts=extra_hosts)
    if identified.platform is not definition.platform:
        raise InvalidUrl(
            "this URL belongs to a different platform than the endpoint addressed",
            details={
                "reason": "platform_mismatch",
                "url_platform": identified.platform.value if identified.platform else None,
                "endpoint_platform": definition.platform.value,
            },
        )
    expected = _RESOURCE_BY_PARAM[wanted]
    sibling = _ANSWERED_BY_SIBLING.get((definition.capability, identified.resource))
    if sibling is not None and identified.resource_id:
        other = registry.endpoint_name(definition.platform, sibling)
        rest = {
            key: value
            for key, value in params.items()
            if key != "url" and registry.ALIASES.get(key, key) != wanted
        }
        rest[_PARAM_BY_RESOURCE[identified.resource]] = identified.resource_id
        log.info("parse.completed", endpoint=other, resource=identified.resource.value)
        return other, rest
    if identified.resource is not expected:
        # Used to surface as the same "missing content_id", which told the
        # caller their id was wrong when it was the link that was.
        raise InvalidParam(
            f"the link points at a {identified.resource.value}; "
            f"{endpoint} takes a link to a {expected.value}",
            details={
                "field": "url",
                "reason": "wrong_resource",
                "resource": identified.resource.value,
                "expected": expected.value,
            },
        )
    if not identified.resource_id:
        raise InvalidUrl(
            "the link is recognized but carries no identifier",
            details={"url": url, "resource": identified.resource.value},
        )

    named = NAMED_BY_LINK.get((definition.platform, identified.resource))
    if named is not None and named not in definition.accepts:
        # A short link to a TikTok tag reached an endpoint that lists by number.
        raise InvalidParam(
            f"the link names the {identified.resource.value} rather than numbering it, "
            f"and {endpoint} takes the number; look it up by name first",
            details={"field": "url", "reason": "named_resource", "name": identified.resource_id},
        )
    filled = {
        key: value
        for key, value in params.items()
        if key != "url" and registry.ALIASES.get(key, key) != wanted
    }
    filled[named or wanted] = identified.resource_id
    log.info("parse.completed", endpoint=endpoint, resource=identified.resource.value)
    return endpoint, filled


__all__ = [
    "EXPAND_DEADLINE_FACTOR",
    "EXPAND_HEADERS",
    "EXPAND_MAX_EXITS",
    "EXPAND_RETRY_AFTER_SECONDS",
    "EXPAND_TIMEOUT_SECONDS",
    "LINKED_RESOURCES",
    "NAMED_BY_LINK",
    "ExitSource",
    "PoolEgress",
    "complete",
    "egress_fetcher",
    "no_egress",
    "plan",
    "platform_exits",
    "redirect_fetcher",
    "resolve_link",
    "to_call",
]
