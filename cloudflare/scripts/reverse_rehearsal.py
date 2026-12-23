"""Rehearse reversing D1 changes into a temporary PostgreSQL schema. Always roll back."""

import argparse
import asyncio
import json
import os
import re
import sqlite3
from pathlib import Path
from uuid import uuid4

import asyncpg

from full_transfer import COLUMNS

ROOT = Path(__file__).resolve().parents[2]
TABLES = ("agents", "agent_flags", "admin_actions")
JSON_COLUMNS = {
    "provider", "capabilities", "default_input_modes", "default_output_modes", "skills",
    "security_requirements", "security_schemes", "conformance_errors", "jev_signals",
}


def read_table(db, table):
    db.row_factory = sqlite3.Row
    if {r["name"] for r in db.execute(f"PRAGMA table_info({table})")} != set(COLUMNS[table]):
        raise ValueError(f"{table}: source and target schemas differ")
    # Keep JSON columns as strings until PostgreSQL casts them. This preserves
    # large decimal values and distinguishes JSON null from SQL NULL.
    return {row["id"]: dict(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY id")}


async def schema_guard(pg):
    schema = await pg.fetchval("SELECT current_schema()")
    if not schema or not re.fullmatch(r"rehearsal_[0-9a-f]{32}", schema):
        raise ValueError("Expected disposable rehearsal schema")
    return schema


async def sequence_state(pg):
    """Capture at the simulated freeze, independently of the D1 row maxima."""
    return await _sequences(pg, await schema_guard(pg))


async def _sequences(pg, schema, tables=TABLES[1:]):
    state = {}
    for table in tables:
        seq = f"{schema}.{table}_id_seq"
        valid = await pg.fetchval("""
            SELECT seqincrement=1 AND NOT seqcycle AND seqcache=1
            FROM pg_sequence WHERE seqrelid=pg_get_serial_sequence($1,'id')::regclass
              AND seqrelid=$2::regclass
        """, f"{schema}.{table}", seq)
        if not valid:
            raise ValueError(f"{table}: unsupported sequence")
        state[table] = tuple(await pg.fetchrow(f"SELECT last_value,is_called FROM {seq}"))
    return state


async def typed_stage(pg, table, records):
    """Build a typed expected relation in bounded batches under the caller's transaction."""
    fields = [r["column_name"] for r in await pg.fetch("""
        SELECT column_name FROM information_schema.columns
        WHERE table_schema=current_schema() AND table_name=$1 ORDER BY ordinal_position
    """, table)]
    if set(fields) != set(COLUMNS[table]):
        raise ValueError(f"{table}: source and target schemas differ")
    expected = f"expected_{table}"
    if await pg.fetchval("SELECT to_regclass($1)", expected):
        raise ValueError("Unexpected staging table")
    await pg.execute(f"CREATE TEMP TABLE {expected} (LIKE {table}) ON COMMIT DROP")
    projection = ",".join(
        f"(item->>'{key}')::jsonb" if key in JSON_COLUMNS else f"src.{key}" for key in fields)
    sql = f"""
        INSERT INTO {expected}
        SELECT {projection} FROM jsonb_array_elements($1::jsonb) AS input(item)
        CROSS JOIN LATERAL jsonb_populate_record(NULL::{table}, item - $2::text[]) src
    """
    for offset in range(0, len(records), 50):
        await pg.execute(sql, json.dumps(records[offset:offset+50], allow_nan=False), list(JSON_COLUMNS))
    await pg.execute(f"ALTER TABLE {expected} ADD PRIMARY KEY(id)")
    return fields


async def verify_typed(pg, table, phase):
    different = await pg.fetchval(f"""
        SELECT EXISTS(SELECT FROM {table} t FULL JOIN expected_{table} e USING (id)
            WHERE t.id IS NULL OR e.id IS NULL OR ROW(t.*) IS DISTINCT FROM ROW(e.*))
    """)
    if different:
        raise ValueError(f"{table}: {phase} mismatch")


async def seed_baseline(pg, before):
    """Simulate a restored PostgreSQL baseline only in an empty scratch schema."""
    schema = await schema_guard(pg)
    async with pg.transaction():
        await pg.execute(f"SET LOCAL search_path = {schema}, pg_catalog, pg_temp")
        for table in TABLES:
            if await pg.fetchval(f"SELECT EXISTS(SELECT FROM {table})"):
                raise ValueError("Expected empty rehearsal tables")
            records = read_table(before, table)
            await typed_stage(pg, table, list(records.values()))
            await pg.execute(f"INSERT INTO {table} SELECT * FROM expected_{table}")
            await pg.execute(f"DROP TABLE expected_{table}")
            if table != "agents":
                first = max(records, default=0) + 1
                await pg.execute(f"ALTER SEQUENCE {table}_id_seq RESTART WITH {first}")
        return await sequence_state(pg)


async def apply_restored(pg, before, after, frozen_sequences):
    """Commit a guarded reverse delta to an existing disposable restore.

    This function only accepts disposable schemas. Under rehearse(), the
    outer transaction discards the schema, sequence restarts and all writes.
    """
    return await _apply(pg, before, after, frozen_sequences, await schema_guard(pg))


async def _apply(pg, before, after, frozen_sequences, schema):
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
        raise ValueError("Invalid schema")
    report = {}
    async with pg.transaction():
        await pg.execute(f"SET LOCAL search_path = {schema}, pg_catalog, pg_temp")
        await pg.execute("SET LOCAL lock_timeout = '2s'")
        await pg.execute("LOCK TABLE agents,agent_flags,admin_actions IN SHARE ROW EXCLUSIVE MODE NOWAIT")
        # Freeze direct nextval calls too. Supported sequences are already NO CYCLE.
        await _sequences(pg, schema)
        for table in TABLES[1:]:
            await pg.execute(f"ALTER SEQUENCE {table}_id_seq NO CYCLE")
        if await _sequences(pg, schema) != frozen_sequences:
            raise ValueError("Frozen sequence drift")

        baselines = {table: read_table(before, table) for table in TABLES}
        for table, baseline in baselines.items():
            await typed_stage(pg, table, list(baseline.values()))
            await verify_typed(pg, table, "frozen baseline")
            await pg.execute(f"DROP TABLE expected_{table}")

        for table, baseline in baselines.items():
            current = read_table(after, table)
            if baseline.keys() - current.keys():
                raise ValueError(f"{table}: hard deletion needs manual reconciliation")
            changed = [key for key, row in current.items() if key in baseline and baseline[key] != row]
            if changed and table != "agents":
                raise ValueError(f"{table}: append-only evidence changed")
            fields = await typed_stage(pg, table, list(current.values()))
            if changed:
                # The PostgreSQL trigger replaces updated_at only on changed agents.
                await pg.execute("""
                    UPDATE expected_agents SET updated_at=transaction_timestamp()
                    WHERE id::text=ANY($1::text[])
                """, changed)
                # PostgreSQL checks this UNIQUE constraint row by row. Free
                # moved URIs inside the transaction before assigning the final
                # ones, so swaps and cycles are independent of update order.
                await pg.execute("""
                    UPDATE agents a SET well_known_uri=$1::text || a.id::text
                    FROM expected_agents e
                    WHERE a.id=e.id AND a.well_known_uri IS DISTINCT FROM e.well_known_uri
                """, f"urn:registry-recovery:{uuid4().hex}:")
                assignments = ",".join(f"{key}=e.{key}" for key in fields if key != "id")
                await pg.execute(f"""
                    UPDATE agents a SET {assignments} FROM expected_agents e
                    WHERE a.id=e.id AND a.id::text=ANY($1::text[])
                """, changed)
            await pg.execute(f"""
                INSERT INTO {table} SELECT e.* FROM expected_{table} e
                WHERE NOT EXISTS(SELECT FROM {table} t WHERE t.id=e.id)
            """)
            report[table] = {"inserted": len(current) - len(baseline)}
            if table == "agents":
                report[table]["updated"] = len(changed)
            else:
                last, called = frozen_sequences[table]
                first = max(last + int(called), max(current, default=0) + 1)
                # Unlike setval(), ALTER SEQUENCE RESTART rolls back on failure.
                await pg.execute(f"ALTER SEQUENCE {table}_id_seq RESTART WITH {first}")
                report[table]["min_next_id"] = first

        await pg.execute("SET CONSTRAINTS ALL IMMEDIATE")
        for table in TABLES:
            await verify_typed(pg, table, "typed replay")
        final = await _sequences(pg, schema)
        if any(final[t] != (report[t]["min_next_id"], False) for t in TABLES[1:]):
            raise ValueError("Sequence replay mismatch")
    return report


async def rehearse(pg, before, after):
    transaction = pg.transaction()
    await transaction.start()
    try:
        schema = "rehearsal_" + uuid4().hex
        await pg.execute(f"CREATE SCHEMA {schema}")
        await pg.execute(f"SET LOCAL search_path = {schema}, public")
        for path in sorted((ROOT / "cloudflare/postgres-migrations").glob("*.sql")):
            await pg.execute(path.read_text())
        frozen = await seed_baseline(pg, before)
        return await apply_restored(pg, before, after, frozen)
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
            before.execute("BEGIN")
            after.execute("BEGIN")
            print(json.dumps(await rehearse(pg, before, after)))
        finally:
            before.close()
            after.close()
    finally:
        await pg.close()


if __name__ == "__main__":
    asyncio.run(main())
