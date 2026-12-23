"""Integration rehearsal against an isolated schema in a disposable Postgres database."""

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

import asyncpg

from shadow import ROOT, normalize, preflight, prepare, verify


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "requires disposable PostgreSQL")
class ShadowTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pg = await asyncpg.connect(os.environ["TEST_DATABASE_URL"])
        self.addAsyncCleanup(self.pg.close)
        schema = "shadow_" + uuid4().hex
        await self.pg.execute(f"CREATE SCHEMA {schema}")
        self.addAsyncCleanup(self.pg.execute, f"DROP SCHEMA {schema} CASCADE")
        await self.pg.execute(f"SET search_path = {schema}, public")
        for path in sorted((ROOT.parent / "cloudflare/postgres-migrations").glob("*.sql")):
            await self.pg.execute(path.read_text())
        await self.pg.execute("""
            INSERT INTO agents (protocol_version, name, description, author, well_known_uri, url, version,
                capabilities, default_input_modes, default_output_modes, skills, maintainer_notes, hidden, review_status)
            SELECT '1.0', 'Demo', 'It''s a demo; café', 'Author', 'https://agent.example/' || i,
                'https://agent.example/rpc', '1', '{"streaming":false}', '[]', '[]', '[]', 'PRIVATE', i=2,
                CASE WHEN i=3 THEN 'pending' END FROM generate_series(1,3) i;
            INSERT INTO health_checks (agent_id, checked_at, success, error_message)
            SELECT id, now() - days * interval '1 day', days=1, 'PRIVATE' FROM agents
            CROSS JOIN (VALUES(1),(2),(91)) t(days);
            INSERT INTO agent_flags(agent_id,reason,ip_address) SELECT id, 'PRIVATE','192.0.2.1' FROM agents;
        """)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name) / "snapshot"

    async def test_round_trip(self):
        manifest = await prepare(self.pg, self.out)
        self.assertEqual(manifest["agents"]["count"], 1)
        self.assertEqual(manifest["health_checks"]["count"], 2)
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("PRAGMA foreign_keys=ON")
        for path in sorted((ROOT / "migrations").glob("*.sql")) + sorted(self.out.glob("*.sql")):
            db.executescript(path.read_text())
        verify(db, manifest)
        self.assertEqual(db.execute("SELECT description FROM agents").fetchone()[0], "It's a demo; café")
        self.assertEqual(db.execute("SELECT sum(checks) FROM uptime_daily").fetchone()[0], 2)
        db.execute("UPDATE health_checks SET error_message='private'")
        with self.assertRaisesRegex(ValueError, "non-exported"):
            verify(db, manifest)
        db.execute("UPDATE health_checks SET error_message=NULL,success=0")
        with self.assertRaisesRegex(ValueError, "checksum"):
            verify(db, manifest)

    async def test_scrub_rejects_before_publication(self):
        for text in ["contact owner@example.test", "https://example.test/agent?key=value", "Bearer demo"]:
            await self.pg.execute("UPDATE agents SET description=$1", text)
            with self.assertRaisesRegex(ValueError, "requires review"):
                await prepare(self.pg, self.out)
            self.assertFalse(self.out.exists())

    async def test_quarantine_excludes_children_and_reports_only_counts(self):
        await self.pg.execute("UPDATE agents SET hidden=false, description='owner@example.test', author='Bearer abc' WHERE hidden")
        report = await preflight(self.pg)
        self.assertEqual(report["rejected_by_field"], {"description": 1, "author": 1})
        self.assertNotIn("owner@", str(report))
        self.assertFalse(self.out.exists())
        manifest = await prepare(self.pg, self.out, quarantine=True)
        self.assertEqual(manifest["scope"], "partial-public-shadow")
        self.assertEqual(manifest["quarantined_agents"], 1)
        self.assertEqual(manifest["quarantined_checks_90d"], 2)
        self.assertEqual(manifest["agents"]["count"], 1)
        self.assertEqual(manifest["health_checks"]["count"], 2)
        self.assertEqual(await self.pg.fetchval("SELECT count(*) FROM agents"), 3)
        self.assertEqual(await self.pg.fetchval("SELECT count(*) FROM health_checks"), 9)

    def test_denies_extra_columns(self):
        with self.assertRaisesRegex(ValueError, "unexpected columns"):
            normalize("agents", {"id": "test", "secret": "private"})


if __name__ == "__main__":
    unittest.main()
