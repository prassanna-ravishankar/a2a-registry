"""Tests for utility functions that perform outbound network fetches."""

import json
import socket
from unittest.mock import patch

import pytest

from app import utils

from .conftest import MOCK_AGENT_CARD


async def test_fetch_agent_card_rejects_loopback_before_http():
    """Direct private IPs must be rejected before creating an HTTP session."""
    with patch("app.utils.aiohttp.ClientSession", side_effect=AssertionError("no HTTP")):
        card, error = await utils.fetch_agent_card("http://127.0.0.1/.well-known/agent.json")

    assert card is None
    assert "non-public" in error


async def test_fetch_agent_card_rejects_if_any_resolved_address_is_private(monkeypatch):
    """A hostname is unsafe if any DNS answer is private, not just the first."""
    calls = []

    async def fake_getaddrinfo(host, port, family=0, type=0):
        calls.append((host, port, family, type))
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port)),
        ]

    loop = utils.asyncio.get_running_loop()
    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)

    with patch("app.utils.aiohttp.ClientSession", side_effect=AssertionError("no HTTP")):
        card, error = await utils.fetch_agent_card(
            "https://mixed.example/.well-known/agent.json"
        )

    assert card is None
    assert "non-public" in error
    assert calls


@pytest.mark.parametrize(
    "url",
    [
        "http://[::1]/.well-known/agent.json",
        "http://[::ffff:127.0.0.1]/.well-known/agent.json",
        "http://169.254.169.254/latest/meta-data",
        "http://100.64.0.1/.well-known/agent.json",
        "http://metadata.google.internal/.well-known/agent.json",
        "http://kubernetes.default.svc/.well-known/agent.json",
    ],
)
async def test_fetch_agent_card_rejects_internal_url_forms(url):
    with patch("app.utils.aiohttp.ClientSession", side_effect=AssertionError("no HTTP")):
        card, error = await utils.fetch_agent_card(url)

    assert card is None
    assert error


async def test_fetch_agent_card_follows_public_redirect_with_each_hop_guarded(monkeypatch):
    """Public canonical redirects are allowed, but aiohttp auto-follow stays disabled."""
    connector = object()
    guarded_urls = []
    get_calls = []

    async def fake_guarded_connector(url):
        guarded_urls.append(url)
        return connector

    class FakeResponse:
        def __init__(self, status, headers=None, payload=None):
            self.status = status
            self.headers = headers or {}
            self.payload = payload or MOCK_AGENT_CARD
            self.content_length = None
            self.content = self

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def iter_chunked(self, _chunk_size):
            yield json.dumps(self.payload).encode()

    class FakeSession:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def get(self, url, **kwargs):
            get_calls.append((url, kwargs))
            if len(get_calls) == 1:
                return FakeResponse(301, headers={"Location": "/.well-known/agent-card.json"})
            return FakeResponse(200)

    monkeypatch.setattr(utils, "_guarded_connector_for_url", fake_guarded_connector)
    monkeypatch.setattr(utils.aiohttp, "ClientSession", FakeSession)

    card, error = await utils.fetch_agent_card("https://example.com/.well-known/agent.json")

    assert error is None
    assert card["name"] == MOCK_AGENT_CARD["name"]
    assert guarded_urls == [
        "https://example.com/.well-known/agent.json",
        "https://example.com/.well-known/agent-card.json",
    ]
    assert [call[0] for call in get_calls] == guarded_urls
    assert all(call[1]["allow_redirects"] is False for call in get_calls)


