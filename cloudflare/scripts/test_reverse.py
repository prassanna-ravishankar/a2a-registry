import os
import sqlite3
import unittest
from uuid import uuid4

import asyncpg

from reverse_rehearsal import ROOT, apply_restored, rehearse, seed_baseline, sequence_state


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "requires disposable PostgreSQL")
class ReverseTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pg = await asyncpg.connect(os.environ["TEST_DATABASE_URL"])
        self.addAsyncCleanup(self.pg.close)
        self.before = sqlite3.connect(":memory:")
        self.after = sqlite3.connect(":memory:")
        self.addCleanup(self.before.close)
        self.addCleanup(self.after.close)
        for migration in sorted((ROOT / "cloudflare/migrations").glob("*.sql")):
            self.before.executescript(migration.read_text())
        self.before.executescript((ROOT / "cloudflare/contract/local-agent.sql").read_text())
        self.before.backup(self.after)

    async def restore(self):
        schema = "rehearsal_" + uuid4().hex
        await self.pg.execute(f"CREATE SCHEMA {schema}")
        self.addAsyncCleanup(self.pg.execute, f"DROP SCHEMA {schema} CASCADE")
        await self.pg.execute(f"SET search_path = {schema}, public")
        for path in sorted((ROOT / "cloudflare/postgres-migrations").glob("*.sql")):
            await self.pg.execute(path.read_text())
        self.before.executescript("""
            UPDATE agents SET provider='null', capabilities='{"ratio":1.123456789012345678901}',
                updated_at='2024-01-01T00:00:00.123456Z';
            INSERT INTO agent_flags(id,agent_id,reason) SELECT 8,id,'original' FROM agents;
        """)
        self.before.backup(self.after)
        frozen = await seed_baseline(self.pg, self.before)
        self.after.executescript("""
            UPDATE agents SET name='Updated', review_revision=1;
            INSERT INTO agent_flags(id,agent_id,reason) SELECT 30,id,'later' FROM agents;
            INSERT INTO admin_actions(id,agent_id,action,card_sha256) SELECT 10,id,'approve','example' FROM agents;
        """)
        return frozen

    async def test_commit_and_no_sequence_rewind(self):
        await self.restore()
        await self.pg.execute("ALTER SEQUENCE agent_flags_id_seq RESTART WITH 99")
        await self.pg.fetchval("SELECT nextval('agent_flags_id_seq')")
        frozen = await sequence_state(self.pg)
        result = await apply_restored(self.pg, self.before, self.after, frozen)
        self.assertFalse(self.pg.is_in_transaction())
        self.assertEqual(result["agent_flags"]["min_next_id"], 100)
        self.assertEqual(result["admin_actions"]["min_next_id"], 11)
        self.assertTrue(await self.pg.fetchval("""
            SELECT name='Updated' AND provider='null'::jsonb AND
                capabilities->>'ratio'='1.123456789012345678901' FROM agents
        """))
        self.assertEqual(await self.pg.fetchval("""
            INSERT INTO agent_flags(agent_id) SELECT id FROM agents RETURNING id
        """), 100)
        self.assertEqual(await self.pg.fetchval("""
            INSERT INTO admin_actions(agent_id,action,card_sha256)
            SELECT id,'reject','example' FROM agents RETURNING id
        """), 11)
        with self.assertRaisesRegex(ValueError, "sequence drift"):
            await apply_restored(self.pg, self.before, self.after, frozen)

    async def test_rejects_timestamp_drift_extra_and_missing_rows(self):
        frozen = await self.restore()
        cases = [
            "UPDATE agents SET name=name",
            "INSERT INTO agent_flags(id,agent_id) SELECT 22,id FROM agents",
            "DELETE FROM agent_flags WHERE id=8",
            "UPDATE agent_flags SET reason='different'",
        ]
        for sql in cases:
            with self.subTest(sql=sql):
                outer = self.pg.transaction()
                await outer.start()
                try:
                    await self.pg.execute(sql)
                    with self.assertRaisesRegex(ValueError, "frozen baseline"):
                        await apply_restored(self.pg, self.before, self.after, frozen)
                    self.assertEqual(await sequence_state(self.pg), frozen)
                finally:
                    await outer.rollback()

    async def test_concurrent_writer_blocks_apply(self):
        frozen = await self.restore()
        schema = await self.pg.fetchval("SELECT current_schema()")
        writer = await asyncpg.connect(os.environ["TEST_DATABASE_URL"])
        try:
            async with writer.transaction():
                await writer.execute(f"LOCK TABLE {schema}.agents IN ROW EXCLUSIVE MODE")
                with self.assertRaises(asyncpg.LockNotAvailableError):
                    await apply_restored(self.pg, self.before, self.after, frozen)
        finally:
            await writer.close()
        self.assertFalse(self.pg.is_in_transaction())
        self.assertEqual(await sequence_state(self.pg), frozen)
        self.assertEqual(await self.pg.fetchval("SELECT name FROM agents"), "Example agent")

    async def test_sequence_only_drift(self):
        frozen = await self.restore()
        await self.pg.fetchval("SELECT nextval('admin_actions_id_seq')")
        with self.assertRaisesRegex(ValueError, "sequence drift"):
            await apply_restored(self.pg, self.before, self.after, frozen)
        self.assertEqual(await self.pg.fetchval("SELECT name FROM agents"), "Example agent")

    async def test_late_failure_rolls_back_rows_and_both_sequences(self):
        frozen = await self.restore()
        await self.pg.execute("""
            CREATE FUNCTION change_action() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN NEW.action='reject'; RETURN NEW; END $$;
            CREATE TRIGGER change_action BEFORE INSERT ON admin_actions
            FOR EACH ROW EXECUTE FUNCTION change_action();
        """)
        with self.assertRaisesRegex(ValueError, "admin_actions: typed replay mismatch"):
            await apply_restored(self.pg, self.before, self.after, frozen)
        self.assertFalse(self.pg.is_in_transaction())
        self.assertEqual(await sequence_state(self.pg), frozen)
        self.assertEqual(await self.pg.fetchval("SELECT name FROM agents"), "Example agent")
        self.assertEqual(await self.pg.fetchval("SELECT count(*) FROM agent_flags"), 1)
        self.assertEqual(await self.pg.fetchval("SELECT count(*) FROM admin_actions"), 0)

    async def test_refuses_edited_flag(self):
        frozen = await self.restore()
        self.after.execute("UPDATE agent_flags SET details='changed' WHERE id=8")
        with self.assertRaisesRegex(ValueError, "append-only"):
            await apply_restored(self.pg, self.before, self.after, frozen)
        self.assertEqual(await self.pg.fetchval("SELECT name FROM agents"), "Example agent")

    async def test_refuses_non_rehearsal_schema(self):
        with self.assertRaisesRegex(ValueError, "disposable"):
            await apply_restored(self.pg, self.before, self.after, {})

    async def test_replay(self):
        self.after.executescript("""
            UPDATE agents SET name='Updated', review_revision=1, review_status='approved';
            INSERT INTO agent_flags(agent_id,reason,ip_address) SELECT id,'example','192.0.2.1' FROM agents;
            INSERT INTO admin_actions(agent_id,action,card_sha256) SELECT id,'approve','example' FROM agents;
            INSERT INTO agents(id,protocol_version,name,description,author,well_known_uri,url,version,
                capabilities,default_input_modes,default_output_modes,skills)
            SELECT '34ea54a1-efab-4c54-aa64-6652995ca72e',protocol_version,'New',description,author,
                'https://other.example/card',url,version,capabilities,default_input_modes,default_output_modes,skills
            FROM agents;
        """)
        result = await rehearse(self.pg, self.before, self.after)
        self.assertEqual(result["agents"], {"inserted": 1, "updated": 1})
        self.assertEqual(result["agent_flags"], {"inserted": 1, "min_next_id": 2})
        self.assertEqual(result["admin_actions"], {"inserted": 1, "min_next_id": 2})
        self.assertFalse(self.pg.is_in_transaction())

    async def test_replays_swapped_uris_with_immediate_unique_constraint(self):
        self.before.executescript("""
            INSERT INTO agents(id,protocol_version,name,description,author,well_known_uri,url,version,
                capabilities,default_input_modes,default_output_modes,skills)
            SELECT '34ea54a1-efab-4c54-aa64-6652995ca72e',protocol_version,'Other',description,author,
                'https://other.example/card',url,version,capabilities,default_input_modes,default_output_modes,skills
            FROM agents;
        """)
        self.before.backup(self.after)
        self.after.executescript("""
            UPDATE agents SET well_known_uri='https://temporary.example/card' WHERE name='Other';
            UPDATE agents SET well_known_uri='https://other.example/card' WHERE name='Example agent';
            UPDATE agents SET well_known_uri='https://fixture.example/.well-known/agent-card.json' WHERE name='Other';
        """)
        result = await rehearse(self.pg, self.before, self.after)
        self.assertEqual(result["agents"], {"inserted": 0, "updated": 2})
        self.assertFalse(self.pg.is_in_transaction())

    async def test_refuses_hard_deletes(self):
        self.after.execute("DELETE FROM agents")
        with self.assertRaisesRegex(ValueError, "hard deletion"):
            await rehearse(self.pg, self.before, self.after)
        self.assertFalse(self.pg.is_in_transaction())


if __name__ == "__main__":
    unittest.main()
