"""Compare two frozen registry replicas. Use distinct http://127.0.0.1:PORT origins.

Only numeric loopback origins are accepted. No environment proxies, redirects,
credentials or body logging. Requests are serial, capped per endpoint. Exit
0 for parity, 1 for differences, 2 for incomplete or invalid runs.
"""

import argparse
import http.client
import json
import re
import time
from collections import Counter
from uuid import UUID


# Keys outside the static contract can themselves contain private data.
FIELDS = frozenset("""
agents total limit offset id agent_id created_at updated_at protocolVersion name description
author wellKnownURI url version provider organization documentationUrl iconUrl
supportsAuthenticatedExtendedCard security securitySchemes capabilities streaming
pushNotifications stateTransitionHistory defaultInputModes defaultOutputModes skills
tags examples inputModes outputModes conformance conformance_errors homepage repository
license pricing contact hidden flag_count maintainer_notes category category_secondary
uptime_percentage avg_response_time_ms last_health_check is_healthy status_notes
task_conformance passed checked_at response_ms transport total_checks successful_checks
failed_checks last_check history period_days status_code response_time_ms success
error_message total_agents healthy_agents new_agents_this_week new_agents_this_month
total_skills health_percentage trending_skills count slug agent_count skill detail path
serverInfo instructions tools inputSchema outputSchema properties required type
content structuredContent text isError result _meta warning content_trust
""".split())
MAX_BODY = 64 * 1024 * 1024
LIMIT = 100
PROTOCOL = "2025-03-26"


def require(condition):
    if not condition:
        raise ValueError("Invalid comparison input or response")


def compare(counts, path, left, right):
    if isinstance(left, dict) and isinstance(right, dict):
        for key in left.keys() | right.keys():
            field = path + "." + (key if key in FIELDS else "*")
            if key not in left or key not in right:
                counts[field] += 1
            else:
                compare(counts, field, left[key], right[key])
    elif isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            counts[path + ".length"] += abs(len(left) - len(right))
        for a, b in zip(left, right):
            compare(counts, path + "[]", a, b)
    elif left != right or isinstance(left, bool) != isinstance(right, bool):
        counts[path] += 1


def rpc_result(raw, mime, method):
    if mime == "text/event-stream":
        messages = []
        for event in raw.decode().replace("\r\n", "\n").split("\n\n"):
            data = [line[5:].lstrip() for line in event.splitlines() if line.startswith("data:")]
            if data:
                messages.append(json.loads("\n".join(data)))
    else:
        require(mime == "application/json")
        messages = [json.loads(raw)]
    matches = [m for m in messages if m.get("id") == 1]
    require(len(matches) == 1 and matches[0].get("jsonrpc") == "2.0" and "error" not in matches[0])
    result = matches[0]["result"]
    require(isinstance(result, dict) and not result.get("isError"))
    if method == "initialize":
        require(result["protocolVersion"] == PROTOCOL)
    elif method == "tools/list":
        require(isinstance(result["tools"], list))
    else:
        require("structuredContent" in result and isinstance(result["content"], list))
        # Compare JSON text semantically across Python and JS serializers.
        for item in result["content"]:
            if item.get("type") == "text":
                try:
                    item["text"] = json.loads(item["text"])
                except json.JSONDecodeError:
                    pass
    return result


class Endpoint:
    def __init__(self, origin, rps):
        parsed = re.fullmatch(r"http://(127\.0\.0\.1|\[::1\]):([1-9][0-9]{0,4})/?", origin)
        require(parsed and 1 <= int(parsed[2]) <= 65535 and 0 < rps <= 50)
        self.origin = origin.rstrip("/")
        self.host = parsed[1].strip("[]")
        self.port = int(parsed[2])
        self.interval = 1 / rps
        self.next_request = 0

    def request(self, path, method=None, params=None, optional=False):
        headers = {"Accept": "application/json"}
        payload = None
        notification = method == "notifications/initialized"
        if method:
            headers.update({"Accept": "application/json, text/event-stream", "Content-Type": "application/json"})
            if method != "initialize":
                headers["MCP-Protocol-Version"] = PROTOCOL
            message = {"jsonrpc": "2.0", "method": method, "params": params}
            if not notification:
                message["id"] = 1
            payload = json.dumps(message)
        conn = http.client.HTTPConnection(self.host, self.port, timeout=30)
        try:
            time.sleep(max(0, self.next_request - time.monotonic()))
            self.next_request = time.monotonic() + self.interval
            conn.request("POST" if method else "GET", path, payload, headers)
            response = conn.getresponse()
            status = response.status
            require(status in (200, 404) if optional else status == (202 if notification else 200))
            raw = response.read(MAX_BODY + 1)
            require(len(raw) <= MAX_BODY)
            mime = response.headers.get_content_type()
            if notification:
                return status, None
            if method:
                return status, rpc_result(raw, mime, method)
            require(mime == "application/json")
            body = json.loads(raw)
            if status == 404 and body.get("path") == self.origin + path:
                body["path"] = path
            return status, body
        finally:
            conn.close()


