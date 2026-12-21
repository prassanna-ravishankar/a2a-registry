"""Check the staged Astro pages against the public D1 projection, before upload."""

import json
import sys
from pathlib import Path

from site_parity import check_artifacts

if __name__ == "__main__":
    site, projection = map(Path, sys.argv[1:])
    data = json.loads(projection.read_text())
    rows = data["agents"]
    report = check_artifacts(site, {row["id"] for row in rows}, set(), data["generated_at"], rows, 0)
    print(json.dumps(report))
    if report["differences"]:
        raise SystemExit("Generated site differs from D1 projection")
