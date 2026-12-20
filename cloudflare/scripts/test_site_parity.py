import io
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing, redirect_stdout
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from uuid import UUID

import full_transfer
import site_parity as audit
from test_final_delta import add_agent, snapshot


def uid(n):
    return str(UUID(int=n))


class SiteParityTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.site = root / "release"
        self.prepared = root / "verified"
        self.pages = root / "pages.json"
        self.rows = [{"id": uid(n), "name": f"Private & <fixture> {n}", "hidden": False}
                     for n in range(1, 102)]
        with closing(sqlite3.connect(":memory:")) as db:
            for path in sorted((Path(__file__).resolve().parents[1] / "migrations").glob("*.sql")):
                db.executescript(path.read_text())
            for n in range(1, 104):
                add_agent(db, uid(n), f"https://fixture.example/{n}")
            db.execute("UPDATE agents SET hidden=1 WHERE id=?", (uid(102),))
            db.execute("UPDATE agents SET review_status='pending' WHERE id=?", (uid(103),))
            snapshot(db, root / "source", 1)
        manifest = full_transfer.consume(root / "source", self.prepared)
        self.payload = [{"agents": self.rows[offset:offset+100], "total": 101, "offset": offset,
                         "limit": 100, "sort": "created"} for offset in (0, 100)]
        self.pages.write_text(json.dumps(self.payload))
        for row in self.rows:
            folder = self.site / "agents" / row["id"]
            folder.mkdir(parents=True)
            card = escape(json.dumps({"id": row["id"], "name": row["name"]}))
            (folder / "index.html").write_text(
                f'<link rel="canonical" href="{audit.listing_path(row["id"])}/">'
                f'<details class="json-disclosure"><pre><code>{card}</code></pre></details>')
        self.static = self.site / "registry-snapshot.json"
        self.static.write_text(json.dumps({"total": 101, "generated_at": manifest["watermark"],
                                           "agents": self.rows[::-1]}))
        ns = audit.NS[1:-1]
        index = "".join(f"<sitemap><loc>{audit.SITE}/sitemap-{n}.xml</loc></sitemap>" for n in range(2))
        (self.site / "sitemap-index.xml").write_text(f'<sitemapindex xmlns="{ns}">{index}</sitemapindex>')
        for n, rows in enumerate((self.rows[:100], self.rows[100:])):
            urls = "".join(f'<url><loc>{audit.listing_path(row["id"])}/</loc></url>' for row in rows)
            (self.site / f"sitemap-{n}.xml").write_text(f'<urlset xmlns="{ns}">{urls}</urlset>')

    def run_audit(self, status, *options):
        output = io.StringIO()
        with redirect_stdout(output):
            result = audit.main([str(self.site), "--private-dir", str(self.prepared),
                                 *(options or ("--pages", str(self.pages)))])
        self.assertEqual(result, status, output.getvalue())
        self.assertNotIn(uid(1), output.getvalue())
        self.assertNotIn("Private", output.getvalue())
        return json.loads(output.getvalue())

    def test_loopback_complete_walk(self):
        requested = []
        pages = self.payload

        class Fixture(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                requested.append(self.path)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(pages[len(requested)-1]).encode())

        with HTTPServer(("127.0.0.1", 0), Fixture) as server:
            thread = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
            thread.start()
            try:
                result = self.run_audit(0, "--origin", f"http://127.0.0.1:{server.server_port}")
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(requested, ["/api/agents?sort=created&limit=100&offset=0",
                                     "/api/agents?sort=created&limit=100&offset=100"])
        self.assertEqual(result["counts"], dict(expected=101, withheld=2, api_pages=2, api=101,
                                                snapshot=101, sitemap=101, pages=101))

    def test_duplicate_withheld_stale_missing_and_changed_content(self):
        self.payload[1]["agents"][0] = self.rows[0]
        self.pages.write_text(json.dumps(self.payload))
        data = json.loads(self.static.read_text())
        data["agents"][0].update(id=uid(102), hidden=True)
        data["agents"][1]["id"] = uid(103)
        data["agents"][2]["name"] = "Out of date"
        data["generated_at"] = "old"
        self.static.write_text(json.dumps(data))
        shard = self.site / "sitemap-1.xml"
        shard.write_text(shard.read_text().replace(uid(101), uid(1)))
        folder = self.site / "agents"
        (folder / uid(1)).rename(folder / uid(104))
        (folder / uid(2) / "index.html").unlink()
        (folder / uid(3) / "index.html").write_text((folder / uid(4) / "index.html").read_text())
        issues = self.run_audit(1)["differences"]
        for key in ("api.duplicates", "api.missing", "snapshot.hidden", "snapshot.changed",
                    "snapshot.watermark", "sitemap.duplicates", "sitemap.missing", "pages.stale"):
            self.assertEqual(issues[key], 1)
        self.assertEqual(issues["snapshot.withheld"], 2)
        self.assertEqual(issues["pages.missing"], 2)
        self.assertEqual(issues["pages.canonical"], 2)
        self.assertGreater(issues["pages.changed"], 0)

    def test_refuses_incomplete_evidence_and_untrusted_origins(self):
        self.run_audit(2, "--origin", "https://example.invalid")
        for pages in (self.payload[:1], self.payload[::-1], self.payload + self.payload,
                      [self.payload[0], {**self.payload[1], "total": 102}]):
            self.pages.write_text(json.dumps(pages))
            self.run_audit(2)
        self.pages.write_text(json.dumps(self.payload))
        index = self.site / "sitemap-index.xml"
        index.write_text(index.read_text().replace(audit.SITE, "https://example.invalid"))
        self.run_audit(2)
