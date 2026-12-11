import { defineConfig } from "vitest/config";

export default defineConfig({
  // Sandboxes without a `localhost` entry in DNS still work: bind explicitly.
  server: { host: "127.0.0.1" },
  test: {
    environment: "node",
    include: ["tests/**/*.test.ts"],
    restoreMocks: true,
  },
});
