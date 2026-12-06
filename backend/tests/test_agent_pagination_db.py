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


# --- walking every page while the worker writes (#251) ---------------------
#
# "ranked" sorts on a maintainer note the task probe rewrites and on a rolling
# 24h uptime band, so a row can change rank between two page requests. Six
# agents, pages of three, created a day apart: ids[0] is the oldest.


async def _six(db, repo):
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return [await _create(db, repo, n, created_at=start + timedelta(days=n)) for n in range(1, 7)]


async def _walk(repo, sort, between):
    first, _ = await repo.list_agents(limit=3, offset=0, sort=sort)
    await between()
    second, _ = await repo.list_agents(limit=3, offset=3, sort=sort)
    return [agent.id for agent in first + second]


async def _note(db, agent_id):
    await db.execute("UPDATE agents SET maintainer_notes = 'Verified working at registration.' WHERE id = $1", agent_id)


async def _failing_checks(db, agent_id):
    for _ in range(5):
        await db.execute("INSERT INTO health_checks(agent_id, success) VALUES ($1, false)", agent_id)


async def test_a_note_rewritten_mid_walk_repeats_a_ranked_row_but_not_a_created_one(db):
    repo = AgentRepository(db)
    ids = await _six(db, repo)
    # Ranked (newest first) puts ids[0] on page two; its note lifts it to the top.
    ranked = await _walk(repo, "ranked", lambda: _note(db, ids[0]))
    assert len(set(ranked)) < len(ranked)
    await db.execute("UPDATE agents SET maintainer_notes = NULL")
    created = await _walk(repo, "created", lambda: _note(db, ids[5]))
    assert created == ids


async def test_failing_health_checks_mid_walk_skip_a_ranked_row_but_not_a_created_one(db):
    repo = AgentRepository(db)
    ids = await _six(db, repo)
    for agent_id in ids:
        await db.execute("INSERT INTO health_checks(agent_id, success) VALUES ($1, true)", agent_id)
    # ids[5], newest and on page one, drops below 50% uptime and to the end.
    ranked = await _walk(repo, "ranked", lambda: _failing_checks(db, ids[5]))
    assert set(ranked) != set(ids)
    await db.execute("DELETE FROM health_checks WHERE success = false")
    created = await _walk(repo, "created", lambda: _failing_checks(db, ids[0]))
    assert created == ids


async def test_a_registration_mid_walk_appends_to_a_created_walk(db):
    repo = AgentRepository(db)
    ids = await _six(db, repo)
    added = []

    async def register():
        added.append(await _create(db, repo, 7, created_at=datetime(2026, 2, 1, tzinfo=timezone.utc)))

    created = await _walk(repo, "created", register)
    assert created == ids
    tail, total = await repo.list_agents(limit=3, offset=6, sort="created")
    assert total == 7 and [agent.id for agent in tail] == added
