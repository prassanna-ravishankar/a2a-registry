export interface WriteFence {
  WRITE_FENCE?: string;
}

export function writesPaused() {
  return Response.json({ detail: "Writes are temporarily paused for maintenance." }, {
    status: 503,
    headers: { "Retry-After": "60", "Cache-Control": "no-store" },
  });
}
