"""Private full registry transfer. The source stream uses only stdlib and a supplied asyncpg connection."""

import argparse
import gzip
import hashlib
import json
import math
import os
import sqlite3
import struct
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

COLUMNS = {
    "agents": tuple("""id created_at updated_at protocol_version name description author
        well_known_uri url version provider documentation_url capabilities default_input_modes
        default_output_modes skills hidden flag_count conformance icon_url
        supports_authenticated_extended_card security_requirements security_schemes
        conformance_errors maintainer_notes task_conformance_category task_conformance_passed
        task_conformance_checked_at task_conformance_response_ms jev_score jev_signals
        jev_model jev_card_sha256 jev_checked_at review_status review_approved_sha256
        review_revision category category_secondary category_confidence last_chat_success_at""".split()),
    "agent_flags": ("id", "agent_id", "flagged_at", "reason", "ip_address", "details"),
    "admin_actions": ("id", "agent_id", "action", "previous_status", "card_sha256", "created_at"),
    "health_checks": ("id", "agent_id", "checked_at", "status_code", "response_time_ms",
                      "success", "error_message", "source"),
}
TABLES = tuple(COLUMNS)
AS_TEXT = {
    "provider", "capabilities", "default_input_modes", "default_output_modes", "skills",
    "security_requirements", "security_schemes", "conformance_errors", "jev_signals", "ip_address",
}
REAL = {"jev_score", "category_confidence"}


def normalize_value(value):
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("Missing timezone")
        return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, float):
        return struct.unpack("!f", struct.pack("!f", value))[0]
    if isinstance(value, bool):
        return int(value)
    if value is None or isinstance(value, (str, int, float)):
        return value
    raise TypeError("Unexpected PostgreSQL column type")


