"""Outcome classification, and the row every request leaves behind.

The split between BUSINESS_ERROR and RISK_CONTROL is the single most
consequential judgement this system makes. V4 treated every non-200 alike, so
looking up a deleted video could condemn a working cookie; conversely, mistaking
a risk-control page for a business error keeps sending a burnt identity back
into rotation.

There used to be two classifiers, and the production path used the cruder one:
a 401, 403 or 444 - the platform refusing the identity - was filed as a business
error, which cools nothing, trips no circuit and tells the caller the content
does not exist. These tests go through :class:`FetchService` with the real
ruleset behind a fake socket, so the pipeline's verdict is the thing asserted
rather than a helper nothing calls.

``tests/unit/test_transport.py`` owns the ruleset itself; this file owns what
the pipeline does with it, and the two must not disagree about a status code.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from dtk.core.config import Config
from dtk.core.errors import (
    DtkError,
    EndpointCircuitOpen,
    IdentityLoginRequired,
    IdentityPoolExhausted,
    InvalidParam,
    NotFound,
    UpstreamChanged,
    UpstreamRiskControl,
    UpstreamUnreachable,
)
from dtk.core.types import BrowserFamily, LoginNeed, Outcome, Platform, RejectReason
from dtk.identity.pool import LiveIdentity
from dtk.platforms import get_adapter
from dtk.platforms.base import RequestSpec as PlatformRequestSpec
from dtk.scheduler.leases import Lease
from dtk.services import cache
from dtk.services import fetch as fetch_module
from dtk.services.fetch import FetchContext, FetchService, _decode, _dump
from dtk.signing.base import SIGNER_BROWSER, SignedParams
from dtk.transport.base import (
    Fingerprint,
    RawResponse,
    TransportFailure,
    TransportIdentity,
)
from dtk.transport.classify import classify_detailed
from dtk.worker import registry
from tests.replay.support import FIXTURES

ENDPOINT = "douyin.content_detail"
IDENTITY_ID = "6f1d7f4e-4c0a-4b3a-9f2e-1d0c8a5b7e31"
#: A second one, for the tests that have to tell "the identity the caller
#: named" apart from "whichever one the pool handed out".
PINNED_ID = "9a2c33b1-77de-4d55-8f10-2b6e4c9a0d18"
PROXY_ID = uuid.UUID("2b9c1e77-3c2a-4a55-8f10-9d6b4c2e0a13")
CHROME_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/130.0.0.0 Safari/537.36"


def response(status: int = 200, payload=None, body: bytes | None = None) -> RawResponse:
    if body is None:
        body = json.dumps(payload if payload is not None else {}).encode()
    return RawResponse(
        status=status,
        headers={"content-type": "application/json; charset=utf-8"},
        body=body,
        final_url="https://www.douyin.com/x",
        elapsed_ms=12,
    )


@pytest.fixture
def adapter():
    return get_adapter(Platform.DOUYIN)


class FakeScheduler:
    """Grants one lease, or refuses the way the real scheduler refuses."""

    def __init__(self, reject: DtkError | None = None) -> None:
        self.reject = reject
        self.released: list[Outcome] = []
        #: Every identity the service asked for, so a test can assert that a
        #: pinned request never widened to the pool.
        self.asked_for: list[str | None] = []
        #: What each request said it would lose on a guest.
        self.logins: list[LoginNeed] = []

    async def acquire(
        self,
        endpoint: str,
        platform: Platform,
        *,
        identity_id: str | None = None,
        login: LoginNeed = LoginNeed.NONE,
    ) -> Lease:
        self.asked_for.append(identity_id)
        self.logins.append(login)
        if self.reject is not None:
            raise self.reject
        return Lease(
            identity_id=identity_id or IDENTITY_ID,
            endpoint=endpoint,
            lease_id="lease-1",
            tokens_left=3,
        )

    async def release(self, lease: Lease, outcome: Outcome) -> None:
        self.released.append(outcome)


class FakePool:
    """Remembers what the identity was charged with; the DB is out of scope."""

    def __init__(self, identity: LiveIdentity | None) -> None:
        self.identity = identity
        self.recorded: list[Outcome] = []

    async def load(self, session: Any, identity_id: str, *, proxy_url: str | None = None) -> Any:
        return self.identity

    async def record_outcome(self, session: Any, identity_id: str, outcome: Outcome, **_: Any):
        self.recorded.append(outcome)


class FakeTransport:
    """The real ruleset; only the socket is faked."""

    def __init__(self, answer: RawResponse | BaseException) -> None:
        self.answer = answer
        #: Every identity the transport was asked to send as.
        self.senders: list[Any] = []
        #: And every request, as the transport received it.
        self.specs: list[Any] = []

    def classify(self, response=None, exception=None, *, empty_body_is_normal=False):
        return classify_detailed(response, exception)

    async def request(self, identity: Any, spec: Any, timeout: float | None = None) -> RawResponse:
        self.senders.append(identity)
        self.specs.append(spec)
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer

    async def evict(self, identity_id: str) -> None: ...

    async def close(self) -> None: ...


class FakeSession:
    """Collects the rows written; ``get`` answers the proxy-id lookup."""

    def __init__(self, proxy_id: uuid.UUID | None = PROXY_ID) -> None:
        self.rows: list[Any] = []
        self.proxy_id = proxy_id

    def add(self, row: Any) -> None:
        self.rows.append(row)

    async def get(self, entity: Any, key: Any) -> Any:
        return SimpleNamespace(id=key, proxy_id=self.proxy_id)


def identity(*, authenticated: bool = False) -> LiveIdentity:
    return LiveIdentity(
        id=IDENTITY_ID,
        platform=Platform.DOUYIN,
        cookies={"ttwid": "x"},
        fingerprint=Fingerprint(
            browser_family=BrowserFamily.CHROME, browser_major=130, user_agent=CHROME_UA
        ),
        proxy_url="http://user:pass@exit.example:8080",
        authenticated=authenticated,
    )


async def signer(platform: Platform, spec: PlatformRequestSpec, sender: TransportIdentity):
    """The real SignedParams, so the pipeline's signer seam is exercised."""
    return SignedParams(query="a_bogus=AAA", params={"a_bogus": "AAA"}, signer=SIGNER_BROWSER)


def service(
    answer: RawResponse | BaseException = None,  # type: ignore[assignment]
    *,
    scheduler: FakeScheduler | None = None,
    pool: FakePool | None = None,
) -> FetchService:
    return FetchService(
        scheduler=scheduler or FakeScheduler(),  # type: ignore[arg-type]
        pool=pool or FakePool(identity()),  # type: ignore[arg-type]
        transport=FakeTransport(answer if answer is not None else response(200, {})),  # type: ignore[arg-type]
        sign=signer,
        cooldown_base=60,
    )


