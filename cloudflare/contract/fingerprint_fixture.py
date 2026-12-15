"""Print the reference fingerprint from the Python moderation implementation."""

import json
import sys
from pathlib import Path

from app.agent_card import agent_create_from_card
from app.card_classifier import card_record, card_sha256, review_document
from app.validators import _normalise_fields

fixture_name = sys.argv[1] if len(sys.argv) > 1 else "fingerprint-card.json"
fixture = Path(__file__).resolve().parents[1] / "test" / "fixtures" / fixture_name
uri = "https://fixture.example/.well-known/agent-card.json"
card = _normalise_fields(json.loads(fixture.read_text(encoding="utf-8")))
record = card_record(agent_create_from_card(card, uri))
print(card_sha256(review_document(record, card)))
