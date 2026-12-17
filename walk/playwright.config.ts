import { defineConfig, devices } from "@playwright/test";

// The walk drives a Studio that is already up (run.sh starts one from a
// published image with a seeded home). It never starts the app itself, so the
// same suite can be pointed at any unauthenticated instance with WALK_BASE_URL.
export default defineConfig({
  testDir: "./tests",
  // One browser at a time: the pages poll the same small container, and an
  // emulated amd64 image on Apple Silicon is slow enough that parallel pages
  // turn timeouts into the main finding.
  workers: 1,
  fullyParallel: false,
  retries: 0,
  timeout: Number(process.env.WALK_TIMEOUT_MS ?? 90_000),
  expect: { timeout: Number(process.env.WALK_EXPECT_MS ?? 20_000) },
  reporter: [
    ["list"],
    ["json", { outputFile: "report/results.json" }],
    ["html", { outputFolder: "report/html", open: "never" }],
  ],
  outputDir: "report/artifacts",
  use: {
    baseURL: process.env.WALK_BASE_URL ?? "http://localhost:8888",
    screenshot: "only-on-failure",
    trace: "retain-on-failure",
  },
  projects: [
    {
      name: "chromium",
      use: { ...devices["Desktop Chrome"], viewport: { width: 1440, height: 900 } },
    },
  ],
});
