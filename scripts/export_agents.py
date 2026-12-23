#!/usr/bin/env python3
"""Export every public agent's wellKnownURI from the registry API, one per line.

Usage (standard library only):

    python3 scripts/export_agents.py > agents.txt
    python3 scripts/export_agents.py --api http://127.0.0.1:8767/api

Pages with sort=created, the API's stable order, so a full walk neither repeats
nor skips agents the way the default ranked order can.
"""

import argparse
import json
import sys
from urllib.parse import urlencode
from urllib.request import Request, urlopen

DEFAULT_API_URL = "https://a2aregistry.org/api"
PAGE = 100  # the API's maximum page size
MAX_PAGES = 1000
USER_AGENT = "A2A-Registry-Export/1.0"  # the edge refuses urllib's default agent


def fetch_page(api_url: str, offset: int, timeout: float) -> dict:
    query = urlencode({"sort": "created", "limit": PAGE, "offset": offset})
    request = Request(f"{api_url.rstrip('/')}/agents?{query}", headers={"Accept": "application/json", "User-Agent": USER_AGENT})
    with urlopen(request, timeout=timeout) as response:
        data = json.load(response)
    if not isinstance(data, dict) or not isinstance(data.get("agents"), list):
        raise ValueError("unexpected registry response")
    return data


def export_agents(api_url: str, timeout: float = 30) -> list[str]:
    """Every wellKnownURI, in created order, without duplicates."""
    uris: list[str] = []
    seen: set[str] = set()
    offset = 0
    for _ in range(MAX_PAGES):
        data = fetch_page(api_url, offset, timeout)
        batch = data["agents"]
        for agent in batch:
            uri = agent.get("wellKnownURI") if isinstance(agent, dict) else None
            if isinstance(uri, str) and uri not in seen:
                seen.add(uri)
                uris.append(uri)
        offset += len(batch)
        if not batch or offset >= data.get("total", offset):
            return uris
    raise ValueError("registry did not finish paging")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--api", default=DEFAULT_API_URL, help=f"API base URL (default: {DEFAULT_API_URL})")
    parser.add_argument("--timeout", type=float, default=30, help="seconds per request (default: 30)")
    args = parser.parse_args()
    try:
        uris = export_agents(args.api, args.timeout)
    except (OSError, ValueError) as error:
        sys.exit(f"Export failed: {error}")
    print(f"# Exported {len(uris)} agents from {args.api}", file=sys.stderr)
    for uri in uris:
        print(uri)


if __name__ == "__main__":
    main()
