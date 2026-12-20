"""Rehearse reversing D1 changes into a temporary PostgreSQL schema. Always roll back."""

import argparse
import asyncio
import json
import os
import sqlite3
from pathlib import Path
from uuid import uuid4

import asyncpg

ROOT = Path(__file__).resolve().parents[2]
TABLES = ("agents", "agent_flags", "admin_actions")
JSON_COLUMNS = {
    "provider", "capabilities", "default_input_modes", "default_output_modes", "skills",
    "security_requirements", "security_schemes", "conformance_errors", "jev_signals",
}


def read_table(db, table):
    db.row_factory = sqlite3.Row
    result = {}
    for row in db.execute(f"SELECT * FROM {table} ORDER BY id"):
        record = dict(row)
        for key in JSON_COLUMNS.intersection(record):
            if record[key] is not None:
                record[key] = json.loads(record[key])
        result[record["id"]] = record
    return result


async def replay(pg, before, after):
    """Load a frozen baseline, replay the delta and compare typed rows in PostgreSQL."""
    report = {}
    for table in TABLES:
        baseline = read_table(before, table)
        current = read_table(after, table)
        if baseline.keys() - current.keys():
            raise ValueError(f"{table}: hard deletion needs manual reconciliation")
        columns = await pg.fetch("""
            SELECT column_name FROM information_schema.columns
            WHERE table_schema=current_schema() AND table_name=$1 ORDER BY ordinal_position
        """, table)
        fields = [row["column_name"] for row in columns]
        for db in (before, after):
            if {r["name"] for r in db.execute(f"PRAGMA table_info({table})")} != set(fields):
                raise ValueError(f"{table}: source and target schemas differ")

        insert = f"INSERT INTO {table} SELECT * FROM jsonb_populate_record(NULL::{table}, $1::jsonb)"
        await pg.executemany(insert, [(json.dumps(v),) for v in baseline.values()])
        new = [v for k, v in current.items() if k not in baseline]
        changed = [v for k, v in current.items() if k in baseline and baseline[k] != v]
        if changed and table != "agents":
            raise ValueError(f"{table}: append-only evidence changed")
        await pg.executemany(insert, [(json.dumps(v),) for v in new])
        if changed:
            assignments = ", ".join(f"{key}=src.{key}" for key in fields if key != "id")
            await pg.executemany(f"""
                UPDATE agents SET {assignments}
                FROM jsonb_populate_record(NULL::agents, $1::jsonb) src WHERE agents.id=src.id
            """, [(json.dumps(v),) for v in changed])

        # PostgreSQL's BEFORE UPDATE trigger owns the new updated_at timestamp.
        ignored = " - 'updated_at'" if table == "agents" else ""
        equal = await pg.fetchval(f"""
            SELECT count(*) FROM {table} actual
            JOIN jsonb_populate_recordset(NULL::{table}, $1::jsonb) expected USING (id)
            WHERE to_jsonb(actual){ignored} = to_jsonb(expected){ignored}
        """, json.dumps(list(current.values())))
        if equal != len(current):
            raise ValueError(f"{table}: typed replay mismatch")
        if table != "agents":
            # Never set a live sequence. Report the first safe ID for a later recovery.
            report[table] = {"inserted": len(new), "min_next_id": max(current, default=0) + 1}
        else:
            report[table] = {"inserted": len(new), "updated": len(changed)}
    return report


async def rehearse(pg, before, after):
    transaction = pg.transaction()
    await transaction.start()
    try:
        schema = "rehearsal_" + uuid4().hex
        await pg.execute(f"CREATE SCHEMA {schema}")
        await pg.execute(f"SET LOCAL search_path = {schema}, public")
        for path in sorted((ROOT / "backend/migrations/versions").glob("*.sql")):
            await pg.execute(path.read_text())
        return await replay(pg, before, after)
    finally:
        await transaction.rollback()


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("current", type=Path)
    args = parser.parse_args()
    pg = await asyncpg.connect(os.environ["TEST_DATABASE_URL"])
    try:
        before = sqlite3.connect(args.baseline.resolve().as_uri() + "?mode=ro", uri=True)
        after = sqlite3.connect(args.current.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            print(json.dumps(await rehearse(pg, before, after)))
        finally:
            before.close()
            after.close()
    finally:
        await pg.close()


if __name__ == "__main__":
    asyncio.run(main())