async def run_fetch(
    svc: FetchService,
    session: FakeSession,
    *,
    parse=lambda payload: payload,
    cache_ttl: int = 0,
    ctx: FetchContext | None = None,
):
    return await svc.fetch(
        session,  # type: ignore[arg-type]
        Platform.DOUYIN,
        ENDPOINT,
        {"aweme_id": "7123"},
        parse=parse,
        cache_ttl=cache_ttl,
        ctx=ctx,
    )


def rows(session: FakeSession) -> list[Any]:
    return [row for row in session.rows if hasattr(row, "outcome")]


class TestClassification:
    """What the pipeline concludes, through the classifier it actually uses."""

    def test_a_healthy_payload_is_ok(self, adapter):
        payload = {"status_code": 0, "aweme_detail": {"aweme_id": "1", "desc": "x"}}
        classification, decoded = service()._classify(
            adapter, "douyin.content_detail", response(200, payload)
        )
        assert classification.outcome is Outcome.OK
        assert decoded == payload

    @pytest.mark.parametrize("status", [401, 403, 405, 412, 429, 444])
    def test_refusal_statuses_are_risk_control(self, adapter, status):
        """The platform refusing this caller. Filing these as business errors is
        what left nothing to cool the identity and nothing to trip the circuit -
        the outage the console could not see."""
        classification, _ = service()._classify(
            adapter, "douyin.content_detail", response(status, {})
        )
        assert classification.outcome is Outcome.RISK_CONTROL

    @pytest.mark.parametrize("status", [400, 404, 410, 451])
    def test_content_statuses_are_business_errors(self, adapter, status):
        """A 404 is a fact about the content. Counting it against the identity
        is exactly the V4 bug this project exists to avoid."""
        classification, _ = service()._classify(
            adapter, "douyin.content_detail", response(status, {})
        )
        assert classification.outcome is Outcome.BUSINESS_ERROR

    @pytest.mark.parametrize("status", [407, 408, 500, 502, 503, 504])
    def test_unreachable_statuses_are_network_errors(self, adapter, status):
        """407 is the proxy, not the platform: a lapsed subscription has to reach
        the health probe rather than look like missing content."""
        classification, _ = service()._classify(
            adapter, "douyin.content_detail", response(status, {})
        )
        assert classification.outcome is Outcome.NETWORK_ERROR

    def test_a_challenge_page_is_risk_control(self, adapter):
        page = b"<html><script src='/verify_center/captcha.js'></script></html>"
        classification, decoded = service()._classify(
            adapter, "douyin.content_detail", response(200, body=page)
        )
        assert classification.outcome is Outcome.RISK_CONTROL
        assert decoded is None

    def test_an_unreadable_200_is_not_evidence_against_the_identity(self, adapter):
        """No challenge marker, no envelope, just not JSON. The identity did get
        served, so the caller hears about a changed response and the pool is left
        alone; cooling on this would burn identities over a shape change."""
        classification, decoded = service()._classify(
            adapter, "douyin.content_detail", response(200, body=b"<html>hi")
        )
        assert classification.outcome is Outcome.OK
        assert decoded is None

    def test_adapter_risk_marker_wins_over_a_200(self, adapter):
        """The platform's tell is a structurally valid 200 with the payload
        hollowed out, which is why status alone is not enough."""
        empty = {"status_code": 0, "aweme_detail": None}
        classification, _ = service()._classify(
            adapter, "douyin.content_detail", response(200, empty)
        )
        assert classification.outcome is Outcome.RISK_CONTROL


