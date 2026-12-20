"""Prepare and verify a scrubbed PostgreSQL snapshot for an empty shadow D1."""

import argparse
import asyncio
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

import asyncpg

ROOT = Path(__file__).resolve().parents[1]
COLUMNS = {
    "agents": """id created_at updated_at protocol_version name description author
        well_known_uri url version provider documentation_url capabilities
        default_input_modes default_output_modes skills conformance icon_url
        supports_authenticated_extended_card task_conformance_category
        task_conformance_passed task_conformance_checked_at task_conformance_response_ms
        category category_secondary""".split(),
    "health_checks": "id agent_id checked_at status_code response_time_ms success source".split(),
}
VISIBLE = "a.hidden = false AND (a.review_status IS NULL OR a.review_status NOT IN ('pending','unscored','rejected'))"
JSON_FIELDS = {"provider", "capabilities", "default_input_modes", "default_output_modes", "skills"}
SENSITIVE = re.compile(
    r"(?i)(?:[\w.+-]+@[\w.-]+\.[a-z]{2,}|\b(?:\d{1,3}\.){3}\d{1,3}\b|\[[0-9a-f:]+\]|"
    r"https?://[^\s/]*@|https?://[^\s]*[?#]|\bBearer\s+|-----BEGIN |"
    r"(?:api[_-]?key|token|password|webhook|secret|authorization|cookie|email|ip_address)\b)"
)


def utc(value):
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def normalize(table, row, *, rejected=None):
    if set(row.keys()) != set(COLUMNS[table]):
        raise ValueError(f"{table}: unexpected columns")
    values = []
    for field in COLUMNS[table]:
        value = row[field]
        if isinstance(value, datetime):
            value = utc(value)
        elif isinstance(value, UUID):
            value = str(value)
        elif isinstance(value, bool):
            value = int(value)
        elif field in JSON_FIELDS and value is not None:
            value = canonical(json.loads(value))
        if table == "agents" and isinstance(value, str) and SENSITIVE.search(value):
            if rejected is None:
                raise ValueError(f"{table}.{field}: sensitive content requires review")
            rejected.append(field)
        if field == "source" and value not in {"worker", "admin", "chat"}:
            raise ValueError("Unexpected health source")
        values.append(value)
    return tuple(values)


def verify(db, manifest):
    db.row_factory = sqlite3.Row
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("Invalid foreign key")
    for table in ("agent_flags", "admin_actions", "rate_limit_counters"):
        if db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
            raise ValueError(f"Unexpected {table}")
    for table, fields in COLUMNS.items():
        # Require every non-exported field to have its schema default. This also
        # catches an import that added private fields to otherwise matching rows.
        for column in db.execute(f"PRAGMA table_info({table})"):
            if column["name"] in fields:
                continue
            default = column["dflt_value"] or "NULL"
            if db.execute(f'SELECT 1 FROM {table} WHERE "{column["name"]}" IS NOT {default} LIMIT 1').fetchone():
                raise ValueError(f"{table}: populated non-exported field")
        digest = hashlib.sha256()
        count = 0
        for row in db.execute(f"SELECT {','.join(fields)} FROM {table} ORDER BY id"):
            digest.update((canonical(normalize(table, row)) + "\n").encode())
            count += 1
        if {"count": count, "sha256": digest.hexdigest()} != manifest[table]:
            raise ValueError(f"{table}: checksum or count mismatch")


async def inspect_source(pg, watermark):
    """Count rejected listings in memory. Never emit their identifiers or contents."""
    rejected_ids = []
    rejected_fields = Counter()
    total = 0
    fields = ",".join(COLUMNS["agents"])
    async for row in pg.cursor(f"SELECT {fields} FROM agents a WHERE {VISIBLE} ORDER BY id"):
        total += 1
        reasons = []
        values = normalize("agents", row, rejected=reasons)
        if sum(len(v.encode()) * 2 for v in values if isinstance(v, str)) > 93_000:
            reasons.append("oversized_row")
        if reasons:
            rejected_ids.append(row["id"])
            rejected_fields.update(reasons)
    checks = await pg.fetchrow(f"""
        SELECT count(*) AS total,
            count(*) FILTER (WHERE h.agent_id = ANY($3::uuid[])) AS excluded
        FROM health_checks h JOIN agents a ON a.id=h.agent_id
        WHERE {VISIBLE} AND h.checked_at >= $1 AND h.checked_at <= $2
    """, watermark - timedelta(days=90), watermark, rejected_ids)
    report = {
        "watermark": utc(watermark),
        "visible_agents": total,
        "eligible_agents": total - len(rejected_ids),
        "quarantined_agents": len(rejected_ids),
        "rejected_by_field": dict(rejected_fields),
        "visible_checks_90d": checks["total"],
        "quarantined_checks_90d": checks["excluded"],
        "scope": "partial-public-shadow" if rejected_ids else "public-shadow",
        "cutover_ready": False,
    }
    return report, rejected_ids


