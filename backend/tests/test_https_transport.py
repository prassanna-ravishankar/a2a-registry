"""Chat, task probes and health checks never send anything over plain HTTP.

Each path is driven with an HTTPS card that 302-redirects to HTTP (and, where the
SDK is involved, a card whose endpoint is HTTP). The recorded requests show the
plain-HTTP URL is never contacted.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

import worker
from app import smoke_test as smoke_module
from app import utils
from app.utils import InsecureTransportError, _redirect_url, guarded_httpx_client

from .test_endpoints import MOCK_UUID, _make_agent_public
from .test_worker_refresh import _stored_agent

CARD_URL = "https://agent.example/.well-known/agent-card.json"


def _card(url: str) -> dict:
    # A fresh dict each time: the SDK's parse_agent_card mutates its input, so a
    # shared fixture can carry another test's supportedInterfaces.
    return {
        "protocolVersion": "0.3.0", "name": "Test Agent", "description": "A test agent", "url": url,
        "version": "1.0.0", "capabilities": {}, "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"], "skills": [],
    }
HTTP_CARD_URL = "http://agent.example/.well-known/agent-card.json"


def _recording_client(routes: dict[str, httpx.Response], seen: list[str]):
    """The production guarded client with its network layer swapped for a recorder."""

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return routes.get(str(request.url), httpx.Response(404))

    def build(**kwargs):
        client = guarded_httpx_client(**kwargs)
        inner = httpx.MockTransport(handler)
        if isinstance(client._transport, utils._HttpsOnlyTransport):
            client._transport._inner = inner
        else:
            client._transport = inner
        return client

    return build


def _redirect_to_http():
    return {CARD_URL: httpx.Response(302, headers={"Location": HTTP_CARD_URL})}


# --- the rule itself --------------------------------------------------------


def test_redirects_may_upgrade_but_never_downgrade():
    assert _redirect_url("http://a.example/card", "https://a.example/card") == "https://a.example/card"
    assert _redirect_url("https://a.example/card", "/other") == "https://a.example/other"
    with pytest.raises(InsecureTransportError):
        _redirect_url("https://a.example/card", "http://a.example/card")


def test_transport_is_https_only_when_card_and_endpoint_both_are():
    secure = _make_agent_public()
    assert secure.transport == "https"
    assert _make_agent_public(url="http://example.com/a2a").transport == "http"
    assert _make_agent_public(wellKnownURI="http://example.com/.well-known/agent.json").transport == "http"
    assert secure.model_dump()["transport"] == "https"


# --- task probe -------------------------------------------------------------


async def test_probe_refuses_an_https_card_that_redirects_to_http():
    seen: list[str] = []
    with patch.object(smoke_module, "guarded_httpx_client", _recording_client(_redirect_to_http(), seen)):
        category, note, _ = await smoke_module.smoke_test(CARD_URL)
    assert category == "INSECURE_TRANSPORT"
    assert note == smoke_module.CATEGORY_NOTES["INSECURE_TRANSPORT"]
    assert seen == [CARD_URL]


async def test_probe_never_posts_to_an_http_endpoint_named_by_an_https_card():
    seen: list[str] = []
    routes = {CARD_URL: httpx.Response(200, json=_card("http://agent.example/a2a"))}
    with patch.object(smoke_module, "guarded_httpx_client", _recording_client(routes, seen)):
        category, _, _ = await smoke_module.smoke_test(CARD_URL)
    assert category == "INSECURE_TRANSPORT"
    assert seen == [CARD_URL]


async def test_probe_of_a_plain_http_listing_sends_nothing():
    with patch.object(smoke_module, "guarded_httpx_client") as client:
        category, _, response_ms = await smoke_module.smoke_test(HTTP_CARD_URL)
    assert (category, response_ms) == ("INSECURE_TRANSPORT", None)
    client.assert_not_called()


# --- chat -------------------------------------------------------------------


class _FakeAiohttp:
    """aiohttp stand-in for the guarded card fetch: answers each URL from routes."""

    def __init__(self, routes, seen):
        self.routes, self.seen = routes, seen

    def session(self, **_kwargs):
        fake = self

        class Response:
            def __init__(self, status, headers):
                self.status, self.headers = status, headers

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def get(self, url, **_kw):
                fake.seen.append(url)
                return Response(*fake.routes[url])

        return Session()


def _chat(client, agent, routes=None, sdk_routes=None):
    seen, sdk_seen = [], []
    fake = _FakeAiohttp(routes or {}, seen)

    async def connector(_url):
        return object()

    with patch("app.main.AgentRepository") as agents, \
         patch("app.main.HealthCheckRepository") as health, \
         patch.object(utils, "_guarded_connector_for_url", connector), \
         patch.object(utils.aiohttp, "ClientSession", fake.session), \
         patch("app.main.guarded_httpx_client", _recording_client(sdk_routes or {}, sdk_seen)), \
         patch("app.main.limit_client", AsyncMock()):
        agents.return_value.get_by_id = AsyncMock(return_value=agent)
        agents.return_value.record_chat_success = AsyncMock()
        health.return_value.create = AsyncMock()
        response = client.post(f"/agents/{MOCK_UUID}/chat", json={"message": "hi"})
    return response, seen, sdk_seen, health.return_value.create


def test_chat_refuses_an_https_card_that_redirects_to_http(client):
    agent = _make_agent_public(wellKnownURI=CARD_URL)
    routes = {CARD_URL: (302, {"Location": HTTP_CARD_URL})}
    response, seen, sdk_seen, _ = _chat(client, agent, routes)
    assert response.status_code == 502
    assert "Redirect from HTTPS to plain HTTP refused" in response.json()["detail"]
    assert seen == [CARD_URL]
    assert sdk_seen == []


def test_chat_never_sends_to_an_http_endpoint_named_by_the_live_card(client):
    agent = _make_agent_public(wellKnownURI=CARD_URL)
    with patch("app.main.fetch_agent_card", AsyncMock(return_value=(_card("http://agent.example/a2a"), None))):
        response, _, sdk_seen, health = _chat(client, agent)
    assert response.status_code == 400
    assert "does not use HTTPS" in response.json()["detail"]
    assert sdk_seen == []
    health.assert_awaited_once()


@pytest.mark.parametrize("field", ["wellKnownURI", "url"])
def test_chat_to_a_plain_http_listing_is_refused_before_any_request(client, field):
    agent = _make_agent_public(**{field: "http://agent.example/a2a"})
    with patch("app.main.fetch_agent_card", AsyncMock()) as fetch:
        response, _, sdk_seen, health = _chat(client, agent)
    assert response.status_code == 400
    assert response.json()["detail"] == utils.PLAIN_HTTP_MESSAGE
    fetch.assert_not_awaited()
    assert sdk_seen == []
    health.assert_not_awaited()


# --- worker health check ----------------------------------------------------


class _RedirectSession:
    """aiohttp session stand-in: the HTTPS card 302s to HTTP."""

    def __init__(self):
        self.seen = []

    def get(self, url, **kwargs):
        self.seen.append((url, kwargs.get("allow_redirects")))

        class Response:
            status = 302
            headers = {"Location": HTTP_CARD_URL}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        return Response()


async def test_health_check_does_not_follow_https_to_http_or_refresh_metadata():
    session = _RedirectSession()
    health_repo = SimpleNamespace(create=AsyncMock())
    agent_repo = SimpleNamespace(update_conformance=AsyncMock())
    agent = _stored_agent(wellKnownURI=CARD_URL, task_conformance=None)
    with patch.object(worker, "refresh_agent_metadata", AsyncMock()) as refresh:
        await worker.check_agent_health(agent, session=session, health_repo=health_repo, agent_repo=agent_repo)
    assert session.seen == [(CARD_URL, False)]
    refresh.assert_not_awaited()
    agent_repo.update_conformance.assert_not_awaited()
    kwargs = health_repo.create.await_args.kwargs
    assert kwargs["success"] is False
    assert kwargs["error_message"] == "Redirect from HTTPS to plain HTTP refused"