class TestPipelineOutcomes:
    """The verdict has to reach the identity, the caller and the row alike."""

    async def test_a_refusal_cools_the_identity_and_is_reported_as_one(self):
        pool = FakePool(identity())
        scheduler = FakeScheduler()
        svc = service(response(403, {}), scheduler=scheduler, pool=pool)
        session = FakeSession()

        with pytest.raises(UpstreamRiskControl):
            await run_fetch(svc, session)

        assert pool.recorded == [Outcome.RISK_CONTROL]
        assert scheduler.released == [Outcome.RISK_CONTROL]
        assert rows(session)[0].outcome == Outcome.RISK_CONTROL.value
        assert rows(session)[0].error_code == "http.risk_status"

    @pytest.mark.parametrize(
        ("answer", "rule"),
        [
            pytest.param(
                replace(response(200, {}), headers={"tt_orcas_res": "1"}),
                "signature.rejected",
                id="the-signer",
            ),
            pytest.param(response(403, {}), "http.risk_status", id="the-status"),
            pytest.param(
                response(200, {"status_code": 0, "verify_center_decision_conf": "SECRET"}),
                "platform.risk_marker",
                id="the-platform-s-own-marker",
            ),
        ],
    )
    async def test_a_refusal_names_the_rule_and_none_of_the_evidence(self, answer, rule):
        """A caller without the log cannot tell our signer from a burnt exit
        by the code alone (#856). Compared whole, so nothing the rule matched
        on can join it here unnoticed."""
        session = FakeSession()

        with pytest.raises(UpstreamRiskControl) as excinfo:
            await run_fetch(service(answer), session)

        assert excinfo.value.details == {"endpoint": ENDPOINT, "classification_rule": rule}
        assert rows(session)[0].error_code == rule

    async def test_a_refusal_without_a_rule_says_nothing_about_one(self, monkeypatch):
        """Absent rather than null: a client checks for the key."""

        async def refused(*_: Any, **__: Any) -> fetch_module._Attempt:
            lease = Lease(
                identity_id=IDENTITY_ID, endpoint=ENDPOINT, lease_id="lease-1", tokens_left=3
            )
            return fetch_module._Attempt(lease=lease, outcome=Outcome.RISK_CONTROL)

        monkeypatch.setattr(FetchService, "_call_once", refused)

        with pytest.raises(UpstreamRiskControl) as excinfo:
            await run_fetch(service(), FakeSession())

        assert excinfo.value.details == {"endpoint": ENDPOINT}

    async def test_a_missing_video_still_leaves_the_identity_alone(self):
        pool = FakePool(identity())
        svc = service(response(404, {}), pool=pool)
        session = FakeSession()

        with pytest.raises(NotFound):
            await run_fetch(svc, session)

        assert pool.recorded == [Outcome.BUSINESS_ERROR]
        # The outcome and the 404 beside it say everything; a rule name here
        # would put a red badge on every deleted video in the console.
        assert rows(session)[0].error_code is None

    async def test_a_login_wall_is_reported_as_one_not_as_a_missing_post(self):
        """TikTok's 2483 for a guest's keyword search came back as NOT_FOUND."""
        pool = FakePool(identity())
        svc = service(
            response(200, {"status_code": 2483, "status_msg": "Please login your account first"}),
            pool=pool,
        )
        session = FakeSession()

        with pytest.raises(IdentityLoginRequired) as excinfo:
            await run_fetch(svc, session)

        assert excinfo.value.details["endpoint"] == ENDPOINT
        # Not the guest's fault: the identity keeps its standing.
        assert pool.recorded == [Outcome.BUSINESS_ERROR]

    @pytest.mark.parametrize("authenticated", [False, True])
    async def test_a_classified_stub_says_who_was_refused_and_costs_nothing(self, authenticated):
        """#858. The parser sees the wall; only the pipeline knows who hit it,
        and "import a login" is the wrong advice when a login is what asked."""
        asker = identity(authenticated=authenticated)
        pool = FakePool(
            replace(
                asker,
                platform=Platform.TIKTOK,
                fingerprint=replace(asker.fingerprint, device_id="7100000000000000099"),
            )
        )
        scheduler = FakeScheduler()
        stub = json.loads((FIXTURES / "tiktok" / "video_classified.json").read_text("utf-8"))
        svc = service(response(200, stub), scheduler=scheduler, pool=pool)
        call = registry.resolve(
            "tiktok.content_detail", {"content_id": "7100000000000000006"}, Config.defaults()
        )

        with pytest.raises(IdentityLoginRequired) as excinfo:
            await svc.fetch(
                FakeSession(),  # type: ignore[arg-type]
                call.platform,
                call.endpoint,
                call.params,
                parse=call.parse,
            )

        assert excinfo.value.details == {
            "content_id": "7100000000000000006",
            "cause": "classified_content",
            "endpoint": "tiktok.content_detail",
            "authenticated": authenticated,
        }
        # Asked once, and the identity is not blamed for the post.
        assert scheduler.asked_for == [None]
        assert scheduler.released == [Outcome.OK]
        assert pool.recorded == [Outcome.OK]

    async def test_a_proxy_auth_failure_is_retried_on_another_identity(self):
        pool = FakePool(identity())
        svc = service(response(407, {}), pool=pool)
        session = FakeSession()

        with pytest.raises(DtkError):
            await run_fetch(svc, session)

        # Three egresses tried, three rows: the retry loop is what a network
        # error buys, and every attempt is accounted for.
        assert pool.recorded == [Outcome.NETWORK_ERROR] * 3
        assert len(rows(session)) == 3

    async def test_an_unreadable_body_is_reported_as_a_changed_upstream(self):
        svc = service(response(200, body=b"<html>hi"))
        session = FakeSession()

        with pytest.raises(UpstreamChanged):
            await run_fetch(svc, session)

        assert rows(session)[0].outcome == Outcome.OK.value
        assert rows(session)[0].error_code == "UPSTREAM_CHANGED"

    async def test_a_healthy_response_is_parsed_and_reports_its_signer(self):
        payload = {"status_code": 0, "aweme_detail": {"aweme_id": "1"}}
        session = FakeSession()
        result = await run_fetch(service(response(200, payload)), session)

        assert result.payload == payload
        assert result.signer == SIGNER_BROWSER
        assert result.identity_id == IDENTITY_ID


class TestRequestLogColumns:
    """Every column the Logs page reads, from the table's only writer."""

    async def test_the_row_carries_the_signer_and_the_proxy(self):
        session = FakeSession()
        await run_fetch(
            service(response(200, {"status_code": 0, "aweme_detail": {"a": 1}})), session
        )

        row = rows(session)[0]
        assert row.signer == SIGNER_BROWSER
        assert row.proxy_id == PROXY_ID
        assert row.identity_id == uuid.UUID(IDENTITY_ID)
        assert row.cache_hit is False
        assert row.reject_reason is None

    async def test_no_row_carries_the_proxy_url_or_a_cookie(self):
        """The id is the join key; the URL next to it carries credentials."""
        session = FakeSession()
        await run_fetch(
            service(response(200, {"status_code": 0, "aweme_detail": {"a": 1}})), session
        )

        printed = " ".join(f"{k}={v!r}" for k, v in vars(rows(session)[0]).items() if k[0] != "_")
        assert "exit.example" not in printed
        assert "ttwid" not in printed

    async def test_a_cache_hit_is_logged_as_one(self, monkeypatch):
        payload = {"cached": True}

        async def hit(digest: str):
            return payload

        monkeypatch.setattr(cache, "get", hit)
        session = FakeSession()
        result = await run_fetch(service(), session, cache_ttl=60)

        assert result.cached is True
        row = rows(session)[0]
        assert row.cache_hit is True
        assert row.outcome == Outcome.OK.value
        assert row.identity_id is None

    @pytest.mark.parametrize(
        ("error", "reason"),
        [
            (
                IdentityPoolExhausted(
                    "every identity is out of quota",
                    details={"endpoint": ENDPOINT, "reject_reason": RejectReason.NO_TOKEN.value},
                ),
                RejectReason.NO_TOKEN.value,
            ),
            (
                EndpointCircuitOpen(
                    "circuit is open",
                    details={
                        "endpoint": ENDPOINT,
                        "reject_reason": RejectReason.CIRCUIT_OPEN.value,
                    },
                ),
                RejectReason.CIRCUIT_OPEN.value,
            ),
        ],
    )
    async def test_a_rejected_request_is_still_logged(self, error, reason):
        """The Logs page must not go quiet during the outage that caused the
        rejection: this service is the only writer request_log has."""
        svc = service(scheduler=FakeScheduler(error))
        session = FakeSession()

        with pytest.raises(DtkError):
            await run_fetch(svc, session)

        row = rows(session)[0]
        assert row.reject_reason == reason
        assert row.error_code == error.code.value
        assert row.identity_id is None
        assert row.endpoint == ENDPOINT

    async def test_a_rejection_writes_one_row_and_does_not_retry(self):
        """A refusal is not a network error: retrying it would queue three times
        against a pool that has already said no."""
        scheduler = FakeScheduler(
            IdentityPoolExhausted(
                "no identity",
                details={"reject_reason": RejectReason.NO_IDENTITY.value},
            )
        )
        session = FakeSession()

        with pytest.raises(IdentityPoolExhausted):
            await run_fetch(service(scheduler=scheduler), session)

        assert len(rows(session)) == 1

    async def test_a_transport_failure_is_logged_with_no_status(self):
        failure = TransportFailure(
            "connect timeout",
            identity_id=IDENTITY_ID,
            url="https://www.douyin.com/x?a_bogus=SECRET",
            elapsed_ms=1,
        )
        session = FakeSession()

        with pytest.raises(DtkError):
            await run_fetch(service(failure), session)

        row = rows(session)[0]
        assert row.http_status is None
        assert row.error_code == "transport_failure"
        assert row.outcome == Outcome.NETWORK_ERROR.value

    @pytest.mark.parametrize(
        ("proxy_url", "proxied"), [("http://exit.example:8080", True), (None, False)]
    )
    async def test_an_unreachable_platform_is_its_own_code_not_a_bug(self, proxy_url, proxied):
        """It was INTERNAL, which tells the caller to report a bug, for what is
        nearly always this host's egress - TikTok from mainland China with no
        proxy on the identity (#781). Whether this attempt had a proxy is the
        first thing the caller needs, so it is in the details."""
        failure = TransportFailure(
            "connect timeout", identity_id=IDENTITY_ID, url="https://x", elapsed_ms=1
        )
        sender = replace(identity(), proxy_url=proxy_url)

        with pytest.raises(UpstreamUnreachable) as excinfo:
            await run_fetch(service(failure, pool=FakePool(sender)), FakeSession())

        assert excinfo.value.code.value == "UPSTREAM_UNREACHABLE"
        assert excinfo.value.details["last_error"] == "transport_failure"
        assert excinfo.value.details["proxied"] is proxied


