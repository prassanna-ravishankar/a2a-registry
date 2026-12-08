"""The health cycle's card GETs: connections are not pooled, and deferred reviews are counted."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

import worker
from app.rate_limits import Limit, RateLimitError
from tests.test_worker_refresh import _live_card, _stored_agent


@pytest.fixture
async def card_server():
    """A local agent-card host that keeps each request's transport, to see when it closes."""
    transports = []

    async def card(request: web.Request) -> web.Response:
        transports.append(request.transport)
        return web.json_response(_live_card())

    app = web.Application()
    app.router.add_get("/.well-known/agent-card.json", card)
    server = TestServer(app)
    await server.start_server()
    yield SimpleNamespace(url=str(server.make_url("/.well-known/agent-card.json")), transports=transports)
    await server.close()


async def _closed(transport) -> bool:
    for _ in range(50):
        if transport.is_closing():
            return True
        await asyncio.sleep(0.02)
    return False


def _repos():
    return SimpleNamespace(create=AsyncMock()), SimpleNamespace(update_conformance=AsyncMock())


async def test_card_get_connection_is_closed_not_pooled(card_server):
    health_repo, agent_repo = _repos()
    agent = _stored_agent(wellKnownURI=card_server.url, task_conformance=None)
    with patch.object(worker, "refresh_agent_metadata", AsyncMock(return_value=False)):
        async with worker.health_check_session() as session:
            await worker.check_agent_health(agent, session=session, health_repo=health_repo, agent_repo=agent_repo)
            # Closed while the session is still open: nothing sits in a keep-alive pool.
            [transport] = card_server.transports
            assert await _closed(transport)
    health_repo.create.assert_awaited_once()
    assert health_repo.create.await_args.kwargs["success"] is True


async def test_deferred_review_returns_its_reason_and_still_refreshes_notes(card_server):
    health_repo, agent_repo = _repos()
    agent = _stored_agent(wellKnownURI=card_server.url, task_conformance=SimpleNamespace(category="WORKING"))
    refused = AsyncMock(side_effect=RateLimitError(Limit("jev-background", 1, 86400, "x"), 60))
    with (
        patch.object(worker, "refresh_agent_metadata", refused),
        patch.object(worker, "refresh_recovery_notes", AsyncMock()) as notes,
        # The local card server is plain HTTP; production refreshes only over HTTPS.
        patch.object(worker, "is_https", return_value=True),
    ):
        async with worker.health_check_session() as session:
            reason = await worker.check_agent_health(agent, session=session, health_repo=health_repo, agent_repo=agent_repo)
    assert reason == "RateLimitError"
    notes.assert_awaited_once()


async def test_reviewed_card_returns_no_deferral(card_server):
    health_repo, agent_repo = _repos()
    agent = _stored_agent(wellKnownURI=card_server.url, task_conformance=None)
    with patch.object(worker, "refresh_agent_metadata", AsyncMock(return_value=True)):
        async with worker.health_check_session() as session:
            assert await worker.check_agent_health(
                agent, session=session, health_repo=health_repo, agent_repo=agent_repo,
            ) is None
