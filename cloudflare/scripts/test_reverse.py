import os
import sqlite3
import unittest

import asyncpg

from reverse_rehearsal import ROOT, rehearse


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

    async def test_refuses_hard_deletes(self):
        self.after.execute("DELETE FROM agents")
        with self.assertRaisesRegex(ValueError, "hard deletion"):
            await rehearse(self.pg, self.before, self.after)
        self.assertFalse(self.pg.is_in_transaction())


if __name__ == "__main__":
    unittest.main()
