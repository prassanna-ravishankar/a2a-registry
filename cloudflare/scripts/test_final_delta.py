import gzip
import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import final_delta
import full_transfer as full


def snapshot(db, directory, day):
    directory.mkdir()
    manifest = {"watermark": f"2026-03-{day:02d}T12:00:00.000000Z"}
    for table, fields in full.COLUMNS.items():
        digest = hashlib.sha256()
        count = 0
        with gzip.open(directory / (table + ".jsonl.gz"), "wb") as stream:
            for row in db.execute(f"SELECT {','.join(fields)} FROM {table} ORDER BY id"):
                line = full.encode_row(full.verify_row(table, row))
                digest.update(line)
                stream.write(line)
                count += 1
        manifest[table] = {"count": count, "sha256": digest.hexdigest()}
    (directory / "manifest.json").write_text(json.dumps(manifest))


def add_agent(db, key, uri):
    db.execute("""INSERT INTO agents(id,protocol_version,name,description,author,well_known_uri,url,
        version,capabilities,default_input_modes,default_output_modes,skills,provider,updated_at)
        VALUES (?,'1','test','demo','owner',?,'https://example.test','1','{}','[]','[]','[]','{}',
        '2025-01-01T00:00:00.000000Z')""", (key, uri))


class DeltaTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.warm, self.frozen, self.output = root / "warm", root / "frozen", root / "out"
        db = self.db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("PRAGMA foreign_keys=ON")
        for path in sorted((Path(__file__).resolve().parents[1] / "migrations").glob("*.sql")):
            db.executescript(path.read_text())
        for key in ("a", "b", "c"):
            add_agent(db, key, "https://example.test/" + key)
        db.executescript("""
            INSERT INTO health_checks(id,agent_id,success,response_time_ms,checked_at)
            VALUES (1,'a',1,21,'2026-01-01'),(2,'a',0,NULL,'2026-01-02'),
                   (3,'c',1,10,'2026-01-02'),(4,'a',1,15,'2026-01-02');
            INSERT INTO agent_flags(agent_id,ip_address) VALUES ('a','192.0.2.1'),('b',NULL);
            INSERT INTO admin_actions(agent_id,action,card_sha256) VALUES ('c','reject','test');
        """)
        snapshot(db, root / "source", 1)
        full.consume(root / "source", self.warm)

    def test_exact_delta(self):
        db = self.db
        db.executescript("""
            DELETE FROM health_checks WHERE id=1;
            UPDATE health_checks SET agent_id='b', success=1, response_time_ms=12 WHERE id=2;
            UPDATE admin_actions SET agent_id='a', action='approve';
            DELETE FROM agents WHERE id='c';
            UPDATE agents SET well_known_uri='temporary' WHERE id='a';
            UPDATE agents SET well_known_uri='https://example.test/a' WHERE id='b';
            UPDATE agents SET well_known_uri='https://example.test/b', hidden=1,
              updated_at='2025-01-01T00:00:00.000000Z' WHERE id='a';
            UPDATE agent_flags SET ip_address=NULL,details='private' WHERE id=1;
            DELETE FROM agent_flags WHERE id=2;
        """)
        add_agent(db, "d", "https://example.test/c")
        db.execute("UPDATE agents SET skills=? WHERE id='b'", (json.dumps(["λ" * 30000], ensure_ascii=False),))
        db.executemany("INSERT INTO health_checks(agent_id,success) VALUES ('d',?)", [(1,)] * 3000)
        snapshot(db, self.frozen, 2)
        with patch.object(full, "CHUNK_LIMIT", 210000):
            result = final_delta.prepare(self.warm, self.frozen, self.output)
        self.assertGreater(len(result["chunks"]), 1)
        self.assertEqual(result["changes"], {
            "agents": dict(added=1, changed=2, removed=1),
            "agent_flags": dict(added=0, changed=1, removed=1),
            "admin_actions": dict(added=0, changed=1, removed=0),
            "health_checks": dict(added=3000, changed=1, removed=2),
        })
        with closing(sqlite3.connect(":memory:")) as replay:
            with closing(sqlite3.connect(self.warm / "registry.sqlite")) as baseline:
                full.verify(baseline, result["baseline"])
                baseline.backup(replay)
            replay.execute("PRAGMA foreign_keys=ON")
            for chunk in result["chunks"]:
                data = (self.output / chunk["file"]).read_bytes()
                self.assertEqual(hashlib.sha256(data).hexdigest(), chunk["sha256"])
                replay.executescript(data.decode("ascii"))
            full.verify(replay, result)
            query = "SELECT * FROM uptime_daily ORDER BY agent_id,day"
            self.assertEqual(list(db.execute(query)), list(replay.execute(query)))
            self.assertFalse(replay.execute("SELECT 1 FROM sqlite_schema WHERE name='_stage'").fetchone())

    def test_no_changes_prepared_snapshot(self):
        snapshot(self.db, self.frozen, 2)
        prepared = self.frozen / "prepared"
        full.consume(self.frozen, prepared)
        self.assertEqual(final_delta.prepare(self.warm, prepared, self.output)["chunks"], [])

    def test_reject_stale_snapshot(self):
        snapshot(self.db, self.frozen, 1)
        with self.assertRaisesRegex(ValueError, "watermark"):
            final_delta.prepare(self.warm, self.frozen, self.output)
        self.assertFalse(self.output.exists())

    def test_reject_corrupted_baseline(self):
        snapshot(self.db, self.frozen, 2)
        with closing(sqlite3.connect(self.warm / "registry.sqlite")) as db:
            db.execute("DELETE FROM health_checks")
            db.commit()
        with self.assertRaisesRegex(ValueError, "digest"):
            final_delta.prepare(self.warm, self.frozen, self.output)
        self.assertFalse(self.output.exists())
