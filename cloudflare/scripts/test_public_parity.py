import io
import json
import threading
import time
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import public_parity as parity


IDS = [str(UUID(int=i)) for i in range(1, 4)]
PRIVATE = "private-fixture-marker"


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send(self, body, status=200, sse=False):
        data = json.dumps(body).encode()
        if sse:
            data = b": keepalive\r\n\r\nevent: message\r\ndata: " + data + b"\r\n\r\n"
        self.send_response(status)
        self.send_header("Content-Type", "text/event-stream" if sse else "application/json")
        self.end_headers()
        if status != 202:
            self.wfile.write(data)

    def do_GET(self):
        self.server.times.append(time.monotonic())
        mode = self.server.mode
        if mode == "redirect":
            self.send_response(302)
            self.send_header("Location", "/secret/" + PRIVATE)
            self.end_headers()
            return
        if mode == "broken":
            return self.send({PRIVATE: PRIVATE}, 500)
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        if url.path == "/api/agents":
            offset, limit = int(query["offset"][0]), int(query["limit"][0])
            rows = [{"id": uid, "name": PRIVATE} for uid in IDS[offset:offset + limit]]
            if mode == "duplicate" and offset:
                rows[0]["id"] = IDS[0]
            return self.send({"agents": rows, "total": len(IDS)})
        if url.path == "/api/categories":
            return self.send([{"slug": "one"}])
        if url.path == "/api/stats":
            return self.send({"total_agents": len(IDS)})
        key = url.path.split("/")[3]
        if url.path.endswith("/health"):
            return self.send({"path": self.server.origin + self.path, "detail": "missing"}, 404)
        if url.path.endswith("/uptime"):
            days = int(query["period_days"][0])
            success = mode != "diff" or days != 90
            return self.send({"period_days": days, "agent_id": key, "history": [{"success": success}]})
        return self.send({"id": key, "skills": [{PRIVATE: "changed" if mode == "diff" else PRIVATE}]})

    def do_POST(self):
        self.server.times.append(time.monotonic())
        message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        method = message["method"]
        if method == "notifications/initialized":
            return self.send(None, 202)
        if method == "initialize":
            result = {"protocolVersion": parity.PROTOCOL}
        elif method == "tools/list":
            result = {"tools": []}
        else:
            tool = message["params"]["name"]
            self.server.tools.append(tool)
            args = message["params"]["arguments"]
            value = {"id": args.get("agent_id"), "name": PRIVATE}
            result = {"structuredContent": {"result": value}, "isError": self.server.mode == "rpc_error",
                      "content": [{"type": "text", "text": json.dumps(value, indent=2 if self.server.sse else None)}]}
        self.send({"id": 1, "jsonrpc": "2.0", "result": result}, sse=self.server.sse)


class ParityTest(unittest.TestCase):
    def server(self, mode, sse):
        server = HTTPServer(("127.0.0.1", 0), Fixture)
        server.origin = f"http://127.0.0.1:{server.server_port}"
        server.mode, server.sse, server.times, server.tools = mode, sse, [], []
        thread = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return server

    def audit(self, mode):
        self.source = self.server("ok", False)
        self.candidate = self.server(mode, True)
        output = io.StringIO()
        with patch.object(parity, "LIMIT", 2), redirect_stdout(output):
            status = parity.main([self.source.origin, self.candidate.origin, "--rps", "50"])
        for secret in [PRIVATE, *IDS, self.source.origin, self.candidate.origin]:
            self.assertNotIn(secret, output.getvalue())
        return status, json.loads(output.getvalue())

    def test_complete_walk(self):
        status, report = self.audit("ok")
        self.assertEqual(status, 0)
        self.assertEqual(report["diffs"], {})
        self.assertEqual(report["checked_pairs"]["created"], 2)
        for label in ("detail", "health", "uptime30", "uptime90", "mcp.get_agent"):
            self.assertEqual(report["checked_pairs"][label], 3)
        for server in (self.source, self.candidate):
            self.assertEqual(set(server.tools), {"search_agents", "list_agents", "get_registry_stats",
                                                "list_skills", "list_categories", "get_agent"})
            self.assertGreaterEqual(server.times[-1] - server.times[0], (len(server.times) - 1) / 50 - .01)

    def test_redacted_differences(self):
        status, report = self.audit("diff")
        self.assertEqual(status, 1)
        self.assertEqual(report["diffs"], {"detail.skills[].*": 3, "uptime90.history[].success": 3})

    def test_fail_closed(self):
        for mode in ("redirect", "broken", "duplicate", "rpc_error"):
            with self.subTest(mode=mode):
                status, report = self.audit(mode)
                self.assertEqual(status, 2)
                self.assertIn("incomplete", report)
                if mode == "redirect":
                    self.assertEqual(len(self.candidate.times), 1)

    def test_origin_validation(self):
        valid = "http://127.0.0.1:8000"
        parity.Endpoint("http://[::1]:8001", 5)
        for url in ("http://example.test:8000", "http://localhost:8000", "http://127.0.0.1:8000@evil.test",
                    "http://user:pass@127.0.0.1:8000", valid + "/other", valid + "?key=x", valid, valid + "/"):
            with self.assertRaises(ValueError):
                parity.Audit(valid, url, 5)
        for rate in (0, -1, 51, float("nan")):
            with self.assertRaises(ValueError):
                parity.Endpoint(valid, rate)
