# Capture a frozen registry

Fence and drain all source writers first, including API, moderation, background workers and scheduled jobs. Keep them fenced through the migration. A repeatable-read transaction alone cannot detect later updates. Use the same PostgreSQL primary endpoint for recovery, because evidence includes the server address, object IDs and sequence positions.

Run from `cloudflare/scripts` with the backend Python environment (asyncpg installed). Set PY to that interpreter, PRIVATE to an existing protected local directory outside the checkout, WARM to the verified pre-load directory, and SOURCE_DB, CONTEXT, NAMESPACE, POD and CONTAINER to independently confirmed source identifiers. Choose the backend container with the DB_* settings. The command uses the container's existing Python and environment. Do not allocate a TTY, merge stderr into stdout or send this archive to CI.

```bash
set -euo pipefail
umask 077
run=$(mktemp -d "${PRIVATE:?}/freeze.XXXXXXXX")
"$PY" freeze_export.py program --database "$SOURCE_DB" --schema public --writers-fenced |
  kubectl --context "$CONTEXT" -n "$NAMESPACE" exec -i "$POD" -c "$CONTAINER" -- \
    /app/.venv/bin/python -B - > "$run/source.gz"
"$PY" freeze_export.py unpack "$run/source.gz" "$run/frozen"
"$PY" final_delta.py "$WARM" "$run/frozen" "$run/delta"
```

A failed pipeline invalidates the run. Start over with a fresh directory. Unpack checks gzip integrity, ordered row counts, source hashes and SQLite readback. The printed freeze hash identifies the private evidence. Keep the four compressed table files, manifest, SQLite baseline and evidence together. For a subsequent `reverse_recovery.py check`, use `"$run/frozen"` as the baseline and `--evidence "$run/frozen/evidence.json"`. The delta directory contains SQL for separate review and import. These commands do not modify either service.
