import importlib.util
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "export_agents.py"
SPEC = importlib.util.spec_from_file_location("export_agents", SCRIPT)
export = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = export
SPEC.loader.exec_module(export)

AGENTS = [{"id": str(i), "wellKnownURI": f"https://a{i}.example/.well-known/agent-card.json"} for i in range(250)]


def serve(handler_body):
    class Handler(BaseHTTPRequestHandler):
        queries = []

        def do_GET(self):
            query = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            Handler.queries.append(query)
            body = json.dumps(handler_body(query)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, Handler.queries


def page(query):
    offset, limit = int(query["offset"]), int(query["limit"])
    return {"agents": AGENTS[offset:offset + limit], "total": len(AGENTS)}


def test_walks_every_page_in_created_order():
    server, queries = serve(page)
    try:
        uris = export.export_agents(f"http://127.0.0.1:{server.server_port}/api/")
    finally:
        server.shutdown()
    assert uris == [a["wellKnownURI"] for a in AGENTS]
    assert [q["offset"] for q in queries] == ["0", "100", "200"]
    assert {q["sort"] for q in queries} == {"created"}
    assert {q["limit"] for q in queries} == {"100"}


def test_rejects_an_unexpected_response():
    server, _ = serve(lambda query: {"error": "nope"})
    try:
        with pytest.raises(ValueError):
            export.export_agents(f"http://127.0.0.1:{server.server_port}/api")
    finally:
        server.shutdown()
