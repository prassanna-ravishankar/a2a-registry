// The snapshot and the admin database have independent lifecycles.
// Only the latter receives writes. Never copy agent or reporter data into it.
const eligible = `((a.hidden=0 AND a.review_status IN ('pending','flagged','unscored'))
  OR EXISTS(SELECT 1 FROM agent_flags f WHERE f.agent_id=a.id))`;
const fields = "a.id,a.name,a.author,a.category,a.hidden,a.review_status,a.updated_at";
const fresh = { state: "open", revision: 0 };
type Status = { state: string; revision: number };

export async function queue(request: Request, db: D1Database, notes: D1Database, id?: string) {
  if (!id) {
    const [agents, saved] = await Promise.all([
      db.prepare(`SELECT ${fields}, count(f.id) report_count, max(f.flagged_at) last_report
        FROM agents a LEFT JOIN agent_flags f ON f.agent_id=a.id WHERE ${eligible}
        GROUP BY a.id ORDER BY last_report DESC,a.updated_at DESC,a.id`).all<{ id: string }>(),
      notes.prepare("SELECT agent_id,state,revision FROM triage").all<Status & { agent_id: string }>(),
    ]);
    const statuses = new Map(saved.results.map(({ agent_id, ...row }) => [agent_id, row]));
    return Response.json({ agents: agents.results.map(a => ({ ...a, ...(statuses.get(a.id) ?? fresh) })) });
  }
  const url = new URL(request.url);
  if (request.method === "PUT" && (request.headers.get("origin") !== url.origin ||
      request.headers.get("X-Registry-Action") !== "triage" ||
      request.headers.get("content-type")?.split(";")[0].trim() !== "application/json"))
    return new Response(null, { status: 403 });

  const agent = await db.prepare(`SELECT ${fields},a.description,a.well_known_uri,a.maintainer_notes,
    a.task_conformance_category FROM agents a WHERE a.id=? AND ${eligible}`).bind(id).first();
  if (!agent) return new Response(null, { status: 404 });
  if (request.method === "GET") {
    const [flags, saved] = await Promise.all([
      db.prepare(`SELECT id,reason,details,flagged_at,ip_address FROM agent_flags
        WHERE agent_id=? ORDER BY flagged_at DESC,id DESC`).bind(id).all(),
      notes.prepare("SELECT state,revision,note FROM triage WHERE agent_id=?").bind(id).first(),
    ]);
    return Response.json({ agent, flags: flags.results, ...(saved ?? { ...fresh, note: "" }) });
  }
  const length = Number(request.headers.get("content-length"));
  if (length > 8192) return new Response(null, { status: 413 });
  const body = await request.json<Record<string, unknown>>().catch(() => null);
  const { state, revision, note } = body ?? {};
  if (typeof state !== "string" || !["open", "follow_up", "reviewed"].includes(state) ||
      typeof note !== "string" || note.length > 1000 || note.includes("\0") ||
      typeof revision !== "number" || !Number.isSafeInteger(revision) || revision < 0 ||
      Object.keys(body ?? {}).some(k => !["state","revision","note"].includes(k)))
    return new Response(null, { status: 422 });

  // One conditional statement per save. A stale browser cannot overwrite another device.
  const write = revision === 0
    ? notes.prepare(`INSERT INTO triage(agent_id,state,note,revision) VALUES(?,?,?,1)
        ON CONFLICT(agent_id) DO NOTHING RETURNING state,note,revision`).bind(id, state, note)
    : notes.prepare(`UPDATE triage SET state=?,note=?,revision=revision+1,updated_at=CURRENT_TIMESTAMP
        WHERE agent_id=? AND revision=? RETURNING state,note,revision`).bind(state, note, id, revision);
  const result = await write.first();
  return result ? Response.json(result) : new Response(null, { status: 409 });
}
