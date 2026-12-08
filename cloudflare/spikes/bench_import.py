"""Measure a synthetic health_checks import using Wrangler's local D1."""

import argparse
import json
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter

WORKSPACE = Path(__file__).resolve().parents[1]
WRANGLER = WORKSPACE / "node_modules" / ".bin" / "wrangler"
AGENTS = 1336
START = datetime(2026, 9, 9, tzinfo=timezone.utc)
ROWS_PER_FILE = 50_000
ROWS_PER_STATEMENT = 400
HEALTH_INSERT = "INSERT INTO health_checks (id, agent_id, checked_at, status_code, response_time_ms, success, error_message) VALUES\n"


def run(state, *args, count=False):
    result = subprocess.run(
        [WRANGLER, "d1", *args, "--local", "--persist-to", state],
        cwd=WORKSPACE,
        text=True,
        capture_output=True,
    )
    if result.returncode:
        raise SystemExit(result.stderr or result.stdout)
    if count:
        return json.loads(result.stdout)[0]["results"][0]["row_count"]


def prepare_agents(path):
    prefix = """INSERT INTO agents (
    id, protocol_version, name, description, author, well_known_uri, url,
    version, capabilities, default_input_modes, default_output_modes, skills
    ) VALUES\n"""
    with path.open("w") as sql:
        for start in range(0, AGENTS, ROWS_PER_STATEMENT):
            values = []
            for index in range(start, min(start + ROWS_PER_STATEMENT, AGENTS)):
                agent = f"00000000-0000-4000-8000-{index:012}"
                url = f"https://agent-{index}.example"
                values.append(f"('{agent}', '0.3.0', 'Agent {index}', '', '', "
                              f"'{url}/card', '{url}', '1', '{{}}', '[]', '[]', '[]')")
            sql.write(prefix + ",\n".join(values) + ";\n")


def prepare_checks(path, start, end):
    with path.open("w") as sql:
        for batch in range(start, end, ROWS_PER_STATEMENT):
            values = []
            for index in range(batch, min(batch + ROWS_PER_STATEMENT, end)):
                agent = f"00000000-0000-4000-8000-{index % AGENTS:012}"
                timestamp = (START + timedelta(seconds=3 * index)).isoformat(timespec="microseconds")
                timestamp = timestamp.replace("+00:00", "Z")
                outcome = "200, 125, 1, NULL" if (index // AGENTS) % 10 else "503, 125, 0, 'Service unavailable'"
                values.append(f"({index + 1}, '{agent}', '{timestamp}', {outcome})")
            sql.write(HEALTH_INSERT + ",\n".join(values) + ";\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=2_600_000)
    args = parser.parse_args()
    if args.rows < 1:
        parser.error("--rows must be positive")

    with tempfile.TemporaryDirectory(prefix="registry-d1-benchmark-") as directory:
        state = Path(directory) / "state"
        file = Path(directory) / "batch.sql"
        run(state, "migrations", "apply", "DB")
        prepare_agents(file)
        run(state, "execute", "DB", "--file", file)
        elapsed = 0.0
        size = 0
        for start in range(0, args.rows, ROWS_PER_FILE):
            end = min(start + ROWS_PER_FILE, args.rows)
            prepare_checks(file, start, end)
            size += file.stat().st_size
            begin = perf_counter()
            run(state, "execute", "DB", "--file", file)
            elapsed += perf_counter() - begin
        count = run(state, "execute", "DB", "--json", "--command",
                    "SELECT count(*) AS row_count FROM health_checks", count=True)
        if count != args.rows:
            raise SystemExit(f"expected {args.rows:,} rows, imported {count:,}")
        print(f"Imported {count:,} rows ({size / 1e6:.1f} MB SQL) in "
              f"{elapsed:.1f}s ({count / elapsed:,.0f} rows/s), excluding SQL generation.")


if __name__ == "__main__":
    main()