class TestDecode:
    def test_empty_body_decodes_to_an_empty_mapping(self):
        assert _decode(RawResponse(status=200, body=b"")) == {}

    def test_utf8_content_survives(self):
        # Escaped rather than literal so this file stays ASCII; the hygiene
        # check keeps CJK out of every source file that is not a declared
        # input fixture.
        payload = {"desc": "\u6d4b\u8bd5 \U0001f600"}
        assert _decode(response(200, payload))["desc"] == payload["desc"]

    def test_invalid_bytes_do_not_raise(self):
        body = b'{"desc": "' + b"\xff\xfe" + b'"}'
        assert isinstance(_decode(RawResponse(status=200, body=body)), dict)


class TestDump:
    def test_raw_is_stripped_unless_requested(self):
        from datetime import UTC, datetime

        from dtk.core.types import ContentKind
        from dtk.models import Author, Content, ContentStats, Media

        content = Content(
            platform=Platform.DOUYIN,
            content_id="7372484719365098803",
            kind=ContentKind.VIDEO,
            web_url="https://www.douyin.com/video/7372484719365098803",
            title="t",
            description="d",
            author=Author(platform=Platform.DOUYIN, uid="MS4x", nickname="n"),
            stats=ContentStats(play_count=None),
            media=Media(),
            fetched_at=datetime.now(UTC),
            raw={"secret": "should not be exposed by default"},
        )
        assert "raw" not in _dump(content, include_raw=False)
        assert _dump(content, include_raw=True)["raw"] is not None

    def test_absent_metrics_stay_null_rather_than_zero(self):
        """A missing play count and a play count of zero are different facts."""
        from datetime import UTC, datetime

        from dtk.core.types import ContentKind
        from dtk.models import Author, Content, ContentStats, Media

        dumped = _dump(
            Content(
                platform=Platform.DOUYIN,
                content_id="1",
                kind=ContentKind.VIDEO,
                web_url="https://x",
                title="t",
                description="d",
                author=Author(platform=Platform.DOUYIN, uid="u", nickname="n"),
                stats=ContentStats(),
                media=Media(),
                fetched_at=datetime.now(UTC),
            ),
            include_raw=False,
        )
        assert dumped["stats"]["play_count"] is None
        assert dumped["content_id"] == "1"
        assert isinstance(dumped["content_id"], str)


class TestTransportSpecSeam:
    """The platform layer and the transport layer both define a RequestSpec.

    They are deliberately different shapes - a TypedDict so platform packages
    stay free of transport types, and a dataclass that also carries the logical
    endpoint name - and the orchestration layer converts between them. Letting
    either side learn the other's type is how two independent modules become one
    tangled one, so the conversion is pinned here.

    These tests used to assert the defect. `test_signed_params_replace_the
    _originals` checked that the signed parameters were merged into a dict and
    handed to the transport to re-encode - which is exactly what broke every
    platform read through the API on both platforms, because the signature is
    computed over an exact query string and Douyin's lives in three headers.
    The contract they now pin is the one `SignedRequest` always stated: send
    the query byte for byte, and carry the headers.
    """

    def _spec(self, **overrides):
        base = {
            "method": "GET",
            "url": "https://www.douyin.com/aweme/v1/web/aweme/detail/",
            "params": {"aweme_id": "1"},
            "headers": {"referer": "https://www.douyin.com/"},
            "body": None,
        }
        base.update(overrides)
        return base

    def _signed(self, query="aweme_id=1&a_bogus=AAA", headers=None, params=None):
        from dtk.signing.base import SignedParams

        return SignedParams(
            query=query,
            params=params or {"a_bogus": "AAA"},
            headers=headers or {},
        )

    def test_produces_the_transport_dataclass(self):
        from dtk.services.fetch import _to_transport_spec
        from dtk.transport.base import RequestSpec as TransportRequestSpec

        out = _to_transport_spec(self._spec(), self._signed(), "douyin.content_detail")
        assert isinstance(out, TransportRequestSpec)
        assert out.method == "GET"

    def test_carries_the_logical_endpoint_not_the_signed_url(self):
        """Signatures make every URL unique; logging them would make every log
        line uncorrelatable and leak the token."""
        from dtk.services.fetch import _to_transport_spec

        out = _to_transport_spec(
            self._spec(), self._signed(query="aweme_id=1&a_bogus=SECRET"), "douyin.content_detail"
        )
        assert out.endpoint == "douyin.content_detail"
        assert "a_bogus" not in (out.endpoint or "")

    def test_the_query_is_sent_byte_for_byte(self):
        """The regression. A base64 signature contains `/`, and re-encoding it
        as `%2F` changes the string the platform verifies - measured at 30 bytes
        of difference on one TikTok detail call, answered 200 with an empty
        payload."""
        from dtk.services.fetch import _to_transport_spec

        query = "aid=1988&itemId=7&X-Gnarly=Mky/8Brd+GN8aH=="
        out = _to_transport_spec(self._spec(), self._signed(query=query), "e")
        assert out.url.endswith("?" + query)
        # None, not the parameters: handing the transport both would let it
        # re-encode them and append a second copy.
        assert out.params is None

    def test_the_signed_headers_are_carried(self):
        """The other half of the regression. Douyin's web signature is three
        headers; dropping them is a 403 on every request."""
        from dtk.services.fetch import _to_transport_spec

        out = _to_transport_spec(
            self._spec(),
            self._signed(
                headers={
                    "uifid": "U",
                    "x-secsdk-web-signature": "S",
                    "x-secsdk-web-expire": "E",
                }
            ),
            "e",
        )
        assert out.headers["x-secsdk-web-signature"] == "S"
        assert out.headers["uifid"] == "U"
        # And the platform's own headers survive alongside them.
        assert out.headers["referer"] == "https://www.douyin.com/"

    def test_an_unsigned_request_still_sends_its_parameters(self):
        """Not every endpoint is signed. With no query, the platform's own
        parameters have to reach the transport."""
        from dtk.services.fetch import _to_transport_spec

        out = _to_transport_spec(self._spec(), self._signed(query="", params={}), "e")
        assert out.params == {"aweme_id": "1"}
        assert out.url.endswith("/aweme/detail/")

    def test_the_body_goes_as_the_bytes_the_platform_built(self):
        """a_bogus hashes a POST's body, so the transport must send the very
        bytes the signer was handed - not a re-encoding of some fields, and
        never as JSON."""
        from dtk.services.fetch import _to_transport_spec

        body = b"count=10&cursor=0"
        out = _to_transport_spec(self._spec(method="POST", body=body), self._signed(), "e")
        assert out.body is body
        assert out.json_body is None
        assert out.method == "POST"

    def test_an_empty_body_is_no_body(self):
        from dtk.services.fetch import _to_transport_spec

        assert _to_transport_spec(self._spec(body=b""), self._signed(), "e").body is None
        assert _to_transport_spec(self._spec(), self._signed(), "e").body is None


