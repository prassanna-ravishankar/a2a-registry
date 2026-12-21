import { ApiError } from "./outbound";

// PostgreSQL TEXT and JSONB reject NUL. JSONB also rejects isolated UTF-16
// surrogates. Test decoded code points so emoji and literal escapes survive.
export function checkStoredText(value: unknown): void {
  if (typeof value === "string") {
    if (/[\0\uD800-\uDFFF]/u.test(value))
      throw new ApiError(400, "Stored text cannot contain NUL or unpaired surrogates.");
  } else if (value && typeof value === "object") {
    for (const [key, member] of Object.entries(value)) {
      checkStoredText(key);
      checkStoredText(member);
    }
  }
}
