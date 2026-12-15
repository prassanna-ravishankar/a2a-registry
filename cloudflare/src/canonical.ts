const tokens = new WeakMap<object, Map<string, string>>();

// JSON numbers share one JS type. Python's hashes distinguish integer and
// float input and preserve integers beyond the JS safe-integer range.
export function parseCardJson(text: string): unknown {
  return JSON.parse(text, function (this: object, key: string, value: unknown, context?: { source?: string }) {
    if (typeof value === "number") {
      if (!context?.source) throw new Error("The runtime did not supply the original JSON number");
      let fields = tokens.get(this);
      if (!fields) tokens.set(this, fields = new Map());
      fields.set(key, context.source);
    }
    return value;
  });
}

export function copyNumberTokens<T extends object>(source: object, target: T): T {
  const original = tokens.get(source);
  if (original) tokens.set(target, original);
  return target;
}

function pythonNumber(value: number, original?: string) {
  if (!original) return JSON.stringify(value);
  if (!/[.eE]/.test(original)) return BigInt(original).toString();
  if (!Number.isFinite(value)) return value < 0 ? "-Infinity" : "Infinity";
  if (Object.is(value, -0)) return "-0.0";
  const [digits, exponentString] = value.toExponential().split("e");
  const exponent = Number(exponentString);
  if (exponent < -4 || exponent >= 16)
    return digits + "e" + (exponent < 0 ? "-" : "+") + String(Math.abs(exponent)).padStart(2, "0");
  const decimal = String(value);
  return decimal.includes(".") ? decimal : decimal + ".0";
}

function pythonKeyOrder(a: string, b: string) {
  const left = [...a], right = [...b];
  for (let i = 0; i < Math.min(left.length, right.length); i++) {
    const difference = left[i].codePointAt(0)! - right[i].codePointAt(0)!;
    if (difference) return difference;
  }
  return left.length - right.length;
}

export function canonical(value: unknown, original?: string): string {
  if (typeof value === "number") return pythonNumber(value, original);
  if (Array.isArray(value)) {
    const fields = tokens.get(value);
    return "[" + value.map((member, index) => canonical(member, fields?.get(String(index)))).join(",") + "]";
  }
  if (value && typeof value === "object") {
    const fields = tokens.get(value);
    return "{" + Object.entries(value).sort(([a], [b]) => pythonKeyOrder(a, b))
      .map(([key, member]) => JSON.stringify(key) + ":" + canonical(member, fields?.get(key))).join(",") + "}";
  }
  return JSON.stringify(value);
}
