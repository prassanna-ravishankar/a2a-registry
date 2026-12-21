import { cloudflareTest, readD1Migrations } from "@cloudflare/vitest-plugin";
import { defineConfig } from "vitest/config";

export default defineConfig({
  plugins: [
    cloudflareTest({
      wrangler: { configPath: "./wrangler.jsonc" },
      miniflare: { d1Databases: ["TRIAGE"], bindings: { TRIAGE_MIGRATIONS: await readD1Migrations("./admin-migrations"), TEST_MIGRATIONS: await readD1Migrations("./migrations") } },
    }),
  ],
});