def encode_row(row):
    return (json.dumps(row, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode()


async def iter_rows(pg, table):
    """The caller holds one read-only repeatable-read transaction across all four streams."""
    columns = COLUMNS[table]
    description = await pg.prepare(f"SELECT * FROM {table} LIMIT 0")
    if {a.name for a in description.get_attributes()} != set(columns):
        raise ValueError(f"{table}: PostgreSQL schema drift")
    projection = ", ".join(f"{key}::text AS {key}" if key in AS_TEXT else key for key in columns)
    if table == "agent_flags":
        projection = projection.replace("ip_address::text AS ip_address", """
            CASE WHEN masklen(ip_address) = CASE family(ip_address) WHEN 4 THEN 32 ELSE 128 END
                 THEN host(ip_address) ELSE ip_address::text END AS ip_address""")
    query = f"SELECT {projection} FROM {table} ORDER BY id"
    async for record in pg.cursor(query, prefetch=2000):
        yield tuple(map(normalize_value, record))


STATEMENT_LIMIT = 95_000
CHUNK_LIMIT = 8_000_000


def verify_row(table, row):
    fields = COLUMNS[table]
    if len(row) != len(fields):
        raise ValueError(f"{table}: wrong column count")
    result = list(row)
    if table == "agents":
        for key in REAL:
            index = fields.index(key)
            if result[index] is not None:
                result[index] = normalize_value(float(result[index]))
    return tuple(result)


def verify(db, manifest):
    """Read back ordered rows from a local SQLite copy of the destination."""
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("Invalid foreign keys")
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='_registry_load_parts'").fetchone():
        raise ValueError("Incomplete large row import")
    for table, columns in COLUMNS.items():
        fields = tuple(row[1] for row in db.execute(f"PRAGMA table_info({table})"))
        if set(fields) != set(columns):
            raise ValueError(f"{table}: D1 schema drift")
        digest = hashlib.sha256()
        count = 0
        for row in db.execute(f"SELECT {','.join(columns)} FROM {table} ORDER BY id"):
            digest.update(encode_row(verify_row(table, row)))
            count += 1
        check_digest(manifest, table, count, digest)


def check_digest(manifest, table, count, digest):
    proof = manifest[table]
    if count != proof["count"] or digest.hexdigest() != proof["sha256"]:
        raise ValueError(f"{table}: digest or row count mismatch")


def load_streams(db, directory, manifest):
    migrations = sorted((Path(__file__).resolve().parents[1] / "migrations").glob("*.sql"))
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript(migrations[0].read_text())
    for table, fields in COLUMNS.items():
        digest = hashlib.sha256()
        count = 0
        insert = f"INSERT INTO {table} ({','.join(fields)}) VALUES ({','.join('?' for _ in fields)})"
        with gzip.open(directory / (table + ".jsonl.gz"), "rb") as stream:
            for line in stream:
                row = json.loads(line)
                if not isinstance(row, list) or len(row) != len(fields):
                    raise ValueError(f"{table}: invalid record at line {count+1}")
                digest.update(line)
                db.execute(insert, row)
                count += 1
        check_digest(manifest, table, count, digest)
    db.commit()
    # Build aggregates once from the imported history instead of firing millions
    # of incremental triggers during the local validation pass.
    for migration in migrations[1:]:
        db.executescript(migration.read_text())
    verify(db, manifest)


def literal(value):
    if value is None:
        return "NULL"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Non-finite REAL")
        return repr(value)
    if value.isascii() and value.isprintable() and "'" not in value and ";" not in value and "\\" not in value:
        return "'" + value + "'"
    return "CAST(X'" + value.encode().hex() + "' AS TEXT)"


def staged_insert(prefix, row):
    # Work within both D1 limits. No partially constructed JSON is ever
    # assigned to a destination column guarded by json_valid().
    if sum(len(v.encode()) if isinstance(v, str) else 8 for v in row) > 1_999_000:
        raise ValueError("Row exceeds the safe D1 row-size budget")
    sql = ["CREATE TABLE _registry_load_parts (field INTEGER, part INTEGER, data TEXT, PRIMARY KEY(field,part));\n"]
    cells = []
    for field, value in enumerate(row):
        if not isinstance(value, str) or len(literal(value)) < 1000:
            cells.append(literal(value))
            continue
        for part, offset in enumerate(range(0, len(value), 10_000)):
            data = literal(value[offset:offset + 10_000])
            sql.append(f"INSERT INTO _registry_load_parts VALUES ({field},{part},{data});\n")
        cells.append(f"(SELECT group_concat(data,'') FROM (SELECT data FROM _registry_load_parts WHERE field={field} ORDER BY part))")
    sql.append(prefix + "(" + ",".join(cells) + ");\n")
    sql.append("DROP TABLE _registry_load_parts;\n")
    if any(len(statement) > STATEMENT_LIMIT for statement in sql):
        raise ValueError("Staged statement too large")
    return "".join(sql)


def statements(db, table):
    fields = ",".join(COLUMNS[table])
    prefix = f"INSERT INTO {table} ({fields}) VALUES "
    size = len(prefix) + 2
    batch = []
    for row in db.execute(f"SELECT {fields} FROM {table} ORDER BY id"):
        line = "(" + ",".join(map(literal, row)) + ")"
        if size + len(line) + 1 > STATEMENT_LIMIT and batch:
            yield prefix + ",".join(batch) + ";\n"
            batch = []
            size = len(prefix) + 2
        if size + len(line) + 1 > STATEMENT_LIMIT:
            yield staged_insert(prefix, row)
        else:
            batch.append(line)
            size += len(line) + 1
    if batch:
        yield prefix + ",".join(batch) + ";\n"


def write_chunks(db, directory):
    chunks = []
    for number, table in enumerate(TABLES):
        buf = bytearray()
        for statement in statements(db, table):
            encoded = statement.encode("ascii")
            if len(encoded) > CHUNK_LIMIT:
                raise ValueError("Oversized statement group")
            if buf and len(buf) + len(encoded) > CHUNK_LIMIT:
                chunks.append(save_chunk(directory, number, table, len(chunks), buf))
                buf.clear()
            buf.extend(encoded)
        if buf:
            chunks.append(save_chunk(directory, number, table, len(chunks), buf))
    return chunks


def save_chunk(directory, number, table, index, buf):
    path = directory / f"{number}-{table}-{index:05}.sql"
    path.write_bytes(buf)
    return {"file": path.name, "bytes": len(buf), "sha256": hashlib.sha256(buf).hexdigest()}


def consume(input_dir, output_dir):
    source, output = Path(input_dir), Path(output_dir)
    if output.exists():
        raise FileExistsError("Choose a fresh output directory")
    manifest = json.loads((source / "manifest.json").read_text())
    if not manifest["agents"]["count"] or not manifest["watermark"]:
        raise ValueError("Missing watermark or agents")
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        stage = Path(temp)
        db = sqlite3.connect(stage / "registry.sqlite")
        try:
            load_streams(db, source, manifest)
            manifest["chunks"] = write_chunks(db, stage)
        finally:
            db.close()
        (stage / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        stage.rename(output)
    return manifest


def verify_export(path, manifest, directory=None):
    """Check a four-table, data-only D1 export in a private scratch DB."""
    def authorize(action, name, argument, database, trigger):
        if action == sqlite3.SQLITE_INSERT and name in TABLES:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION and argument in {"replace", "char", "unhex", "json_valid"}:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_PRAGMA and name == "defer_foreign_keys":
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    with tempfile.TemporaryDirectory(dir=directory) as scratch:
        db = sqlite3.connect(Path(scratch) / "readback.sqlite")
        try:
            migration = Path(__file__).resolve().parents[1] / "migrations/0001_registry.sql"
            db.executescript(migration.read_text())
            db.execute("BEGIN")
            db.set_authorizer(authorize)
            statement = ""
            with Path(path).open(encoding="utf-8", newline="") as stream:
                for line in stream:
                    statement += line
                    if sqlite3.complete_statement(statement):
                        db.execute(statement)
                        statement = ""
            if statement.strip():
                raise ValueError("Incomplete SQL readback")
            db.set_authorizer(None)
            db.commit()
            verify(db, manifest)
        finally:
            db.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_dir", type=Path)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--output", type=Path)
    action.add_argument("--verify", type=Path, help="Check a local SQLite readback")
    action.add_argument("--verify-export", type=Path, help="Check a local data-only D1 SQL export")
    args = parser.parse_args()
    os.umask(0o077)
    if args.output:
        manifest = consume(args.input_dir, args.output)
        print(f"Prepared {len(manifest['chunks'])} chunks")
    else:
        manifest = json.loads((args.input_dir / "manifest.json").read_text())
        if args.verify_export:
            verify_export(args.verify_export, manifest, args.input_dir.parent)
            print("All four counts and row digests match")
            return
        db = sqlite3.connect(args.verify.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            verify(db, manifest)
        finally:
            db.close()
        print("All four counts and row digests match")


if __name__ == "__main__":
    main()