class Audit:
    def __init__(self, source, candidate, rps):
        self.endpoints = [Endpoint(url, rps) for url in (source, candidate)]
        require(self.endpoints[0].origin != self.endpoints[1].origin)
        self.checked = Counter()
        self.diffs = Counter()
        self.current = "setup"

    def pair(self, label, path, **kwargs):
        self.current = label
        (a, left), (b, right) = [ep.request(path, **kwargs) for ep in self.endpoints]
        if a != b:
            self.diffs[label + ".status"] += 1
        compare(self.diffs, label, left, right)
        self.checked[label] += 1
        return left, right

    def rpc(self, method, params):
        label = "mcp." + params.get("name", method)
        return self.pair(label, "/mcp/", method=method, params=params)

    def tool(self, name, **args):
        return self.rpc("tools/call", {"name": name, "arguments": args})

    def walk(self):
        totals = None
        seen = [{}, {}]
        offset = 0
        while totals is None or offset < max(totals):
            pages = self.pair("created", f"/api/agents?sort=created&limit={LIMIT}&offset={offset}")
            counts = [page["total"] for page in pages]
            require(all(type(n) is int and n >= 0 for n in counts))
            require(totals is None or totals == counts)
            totals = counts
            for ids, page in zip(seen, pages):
                rows = page["agents"]
                require(isinstance(rows, list) and len(rows) == max(0, min(LIMIT, page["total"] - offset)))
                for row in rows:
                    key = row["id"]
                    require(str(UUID(key)) == key and key not in ids)
                    ids[key] = None
            offset += LIMIT
        require(all(totals))
        return seen[0] | seen[1]

    def run(self):
        ids = self.walk()
        for stats in self.pair("stats", "/api/stats"):
            require(type(stats["total_agents"]) is int)
        for categories in self.pair("categories", "/api/categories"):
            require(isinstance(categories, list))
        self.rpc("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                "clientInfo": {"name": "registry-parity", "version": "1.0"}})
        self.rpc("notifications/initialized", {})
        self.rpc("tools/list", {})
        self.tool("list_agents", sort="created", limit=20, offset=0)
        self.tool("search_agents", query="agent", limit=20)
        self.tool("get_registry_stats")
        self.tool("list_categories")
        self.tool("list_skills", limit=50)
        for key in ids:
            base = "/api/agents/" + key
            details = self.pair("detail", base, optional=True)
            if all(detail.get("id") != key for detail in details):
                self.diffs["detail.id"] += 1
            self.pair("health", base + "/health", optional=True)
            for days in (30, 90):
                self.pair(f"uptime{days}", f"{base}/uptime?period_days={days}", optional=True)
            results = self.tool("get_agent", agent_id=key)
            agents = [result["structuredContent"]["result"] for result in results]
            if all(not agent or agent.get("id") != key for agent in agents):
                self.diffs["mcp.get_agent.structuredContent.result.id"] += 1

    def report(self):
        return {"checked_pairs": dict(self.checked), "diffs": dict(self.diffs)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source")
    parser.add_argument("candidate")
    parser.add_argument("--rps", type=float, default=5)
    args = parser.parse_args(argv)
    audit = None
    try:
        audit = Audit(args.source, args.candidate, args.rps)
        audit.run()
    except Exception:
        # Network and parsing exceptions can contain response text or UUIDs.
        print(json.dumps({"incomplete": audit.current if audit else "setup", **(audit.report() if audit else {})}))
        return 2
    print(json.dumps(audit.report(), sort_keys=True))
    return int(bool(audit.diffs))


if __name__ == "__main__":
    raise SystemExit(main())
