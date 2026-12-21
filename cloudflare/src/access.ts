import { createRemoteJWKSet, jwtVerify } from "jose";
import { ApiError } from "./outbound";

export interface AccessConfig {
  ACCESS_TEAM_DOMAIN?: string;
  ACCESS_AUD?: string;
}

let cachedKeys: { issuer: string; resolve: ReturnType<typeof createRemoteJWKSet> } | undefined;

export async function requireAccess(request: Request, config: AccessConfig) {
  const issuer = config.ACCESS_TEAM_DOMAIN;
  const audience = config.ACCESS_AUD;
  const assertion = request.headers.get("Cf-Access-Jwt-Assertion");
  if (!issuer || !/^https:\/\/[a-z0-9-]+\.cloudflareaccess\.com$/.test(issuer) ||
      !audience?.trim() || !assertion)
    throw new ApiError(403, "Forbidden");

  if (cachedKeys?.issuer !== issuer) {
    const certs = new URL("/cdn-cgi/access/certs", issuer);
    cachedKeys = { issuer, resolve: createRemoteJWKSet(certs) };
  }
  try {
    await jwtVerify(assertion, cachedKeys.resolve, {
      issuer, audience, algorithms: ["RS256"], requiredClaims: ["exp"],
    });
  } catch {
    throw new ApiError(403, "Forbidden");
  }
}

export function adminAsset(pathname: string) {
  // Match aliases before the asset service applies HTML routing.
  let decoded: string;
  try {
    decoded = decodeURIComponent(pathname);
  } catch {
    throw new ApiError(400, "Invalid asset path");
  }
  if (decoded.includes("%") || decoded.includes("\\") || decoded.split("/").some(part => part === "." || part === ".."))
    throw new ApiError(400, "Invalid asset path");
  return /^\/+admin(?:[./]|$)/i.test(decoded) || /^\/+assets\/+admin[.]/i.test(decoded);
}
