import ipaddr from "ipaddr.js";
import { ApiError } from "./outbound";

type Limit = readonly [scope: string, maximum: number, window: number, message?: string];
const hour = 3600, day = 86400;
const clientMessage = "Too many requests from this address. Retry after the time in the Retry-After header.";
const capacity = "The registry has reached its review capacity for now, so it is not accepting submissions. Retry after the time in the Retry-After header.";
const clientRules: Record<string, Limit[]> = {
  submit: [["submit", 10, hour], ["submit-day", 30, day]],
  preview: [["preview", 30, hour]], recheck: [["recheck", 5, hour]],
  flag: [["flag", 5, hour]], chat: [["chat", 30, 60]],
};

export const registration = (): Limit[] => [
  ["registrations-hour", 25, hour, capacity], ["registrations", 60, day, capacity],
];

export const refresh = (id: string): Limit[] => [
  [`refresh-agent:${id}`, 4, day, "This listing was refreshed recently. Retry after the time in the Retry-After header."],
  ["refreshes", 100, day, capacity],
];

export const recheck = (id: string): Limit[] => [
  [`recheck-agent:${id}`, 4, hour, "This agent was rechecked recently. Retry after the time in the Retry-After header."],
];

const backgroundDaily = 2000, submissionsDaily = 200;

export function jevLimits(client?: string): Limit[] {
  const ceiling: Limit = ["jev", backgroundDaily + submissionsDaily, day, capacity];
  if (!client) return [["jev-background", backgroundDaily, day, capacity], ceiling];
  return [[`jev-client:${client}`, 60, day], ["jev-submissions-hour", 60, hour, capacity],
    ["jev-submissions", submissionsDaily, day, capacity], ceiling];
}

export async function meter(db: D1Database, limits: Limit[], cost: number) {
  const now = Math.floor(Date.now() / 1000);
  const windows = limits.map(([_key, _max, seconds]) => (Math.floor(now / seconds) + 1) * seconds);
  const params = limits.flatMap(([key, maximum], index) => [key, maximum, windows[index], index]);
  const cte = `WITH limits(scope, maximum, window_end, position) AS
    (VALUES ${limits.map(() => "(?,?,?,?)").join(",")})`;
  const exhausted = `SELECT position FROM limits l
    LEFT JOIN rate_limit_counters c ON c.scope = l.scope AND c.window_end = l.window_end
    WHERE coalesce(c.used, 0) + ? > l.maximum ORDER BY position LIMIT 1`;
  let refused: number | undefined;
  try {
    const read = db.prepare(`${cte} ${exhausted}`).bind(...params, cost || 1);
    if (cost) {
      const write = db.prepare(`${cte} INSERT INTO rate_limit_counters (scope, window_end, used)
        SELECT scope, window_end, ? FROM limits WHERE NOT EXISTS (${exhausted})
        ON CONFLICT(scope, window_end) DO UPDATE SET used = used + excluded.used`).bind(...params, cost, cost);
      const [result] = await db.batch<{ position: number }>([read, write]);
      refused = result.results[0]?.position;
    } else {
      refused = (await read.first<{ position: number }>())?.position;
    }
  } catch {
    throw new ApiError(503, "Temporarily unavailable. Retry after the time in the Retry-After header.", { "Retry-After": "60" });
  }
  if (refused !== undefined) throw new ApiError(429, limits[refused][3] ?? clientMessage,
    { "Retry-After": String(windows[refused] - now) });
}

// PostgreSQL restores this column as nullable INET. Only metering needs a
// shared bucket for callers without a usable connecting address.
export function clientAddress(request: Request) {
  const raw = request.headers.get("CF-Connecting-IP")?.trim() ?? "";
  if (!ipaddr.isValid(raw)) return null;
  const ip = ipaddr.process(raw);
  if (ip instanceof ipaddr.IPv6) return ipaddr.IPv6.networkAddressFromCIDR(ip.toString() + "/64").toString() + "/64";
  return ip.toString();
}
export function clientKey(request: Request) {
  return clientAddress(request) ?? "unknown";
}
export function meterClient(db: D1Database, request: Request, operation: string) {
  const client = clientKey(request);
  return meter(db, clientRules[operation].map(([key, ...rest]) => [`${key}:${client}`, ...rest]), 1);
}
