import { checkStoredText } from "./stored-text";
import { canonical, copyNumberTokens } from "./canonical";
import questions from "./contracts/jev-questions.json";
import { jevLimits, meter } from "./limits";
import { ApiError, boundedJson, type Card } from "./outbound";
import { categorySlugs, timestamp, type AgentRow } from "./registry";

export const held = new Set(["pending", "unscored", "rejected"]);
const model = "jev-1.13.0";
const secondaryThreshold = 0.3;
const windowLimit = 3000;
const overlap = 200;

function* strings(value: unknown, path = "$"): Generator<[string, string]> {
  if (Array.isArray(value)) {
    for (const [index, child] of value.entries()) yield* strings(child, `${path}[${index}]`);
  } else if (value && typeof value === "object") {
    for (const [key, child] of Object.entries(value)) {
      yield [path + " property name", key];
      yield* strings(child, path + "." + key);
    }
  } else if (typeof value === "string" && value.trim()) yield [path, value];
}

function windows(document: unknown) {
  const parts: string[] = [], seen = new Set<string>();
  let pending = "";
  const push = (piece: string) => {
    if (pending && pending.length + piece.length + 1 > windowLimit) {
      parts.push(pending);
      pending = "";
    }
    if (parts.length >= 60) throw new Error("Card too large to classify");
    pending += piece + "\n";
  };
  for (const [path, value] of strings(document)) {
    if (seen.has(value)) continue;
    seen.add(value);
    if (path.length > 1000) throw new Error("Card field path too long to classify");
    const line = path + ": " + value;
    if (line.length <= windowLimit) {
      push(line);
      continue;
    }
    const step = windowLimit - overlap - path.length - 40;
    for (let start = 0; start < value.length; start += step)
      push(`${path} (from char ${start}): ${value.slice(start, start + step + overlap)}`);
  }
  if (pending) parts.push(pending);
  return parts;
}

const { category, ...moderationQuestions } = questions;
const probability = (value: unknown) => {
  if (typeof value !== "number" || !(value >= 0 && value <= 1)) throw new Error("Invalid Jev probability");
  return value;
};
interface JevAnswer { noul?: number; probabilities?: Record<string, number> }

async function verdict(db: D1Database, apiKey: string | undefined, client: string | undefined, document: unknown) {
  if (!apiKey) throw new Error("Jev key is unavailable");
  const checks = windows(document);
  const limits = jevLimits(client);
  if (checks.length) await meter(db, limits, checks.length);
  const signal = AbortSignal.timeout(45_000);
  const scores = Object.fromEntries(Object.keys(moderationQuestions).map(name => [name, 0]));
  const categories = new Map([...categorySlugs].map(slug => [slug, 0]));
  let categoryComplete = true;
  let returnedModel = model;

  async function ask(state: string, requested: typeof moderationQuestions & { category?: typeof category }) {
    const response = await fetch("https://api.typesafe.ai/v1/systemone", {
      method: "POST", redirect: "error", signal,
      headers: { authorization: `Bearer ${apiKey}`, "content-type": "application/json" },
      body: JSON.stringify({ state, model, questions: requested }),
    });
    if (!response.ok) {
      await response.body?.cancel();
      throw new Error("Jev request failed");
    }
    const value = await boundedJson(response) as { model: string; answers: Record<string, JevAnswer> };
    for (const name in scores) probability(value.answers[name]?.noul);
    if (typeof value.model !== "string") throw new Error("Invalid Jev model");
    return value;
  }

  for (const [index, window] of checks.entries()) {
    const response = await ask(window, { ...moderationQuestions, category });
    if (!index) returnedModel = response.model;
    for (const name in scores) scores[name] = Math.max(scores[name], probability(response.answers[name].noul));
    try {
      for (const [slug, chance] of Object.entries(response.answers.category.probabilities!))
        if (categories.has(slug)) categories.set(slug, categories.get(slug)! + probability(chance) / checks.length);
    } catch {
      categoryComplete = false;
    }
  }
  const [[primary, confidence], [secondary, runnerUp]] = [...categories].sort((a, b) => b[1] - a[1]);
  checkStoredText(returnedModel);
  return {
    jev_score: Math.max(0, ...Object.values(scores)),
    jev_signals: JSON.stringify(scores), jev_model: returnedModel, jev_checked_at: timestamp(),
    category: categoryComplete && confidence > 0 ? primary : null,
    category_secondary: categoryComplete && runnerUp >= secondaryThreshold ? secondary : null,
    category_confidence: categoryComplete && confidence > 0 ? Math.round(confidence * 10_000) / 10_000 : null,
  };
}

function reviewDocument(record: unknown, card: Card) {
  const signatures = Array.isArray(card.signatures)
    ? card.signatures.map(sig => {
      if (!sig || typeof sig !== "object") return sig;
      const { protected: _protected, signature: _signature, ...staticMembers } = sig;
      return copyNumberTokens(sig, staticMembers);
    }) : card.signatures;
  return { record, live_card: signatures === undefined ? card : copyNumberTokens(card, { ...card, signatures }) };
}

async function fingerprint(document: unknown) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(canonical(document)));
  return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("");
}

export const cardFingerprint = (record: unknown, card: Card) => fingerprint(reviewDocument(record, card));

export async function assess(db: D1Database, key: string | undefined, record: unknown, card: Card, existing?: AgentRow, client?: string) {
  const document = reviewDocument(record, card);
  const sha = await fingerprint(document);
  if (existing?.jev_card_sha256 === sha && existing.review_status !== "unscored") return null;

  let result: Awaited<ReturnType<typeof verdict>> | null = null;
  try {
    result = await verdict(db, key, client, document);
  } catch (error) {
    if (error instanceof ApiError && [429, 503].includes(error.status)) throw error;
    console.warn("registry classifier unavailable", error instanceof Error ? error.name : "UnknownError");
  }
  const status = existing?.review_status === "rejected" ? "rejected"
    : !result ? "unscored"
    : existing?.review_status === "approved" && existing.review_approved_sha256 === sha ? "approved"
    : result.jev_score >= 0.45 ? "pending" : null;

  return {
    ...(result ? { ...result, jev_card_sha256: sha } : {}),
    review_status: status, review_revision: existing ? existing.review_revision + 1 : 0,
  };
}
