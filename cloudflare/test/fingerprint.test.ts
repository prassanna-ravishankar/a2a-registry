import { expect, test } from "vitest";
import { normalizeCard, type Card } from "../src/cards";
import { parseCardJson } from "../src/canonical";
import { cardFingerprint } from "../src/moderation";
import { cardRecord } from "../src/writes";
import rawCard from "./fixtures/fingerprint-card.json?raw";
import pythonHash from "./fixtures/fingerprint-card.sha256?raw";
import rawV1Card from "./fixtures/fingerprint-v1-card.json?raw";
import pythonV1Hash from "./fixtures/fingerprint-v1-card.sha256?raw";

test.each([
  ["0.3", rawCard, pythonHash],
  ["1.0", rawV1Card, pythonV1Hash],
])("uses the existing Python review hash for an A2A %s card", async (_version, rawCard, pythonHash) => {
  const card = normalizeCard(parseCardJson(rawCard) as Card);
  const record = cardRecord(card, "https://fixture.example/.well-known/agent-card.json", "Unknown");
  expect(await cardFingerprint(record, card)).toBe(pythonHash.trim());
});
