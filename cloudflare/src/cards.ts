import { copyNumberTokens } from "./canonical";

export type Card = Record<string, unknown>;

const fields = {
  protocol_version: "protocolVersion", default_input_modes: "defaultInputModes",
  default_output_modes: "defaultOutputModes", documentation_url: "documentationUrl", icon_url: "iconUrl",
  supports_authenticated_extended_card: "supportsAuthenticatedExtendedCard", security_schemes: "securitySchemes",
  preferred_transport: "preferredTransport", additional_interfaces: "additionalInterfaces",
};

export const object = (value: unknown): Card =>
  value && typeof value === "object" && !Array.isArray(value) ? value as Card : {};

const isObject = (value: unknown): value is Card => !!value && typeof value === "object" && !Array.isArray(value);

function promote(source: Card, aliases: Record<string, string>) {
  const result = copyNumberTokens(source, { ...source });
  for (const [snake, camel] of Object.entries(aliases)) {
    if (Object.hasOwn(result, snake) && !Object.hasOwn(result, camel)) {
      result[camel] = result[snake];
      delete result[snake];
    }
  }
  return result;
}

export function normalizeCard(card: Card) {
  const result = promote(card, fields);
  if (!Object.hasOwn(result, "security") && Object.hasOwn(result, "securityRequirements"))
    result.security = result.securityRequirements;
  const extended = object(result.capabilities).extendedAgentCard;
  if (!Object.hasOwn(result, "supportsAuthenticatedExtendedCard") && typeof extended === "boolean")
    result.supportsAuthenticatedExtendedCard = extended;
  if (!Object.hasOwn(result, "url")) {
    for (const key of ["interfaces", "supportedInterfaces"]) {
      const interfaces = result[key];
      if (!Array.isArray(interfaces) || !isObject(interfaces[0])) continue;
      if (Object.hasOwn(interfaces[0], "url")) result.url = interfaces[0].url;
      if (!Object.hasOwn(result, "protocolVersion") && Object.hasOwn(interfaces[0], "protocolVersion"))
        result.protocolVersion = interfaces[0].protocolVersion;
      break;
    }
  }
  if (!Object.hasOwn(result, "description")) result.description = "";
  if (!Object.hasOwn(result, "version")) result.version = "1.0.0";
  if (Array.isArray(result.skills)) result.skills = result.skills.map(skill =>
    isObject(skill) ? promote(skill, { input_modes: "inputModes", output_modes: "outputModes" }) : skill);
  return result;
}

export function validateCard(card: Card, strict = false) {
  const required = ["name", "description", "url", "version"];
  if (strict) required.push("capabilities", "defaultInputModes", "defaultOutputModes", "skills");
  const errors = required.filter(field => !Object.hasOwn(card, field)).map(field => `Required field is missing: '${field}'.`);
  if (Object.hasOwn(card, "name") && (typeof card.name !== "string" || !card.name.trim()))
    errors.push("Field 'name' must be a non-empty string.");
  for (const field of ["description", "version"]) {
    if (Object.hasOwn(card, field) && typeof card[field] !== "string") errors.push(`Field '${field}' must be a string.`);
  }
  for (const [field, limit] of Object.entries({ name: 300, description: 32768, version: 100, protocolVersion: 100 })) {
    const value = card[field];
    if (typeof value === "string" && [...value].length > limit)
      errors.push(`Field '${field}' exceeds maximum length of ${limit} characters.`);
  }
  for (const field of ["url", "documentationUrl"]) {
    const value = card[field];
    if (value == null) continue;
    if (typeof value !== "string") errors.push(`Field '${field}' must be a string.`);
    else if (!/^https?:\/\//.test(value)) errors.push(`Field '${field}' must be an absolute URL starting with http:// or https://.`);
  }
  for (const field of ["capabilities", "provider"]) {
    if (Object.hasOwn(card, field) && !isObject(card[field])) errors.push(`Field '${field}' must be an object.`);
  }
  for (const [canonical, alias] of [["defaultInputModes", "inputModes"], ["defaultOutputModes", "outputModes"]]) {
    const field = Object.hasOwn(card, canonical) ? canonical : alias;
    if (!Object.hasOwn(card, field)) continue;
    const modes = card[field];
    if (!Array.isArray(modes)) errors.push(`Field '${field}' must be an array of strings.`);
    else if (!modes.length) errors.push(`Field '${field}' must not be empty.`);
    else if (!modes.every(item => typeof item === "string")) errors.push(`All items in '${field}' must be strings.`);
  }
  if (Object.hasOwn(card, "skills")) {
    if (!Array.isArray(card.skills)) errors.push("Field 'skills' must be an array of AgentSkill objects.");
    else {
      if (card.skills.length > 200) errors.push("Field 'skills' exceeds maximum of 200 entries.");
      for (const [index, skill] of card.skills.slice(0, 200).entries()) {
        const prefix = `Skill at index ${index}`;
        if (!isObject(skill)) {
          errors.push(prefix + " must be an object.");
          continue;
        }
        for (const [field, limit] of Object.entries({ id: 200, name: 300, description: 4096 })) {
          if (!Object.hasOwn(skill, field)) errors.push(`${prefix} missing required field: '${field}'.`);
          else if (field !== "description" && (typeof skill[field] !== "string" || !skill[field].trim()))
            errors.push(`${prefix}: '${field}' must be a non-empty string.`);
          else if (typeof skill[field] === "string" && [...skill[field]].length > limit)
            errors.push(`${prefix}: '${field}' exceeds maximum length of ${limit} characters.`);
        }
        for (const field of ["tags", "examples", "inputModes", "outputModes"]) {
          if (!Object.hasOwn(skill, field)) continue;
          const values = skill[field];
          if (!Array.isArray(values)) errors.push(`${prefix}: '${field}' must be an array.`);
          else if (!values.every(item => typeof item === "string")) errors.push(`${prefix}: all items in '${field}' must be strings.`);
        }
      }
    }
  }
  return errors;
}
