"""Generate a read-only stdin exporter or verify and unpack its private gzip stream."""
import argparse
import gzip
import hashlib
import inspect
import json
import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

import full_transfer as full


# These two functions are shipped to the exporter with only the read-only helpers.
async def export(pg, database, schema, stream):
    async with pg.transaction(isolation="repeatable_read", readonly=True):
        await pg.execute(f"SET LOCAL search_path = {schema}, pg_catalog, pg_temp")
        await pg.execute("SET LOCAL lock_timeout = '2s'")
        if await pg.fetchval("SHOW transaction_read_only") != "on" or await pg.fetchval(
                "SHOW transaction_isolation") != "repeatable read":
            raise ValueError()
        target = dict(await pg.fetchrow("""
            SELECT current_database() AS database, current_schema() AS schema,
                   oid AS database_oid, inet_server_addr()::text AS server, inet_server_port() AS port
            FROM pg_database WHERE datname=current_database() AND NOT pg_is_in_recovery()
        """))
        if target["database"] != database or target["schema"] != schema:
            raise ValueError()
        baseline = {"watermark": normalize_value(await pg.fetchval("SELECT transaction_timestamp()"))}
        positions = await _sequences(pg, schema, TABLES[1:])
        for table in TABLES:
            target[table] = await pg.fetchval("SELECT $1::text::regclass::oid", f"{schema}.{table}")
            stream.write(encode_row({"table": table}))
            proof = hashlib.sha256()
            count = 0
            async for row in iter_rows(pg, table):
                data = encode_row(row)
                stream.write(data)
                proof.update(data)
                count += 1
            baseline[table] = {"count": count, "sha256": proof.hexdigest()}
        if not baseline["agents"]["count"] or positions != await _sequences(pg, schema, TABLES[1:]):
            raise ValueError()
    return {"version": 1, "target": target, "baseline": baseline, "sequences": positions}


async def pod(database, schema):
    if sys.stdout.isatty():
        raise ValueError()
    env = os.environ
    override = env.get("DATABASE_URL_OVERRIDE")
    params = {"dsn": override} if override else {
        "host": env["DB_HOST"], "port": int(env.get("DB_PORT", "5432")),
        "user": env["DB_USER"], "password": env["DB_PASSWORD"], "database": env["DB_NAME"],
    }
    pg = await asyncpg.connect(**params, server_settings={"default_transaction_read_only": "on"})
    with gzip.GzipFile(fileobj=sys.stdout.buffer, mode="wb", compresslevel=2, mtime=0) as stream:
        try:
            evidence = await export(pg, database, schema, stream)
        finally:
            await pg.close()
        # Missing trailer, including on transaction/connection failure, invalidates the archive.
        stream.write(encode_row(evidence))


def program(database, schema):
    import re
    from reverse_rehearsal import _sequences

    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema) or schema.startswith("pg_") or not database:
        raise ValueError("Invalid database or schema")
    return "\n".join([
        "import asyncio,asyncpg,gzip,hashlib,json,os,struct,sys",
        "from datetime import datetime,timezone",
        "from uuid import UUID",
        f"TABLES={full.TABLES!r}", f"COLUMNS={full.COLUMNS!r}", f"AS_TEXT={full.AS_TEXT!r}",
        *(inspect.getsource(fn) for fn in (full.normalize_value, full.encode_row, full.iter_rows,
                                          _sequences, export, pod)),
        "try:",
        f"    asyncio.run(pod({database!r}, {schema!r}))",
        "except BaseException:",
        "    sys.exit('Frozen export failed. Discard partial file.')",
    ])


def unpack(archive, output):
    if output.exists() or archive.stat().st_mode & 0o077:
        raise ValueError("Require a fresh destination and private archive")
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        stage = Path(temp) / "frozen"
        stage.mkdir(mode=0o700)
        with gzip.open(archive, "rb") as stream:
            line = stream.readline()
            for table in full.TABLES:
                if line != full.encode_row({"table": table}):
                    raise ValueError("Missing or out-of-order table")
                with gzip.open(stage / (table + ".jsonl.gz"), "wb", compresslevel=2) as rows:
                    line = stream.readline()
                    while line.startswith(b"["):
                        rows.write(line)
                        line = stream.readline()
            evidence = json.loads(line)
            if stream.read(1) or evidence["version"] != 1 or set(evidence["sequences"]) != set(full.TABLES[1:]):
                raise ValueError("Invalid archive trailer")
        baseline = evidence["baseline"]
        with closing(sqlite3.connect(stage / "registry.sqlite")) as db:
            db.execute("PRAGMA temp_store=MEMORY")
            full.load_streams(db, stage, baseline)
        for name, value in [("manifest", baseline), ("evidence", evidence)]:
            (stage / (name + ".json")).write_text(json.dumps(value, sort_keys=True))
        stage.rename(output)
    return hashlib.sha256(json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    source = modes.add_parser("program")
    source.add_argument("--database", required=True)
    source.add_argument("--schema", default="public")
    source.add_argument("--writers-fenced", action="store_true", required=True)
    local = modes.add_parser("unpack")
    local.add_argument("archive", type=Path)
    local.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.mode == "program":
        print(program(args.database, args.schema))
    else:
        try:
            print(json.dumps({"frozen": unpack(args.archive, args.output)}))
        except Exception:
            sys.exit("Invalid or incomplete private export. No output published.")
