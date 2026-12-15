"""Capture and compare A2A Registry HTTP and MCP contracts using read-only operations."""

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

MISSING_ID = "00000000-0000-0000-0000-000000000000"
ADMIN_ROUTES = ("/api/admin/snapshot", "/api/admin/flags", "/api/admin/review")
WEBSITE_PATHS = ("/", "/api-extra", "/mcp-extra", "/llms.txt/extra")
ALIAS_PATHS = ("/", "/api", "/api/agents?limit=1&sort=created", "/mcp/", "/llms.txt", "/.well-known/ai-plugin.json")


class ContractError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = build_opener(NoRedirect())


def request(base, path, *, payload=None, headers=None, keep_body=True, method=None):
    # The only production POSTs are the read-only MCP operations below.
    if payload is not None and path != "/mcp/":
        raise ContractError("Only MCP RPC requests can use POST")
    req = Request(
        base + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"User-Agent": "A2A-Registry-Migration-Contract/1.0", **(headers or {})},
        method=method,
    )
    try:
        response = OPENER.open(req, timeout=45)
    except HTTPError as error:
        response = error
    except OSError as error:
        raise ContractError(f"{path}: request failed ({type(error).__name__})") from None

    with response:
        media_type = response.headers.get_content_type() if "Content-Type" in response.headers else None
        result = {"status": response.code, "media_type": media_type}
        for header in (
            "Location", "Allow", "Cache-Control", "WWW-Authenticate",
            "Access-Control-Allow-Origin", "Access-Control-Allow-Credentials",
            "Access-Control-Allow-Methods", "Access-Control-Allow-Headers",
        ):
            if header in response.headers:
                result[header.lower()] = response.headers[header]
        if not keep_body:
            return result
        body = response.read().decode("utf-8")
        if media_type == "application/json" and body:
            try:
                result["body"] = json.loads(body)
            except ValueError:
                raise ContractError(f"{path}: invalid JSON (HTTP {response.code})") from None
        elif media_type == "text/event-stream":
            result["body"] = [
                json.loads("\n".join(data))
                for event in body.replace("\r\n", "\n").split("\n\n")
                if (data := [line.removeprefix("data:").lstrip() for line in event.splitlines()
                             if line.startswith("data:")])
            ]
        else:
            result["body"] = body
        return result


def expect(label, response, *statuses):
    if response["status"] not in statuses:
        raise ContractError(f"{label}: expected HTTP {statuses}, got {response['status']}")
    return response


