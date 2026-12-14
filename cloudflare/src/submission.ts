type Location = [string, ...Array<string | number>];
export interface ValidationIssue {
  type: string;
  loc: Location;
  msg: string;
  input: unknown;
  ctx?: Record<string, unknown>;
}

export class InvalidRequest extends Error {
  constructor(public issues: ValidationIssue[]) { super("Validation failed"); }
}

function isObject(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

export function validateSubmission(body: Record<string, unknown>, full: boolean) {
  const issues: ValidationIssue[] = [];
  function issue(type: string, loc: Location, msg: string, input: unknown, ctx?: Record<string, unknown>) {
    issues.push({ type, loc, msg, input, ...(ctx ? { ctx } : {}) });
  }

  function string(value: unknown, loc: Location, max?: number) {
    if (typeof value !== "string") issue("string_type", loc, "Input should be a valid string", value);
    else if (max !== undefined && [...value].length > max)
      issue("string_too_long", loc, `String should have at most ${max} characters`, value, { max_length: max });
  }

  function visit(parent: Record<string, unknown>, loc: Location, field: string, check: (value: unknown, path: Location) => void) {
    const path: Location = [...loc, field];
    if (!Object.hasOwn(parent, field)) issue("missing", path, "Field required", parent);
    else check(parent[field], path);
  }

  function httpUrl(value: unknown, loc: Location) {
    if (typeof value !== "string") {
      issue("url_type", loc, "URL input should be a string or URL", value);
      return;
    }
    if ([...value].length > 2083) {
      issue("url_too_long", loc, "URL should have at most 2083 characters", value, { max_length: 2083 });
      return;
    }
    let parsed: URL;
    try { parsed = new URL(value); }
    catch {
      const error = /^[a-z][a-z0-9+.-]*:/i.test(value) ? "invalid domain character" : "relative URL without a base";
      issue("url_parsing", loc, "Input should be a valid URL, " + error, value, { error });
      return;
    }
    if (!["http:", "https:"].includes(parsed.protocol))
      issue("url_scheme", loc, "URL scheme should be 'http' or 'https'", value, { expected_schemes: "'http' or 'https'" });
  }

  function array(value: unknown, loc: Location, max: number, check: (item: unknown, path: Location) => void) {
    if (!Array.isArray(value)) issue("list_type", loc, "Input should be a valid list", value);
    else if (value.length > max)
      issue("too_long", loc, `List should have at most ${max} items after validation, not ${value.length}`,
        value, { field_type: "List", max_length: max, actual_length: value.length });
    else value.forEach((item, index) => check(item, [...loc, index]));
  }

  function model(value: unknown, loc: Location, name: string) {
    if (isObject(value)) return value;
    issue("model_type", loc, `Input should be a valid dictionary or instance of ${name}`, value, { class_name: name });
  }

  const loc: Location = ["body"];
  if (full) {
    visit(body, loc, "protocolVersion", (value, path) => string(value, path, 100));
    visit(body, loc, "name", (value, path) => string(value, path, 300));
    visit(body, loc, "description", (value, path) => string(value, path, 32768));
    visit(body, loc, "author", (value, path) => string(value, path, 300));
  }
  visit(body, loc, "wellKnownURI", httpUrl);

  if (full) {
    visit(body, loc, "url", httpUrl);
    visit(body, loc, "version", (value, path) => string(value, path, 100));
    visit(body, loc, "capabilities", (value, path) => {
      const capabilities = model(value, path, "Capabilities");
      if (!capabilities) return;
      for (const name of ["streaming", "pushNotifications", "stateTransitionHistory"]) {
        if (!Object.hasOwn(capabilities, name)) continue;
        const input = capabilities[name];
        if (typeof input === "boolean" || input === 0 || input === 1 ||
            (typeof input === "string" && /^(?:true|false|yes|no|on|off|t|f|y|n|1|0)$/i.test(input))) continue;
        const type = typeof input === "string" || typeof input === "number" ? "bool_parsing" : "bool_type";
        issue(type, [...path, name], type === "bool_type" ? "Input should be a valid boolean" :
          "Input should be a valid boolean, unable to interpret input", input);
      }
    });
    for (const name of ["defaultInputModes", "defaultOutputModes"])
      visit(body, loc, name, (value, path) => array(value, path, 50, string));
    visit(body, loc, "skills", (value, path) => array(value, path, 200, (item, itemPath) => {
      const skill = model(item, itemPath, "Skill");
      if (!skill) return;
      for (const [field, max] of [["id", 200], ["name", 300], ["description", 4096]] as const)
        visit(skill, itemPath, field, (member, fieldPath) => string(member, fieldPath, max));
      for (const [field, max] of [["tags", 100], ["examples", 50], ["inputModes", 50], ["outputModes", 50]] as const) {
        if (Object.hasOwn(skill, field) && (field === "tags" || skill[field] !== null))
          array(skill[field], [...itemPath, field], max, string);
      }
    }));
  } else if (body.author != null) {
    string(body.author, ["body", "author"], 300);
  }

  if (issues.length) throw new InvalidRequest(issues);
  return { wellKnownURI: body.wellKnownURI as string, author: body.author as string | null | undefined };
}