async def test_the_signature_and_the_request_describe_the_same_visitor() -> None:
    """One identity object reaches both seams, because the platform compares them.

    The signer and the transport used to be handed the identity separately -
    the signer got a bare fingerprint, the transport got the cookies - so
    nothing in the pipeline connected the two. That is how requests came to go
    out with a signature naming one session and a Cookie header naming another,
    which Douyin and TikTok answer by withholding the payload rather than by
    returning an error, so it read as rate limiting for weeks.
    """
    signed_as: list[Any] = []

    async def recording_signer(
        platform: Platform, spec: PlatformRequestSpec, sender: TransportIdentity
    ):
        signed_as.append(sender)
        return SignedParams(query="a_bogus=AAA", params={"a_bogus": "AAA"}, signer=SIGNER_BROWSER)

    transport = FakeTransport(response(200, {"status_code": 0, "aweme_detail": {"x": 1}}))
    svc = FetchService(
        scheduler=FakeScheduler(),  # type: ignore[arg-type]
        pool=FakePool(identity()),  # type: ignore[arg-type]
        transport=transport,  # type: ignore[arg-type]
        sign=recording_signer,
        cooldown_base=60,
    )
    await run_fetch(svc, FakeSession())

    assert len(signed_as) == 1 and len(transport.senders) == 1
    assert signed_as[0] is transport.senders[0]
    # Named explicitly: the cookie jar is the half the signer needs and the
    # half a bare fingerprint would not have carried.
    assert signed_as[0].cookies == {"ttwid": "x"}
    assert signed_as[0].proxy_url == "http://user:pass@exit.example:8080"


async def test_a_cookie_the_signature_names_goes_out_in_place_of_the_jars() -> None:
    """The browser page seals its own msToken, so the Cookie header follows it.

    TikTok rotates the token as the page loads, and X-Gnarly seals the one in
    the query: sending the jar's beside it describes two sessions in one
    request. The rest of the jar goes out unchanged, and the pool's record is
    not rewritten - the override is this request's alone.
    """
    jar_identity = replace(identity(), cookies={"ttwid": "x", "msToken": "JAR"})

    async def page_signer(platform: Platform, spec: PlatformRequestSpec, sender: TransportIdentity):
        return SignedParams(
            query="X-Gnarly=G",
            params={"msToken": "PAGE", "X-Gnarly": "G"},
            signer=SIGNER_BROWSER,
            cookies={"msToken": "PAGE"},
        )

    transport = FakeTransport(response(200, {"status_code": 0, "aweme_detail": {"x": 1}}))
    svc = FetchService(
        scheduler=FakeScheduler(),  # type: ignore[arg-type]
        pool=FakePool(jar_identity),  # type: ignore[arg-type]
        transport=transport,  # type: ignore[arg-type]
        sign=page_signer,
        cooldown_base=60,
    )
    await run_fetch(svc, FakeSession())

    assert dict(transport.senders[0].cookies) == {"ttwid": "x", "msToken": "PAGE"}
    assert jar_identity.cookies == {"ttwid": "x", "msToken": "JAR"}


class TestBareEnvelope:
    """A 200 carrying a status and no payload.

    Measured on 2026-09-08: Douyin answers author_posts with any non-zero
    max_cursor as exactly `{"status_code":0}` - 17 bytes - while max_cursor=0
    returns 612 KB. It is a refusal, not the end of the feed. It used to reach
    the parser and come back as a non-retryable UPSTREAM_CHANGED telling the
    operator to report a parser bug, and it was logged as outcome=ok, so the
    pool never learned anything from it.
    """

    def _classify(self, body: bytes, status: int = 200):
        return classify_detailed(response(status=status, body=body))

    def test_a_status_only_envelope_is_withheld_not_ok(self):
        result = self._classify(b'{"status_code":0}')
        assert result.outcome is Outcome.RISK_CONTROL
        assert result.rule == "payload.bare_envelope"

    def test_tracing_crumbs_do_not_make_it_look_like_a_payload(self):
        result = self._classify(b'{"status_code":0,"status_msg":"","log_pb":{"impr_id":"x"}}')
        assert result.outcome is Outcome.RISK_CONTROL

    def test_a_real_answer_is_untouched(self):
        """The rule must key on 'nothing but metadata', not on a payload name -
        the payload key differs per endpoint."""
        result = self._classify(b'{"status_code":0,"aweme_list":[{"aweme_id":"1"}],"has_more":1}')
        assert result.outcome is Outcome.OK

    def test_an_empty_list_is_still_a_real_answer(self):
        """An author with no posts answers with the key present and empty; that
        is the end of a feed, not a refusal."""
        result = self._classify(b'{"status_code":0,"aweme_list":[],"has_more":0}')
        assert result.outcome is Outcome.OK

    def test_a_named_refusal_still_reports_its_own_reason(self):
        """payload.explained runs first, so a platform that says why keeps
        being reported as the business answer it is."""
        body = (
            b'{"status_code":0,"aweme_detail":null,'
            b'"filter_detail":{"filter_reason":"self_see","detail_msg":"only you"}}'
        )
        assert self._classify(body).outcome is Outcome.BUSINESS_ERROR


