"""Total ordering on disposable PostgreSQL; not a cross-request snapshot promise."""

from datetime import datetime, timedelta, timezone
from uuid import UUID

from app.repositories import AgentRepository

from .conftest import requires_postgres
from .test_review_visibility_db import _agent

pytestmark = requires_postgres


async def _create(db, repo, number, *, created_at=None):
    agent = await repo.create(_agent(number))
    agent_id = UUID(int=number)
    await db.execute(
        "UPDATE agents SET id = $1, created_at = $2 WHERE id = $3",
        agent_id, created_at or datetime(2026, 1, 1, tzinfo=timezone.utc), agent.id,
    )
    return agent_id


async def test_tied_pages_survive_a_non_sort_update(db):
    repo = AgentRepository(db)
    # Reverse physical insertion order so the expected ID order cannot pass
    # merely because a heap scan happens to return records in ascending order.
    ids = sorted([await _create(db, repo, n) for n in range(101, 0, -1)])
    first, total = await repo.list_agents(limit=100, offset=0)
    assert total == 101
    assert [agent.id for agent in first] == ids[:100]
    # A worker write replaces a tuple without changing its ranking values.
    await db.execute("UPDATE agents SET updated_at = NOW() WHERE id = $1", ids[0])
    second, total = await repo.list_agents(limit=100, offset=100)
    assert total == 101
    assert [agent.id for agent in second] == ids[100:]
    assert [agent.id for agent in first + second] == ids


async def test_priority_creation_and_visibility_rules_still_win(db):
    repo = AgentRepository(db)
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    ids = [await _create(db, repo, n, created_at=now - timedelta(days=n)) for n in range(1, 9)]
    # An old low-uptime record keeps its existing note-prefix promotion.
    await db.execute("UPDATE agents SET maintainer_notes = 'Verified working fixture' WHERE id = $1", ids[5])
    # 100% precedes 60%, which precedes 0%; created_at orders each group.
    for index, successes in [(0, 0), (1, 3), (2, 5), (3, 5), (4, 5), (5, 0)]:
        for check in range(5):
            await db.execute("INSERT INTO health_checks(agent_id, success) VALUES ($1, $2)", ids[index], check < successes)
    await db.execute("UPDATE agents SET hidden = true WHERE id = $1", ids[6])
    await db.execute("UPDATE agents SET review_status = 'pending' WHERE id = $1", ids[7])
    agents, total = await repo.list_agents(search='reviewtoken', limit=100)
    assert total == 6
    assert [agent.id for agent in agents] == [ids[5], ids[2], ids[3], ids[4], ids[1], ids[0]]
