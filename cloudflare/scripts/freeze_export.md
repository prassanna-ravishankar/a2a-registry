# Capture a frozen registry

Fence and drain all source writers first, including API, moderation, background workers and scheduled jobs. Keep them fenced through the migration. A repeatable-read transaction alone cannot detect later updates. Use the same PostgreSQL primary endpoint for recovery, because evidence includes the server address, object IDs and sequence positions.

`freeze_export.py program` prints a self-contained exporter that needs only Python and asyncpg. Run it with the repository's tooling environment (`uv run --locked` from the root), or pipe it to any interpreter that has asyncpg and a route to the source database. The exporter reads the connection from `DATABASE_URL_OVERRIDE`, or from `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER` and `DB_PASSWORD`. Set them in the exporter's environment only; never pass credentials as arguments.

From `cloudflare/scripts`, set PRIVATE to an existing protected local directory outside the checkout, WARM to the verified pre-load directory and SOURCE_DB to the independently confirmed source database name. Do not allocate a TTY, merge stderr into stdout or send this archive to CI.

```bash
set -euo pipefail
umask 077
registry_python() { uv run --locked --project ../.. python "$@"; }
run=$(mktemp -d "${PRIVATE:?}/freeze.XXXXXXXX")
registry_python freeze_export.py program --database "$SOURCE_DB" --schema public --writers-fenced |
  registry_python -B - > "$run/source.gz"
registry_python freeze_export.py unpack "$run/source.gz" "$run/frozen"
registry_python final_delta.py "$WARM" "$run/frozen" "$run/delta"
```

A failed pipeline invalidates the run. Start over with a fresh directory. Unpack checks gzip integrity, ordered row counts, source hashes and SQLite readback. The printed freeze hash identifies the private evidence. Keep the four compressed table files, manifest, SQLite baseline and evidence together. For a subsequent `reverse_recovery.py check`, use `"$run/frozen"` as the baseline and `--evidence "$run/frozen/evidence.json"`. The delta directory contains SQL for separate review and import. These commands do not modify either service.
