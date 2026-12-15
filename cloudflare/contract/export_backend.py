"""Export the Python registry's static API and classification contracts."""

import asyncio
import json
from pathlib import Path

from app.card_classifier import _questions
from app.categories import CATEGORIES
from app.main import ai_plugin, app, llms_txt
from app.smoke_test import CATEGORY_NOTES


def main():
    output = Path(__file__).resolve().parents[1] / "src" / "contracts"
    output.mkdir(exist_ok=True)
    fixture = json.loads((output.parents[1] / "contract" / "gke-stable.json").read_text())["cases"]
    mcp = {
        key: fixture[f"MCP {case}"]["body"][0]["result"]
        for key, case in (("initialize", "initialize"), ("tools", "tools/list"))
    }
    artifacts = {
        "mcp": mcp,
        "openapi": app.openapi(),
        "probe-notes": CATEGORY_NOTES,
        "discovery": {"plugin": asyncio.run(ai_plugin()), "llms": asyncio.run(llms_txt())},
        "categories": [vars(category) for category in CATEGORIES],
        "jev-questions": {
            name: question.model_dump(mode="json", exclude_none=True, by_alias=True)
            for name, question in _questions().items()
        },
    }
    for name, value in artifacts.items():
        (output / f"{name}.json").write_text(
            json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )


if __name__ == "__main__":
    main()