class TestPinnedIdentity:
    """What a request that names one identity must and must not do.

    The case is a caller reading content only their own account can see, with a
    jar they imported from their own browser. Every guarantee here follows from
    that one sentence: the answer belongs to a session, so serving it from
    another identity, or from a cache anyone else can read, does not degrade
    the answer - it changes what was asked and hides that it did.
    """

    async def test_the_pin_reaches_the_scheduler(self):
        scheduler = FakeScheduler()
        svc = service(
            response(200, {"status_code": 0, "aweme_detail": {"x": 1}}), scheduler=scheduler
        )

        await run_fetch(svc, FakeSession(), ctx=FetchContext(identity_id=PINNED_ID))

        assert scheduler.asked_for == [PINNED_ID]

    async def test_an_unpinned_call_asks_for_nothing_in_particular(self):
        scheduler = FakeScheduler()
        svc = service(
            response(200, {"status_code": 0, "aweme_detail": {"x": 1}}), scheduler=scheduler
        )

        await run_fetch(svc, FakeSession())

        assert scheduler.asked_for == [None]

    async def test_a_pinned_answer_is_never_written_to_the_shared_cache(self, monkeypatch):
        """The leak this prevents: a private post fetched on the caller's own
        session, cached, then served to the next anonymous caller who asks for
        the same post."""
        written: list[str] = []

        async def record(digest, payload, ttl):
            written.append(digest)

        monkeypatch.setattr(fetch_module.cache, "put", record)
        svc = service(response(200, {"status_code": 0, "aweme_detail": {"x": 1}}))

        await run_fetch(svc, FakeSession(), cache_ttl=600, ctx=FetchContext(identity_id=PINNED_ID))

        assert written == []

    async def test_an_unpinned_answer_is_still_cached(self, monkeypatch):
        """The bypass must be exactly as narrow as it claims to be."""
        written: list[str] = []

        async def record(digest, payload, ttl):
            written.append(digest)

        async def miss(digest):
            return None

        monkeypatch.setattr(fetch_module.cache, "get", miss)
        monkeypatch.setattr(fetch_module.cache, "put", record)
        svc = service(response(200, {"status_code": 0, "aweme_detail": {"x": 1}}))

        await run_fetch(svc, FakeSession(), cache_ttl=600)

        assert len(written) == 1

    async def test_a_pinned_call_never_reads_the_shared_cache(self, monkeypatch):
        """Reading is the other half. A pinned caller who was handed the public
        view of their own post would have no way to tell."""
        reads: list[str] = []

        async def record(digest):
            reads.append(digest)
            return {"data": "somebody else's answer"}

        monkeypatch.setattr(fetch_module.cache, "get", record)
        svc = service(response(200, {"status_code": 0, "aweme_detail": {"x": 1}}))

        result = await run_fetch(
            svc, FakeSession(), cache_ttl=600, ctx=FetchContext(identity_id=PINNED_ID)
        )

        assert reads == []
        assert result.cached is False

    async def test_a_pinned_call_does_not_retry_onto_the_same_bucket(self):
        """Retrying is only worth anything because the next attempt lands on a
        different identity. Pinned it does not, and three attempts would empty
        a token bucket that holds three to five."""
        scheduler = FakeScheduler()
        svc = service(response(407, {}), scheduler=scheduler)

        with pytest.raises(DtkError):
            await run_fetch(svc, FakeSession(), ctx=FetchContext(identity_id=PINNED_ID))

        assert scheduler.asked_for == [PINNED_ID]

    async def test_an_unpinned_call_still_retries_across_identities(self):
        scheduler = FakeScheduler()
        svc = service(response(407, {}), scheduler=scheduler)

        with pytest.raises(DtkError):
            await run_fetch(svc, FakeSession())

        assert len(scheduler.asked_for) == fetch_module.MAX_TRANSPORT_ATTEMPTS


AUTHOR_POSTS = "douyin.author_posts"
POSTS_PAGE = {"status_code": 0, "aweme_list": [{"aweme_id": "1"}], "max_cursor": 1, "has_more": 1}


async def fetch_posts(svc: FetchService, *, cursor: str | None = None, **kwargs: Any):
    params: dict[str, Any] = {"sec_user_id": "MS4wLjABAAAA"}
    if cursor is not None:
        params["cursor"] = cursor
    return await svc.fetch(
        FakeSession(),  # type: ignore[arg-type]
        Platform.DOUYIN,
        AUTHOR_POSTS,
        params,
        parse=lambda payload: payload,
        **kwargs,
    )


class TestLoginNeed:
    """Douyin pages an author's posts for signed-in accounts only (#782), and
    leaves the newest ones out of what it shows a guest (#783)."""

    async def test_a_later_page_asks_for_a_signed_in_identity(self):
        scheduler = FakeScheduler()
        svc = service(response(200, POSTS_PAGE), scheduler=scheduler)

        await fetch_posts(svc, cursor="1787228699000")

        assert scheduler.logins == [LoginNeed.REQUIRED]

    @pytest.mark.parametrize("cursor", [None, "0", ""])
    async def test_the_first_page_only_prefers_one(self, cursor):
        scheduler = FakeScheduler()
        svc = service(response(200, POSTS_PAGE), scheduler=scheduler)

        await fetch_posts(svc, cursor=cursor)

        assert scheduler.logins == [LoginNeed.PREFERRED]

    async def test_an_endpoint_a_guest_reads_in_full_asks_for_nothing(self):
        scheduler = FakeScheduler()
        svc = service(
            response(200, {"status_code": 0, "aweme_detail": {"x": 1}}), scheduler=scheduler
        )

        await run_fetch(svc, FakeSession())

        assert scheduler.logins == [LoginNeed.NONE]

    async def test_a_guest_answer_says_so_and_is_not_cached(self, monkeypatch):
        """A guest's first page looks complete. Cached, it would go on being
        served after a login was imported, to callers never told."""
        written: list[str] = []

        async def record(digest, payload, ttl):
            written.append(digest)

        async def miss(digest):
            return None

        monkeypatch.setattr(fetch_module.cache, "get", miss)
        monkeypatch.setattr(fetch_module.cache, "put", record)
        svc = service(response(200, POSTS_PAGE), pool=FakePool(identity(authenticated=False)))

        result = await fetch_posts(svc, cache_ttl=300)

        assert result.guest_fallback is True
        assert written == []

    async def test_a_signed_in_answer_is_ordinary(self, monkeypatch):
        written: list[str] = []

        async def record(digest, payload, ttl):
            written.append(digest)

        async def miss(digest):
            return None

        monkeypatch.setattr(fetch_module.cache, "get", miss)
        monkeypatch.setattr(fetch_module.cache, "put", record)
        svc = service(response(200, POSTS_PAGE), pool=FakePool(identity(authenticated=True)))

        result = await fetch_posts(svc, cache_ttl=300)

        assert result.guest_fallback is False
        assert len(written) == 1

    async def test_a_pinned_guest_is_not_a_fallback(self):
        """The caller chose that session; nothing was substituted for them."""
        svc = service(response(200, POSTS_PAGE), pool=FakePool(identity(authenticated=False)))

        result = await fetch_posts(svc, ctx=FetchContext(identity_id=PINNED_ID))

        assert result.guest_fallback is False