def capture(base, *, stable=False, full=False, admin_key=None, alias=None, api_only=False):
    cases = {}

    def get(path, *statuses, keep_body=True, headers=None, prefix="GET"):
        label = f"{prefix} {path}"
        response = request(base, path, keep_body=keep_body, headers=headers)
        cases[label] = expect(label, response, *statuses)
        return response.get("body")

    get("/api", 307, keep_body=False)
    get("/api/", 200)
    get("/api/health", 200)
    get("/api/docs", 200, keep_body=False)
    get("/api/redoc", 200, keep_body=False)
    openapi = get("/api/openapi.json", 200)
    if stable:
        serialized = json.dumps(openapi, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        del cases["GET /api/openapi.json"]["body"]
        cases["GET /api/openapi.json"]["body_sha256"] = hashlib.sha256(serialized.encode()).hexdigest()
    cors_headers = {"Origin": "https://a2aregistry.org", "Access-Control-Request-Method": "GET"}
    cases["OPTIONS /api/agents"] = expect(
        "OPTIONS /api/agents", request(base, "/api/agents", method="OPTIONS", headers=cors_headers), 200,
    )
    get("/.well-known/ai-plugin.json", 200)
    get("/llms.txt", 200)
    if not api_only:
        for path in WEBSITE_PATHS:
            get(path, 200, keep_body=False)
    get("/api/agents/not-a-uuid", 422)
    get("/api/agents?category=unknown-contract-category", 400)
    get("/api/agents?sort=invalid", 422)
    for suffix in ("", "/health", "/uptime"):
        get(f"/api/agents/{MISSING_ID}{suffix}", 404)
    get("/api/this-route-does-not-exist", 404)
    get("/api/snapshot", 404)
    get("/mcp", 307, keep_body=False)
    get("/mcp/", 405)

    admin_review = f"/api/admin/agents/{MISSING_ID}/review"
    for path in (*ADMIN_ROUTES, admin_review):
        get(path, 403)

    agent_ids = []
    if not stable:
        get("/api/stats", 200)
        categories = get("/api/categories", 200)
        get("/api/agents?limit=5", 200)
        for filters in (
            {"category": categories[0]["slug"]},
            {"skill": "search", "search": "agent"},
            {"capability": "streaming", "healthy": "true"},
            {"author": "google", "conformance": "standard", "task_verified": "true"},
        ):
            get("/api/agents?" + urlencode({"limit": 5, **filters}), 200)

        limit = 100 if full else 3
        for offset in range(0, sys.maxsize, limit):
            page = get(f"/api/agents?sort=created&limit={limit}&offset={offset}", 200)
            agent_ids.extend(agent["id"] for agent in page["agents"])
            if not full or offset + len(page["agents"]) >= page["total"]:
                break
            if len(page["agents"]) != limit:
                raise ContractError("Created-order walk returned a short page before reaching total")
        if len(set(agent_ids)) != len(agent_ids) or (full and len(agent_ids) != page["total"]):
            raise ContractError("Registry changed during the created-order walk; retry at a frozen watermark")

        for agent_id in agent_ids:
            get(f"/api/agents/{agent_id}", 200)
            get(f"/api/agents/{agent_id}/health", 200, 404)
            for days in (30, 90):
                get(f"/api/agents/{agent_id}/uptime?period_days={days}", 200, 404)

        if admin_key:
            headers = {"X-Admin-Key": admin_key}
            for path in ADMIN_ROUTES:
                get(path, 200, headers=headers, prefix="ADMIN GET")
            get(admin_review, 404, headers=headers, prefix="ADMIN GET")
            if agent_ids:
                get(f"/api/admin/agents/{agent_ids[0]}/review", 200, headers=headers, prefix="ADMIN GET")

    mcp_headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}

    def rpc(label, method, params, request_id=1):
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        if request_id is not None:
            payload["id"] = request_id
        response = request(base, "/mcp/", payload=payload, headers=mcp_headers)
        cases[f"MCP {label}"] = expect(label, response, 202 if request_id is None else 200)
        if request_id is None:
            return None
        body = response["body"]
        message = next((item for item in body if item.get("id") == request_id), {}) if isinstance(body, list) else body
        if message.get("id") != request_id or "result" not in message or message["result"].get("isError"):
            raise ContractError(f"MCP {label}: missing or unsuccessful JSON-RPC result")
        return message["result"]

    hello = rpc("initialize", "initialize", {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "registry-contract", "version": "1.0"},
    })
    mcp_headers["MCP-Protocol-Version"] = hello["protocolVersion"]
    rpc("notifications/initialized", "notifications/initialized", {}, request_id=None)
    rpc("tools/list", "tools/list", {})
    rpc("get_agent missing", "tools/call", {"name": "get_agent", "arguments": {"agent_id": MISSING_ID}})
    if stable:
        public = expect("GET /api/agents (MCP fixture)", request(base, "/api/agents?sort=created&limit=1"), 200)["body"]
        if not public["agents"]:
            raise ContractError("Stable MCP coverage requires one visible agent; load the synthetic local-agent.sql fixture")
        agent = public["agents"][0]
        result = rpc("get_agent found", "tools/call", {"name": "get_agent", "arguments": {"agent_id": agent["id"]}})
        expected = result.get("structuredContent")
        wrapped = expected.get("result") if isinstance(expected, dict) and set(expected) == {"result"} else None
        if not isinstance(wrapped, dict) or wrapped.get("id") != agent["id"]:
            raise ContractError("MCP get_agent found: expected the selected agent under structuredContent.result")
        # Compare the wire shape while allowing GKE and local D1 to use different agents.
        cases["MCP get_agent found"]["body"] = {"structuredContent": {"result": "selected agent"}, "isError": False}
    if not stable:
        for name, arguments in (
            ("search_agents", {"query": "agent", "limit": 3}),
            ("list_agents", {"limit": 3, "offset": 1, "sort": "created"}),
            ("list_categories", {}),
            ("get_agent", {"agent_id": agent_ids[0] if agent_ids else MISSING_ID}),
            ("get_registry_stats", {}),
            ("list_skills", {"limit": 3}),
        ):
            rpc(name, "tools/call", {"name": name, "arguments": arguments})

    for path in ("/api", "/mcp"):
        redirect = cases[f"GET {path}"].get("location", "")
        target = urlsplit(redirect)
        if target.netloc == urlsplit(base).netloc:
            cases[f"GET {path}"]["location"] = target._replace(netloc="registry").geturl()

    if alias:
        for path in ALIAS_PATHS:
            label = f"Alias GET {path}"
            cases[label] = expect(label, request(alias, path, keep_body=False), 301)
            if cases[label].get("location") != base + path:
                raise ContractError(f"{label}: redirect must preserve the path and target the primary origin")
            cases[label]["location"] = path

    return {"version": 1, "mode": "stable" if stable else "full" if full else "sample", "cases": cases}


