"""Offline Astro build from two private synthetic snapshots."""

import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from uuid import UUID

import full_transfer
import site_parity
from test_final_delta import add_agent, snapshot

ROOT = Path(__file__).resolve().parents[1]
KEEP = "7f3ae170-56f2-4cf2-a497-6e5cbbf72501"
REMOVE = "7f3ae170-56f2-4cf2-a497-6e5cbbf72502"
HELD = "7f3ae170-56f2-4cf2-a497-6e5cbbf72503"


class SiteBuildTest(unittest.TestCase):
    def build(self, db, day):
        source = self.root / f"source-{day}"
        prepared = self.root / f"prepared-{day}"
        out = self.root / f"release-{day}"
        snapshot(db, source, day)
        full_transfer.consume(source, prepared)
        result = subprocess.run(
            ["npm", "run", "build:website", "--", "--private-dir", prepared, "--output", out],
            cwd=ROOT, capture_output=True, text=True,
            env={"PATH": os.environ["PATH"], "HOME": str(self.root), "npm_config_offline": "true",
                 "npm_config_update_notifier": "false", "REGISTRY_ADMIN_KEY": "PRIVATE_SENTINEL"},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("0 registry API requests", result.stdout)
        return out

    def test_hourly_d1_refresh(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "synthetic.sqlite"

            def run_node(*args, mode=""):
                return subprocess.run(
                    ["node", "--experimental-strip-types", "--import", "./scripts/d1-fixture.mjs", *args],
                    cwd=ROOT, capture_output=True, text=True,
                    env={"PATH": os.environ["PATH"], "HOME": directory, "TEST_SQLITE": str(source),
                         "TEST_MODE": mode, "CLOUDFLARE_ACCOUNT_ID": "a" * 32,
                         "REGISTRY_PRIVATE_D1_ID": KEEP, "REGISTRY_D1_READ_TOKEN": "SYNTHETIC_READ_TOKEN"},
                )

            def verify(output):
                return run_node("--input-type=module", "-e", """
                    import { readFileSync } from 'node:fs';
                    import { assertCurrent } from './scripts/d1-refresh.mjs';
                    await assertCurrent(JSON.parse(readFileSync(process.argv[1])));
                """, output / "registry-snapshot.json")

            def build(name, mode=""):
                output = root / name
                result = run_node("scripts/build-website.mjs", "--d1", "--output", output, mode=mode)
                if mode:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("Wrong registry" if mode == "shadow" else "Listing revisions changed", result.stderr)
                    self.assertFalse(output.exists())
                else:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn("0 registry API requests", result.stdout)
                return output

            with closing(sqlite3.connect(source)) as db:
                for path in sorted((ROOT / "migrations").glob("*.sql")):
                    db.executescript(path.read_text())
                for key in (KEEP, REMOVE, HELD, *(str(UUID(int=n)) for n in range(1, 51))):
                    add_agent(db, key, "https://example.test/" + key)
                db.execute("UPDATE agents SET review_status='pending' WHERE id=?", (HELD,))
                db.executemany("INSERT INTO health_checks(agent_id,success,response_time_ms) VALUES (?,1,?)",
                               [(KEEP, 12), (HELD, 9999)])
                db.commit()
                first = build("first")
                db.execute("UPDATE agents SET hidden=1 WHERE id NOT IN (?,?)", (KEEP, HELD))
                db.commit()
                self.assertIn("Public listings changed after upload", verify(first).stderr)
                second = build("second")
                valid = verify(second)
                self.assertEqual(valid.returncode, 0, valid.stderr)
                self.assertEqual(len(list(site_parity.sitemap_ids(first))), 52)
                self.assertTrue((first / "agents" / REMOVE / "index.html").exists())
                self.assertEqual([p.name for p in (second / "agents").iterdir()], [KEEP])
                self.assertEqual(list(site_parity.sitemap_ids(second)), [KEEP])
                for path in second.rglob("*"):
                    if path.is_file():
                        for marker in (REMOVE, HELD, "SYNTHETIC_READ_TOKEN"):
                            self.assertNotIn(marker.encode(), path.read_bytes())
                build("invalid", "shadow")
                build("stale", "drift")

    def test_removed_listing(self):
        with tempfile.TemporaryDirectory() as directory, closing(sqlite3.connect(":memory:")) as db:
            self.root = Path(directory)
            for path in sorted((ROOT / "migrations").glob("*.sql")):
                db.executescript(path.read_text())
            for key in (KEEP, REMOVE, HELD):
                add_agent(db, key, "https://example.test/" + key)
            db.execute("UPDATE agents SET review_status='pending',name='PRIVATE_SENTINEL' WHERE id=?", (HELD,))
            db.execute("UPDATE agents SET name='Removed example' WHERE id=?", (REMOVE,))
            db.execute("UPDATE agents SET jev_signals='[\"PRIVATE_SENTINEL\"]' WHERE id=?", (KEEP,))
            db.execute("INSERT INTO agent_flags(agent_id,details) VALUES (?, 'PRIVATE_SENTINEL')", (KEEP,))
            db.execute("INSERT INTO health_checks(agent_id,success,error_message) VALUES (?,0,'PRIVATE_SENTINEL')", (KEEP,))

            first = self.build(db, 1)
            db.execute("UPDATE agents SET hidden=1 WHERE id=?", (REMOVE,))
            second = self.build(db, 2)
            for day, site in enumerate((first, second), 1):
                published = json.loads((site / "registry-snapshot.json").read_text())
                pages = self.root / "worker-pages.json"
                pages.write_text(json.dumps([{**published, "limit": 100, "offset": 0, "sort": "created"}]))
                audit = site_parity.check(site, self.root / f"prepared-{day}", pages=pages)
                self.assertEqual(audit["differences"], {})
            with closing(sqlite3.connect(self.root / "prepared-2" / "registry.sqlite")) as corrupt:
                corrupt.execute("UPDATE agents SET hidden=0")
                corrupt.commit()
            invalid = self.root / "invalid"
            result = subprocess.run(
                ["node", "--experimental-strip-types", "scripts/build-website.mjs",
                 "--private-dir", self.root / "prepared-2", "--output", invalid],
                cwd=ROOT, capture_output=True, text=True, env={"PATH": os.environ["PATH"]},
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("digest or row count mismatch", result.stderr)
            self.assertFalse(invalid.exists())
            for day, site, expected in [(1, first, {KEEP, REMOVE}), (2, second, {KEEP})]:
                published = json.loads((site / "registry-snapshot.json").read_text())
                self.assertEqual(published["generated_at"], f"2026-03-{day:02d}T12:00:00.000000Z")
                self.assertEqual({a["id"] for a in published["agents"]}, expected)
                pages = {path.parent.name for path in site.glob("agents/*/index.html")}
                self.assertEqual(pages, expected)
                sitemap = "".join(path.read_text() for path in site.glob("sitemap*.xml"))
                self.assertIn(KEEP, sitemap)
                self.assertEqual(REMOVE in sitemap, REMOVE in expected)
                for path in site.rglob("*"):
                    if path.is_file():
                        contents = path.read_bytes()
                        for marker in ["PRIVATE_SENTINEL", HELD] + ([] if day == 1 else [REMOVE, "Removed example"]):
                            self.assertFalse(marker.encode() in contents, f"Unexpected listing or private data in {path}")


if __name__ == "__main__":
    unittest.main()
