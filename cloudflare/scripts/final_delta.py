"""Reconcile a verified private warm load with a later, frozen full snapshot."""

import argparse
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime
from pathlib import Path

import full_transfer as full


def index_changes(db):
    summary = {}
    for table, fields in full.COLUMNS.items():
        # Keep only changed keys in memory. Compare nullable fields explicitly,
        # including edits that did not advance an agent timestamp.
        diff = " OR ".join(f"b.{col} IS NOT f.{col}" for col in fields[1:])
        db.executescript(f"""
            CREATE TEMP TABLE delta_{table}(id PRIMARY KEY, op TEXT) WITHOUT ROWID;
            INSERT INTO delta_{table}
              SELECT b.id, CASE WHEN f.id IS NULL THEN 'removed' ELSE 'changed' END
              FROM warm.{table} b LEFT JOIN frozen.{table} f ON b.id=f.id
              WHERE f.id IS NULL OR {diff};
            INSERT INTO delta_{table}
              SELECT f.id,'added' FROM frozen.{table} f
              LEFT JOIN warm.{table} b ON b.id=f.id WHERE b.id IS NULL;
            CREATE TEMP VIEW {table} AS
              SELECT f.* FROM delta_{table} d JOIN frozen.{table} f ON f.id=d.id;
        """)
        counts = dict(added=0, changed=0, removed=0)
        counts.update(db.execute(f"SELECT op,count(*) FROM delta_{table} GROUP BY op"))
        summary[table] = counts
    return summary


def operations(db, summary):
    # Remove changed children too, before a former parent can cascade.
    for table in reversed(full.TABLES):
        condition = "op='removed'" if table == "agents" else "op!='added'"
        cursor = db.execute(f"SELECT id FROM delta_{table} WHERE {condition} ORDER BY id")
        while keys := cursor.fetchmany(500):
            ids = ",".join(full.literal(key[0]) for key in keys)
            yield f"DELETE FROM {table} WHERE id IN ({ids});\n"

    if summary["agents"]["changed"] or summary["agents"]["added"]:
        # Same length as "agents" to preserve the statement budget, including
        # multipart inserts. Stage all changed agents before swapping unique URIs.
        yield "CREATE TABLE _stage AS SELECT * FROM agents WHERE 0;\n"
        for sql in full.statements(db, "agents"):
            yield sql.replace("INSERT INTO agents (", "INSERT INTO _stage (", 1)
        fields = ",".join(full.COLUMNS["agents"])
        updates = ",".join(f"{key}=excluded.{key}" for key in full.COLUMNS["agents"][1:])
        # An intermediate timestamp prevents agents_set_updated_at from
        # rewriting the source timestamp when the old and new values match.
        yield (
            "UPDATE agents SET well_known_uri='urn:registry-delta:'||id,updated_at='pending' "
            "WHERE id IN (SELECT id FROM _stage);\n"
            f"INSERT INTO agents ({fields}) SELECT {fields} FROM _stage WHERE true "
            f"ON CONFLICT(id) DO UPDATE SET {updates};\n"
            "DROP TABLE _stage;\n"
        )
    for table in full.TABLES[1:]:
        yield from full.statements(db, table)


def write_chunks(db, summary, stage):
    chunks = []
    buf = bytearray()
    for sql in operations(db, summary):
        if len(sql) > full.CHUNK_LIMIT or any(len(line) > full.STATEMENT_LIMIT for line in sql.splitlines(True)):
            raise ValueError("Delta exceeds D1 SQL budget")
        if buf and len(buf) + len(sql) > full.CHUNK_LIMIT:
            chunks.append(full.save_chunk(stage, 0, "delta", len(chunks), buf))
            buf.clear()
        buf.extend(sql.encode("ascii"))
    if buf:
        chunks.append(full.save_chunk(stage, 0, "delta", len(chunks), buf))
    return chunks


def readonly(path):
    return path.resolve().as_uri() + "?mode=ro"


def prepare(baseline, frozen, output):
    baseline, frozen, output = map(Path, (baseline, frozen, output))
    if output.exists():
        raise FileExistsError("Choose a fresh output directory")
    before, after = [json.loads((d / "manifest.json").read_text()) for d in (baseline, frozen)]
    times = [datetime.fromisoformat(m["watermark"].replace("Z", "+00:00")) for m in (before, after)]
    if not all(t.tzinfo for t in times) or times[0] >= times[1]:
        raise ValueError("Expected later frozen watermark")
    if not all(m["agents"]["count"] for m in (before, after)):
        raise ValueError("Missing agents")

    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        scratch = Path(temp)
        stage = scratch / "output"
        stage.mkdir(mode=0o700)
        warm = baseline / "registry.sqlite"
        target = frozen / "registry.sqlite"
        if target.exists():
            with closing(sqlite3.connect(readonly(target), uri=True)) as db:
                full.verify(db, after)
        else:
            target = scratch / "frozen.sqlite"
            with closing(sqlite3.connect(target)) as db:
                full.load_streams(db, frozen, after)
        with closing(sqlite3.connect(":memory:", uri=True)) as db:
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("ATTACH DATABASE ? AS warm", (readonly(warm),))
            db.execute("ATTACH DATABASE ? AS frozen", (readonly(target),))
            after["baseline"] = {key: before[key] for key in (*full.TABLES, "watermark")}
            after["changes"] = index_changes(db)
            after["chunks"] = write_chunks(db, after["changes"], stage)

        # Prove the exact SQL against a disposable copy with migrations and
        # foreign keys active. Neither input database is modified.
        with closing(sqlite3.connect(scratch / "replay.sqlite")) as replay:
            with closing(sqlite3.connect(readonly(warm), uri=True)) as db:
                db.backup(replay)
            replay.execute("PRAGMA foreign_keys=ON")
            full.verify(replay, before)
            for chunk in after["chunks"]:
                replay.executescript((stage / chunk["file"]).read_text())
            full.verify(replay, after)
        (stage / "manifest.json").write_text(json.dumps(after, indent=2) + "\n")
        stage.rename(output)
    return after


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("baseline", "frozen", "output"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    result = prepare(args.baseline, args.frozen, args.output)
    print(json.dumps(result["changes"]))
    print(f"Verified {len(result['chunks'])} delta chunks locally")
