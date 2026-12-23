"""The production Jev contract, read from the registry Worker.

The Worker scores cards with cloudflare/src/contracts/jev-questions.json and
categorises them with categories.json; cloudflare/src/moderation.ts owns the
model pin, the threshold and the card windows. This module reads those same
contracts and mirrors the windowing, so the evaluation tools score exactly what
production asks Jev.
"""

import json
import os
from pathlib import Path
from typing import Any, Iterator

CONTRACTS = Path(__file__).resolve().parents[2] / "cloudflare" / "src" / "contracts"
QUESTIONS: dict[str, dict] = json.loads((CONTRACTS / "jev-questions.json").read_text())

# Mirrors cloudflare/src/moderation.ts.
MODEL = "jev-1.13.0"
THRESHOLD = 0.45
WINDOW_CHARS = 3000
OVERLAP_CHARS = 200
MAX_PATH_CHARS = 1000
MAX_WINDOWS = 60

API_KEY = os.environ.get("JEV_API_KEY", "")


class CardTooLargeError(Exception):
    """Production holds this card unscored instead of classifying it."""


def moderation_config() -> dict:
    """The production abuse questions as an evaluation config."""
    return {
        name: {"instructions": q["instructions"], "criteria": q["criteria"]}
        for name, q in QUESTIONS.items()
        if q["type"] == "noul"
    }


def category_variant() -> dict:
    """The production category question as an evaluation variant."""
    question = QUESTIONS["category"]
    return {"instructions": question["instructions"], "criteria": question["criteria"]}


def _strings(value: Any, path: str = "$") -> Iterator[tuple[str, str]]:
    # Property names are attacker-controlled too, so each is scored as text.
    if isinstance(value, list):
        for index, child in enumerate(value):
            yield from _strings(child, f"{path}[{index}]")
    elif isinstance(value, dict):
        for key, child in value.items():
            yield f"{path} property name", str(key)
            yield from _strings(child, f"{path}.{key}")
    elif isinstance(value, str) and value.strip():
        yield path, value


def card_windows(document: Any) -> list[str]:
    """Unique `path: text` lines packed into overlapping windows, as the Worker does."""
    parts: list[str] = []
    seen: set[str] = set()
    pending = ""

    def push(piece: str) -> None:
        nonlocal pending
        if pending and len(pending) + len(piece) + 1 > WINDOW_CHARS:
            parts.append(pending)
            pending = ""
        if len(parts) >= MAX_WINDOWS:
            raise CardTooLargeError("card too large to classify")
        pending += piece + "\n"

    for path, text in _strings(document):
        if text in seen:
            continue
        seen.add(text)
        if len(path) > MAX_PATH_CHARS:
            raise CardTooLargeError("card field path too long to classify")
        line = f"{path}: {text}"
        if len(line) <= WINDOW_CHARS:
            push(line)
            continue
        step = WINDOW_CHARS - OVERLAP_CHARS - len(path) - 40
        for start in range(0, len(text), step):
            push(f"{path} (from char {start}): {text[start:start + step + OVERLAP_CHARS]}")
    if pending:
        parts.append(pending)
    return parts
