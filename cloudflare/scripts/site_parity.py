"""Audit a frozen Astro release against a verified transfer and local Worker.

Use --origin for a loopback Worker, or --pages for a local JSON array of
/api/agents?sort=created&limit=100&offset=N responses in offset order.
Exit 0 for parity, 1 for differences, 2 for incomplete or invalid evidence.
"""

import argparse
import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path
from uuid import UUID
from xml.etree import ElementTree

import full_transfer
from public_parity import Endpoint, LIMIT, require

SITE = "https://a2aregistry.org"
NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
# Rolling health changes as samples age out even on an immutable database.
ROLLING = {"uptime_percentage", "avg_response_time_ms", "last_health_check", "is_healthy", "status_notes"}
# Keep aligned with rawCard in website/src/pages/agents/[slug].astro.
OMITTED = ROLLING | {"task_conformance", "created_at", "updated_at", "hidden", "flag_count",
                     "maintainer_notes", "transport"}


def identifier(value):
    require(str(UUID(value)) == value)
    return value


def listing_path(key):
    return SITE + "/agents/" + key


def same(left, right, skip):
    def stable(obj):
        return json.dumps({k: v for k, v in obj.items() if k not in skip}, sort_keys=True, allow_nan=False)
    return stable(left) == stable(right)


def visibility(directory):
    manifest = json.loads((directory / "manifest.json").read_text())
    uri = (directory / "registry.sqlite").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("BEGIN")
        full_transfer.verify(db, manifest)
        public, withheld = set(), set()
        for key, hidden, review in db.execute("SELECT id,hidden,review_status FROM agents"):
            visible = hidden == 0 and review in (None, "flagged", "approved")
            (public if visible else withheld).add(identifier(key))
    require(public and manifest["watermark"])
    return public, withheld, manifest["watermark"]


def api_rows(origin, pages):
    endpoint = Endpoint(origin, 5) if origin else None
    data = json.loads(pages.read_text()) if pages else None
    require(endpoint or isinstance(data, list))
    rows = []
    total = None
    index = 0
    while total is None or index * LIMIT < total:
        offset = index * LIMIT
        if endpoint:
            _, page = endpoint.request(f"/api/agents?sort=created&limit={LIMIT}&offset={offset}")
        else:
            page = data[index]
        require(page["sort"] == "created" and page["limit"] == LIMIT and page["offset"] == offset)
        require(type(page["total"]) is int and page["total"] >= 0 and total in (None, page["total"]))
        total = page["total"]
        require(isinstance(page["agents"], list) and len(page["agents"]) == min(LIMIT, total - offset))
        rows.extend(page["agents"])
        index += 1
    require(endpoint or len(data) == index)
    return rows, index


def sitemap_ids(site):
    def locations(path, root, entry):
        tree = ElementTree.parse(path).getroot()
        require(tree.tag == NS + root)
        for node in tree:
            loc = node.findall(NS + "loc")
            require(node.tag == NS + entry and len(loc) == 1 and loc[0].text)
            yield loc[0].text

    index = site / "sitemap-index.xml"
    shards = []
    for url in locations(index, "sitemapindex", "sitemap"):
        require(url.startswith(SITE + "/"))
        name = url[len(SITE) + 1:]
        require(re.fullmatch(r"sitemap-\d+\.xml", name))
        shards.append(site / name)
    require(shards and len(set(shards)) == len(shards))
    require(set(site.glob("sitemap*.xml")) == {index, *shards})
    for shard in shards:
        for url in locations(shard, "urlset", "url"):
            require(url.startswith(SITE + "/"))
            if url.startswith(SITE + "/agents/"):
                key = identifier(url[len(SITE + "/agents/"):].removesuffix("/"))
                yield key


class AgentPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.canonicals = []
        self.cards = []
        self.disclosure = False
        self.code = False

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "link" and values.get("rel") == "canonical":
            self.canonicals.append(values["href"].removesuffix("/"))
        if tag == "details":
            self.disclosure = "json-disclosure" in (values.get("class") or "").split()
        if self.disclosure and tag == "code":
            self.code = True
            self.cards.append("")

    def handle_endtag(self, tag):
        if tag == "code":
            self.code = False
        if tag == "details":
            self.disclosure = False

    def handle_data(self, data):
        if self.code:
            self.cards[-1] += data


def check(site, directory, origin=None, pages=None):
    expected, withheld, watermark = visibility(directory)
    rows, page_count = api_rows(origin, pages)
    return check_artifacts(site, expected, withheld, watermark, rows, page_count)


def check_artifacts(site, expected, withheld, watermark, rows, page_count):
    require(site.is_dir() and not any(path.is_symlink() for path in site.rglob("*")))
    snapshot = json.loads((site / "registry-snapshot.json").read_text())
    counts = {"expected": len(expected), "withheld": len(withheld), "api_pages": page_count}
    errors = Counter()

    def compare(label, ids):
        found = set(ids)
        counts[label] = len(ids)
        errors[label + ".duplicates"] = len(ids) - len(found)
        errors[label + ".missing"] = len(expected - found)
        errors[label + ".withheld"] = len(found & withheld)
        errors[label + ".stale"] = len(found - expected - withheld)

    def listings(label, agents):
        require(isinstance(agents, list))
        compare(label, [identifier(row["id"]) for row in agents])
        for row in agents:
            if row.get("hidden") is not False or row.get("review_status") not in (None, "flagged", "approved"):
                errors[label + ".hidden"] += 1
        return {row["id"]: row for row in agents}

    api = listings("api", rows)
    static = listings("snapshot", snapshot["agents"])
    if snapshot["generated_at"] != watermark:
        errors["snapshot.watermark"] += 1
    if snapshot["total"] != len(snapshot["agents"]):
        errors["snapshot.total"] += 1
    for key in static.keys() & api.keys():
        if not same(static[key], api[key], ROLLING):
            errors["snapshot.changed"] += 1

    compare("sitemap", list(sitemap_ids(site)))
    files = []
    for path in (site / "agents").rglob("*"):
        if not path.is_file():
            continue
        key = identifier(path.parent.name)
        require(path == site / "agents" / key / "index.html")
        files.append(key)
        page = AgentPage()
        page.feed(path.read_text())
        page.close()
        if page.canonicals != [listing_path(key)]:
            errors["pages.canonical"] += 1
        if len(page.cards) != 1:
            errors["pages.card"] += 1
            continue
        card = json.loads(page.cards[0])
        if key not in api or card.keys() & OMITTED or not same(card, api[key], OMITTED):
            errors["pages.changed"] += 1
    compare("pages", files)
    return {"counts": counts, "differences": dict(+errors)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("site", type=Path)
    parser.add_argument("--private-dir", required=True, type=Path)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--origin")
    source.add_argument("--pages", type=Path)
    args = parser.parse_args(argv)
    try:
        report = check(args.site, args.private_dir, args.origin, args.pages)
    except Exception as error:
        # File paths, database errors and third-party fields are private.
        print(json.dumps({"incomplete": type(error).__name__}))
        return 2
    print(json.dumps(report, sort_keys=True))
    return int(bool(report["differences"]))


if __name__ == "__main__":
    raise SystemExit(main())
