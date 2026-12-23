import argparse
import asyncio
import gzip
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import asyncpg

import full_transfer as full
from reverse_rehearsal import ROOT
from reverse_recovery import recover


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "requires disposable PostgreSQL")
class ReverseRecoveryTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        pg = self.pg = await asyncpg.connect(os.environ["TEST_DATABASE_URL"])
        self.addAsyncCleanup(pg.close)
        schema = "recovery_" + uuid4().hex
        await pg.execute(f"CREATE SCHEMA {schema}")
        self.addAsyncCleanup(pg.execute, f"DROP SCHEMA {schema} CASCADE")
        await pg.execute(f"SET search_path = {schema}, public")
        for path in sorted((ROOT / "cloudflare/postgres-migrations").glob("*.sql")):
            await pg.execute(path.read_text())
        await pg.execute("""
            INSERT INTO agents(protocol_version,name,description,author,well_known_uri,url,version,
                capabilities,default_input_modes,default_output_modes,skills)
            VALUES ('1','Original','demo','author','https://fixture.example/card',
                'https://fixture.example/rpc','1','{}','[]','[]','[]');
            INSERT INTO health_checks(agent_id,success) SELECT id,true FROM agents;
            INSERT INTO agent_flags(agent_id,reason) SELECT id,'example' FROM agents;
        """)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        args = self.args = argparse.Namespace(
            mode="freeze", database=await pg.fetchval("SELECT current_database()"), schema=schema,
            baseline=root / "baseline", evidence=root / "evidence", export=None, counts=None,
            confirm=None, writers_fenced=True)
        async with pg.transaction(isolation="repeatable_read", readonly=True):
            manifest = {"watermark": str(await pg.fetchval("SELECT transaction_timestamp()"))}
            for table in full.TABLES:
                digest = hashlib.sha256()
                count = 0
                with gzip.open(root / (table + ".jsonl.gz"), "wb") as stream:
                    async for row in full.iter_rows(pg, table):
                        data = full.encode_row(row)
                        stream.write(data)
                        digest.update(data)
                        count += 1
                manifest[table] = {"count": count, "sha256": digest.hexdigest()}
        (root / "manifest.json").write_text(json.dumps(manifest))
        full.consume(root, args.baseline)
        await recover(pg, args)
        args.mode = "check"
        args.export, args.counts = root / "export.sql", root / "counts.json"
        with closing(sqlite3.connect(":memory:")) as db:
            with closing(sqlite3.connect(args.baseline / "registry.sqlite")) as baseline:
                baseline.backup(db)
            db.executescript("""
                UPDATE agents SET name='Changed';
                INSERT INTO agent_flags(id,agent_id,reason) SELECT 10,id,'example' FROM agents;
                INSERT INTO admin_actions(id,agent_id,action,card_sha256) SELECT 20,id,'reject','demo' FROM agents;
                INSERT INTO health_checks(agent_id,success) SELECT id,false FROM agents;
            """)
            counts = {t: db.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in full.TABLES}
            args.counts.write_text(json.dumps(counts))
            with args.export.open("w") as stream:
                stream.write("PRAGMA defer_foreign_keys=TRUE;\n")
                for table in full.TABLES:
                    columns = ",".join(f"quote({c})" for c in full.COLUMNS[table])
                    for values in db.execute(f"SELECT {columns} FROM {table} ORDER BY id"):
                        stream.write(f'INSERT INTO "{table}" VALUES({",".join(values)});\n')

    async def test_cli_separate_connections(self):
        args = self.args

        async def run(mode, *extra):
            proc = await asyncio.create_subprocess_exec(
                sys.executable, str(Path(__file__).with_name("reverse_recovery.py")),
                mode, str(args.baseline), "--database", args.database, "--schema", args.schema,
                "--writers-fenced", "--evidence", str(args.evidence.with_suffix(".cli")), *extra,
                env={"REGISTRY_RECOVERY_DSN": os.environ["TEST_DATABASE_URL"]},
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            out, errors = await proc.communicate()
            self.assertEqual(proc.returncode, 0, errors)
            return json.loads(out)

        self.assertIn("frozen", await run("freeze"))
        inputs = ("--export", str(args.export), "--counts", str(args.counts))
        result = await run("check", *inputs)
        self.assertEqual(await self.pg.fetchval("SELECT name FROM agents"), "Original")
        commit = await run("apply", *inputs, "--confirm", result["confirm"])
        self.assertEqual(commit["committed"], result["checked"])
        self.assertEqual(await self.pg.fetchval("SELECT name FROM agents"), "Changed")

    async def test_real_commit_path(self):
        self.assertEqual(self.args.evidence.stat().st_mode & 0o777, 0o600)
        check = await recover(self.pg, self.args)
        self.assertFalse(self.pg.is_in_transaction())
        self.assertEqual(await self.pg.fetchval("SELECT name FROM agents"), "Original")
        self.assertEqual(await self.pg.fetchval("SELECT last_value FROM agent_flags_id_seq"), 1)
        self.args.mode = "apply"
        self.args.confirm = check["confirm"]
        report = await recover(self.pg, self.args)
        self.assertEqual(report["committed"], check["checked"])
        self.assertEqual(await self.pg.fetchval("SELECT name FROM agents"), "Changed")
        self.assertEqual(await self.pg.fetchval("SELECT count(*) FROM health_checks"), 1)
        self.assertEqual(await self.pg.fetchval("SELECT nextval('admin_actions_id_seq')"), 21)
        with self.assertRaisesRegex(ValueError, "digest"):
            await recover(self.pg, self.args)

    async def test_fence_target_and_confirm(self):
        self.args.writers_fenced = False
        with self.assertRaisesRegex(ValueError, "fence"):
            await recover(self.pg, self.args)
        self.args.writers_fenced = True
        database = self.args.database
        self.args.database = "other"
        with self.assertRaisesRegex(ValueError, "wrong target"):
            await recover(self.pg, self.args)
        self.args.database = database
        checked = await recover(self.pg, self.args)
        self.args.mode = "apply"
        with self.assertRaisesRegex(ValueError, "confirmation"):
            await recover(self.pg, self.args)
        self.args.confirm = checked["confirm"]
        self.args.export.write_text(self.args.export.read_text().replace("Changed", "Tampered"))
        with self.assertRaisesRegex(ValueError, "confirmation mismatch"):
            await recover(self.pg, self.args)
        self.assertEqual(await self.pg.fetchval("SELECT name FROM agents"), "Original")

    async def test_sequence_and_row_drift(self):
        checked = await recover(self.pg, self.args)
        self.args.mode = "apply"
        self.args.confirm = checked["confirm"]
        await self.pg.execute("SELECT nextval('health_checks_id_seq')")
        with self.assertRaisesRegex(ValueError, "sequence drift"):
            await recover(self.pg, self.args)
        await self.pg.execute("UPDATE health_checks SET success=false")
        with self.assertRaisesRegex(ValueError, "digest"):
            await recover(self.pg, self.args)
        self.assertFalse(self.pg.is_in_transaction())
        self.assertEqual(await self.pg.fetchval("SELECT name FROM agents"), "Original")

    async def test_truncation_and_untrusted_sql(self):
        sql = self.args.export.read_text()
        self.args.export.write_text("\n".join(sql.splitlines()[:-1]))
        with self.assertRaisesRegex(ValueError, "readback count"):
            await recover(self.pg, self.args)
        self.args.export.write_text(sql + "DELETE FROM agents;\n")
        with self.assertRaises(sqlite3.DatabaseError):
            await recover(self.pg, self.args)

    async def test_evidence_drift_and_overwrite(self):
        evidence = json.loads(self.args.evidence.read_text())
        evidence["target"]["agents"] += 1
        self.args.evidence.write_text(json.dumps(evidence))
        with self.assertRaisesRegex(ValueError, "target or sequence drift"):
            await recover(self.pg, self.args)
        self.args.mode = "freeze"
        self.args.counts = self.args.export = None
        with self.assertRaises(FileExistsError):
            await recover(self.pg, self.args)

    async def test_stdin_freeze(self):
        import final_delta
        import freeze_export
        from reverse_recovery import digest

        args = self.args
        root = args.baseline.parent

        async def run(database, env=None):
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-B", "-", stdin=asyncio.subprocess.PIPE,
                env=env or {"DATABASE_URL_OVERRIDE": os.environ["TEST_DATABASE_URL"]},
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            data, error = await proc.communicate(freeze_export.program(database, args.schema).encode())
            return proc.returncode, data, error

        status, data, error = await run("wrong_database")
        self.assertNotEqual(status, 0)
        self.assertEqual(error, b"Frozen export failed. Discard partial file.\n")
        await self.pg.execute("UPDATE agents SET description='private example', hidden=true")
        from urllib.parse import unquote, urlsplit
        source = urlsplit(os.environ["TEST_DATABASE_URL"])
        params = None
        if source.hostname and source.username and source.password and not source.query:
            params = {"DB_HOST": source.hostname, "DB_PORT": str(source.port or 5432),
                      "DB_NAME": args.database, "DB_USER": unquote(source.username),
                      "DB_PASSWORD": unquote(source.password)}
        status, data, error = await run(args.database, params)
        self.assertEqual((status, error), (0, b""))
        archive, frozen = root / "stream.gz", root / "frozen"
        archive.write_bytes(data[:-4])
        archive.chmod(0o600)
        with self.assertRaises(EOFError):
            freeze_export.unpack(archive, frozen)
        self.assertFalse(frozen.exists())
        archive.write_bytes(data)
        proof = freeze_export.unpack(archive, frozen)
        delta = final_delta.prepare(args.baseline, frozen, root / "delta")
        self.assertTrue(delta["chunks"])
        args.baseline = frozen
        args.evidence = frozen / "evidence.json"
        evidence = json.loads(args.evidence.read_text())
        self.assertEqual(proof, digest(evidence))
        self.assertIn("confirm", await recover(self.pg, args))
        args.mode, args.counts, args.export = "freeze", None, None
        args.evidence = root / "independent.json"
        self.assertEqual(await recover(self.pg, args), {"frozen": proof})