def comparable_api(capture):
    """Compare Worker-owned paths and normalize origin-generated URLs.

    The source is behind a TLS-terminating proxy and reports HTTP origins.
    The Worker returns redirects relative to the request and reports its own
    origin on 404. The path and query still must coincide.
    """
    cases = {}
    for label, response in capture["cases"].items():
        if label.startswith("Alias GET ") or label in {f"GET {path}" for path in WEBSITE_PATHS}:
            continue
        response = response.copy()
        if label in {"GET /api", "GET /mcp"} and "location" in response:
            target = urlsplit(urljoin("http://registry", response["location"]))
            if target.hostname == "registry":
                response["location"] = target.path + ("?" + target.query if target.query else "")
        if response["status"] == 404 and isinstance(response.get("body"), dict) and "path" in response["body"]:
            target = urlsplit(response["body"]["path"])
            response["body"] = {**response["body"], "path": target.path + ("?" + target.query if target.query else "")}
        cases[label] = response
    return {**capture, "cases": cases}


def differences(expected, actual, path=""):
    if isinstance(expected, dict) and isinstance(actual, dict):
        for key in sorted(expected.keys() | actual.keys()):
            field = f"{path}/{key}"
            if key not in expected:
                yield f"{field} added"
            elif key not in actual:
                yield f"{field} missing"
            else:
                yield from differences(expected[key], actual[key], field)
    elif isinstance(expected, list) and isinstance(actual, list):
        if len(expected) != len(actual):
            yield f"{path} length differs"
        for index, (left, right) in enumerate(zip(expected, actual)):
            yield from differences(left, right, f"{path}/{index}")
    elif expected != actual or isinstance(expected, bool) != isinstance(actual, bool):
        yield f"{path} differs"


def origin(value):
    base = value.rstrip("/")
    url = urlsplit(base)
    if url.scheme not in ("http", "https") or not url.hostname or url.username or url.path or url.query or url.fragment:
        raise argparse.ArgumentTypeError("expected an origin, including scheme")
    return base


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base_url", type=origin, help="Registry origin, including scheme")
    parser.add_argument("--alias", type=origin, help="Redirect origin, e.g. https://www.a2aregistry.org")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--stable", action="store_true", help="Capture only fixture-independent responses")
    modes.add_argument("--full", action="store_true", help="Walk every public agent at a frozen watermark")
    outputs = parser.add_mutually_exclusive_group(required=True)
    outputs.add_argument("--out", type=Path, help="Create a new capture file")
    outputs.add_argument("--against", type=Path, help="Compare with an existing capture")
    parser.add_argument("--admin", action="store_true", help="Use REGISTRY_CONTRACT_ADMIN_KEY for authenticated reads")
    parser.add_argument("--api-only", action="store_true", help="Compare Worker API and MCP, excluding website and alias paths")
    args = parser.parse_args()
    base = args.base_url
    key = os.environ.get("REGISTRY_CONTRACT_ADMIN_KEY") if args.admin else None
    if args.admin and (not key or not base.startswith("https://") or args.stable):
        parser.error("--admin requires an HTTPS origin, REGISTRY_CONTRACT_ADMIN_KEY, and sample or full mode")

    try:
        result = capture(base, stable=args.stable, full=args.full, admin_key=key, alias=args.alias, api_only=args.api_only)
        if args.out:
            # Exclusive control of the output path and permissions. Authenticated
            # captures contain private moderation data and must stay out of Git.
            with os.fdopen(os.open(args.out, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as file:
                json.dump(result, file, indent=2, sort_keys=True, ensure_ascii=False)
                file.write("\n")
        else:
            expected = json.loads(args.against.read_text())
            if args.api_only:
                expected, result = comparable_api(expected), comparable_api(result)
            mismatch_count = 0
            for difference in differences(expected, result):
                mismatch_count += 1
                if mismatch_count <= 30:
                    print(difference, file=sys.stderr)
            if mismatch_count:
                raise ContractError(f"{mismatch_count} contract differences")
        print(f"{len(result['cases'])} {result['mode']} contract cases passed")
    except (ContractError, OSError, ValueError, KeyError) as exc:
        if isinstance(exc, ContractError):
            parser.exit(1, f"{exc}\n")
        parser.exit(1, f"Capture failed ({type(exc).__name__})\n")


if __name__ == "__main__":
    main()