async def test_fetch_agent_card_rejects_private_redirect_target(monkeypatch):
    """A redirect hop is rejected if its target fails the same SSRF guard."""
    guarded_urls = []

    async def fake_guarded_connector(url):
        guarded_urls.append(url)
        if url.startswith("https://127.0.0.1"):
            raise ValueError("Host '127.0.0.1' resolves to a non-public address")
        return object()

    class FakeResponse:
        status = 302
        headers = {"Location": "https://127.0.0.1/.well-known/agent.json"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class FakeSession:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def get(self, *_args, **_kwargs):
            return FakeResponse()

    monkeypatch.setattr(utils, "_guarded_connector_for_url", fake_guarded_connector)
    monkeypatch.setattr(utils.aiohttp, "ClientSession", FakeSession)

    card, error = await utils.fetch_agent_card("https://example.com/.well-known/agent.json")

    assert card is None
    assert "non-public" in error
    assert guarded_urls == [
        "https://example.com/.well-known/agent.json",
        "https://127.0.0.1/.well-known/agent.json",
    ]


async def test_fetch_agent_card_accepts_public_non_redirect(monkeypatch):
    connector = object()

    async def fake_guarded_connector(_url):
        return connector

    class FakeResponse:
        status = 200
        content_length = None
        content = None

        def __init__(self):
            self.content = self

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def iter_chunked(self, _chunk_size):
            yield json.dumps(MOCK_AGENT_CARD).encode()

    class FakeSession:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def get(self, *_args, **_kwargs):
            return FakeResponse()

    monkeypatch.setattr(utils, "_guarded_connector_for_url", fake_guarded_connector)
    monkeypatch.setattr(utils.aiohttp, "ClientSession", FakeSession)

    card, error = await utils.fetch_agent_card("https://example.com/.well-known/agent.json")

    assert error is None
    assert card["name"] == MOCK_AGENT_CARD["name"]


async def test_fetch_agent_card_rejects_oversized_content_length(monkeypatch):
    async def fake_guarded_connector(_url):
        return object()

    class FakeResponse:
        status = 200
        content_length = utils._MAX_AGENT_CARD_BYTES + 1

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class FakeSession:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def get(self, *_args, **_kwargs):
            return FakeResponse()

    monkeypatch.setattr(utils, "_guarded_connector_for_url", fake_guarded_connector)
    monkeypatch.setattr(utils.aiohttp, "ClientSession", FakeSession)

    card, error = await utils.fetch_agent_card("https://example.com/.well-known/agent.json")

    assert card is None
    assert "byte limit" in error


async def test_fetch_agent_card_reads_chunked_body_to_eof(monkeypatch):
    """A stream read may produce partial chunks before the complete JSON body."""
    payload = json.dumps(MOCK_AGENT_CARD).encode()
    split_at = len(payload) // 2

    async def fake_guarded_connector(_url):
        return object()

    class FakeResponse:
        status = 200
        content_length = len(payload)
        content = None

        def __init__(self):
            self.content = self

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def iter_chunked(self, _chunk_size):
            yield payload[:split_at]
            yield payload[split_at:]

    class FakeSession:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def get(self, *_args, **_kwargs):
            return FakeResponse()

    monkeypatch.setattr(utils, "_guarded_connector_for_url", fake_guarded_connector)
    monkeypatch.setattr(utils.aiohttp, "ClientSession", FakeSession)

    card, error = await utils.fetch_agent_card(
        "https://example.com/.well-known/agent.json"
    )

    assert error is None
    assert card["name"] == MOCK_AGENT_CARD["name"]


async def test_bounded_body_rejects_chunked_payload_over_limit():
    class FakeContent:
        async def iter_chunked(self, _chunk_size):
            yield b"1234"
            yield b"5678"

    assert await utils._read_bounded_body(FakeContent(), 7) is None



def test_track_event_uses_the_posthog_keyword_api():
    """posthog>=7 takes the event positionally and everything else by keyword; the old
    positional call raised TypeError on every tracked request and silently dropped analytics."""
    from unittest.mock import MagicMock, patch

    from app import utils

    client = MagicMock()
    with patch.object(utils, "posthog_client", client), patch.object(utils.settings, "posthog_enabled", True):
        utils.track_api_query("POST /agents/register", wellKnownURI="https://x.test")

    client.capture.assert_called_once_with(
        "api_query", distinct_id="api_user", properties={"endpoint": "POST /agents/register", "wellKnownURI": "https://x.test"}
    )


@pytest.mark.parametrize(
    "location",
    [
        "https://a2aregistry.org/api/agents/30c4def8-ebf4-4755-ad70-b389ad9387e8",
        "https://WWW.a2aregistry.org./api/agents/x",
        "//a2aregistry.org/api/agents/x",
    ],
    ids=["absolute", "case-and-dot", "scheme-relative"],
)
def test_redirects_to_the_registry_itself_are_refused(location):
    from app.utils import _redirect_url

    with pytest.raises(ValueError, match="registry itself"):
        _redirect_url("https://agent.example.com/.well-known/agent.json", location)


def test_redirects_elsewhere_still_work():
    from app.utils import _redirect_url

    assert _redirect_url("https://agent.example.com/.well-known/agent.json", "/v2/agent.json") == \
        "https://agent.example.com/v2/agent.json"
    assert _redirect_url("https://a.example/x", "https://hello.a2aregistry.org/.well-known/agent-card.json")


class _FakeResponse:
    def __init__(self, status, headers=None, body=b""):
        self.status, self.headers, self._body = status, headers or {}, body
        self.content_length = len(body)
        self.content = self

    async def iter_chunked(self, _size):
        yield self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _fake_session(routes, requested):
    class Session:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def get(self, url, **kwargs):
            requested.append(url)
            return routes[url]

    return Session


async def _fetch_through(routes):
    from unittest.mock import AsyncMock, patch

    from app.utils import fetch_agent_card

    requested: list[str] = []
    with patch("app.utils._guarded_connector_for_url", new=AsyncMock(return_value=None)), \
         patch("app.utils.aiohttp.ClientSession", _fake_session(routes, requested)):
        result = await fetch_agent_card("https://agent.example.com/.well-known/agent.json")
    return result, requested


async def test_a_redirect_to_the_registry_is_refused_before_it_is_requested():
    routes = {"https://agent.example.com/.well-known/agent.json": _FakeResponse(
        302, {"Location": "https://a2aregistry.org/api/agents/30c4def8-ebf4-4755-ad70-b389ad9387e8"})}
    (card, error), requested = await _fetch_through(routes)
    assert card is None and "registry itself" in error
    assert requested == ["https://agent.example.com/.well-known/agent.json"]


async def test_a_redirect_to_the_hello_world_agent_is_followed():
    import json as _json

    card = {
        "protocolVersion": "0.3.0", "name": "Hello", "description": "d", "url": "https://hello.a2aregistry.org/a2a",
        "version": "1.0.0", "capabilities": {}, "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"], "skills": [],
    }
    hello = "https://hello.a2aregistry.org/.well-known/agent-card.json"
    routes = {
        "https://agent.example.com/.well-known/agent.json": _FakeResponse(302, {"Location": hello}),
        hello: _FakeResponse(200, body=_json.dumps(card).encode()),
    }
    (fetched, error), requested = await _fetch_through(routes)
    assert error is None and fetched["name"] == "Hello"
    assert requested == ["https://agent.example.com/.well-known/agent.json", hello]
