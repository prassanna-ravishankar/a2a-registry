"""Guarded recovery of registrations, flags and moderation into frozen PostgreSQL.

Run only under a confirmed writer fence with REGISTRY_RECOVERY_DSN in the environment.
Common arguments: BASELINE --database NAME --schema public --evidence FILE --writers-fenced
1. freeze at cutover with a new evidence path and a full_transfer baseline directory.
2. check at rollback with --export FILE (four-table data-only Wrangler SQL) and
   --counts FILE (independent JSON object with one integer count per table).
   Review the report and retain its confirmation hash. This transaction rolls back.
3. apply with the same files plus --confirm HASH only after approval. Keep the
   fence until independent readback. On uncertain commit inspect before retrying.
Health history is verified on PostgreSQL but is not replayed from D1.
"""

import argparse
import asyncio
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from contextlib import ExitStack, closing
from pathlib import Path

import asyncpg

import full_transfer as full
import reverse_rehearsal as reverse


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def read_export(path, db, counts):
    """Allow only the four data tables. Require independent counts to catch a truncated dump."""
    require(set(counts) == set(full.TABLES) and all(type(n) is int and n >= 0 for n in counts.values()),
            "invalid counts")
    db.executescript((reverse.ROOT / "cloudflare/migrations/0001_registry.sql").read_text())

    def authorize(action, name, argument, database, trigger):
        allowed = (
            (action == sqlite3.SQLITE_INSERT and name in full.TABLES)
            or (action == sqlite3.SQLITE_FUNCTION and argument in {"json_valid", "char", "replace", "unhex"})
            or (action == sqlite3.SQLITE_PRAGMA and name == "defer_foreign_keys")
        )
        return sqlite3.SQLITE_OK if allowed else sqlite3.SQLITE_DENY

    proof = hashlib.sha256()
    db.execute("BEGIN")
    db.set_authorizer(authorize)
    try:
        statement = ""
        with path.open("rb") as stream:
            for line in stream:
                proof.update(line)
                statement += line.decode()
                if sqlite3.complete_statement(statement):
                    db.execute(statement)
                    statement = ""
        require(not statement.strip(), "incomplete readback")
    finally:
        db.set_authorizer(None)
    db.commit()
    for table in full.TABLES:
        count = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        require(count == counts[table], "readback count mismatch")
    require(not db.execute("PRAGMA foreign_key_check").fetchone(), "readback foreign key mismatch")
    return proof.hexdigest()


async def capture(pg, baseline, database, schema, lock):
    require(re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema) and not schema.startswith("pg_"),
            "invalid schema")
    await pg.execute(f"SET LOCAL search_path = {schema}, pg_catalog, pg_temp")
    await pg.execute("SET LOCAL lock_timeout = '2s'")
    target = dict(await pg.fetchrow("""
        SELECT current_database() AS database, current_schema() AS schema,
               oid AS database_oid, inet_server_addr()::text AS server, inet_server_port() AS port
        FROM pg_database WHERE datname=current_database()
    """))
    require(target["database"] == database and target["schema"] == schema, "wrong target")
    if lock:
        await pg.execute("LOCK TABLE agents,agent_flags,admin_actions,health_checks "
                         "IN SHARE ROW EXCLUSIVE MODE NOWAIT")
    serial = full.TABLES[1:]
    positions = await reverse._sequences(pg, schema, serial)
    if lock:
        for table in serial:
            await pg.execute(f"ALTER SEQUENCE {table}_id_seq NO CYCLE")
        positions = await reverse._sequences(pg, schema, serial)

    for table in full.TABLES:
        target[table] = await pg.fetchval("SELECT $1::text::regclass::oid", f"{schema}.{table}")
        proof = hashlib.sha256()
        count = 0
        async for row in full.iter_rows(pg, table):
            proof.update(full.encode_row(row))
            count += 1
        full.check_digest(baseline, table, count, proof)
    require(positions == await reverse._sequences(pg, schema, serial), "sequence changed")
    return {"version": 1, "target": target, "baseline": baseline,
            "sequences": {key: list(value) for key, value in positions.items()}}


async def recover(pg, args):
    require(args.writers_fenced and not pg.is_in_transaction(), "writer fence and fresh connection required")
    require(args.mode in {"freeze", "check", "apply"}, "invalid mode")
    require((args.mode == "apply") == bool(args.confirm), "confirmation required only for apply")
    with ExitStack() as stack:
        manifest = json.loads((args.baseline / "manifest.json").read_text())
        baseline = {k: manifest[k] for k in (*full.TABLES, "watermark")}
        require(baseline["watermark"] and baseline["agents"]["count"], "missing baseline")
        uri = (args.baseline / "registry.sqlite").resolve().as_uri() + "?mode=ro"
        before = stack.enter_context(closing(sqlite3.connect(uri, uri=True)))
        before.execute("BEGIN")
        full.verify(before, baseline)
        if args.mode == "freeze":
            require(not args.export and not args.counts, "freeze accepts baseline only")
            async with pg.transaction(isolation="repeatable_read", readonly=True):
                evidence = await capture(pg, baseline, args.database, args.schema, False)
            with args.evidence.open("x") as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(evidence, stream, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            return {"frozen": digest(evidence)}

        require(args.export and args.counts, "export and independent counts required")
        evidence = json.loads(args.evidence.read_text())
        require(evidence["baseline"] == baseline, "wrong baseline")
        counts = json.loads(args.counts.read_text())
        scratch = stack.enter_context(tempfile.TemporaryDirectory(dir=args.evidence.parent))
        after = stack.enter_context(closing(sqlite3.connect(Path(scratch) / "current.sqlite")))
        export_hash = read_export(args.export, after, counts)
        confirmation = digest({"freeze": evidence, "export": export_hash, "counts": counts})
        if args.mode == "apply":
            require(args.confirm == confirmation, "confirmation mismatch")
        tx = pg.transaction()
        await tx.start()
        try:
            actual = await capture(pg, baseline, args.database, args.schema, True)
            require(actual == evidence, "target or sequence drift")
            sequences = {t: tuple(actual["sequences"][t]) for t in reverse.TABLES[1:]}
            report = await reverse._apply(pg, before, after, sequences, args.schema)
        except BaseException:
            await tx.rollback()
            raise
        if args.mode == "check":
            await tx.rollback()
            return {"checked": report, "confirm": confirmation}
        await tx.commit()
        return {"committed": report}


async def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", choices=["freeze", "check", "apply"])
    parser.add_argument("baseline", type=Path)
    parser.add_argument("--writers-fenced", action="store_true", required=True)
    parser.add_argument("--database", required=True)
    parser.add_argument("--schema", required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--export", type=Path)
    parser.add_argument("--counts", type=Path)
    parser.add_argument("--confirm")
    args = parser.parse_args()
    os.umask(0o077)
    pg = await asyncpg.connect(os.environ["REGISTRY_RECOVERY_DSN"])
    try:
        print(json.dumps(await recover(pg, args)))
    finally:
        await pg.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        # Never echo database errors, DSNs or malformed private data.
        raise SystemExit(f"Recovery stopped ({type(exc).__name__}). Keep writers fenced and inspect state.") from None