class TestCacheKeyDiscriminators:
    """Two callers who will not receive the same answer must not share a key."""

    def test_a_different_egress_is_a_different_entry(self):
        plain = cache.cache_key(ENDPOINT, {"aweme_id": "7123"})
        proxied = cache.cache_key(
            ENDPOINT, {"aweme_id": "7123"}, egress="http://user:pw@example:8080"
        )
        assert plain != proxied

    def test_the_egress_value_never_appears_in_the_key(self):
        """It arrives as a URL that can carry credentials."""
        secret = "http://user:hunter2@example:8080"
        digest = cache.cache_key(ENDPOINT, {"aweme_id": "7123"}, egress=secret)
        assert "hunter2" not in digest
        assert "example" not in digest

    def test_the_same_egress_is_the_same_entry(self):
        first = cache.cache_key(ENDPOINT, {"aweme_id": "7123"}, egress="http://a:1")
        second = cache.cache_key(ENDPOINT, {"aweme_id": "7123"}, egress="http://a:1")
        assert first == second


class TestRefresh:
    """``refresh=true``: do not read the cache, do write it.

    The two halves are separate requests. "Give me a fresh answer" is what the
    caller asked for; "and throw it away afterwards" is not, and honouring the
    second would make every refreshed call a permanent cache miss for everybody
    who follows.
    """

    @pytest.fixture
    def store(self, monkeypatch):
        """A cache that answers, and records what it was asked."""
        entries: dict[str, dict[str, Any]] = {}
        reads: list[str] = []
        writes: list[str] = []

        async def fake_get(digest: str):
            reads.append(digest)
            return entries.get(digest)

        async def fake_put(digest: str, payload: dict[str, Any], ttl: int) -> None:
            writes.append(digest)
            entries[digest] = payload

        monkeypatch.setattr(cache, "get", fake_get)
        monkeypatch.setattr(cache, "put", fake_put)
        return SimpleNamespace(entries=entries, reads=reads, writes=writes)

    async def test_a_second_plain_call_is_served_from_the_cache(self, store):
        svc = service(response(200, {"aweme_detail": {"aweme_id": "7123"}}))

        first = await run_fetch(svc, FakeSession(), cache_ttl=60)
        second = await run_fetch(svc, FakeSession(), cache_ttl=60)

        assert first.cached is False
        assert second.cached is True
        assert len(store.reads) == 2

    async def test_refresh_does_not_read_the_cache(self, store):
        svc = service(response(200, {"aweme_detail": {"aweme_id": "7123"}}))
        await run_fetch(svc, FakeSession(), cache_ttl=60)
        store.reads.clear()

        again = await run_fetch(svc, FakeSession(), cache_ttl=60, ctx=FetchContext(refresh=True))

        assert again.cached is False
        assert store.reads == []

    async def test_refresh_still_writes_what_it_found(self, store):
        svc = service(response(200, {"aweme_detail": {"aweme_id": "7123"}}))

        await run_fetch(svc, FakeSession(), cache_ttl=60, ctx=FetchContext(refresh=True))
        after = await run_fetch(svc, FakeSession(), cache_ttl=60)

        assert store.writes  # the refreshed answer went in
        assert after.cached is True  # and the next plain caller got it

    async def test_refresh_spends_an_identity(self, store):
        """The point of the flag: it costs a real upstream request."""
        scheduler = FakeScheduler()
        svc = service(response(200, {"aweme_detail": {"aweme_id": "7123"}}), scheduler=scheduler)
        await run_fetch(svc, FakeSession(), cache_ttl=60)
        spent = len(scheduler.asked_for)

        await run_fetch(svc, FakeSession(), cache_ttl=60)  # cached: costs nothing
        assert len(scheduler.asked_for) == spent

        await run_fetch(svc, FakeSession(), cache_ttl=60, ctx=FetchContext(refresh=True))
        assert len(scheduler.asked_for) == spent + 1

    async def test_an_uncacheable_endpoint_is_unaffected(self, store):
        """cache_ttl=0 never touched the cache, with or without the flag."""
        svc = service(response(200, {"aweme_detail": {"aweme_id": "7123"}}))

        await run_fetch(svc, FakeSession(), ctx=FetchContext(refresh=True))

        assert store.reads == [] and store.writes == []


BOOKMARKS = "douyin.author_bookmarks"
BOOKMARKS_PAGE = {"status_code": 0, "aweme_list": [], "cursor": 0, "has_more": 0}


class TestSessionBound:
    """An endpoint whose answer belongs to the session that asks.

    Douyin's bookmarks and folders name nobody; TikTok's bookmarks name the
    account and answer only its own session. Rotated, either would come back
    as some arbitrary account's private list, and the shared cache would hand
    that list to the next caller - a demo visitor included.
    """

    async def test_an_unpinned_call_is_refused_before_it_spends_anything(self):
        scheduler = FakeScheduler()
        svc = service(response(200, BOOKMARKS_PAGE), scheduler=scheduler)

        with pytest.raises(InvalidParam) as excinfo:
            await svc.fetch(
                FakeSession(),  # type: ignore[arg-type]
                Platform.DOUYIN,
                BOOKMARKS,
                {},
                parse=lambda payload: payload,
                cache_ttl=300,
            )

        assert excinfo.value.details["field"] == "identity"
        assert scheduler.asked_for == []

    async def test_a_pinned_call_goes_through_and_is_not_cached(self, monkeypatch):
        written: list[str] = []

        async def record(digest, payload, ttl):
            written.append(digest)

        monkeypatch.setattr(fetch_module.cache, "put", record)
        scheduler = FakeScheduler()
        svc = service(response(200, BOOKMARKS_PAGE), scheduler=scheduler)

        await svc.fetch(
            FakeSession(),  # type: ignore[arg-type]
            Platform.DOUYIN,
            BOOKMARKS,
            {},
            parse=lambda payload: payload,
            cache_ttl=300,
            ctx=FetchContext(identity_id=PINNED_ID),
        )

        assert scheduler.asked_for == [PINNED_ID]
        assert written == []