async def preflight(pg):
    async with pg.transaction(isolation="repeatable_read", readonly=True):
        report, _ = await inspect_source(pg, await pg.fetchval("SELECT transaction_timestamp()"))
        return report


async def snapshot(pg, db, quarantine=False):
    for migration in sorted((ROOT / "migrations").glob("*.sql")):
        db.executescript(migration.read_text())
    async with pg.transaction(isolation="repeatable_read", readonly=True):
        watermark = await pg.fetchval("SELECT transaction_timestamp()")
        manifest, rejected_ids = await inspect_source(pg, watermark)
        if rejected_ids and not quarantine:
            raise ValueError("Source requires review. Run --preflight for aggregate counts.")

        for table, fields in COLUMNS.items():
            if table == "agents":
                source = f"agents a WHERE {VISIBLE} AND NOT (a.id = ANY($1::uuid[]))"
                alias, params = "a", (rejected_ids,)
            else:
                source = f"""health_checks h JOIN agents a ON a.id=h.agent_id
                    WHERE {VISIBLE} AND h.checked_at >= $1 AND h.checked_at <= $2
                    AND NOT (h.agent_id = ANY($3::uuid[]))"""
                alias, params = "h", (watermark - timedelta(days=90), watermark, rejected_ids)
            selection = ",".join(f"{alias}.{field}" for field in fields)
            sql = f"SELECT {selection} FROM {source} ORDER BY {alias}.id"
            insert = f"INSERT INTO {table} ({','.join(fields)}) VALUES ({','.join('?' for _ in fields)})"
            digest = hashlib.sha256()
            count = 0
            async for row in pg.cursor(sql, *params, prefetch=2000):
                values = normalize(table, row)
                digest.update((canonical(values) + "\n").encode())
                db.execute(insert, values)
                count += 1
            manifest[table] = {"count": count, "sha256": digest.hexdigest()}
    if not manifest["agents"]["count"]:
        raise ValueError("Empty source")
    if (manifest["agents"]["count"] != manifest["eligible_agents"] or
            manifest["health_checks"]["count"] != manifest["visible_checks_90d"] - manifest["quarantined_checks_90d"]):
        raise ValueError("Selected cohort counts changed")
    db.commit()
    verify(db, manifest)
    return manifest


def statements(db, table):
    fields = COLUMNS[table]
    prefix = f"INSERT INTO {table} ({','.join(fields)}) VALUES "
    # Text as hex avoids SQL, statement separators and Wrangler metacommands
    # embedded in untrusted listing text. Keep statements below D1's 100 KB.
    rows = []
    size = len(prefix)
    for row in db.execute(f"SELECT {','.join(fields)} FROM {table} ORDER BY id"):
        cells = []
        for value in row:
            if value is None:
                cells.append("NULL")
            elif isinstance(value, str):
                cells.append(f"CAST(X'{value.encode().hex()}' AS TEXT)")
            else:
                cells.append(str(value))
        line = "(" + ",".join(cells) + ")"
        if len(prefix) + len(line) > 95_000:
            raise ValueError(f"{table}: oversized row requires review")
        if size + len(line) > 95_000:
            yield prefix + ",".join(rows) + ";\n"
            rows, size = [], len(prefix)
        rows.append(line)
        size += len(line) + 1
    if rows:
        yield prefix + ",".join(rows) + ";\n"


async def prepare(pg, output, quarantine=False):
    if output.exists():
        raise FileExistsError("Choose a new output directory")
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        stage = Path(temp)
        db = sqlite3.connect(stage / "shadow.sqlite")
        try:
            db.execute("PRAGMA foreign_keys = ON")
            manifest = await snapshot(pg, db, quarantine)
            for index, table in enumerate(COLUMNS):
                file = None
                try:
                    for part, statement in enumerate(statements(db, table)):
                        if part % 100 == 0:
                            if file:
                                file.close()
                            file = (stage / f"{index}-{table}-{part // 100:05}.sql").open("x")
                        file.write(statement)
                finally:
                    if file:
                        file.close()
        finally:
            db.close()
        (stage / "manifest.json").write_text(canonical(manifest) + "\n")
        stage.rename(output)
    return manifest


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--preflight", action="store_true", help="Aggregate counts only, no files")
    action.add_argument("--output", type=Path, help="Create a new private local directory")
    parser.add_argument("--quarantine", action="store_true", help="Exclude flagged agents and their checks from a partial shadow")
    args = parser.parse_args()
    if args.quarantine and not args.output:
        parser.error("--quarantine requires --output")
    os.umask(0o077)
    pg = await asyncpg.connect(os.environ["REGISTRY_SOURCE_DSN"])
    try:
        if args.preflight:
            print(canonical(await preflight(pg)))
        else:
            print(canonical(await prepare(pg, args.output, args.quarantine)))
    finally:
        await pg.close()


if __name__ == "__main__":
    asyncio.run(main())
