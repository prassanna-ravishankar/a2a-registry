# Registry health Worker activation

The dedicated `a2a-registry-health` Worker has no HTTP handler, routes or previews. Keep the public site's cron list and consumers empty. API and health fences are independent. Changing one leaves the other untouched.

## Stage off

From `cloudflare/`, run `npm run typecheck` and `npm test`. The latter runs synthetic D1 tests and a Wrangler dry run of both configurations, then exercises the bundled consumer and dead-letter queue in local Miniflare. No external probes are needed.

The checked-in `wrangler.health.jsonc` is the off configuration. It has no database, queue bindings, consumers or triggers. Its explicit fence also rejects in-flight work. Deploy this configuration only under an approved release. Confirm there is no attached consumer or active schedule and provision the approved Jev secret on the dedicated Worker before enabling it. Never put a secret in the config or in Terraform output files.

## Enable after cutover approval

1. Confirm the full private D1 watermark, migrations 0001–0004, final readback, rollback evidence and successful public write smoke checks. Verify the Google health worker and all other schedulers have stopped and drained. Check source queue age, backlog and dead letters. Investigate prior work before connecting the consumer.
2. Save only the clusterkit registry project's `terraform output -json wrangler` object to a private file. Confirm its private D1 ID matches the verified destination and its queue pair belongs to the intended account. From `cloudflare/`, render and inspect a fresh file.

```sh
mkdir -p .wrangler
node scripts/health-config.mjs --after-google-drain "$PRIVATE/wrangler.json" .wrangler/health-live.json
./node_modules/.bin/wrangler deploy --dry-run --config .wrangler/health-live.json
```

3. After approval, run the reviewed deploy command without `--dry-run`. Verify only this Worker consumes `a2a-registry-health` and the dead-letter destination is `a2a-registry-health-dlq`. Confirm one job per delivery, four concurrent consumers at most, three retries with 60-second delay and exactly two UTC schedules. Missing activation flags, Jev secret, database or producer prevent probes.
4. Check the first half-hour slot for newly recorded worker samples and matching daily rollups. Daily maintenance and task probes run at 00:15 UTC. Watch D1 errors, sample freshness, duplicate evidence, oldest queued job, Jev spend and DLQ depth. Investigate any dead letter. Expired jobs skip work after 30 minutes for cards or one day for tasks. Replay of a completed card slot skips its stored sample. An interrupted probe can still make a second outbound request before a successful commit.

## Stop or roll back

Pause health delivery and stop cron production before taking a rollback snapshot. Deploy the reviewed off configuration, verify both triggers and consumer are absent, and wait for in-flight work to finish. Explicitly detach any remaining consumer. Do not rely on a Worker version rollback alone to change trigger configuration. A delivery racing the fence requests a five-minute retry and can exhaust retries into the DLQ. Preserve and inspect backlog and dead letters. Verify zero new worker writes before restoring any Google scheduler.
