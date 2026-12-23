import gzip
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

import asyncpg

import full_transfer as transfer

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "requires disposable PostgreSQL")
class FullTransferTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pg = await asyncpg.connect(os.environ["TEST_DATABASE_URL"])
        self.addAsyncCleanup(self.pg.close)
        schema = "full_" + uuid4().hex
        await self.pg.execute(f"CREATE SCHEMA {schema}")
        self.addAsyncCleanup(self.pg.execute, f"DROP SCHEMA {schema} CASCADE")
        await self.pg.execute(f"SET search_path = {schema}, public")
        for path in sorted((ROOT / "cloudflare/postgres-migrations").glob("*.sql")):
            await self.pg.execute(path.read_text())
        await self.pg.execute("""
            INSERT INTO agents(protocol_version,name,description,author,well_known_uri,url,version,capabilities,
                default_input_modes,default_output_modes,skills,maintainer_notes,hidden,review_status,
                jev_score,category_confidence,jev_signals,review_revision)
            SELECT '1.0','Demo','Private; text','Owner','https://fixture.example/' || i,
                'https://fixture.example/rpc','1','{}','[]','[]',
                jsonb_build_array(jsonb_build_object('description',repeat('café 🍍; ',20000))),
                'moderation notes',i=2,'pending',0.17,0.99999,'{"score":0.1234567890123456789}',42
            FROM generate_series(1,2) i;
            INSERT INTO agent_flags(agent_id,reason,details,ip_address)
            SELECT id,'example','private',CASE WHEN hidden THEN '192.0.2.1'::inet ELSE '2001:db8::1/64'::inet END FROM agents;
            INSERT INTO admin_actions(agent_id,action,card_sha256) SELECT id,'approve','example' FROM agents;
            INSERT INTO health_checks(agent_id,checked_at,success,error_message)
            SELECT id,'2025-01-01 03:00:00.123456+03'::timestamptz,false,'private error'
            FROM agents CROSS JOIN generate_series(1,1200);
        """)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.output = self.directory / "result"
        manifest = {}
        async with self.pg.transaction(isolation="repeatable_read", readonly=True):
            manifest["watermark"] = str(await self.pg.fetchval("SELECT transaction_timestamp()"))
            for table in transfer.TABLES:
                digest = hashlib.sha256()
                count = 0
                with gzip.open(self.directory / (table + ".jsonl.gz"), "wb") as stream:
                    async for row in transfer.iter_rows(self.pg, table):
                        line = transfer.encode_row(row)
                        stream.write(line)
                        digest.update(line)
                        count += 1
                manifest[table] = {"count": count, "sha256": digest.hexdigest()}
        (self.directory / "manifest.json").write_text(json.dumps(manifest))

    async def test_complete_replay(self):
        manifest = transfer.consume(self.directory, self.output)
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("PRAGMA foreign_keys=ON")
        for path in sorted((ROOT / "cloudflare/migrations").glob("*.sql")):
            db.executescript(path.read_text())
        for chunk in manifest["chunks"]:
            sql = (self.output / chunk["file"]).read_bytes()
            self.assertEqual(hashlib.sha256(sql).hexdigest(), chunk["sha256"])
            self.assertLessEqual(len(sql), transfer.CHUNK_LIMIT)
            self.assertLessEqual(max(map(len, sql.splitlines())), transfer.STATEMENT_LIMIT)
            db.executescript(sql.decode())
        transfer.verify(db, manifest)
        self.assertEqual(db.execute("SELECT sum(checks) FROM uptime_daily").fetchone()[0], 2400)
        self.assertEqual(db.execute("SELECT checked_at FROM health_checks LIMIT 1").fetchone()[0],
                         "2025-01-01T00:00:00.123456Z")
        self.assertEqual(db.execute("SELECT maintainer_notes,review_revision FROM agents WHERE hidden=1").fetchone(),
                         ("moderation notes", 42))
        self.assertEqual({row[0] for row in db.execute("SELECT ip_address FROM agent_flags")},
                         {"192.0.2.1", "2001:db8::1/64"})
        self.assertIn("0.1234567890123456789", db.execute("SELECT jev_signals FROM agents LIMIT 1").fetchone()[0])
        db.execute("UPDATE health_checks SET error_message=NULL WHERE id=2")
        with self.assertRaisesRegex(ValueError, "digest"):
            transfer.verify(db, manifest)

    async def test_data_only_readback(self):
        manifest = transfer.consume(self.directory, self.output)
        source = sqlite3.connect(self.output / "registry.sqlite")
        self.addCleanup(source.close)
        export = self.directory / "fixture.sql"
        with export.open("w") as stream:
            stream.write("PRAGMA defer_foreign_keys=TRUE;\n")
            for table in transfer.TABLES:
                fields = transfer.COLUMNS[table]
                literals = ",".join(f"quote({field})" for field in fields)
                for row in source.execute(f"SELECT {literals} FROM {table}"):
                    stream.write(f'INSERT INTO "{table}" VALUES({",".join(row)});\n')
        transfer.verify_export(export, manifest)
        with export.open("a") as stream:
            stream.write("DELETE FROM agents;\n")
        with self.assertRaises(sqlite3.DatabaseError):
            transfer.verify_export(export, manifest)

    async def test_incomplete_stream_never_publishes(self):
        with gzip.open(self.directory / "admin_actions.jsonl.gz", "wb"):
            pass
        with self.assertRaisesRegex(ValueError, "digest"):
            transfer.consume(self.directory, self.output)
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