class TestPostedBody:
    """A POST's body is signed and sent as one set of bytes.

    a_bogus hashes the body. Before this seam carried the request whole, the
    signer saw only a URL and parameters, so a body could never have reached
    it, and every POST would have carried a signature over an empty one -
    unlike the page's own. Douyin did not check that binding when measured on
    2026-10-17, which is luck rather than design.
    """

    async def test_the_signer_and_the_transport_see_the_same_bytes(self):
        signed: list[Any] = []

        async def recording_signer(
            platform: Platform, spec: PlatformRequestSpec, sender: TransportIdentity
        ):
            signed.append(spec)
            return SignedParams(query="a_bogus=AAA", params={"a_bogus": "AAA"})

        transport = FakeTransport(response(200, BOOKMARKS_PAGE))
        svc = FetchService(
            scheduler=FakeScheduler(),  # type: ignore[arg-type]
            pool=FakePool(identity()),  # type: ignore[arg-type]
            transport=transport,  # type: ignore[arg-type]
            sign=recording_signer,
            cooldown_base=60,
        )

        result = await svc.fetch(
            FakeSession(),  # type: ignore[arg-type]
            Platform.DOUYIN,
            BOOKMARKS,
            {"cursor": "1792302641724339", "count": 10},
            parse=lambda payload: payload,
            ctx=FetchContext(identity_id=PINNED_ID, explain=True),
        )

        body = b"count=10&cursor=1792302641724339"
        assert signed[0]["method"] == "POST"
        assert signed[0]["body"] == body
        sent = transport.specs[0]
        assert sent.method == "POST"
        assert sent.body is signed[0]["body"]
        assert sent.headers["Content-Type"].startswith("application/x-www-form-urlencoded")
        # And a curl built from the explanation replays the same body.
        assert result.explain is not None
        assert result.explain.body == body.decode()

    async def test_a_get_carries_no_body(self):
        transport = FakeTransport(response(200, {"status_code": 0, "aweme_detail": {"x": 1}}))
        svc = FetchService(
            scheduler=FakeScheduler(),  # type: ignore[arg-type]
            pool=FakePool(identity()),  # type: ignore[arg-type]
            transport=transport,  # type: ignore[arg-type]
            sign=signer,
            cooldown_base=60,
        )

        result = await run_fetch(svc, FakeSession(), ctx=FetchContext(explain=True))

        assert transport.specs[0].body is None
        assert result.explain is not None and result.explain.body is None


class TestAbsentWhenNull:
    """An endpoint whose top-level null names something that is not there.

    Measured 2026-10-20: Douyin answers a sound that does not exist with
    ``status_code: 0`` and ``music_info: null``, which read as a payload with a
    field missing - a schema change - instead of as not found. An empty list
    in the same envelope is still a page, so this is declared per endpoint.
    """

    def test_a_private_douyin_likes_list_asked_by_a_login_is_a_business_error(self):
        """A guest is told "private" with zero bytes; a login, measured
        2026-10-20 on fourteen private lists, with ``aweme_list: null`` and no
        ``has_more``. That read as a changed schema - a 502 asking to be
        reported - on the identity the endpoint now requires."""
        private = {"status_code": 0, "aweme_list": None, "log_pb": {"impr_id": "x"}}
        classification, _ = service()._classify(
            get_adapter(Platform.DOUYIN), "douyin.author_likes", response(200, private)
        )
        assert classification.outcome is Outcome.BUSINESS_ERROR
        assert classification.rule == "payload.absent"

    def test_a_douyin_likes_page_is_still_a_page(self):
        page = {"status_code": 0, "aweme_list": [], "has_more": 0, "max_cursor": 0}
        classification, _ = service()._classify(
            get_adapter(Platform.DOUYIN), "douyin.author_likes", response(200, page)
        )
        assert classification.outcome is Outcome.OK

    def test_a_douyin_sound_nobody_has_is_not_a_schema_change(self):
        """Measured 2026-10-20: `status_code: 0` and `music_info: null`."""
        payload = {"status_code": 0, "msg": "success", "music_info": None, "rec_list": []}
        classification, _ = service()._classify(
            get_adapter(Platform.DOUYIN), "douyin.music_detail", response(200, payload)
        )
        assert classification.outcome is Outcome.BUSINESS_ERROR
        assert classification.rule == "payload.absent"

    def test_only_measured_endpoints_declare_it(self):
        declared = {
            name
            for platform in Platform
            for name, spec in get_adapter(platform).endpoints.specs.items()
            if spec.absent_when_null is not None
        }
        assert declared == {
            "douyin.author_likes",
            "douyin.hashtag_detail",
            "douyin.music_detail",
        }


class TestABrowserThatCannotSignThisIdentity:
    """#832: browser-rpc refuses an identity whose User-Agent its page does not
    run, and when native may not take the request either, the registry raises
    the refusal. That is a fault on this side, not the platform judging the
    identity, so nothing about the identity may change."""

    async def test_the_identity_is_not_cooled_and_the_cause_survives(self) -> None:
        from dtk.core.errors import SigningFailed
        from dtk.signing.rpc import USER_AGENT_MISMATCH, is_user_agent_mismatch

        async def refusing(
            platform: Platform, spec: PlatformRequestSpec, sender: TransportIdentity
        ):
            raise SigningFailed(
                "browser-rpc failed (HTTP 409)", details={"cause": USER_AGENT_MISMATCH}
            )

        pool = FakePool(identity())
        scheduler = FakeScheduler()
        transport = FakeTransport(response(200, {}))
        svc = FetchService(
            scheduler=scheduler,  # type: ignore[arg-type]
            pool=pool,  # type: ignore[arg-type]
            transport=transport,  # type: ignore[arg-type]
            sign=refusing,
            cooldown_base=60,
        )
        session = FakeSession()

        with pytest.raises(SigningFailed) as excinfo:
            await run_fetch(svc, session)

        assert is_user_agent_mismatch(excinfo.value)
        # Nothing went upstream, and what was recorded is the outcome that
        # cools nothing and feeds no circuit.
        assert transport.specs == []
        assert set(pool.recorded) == {Outcome.BUSINESS_ERROR}
        assert set(scheduler.released) == {Outcome.BUSINESS_ERROR}
        assert {row.error_code for row in rows(session)} == {"SIGNING_FAILED"}
