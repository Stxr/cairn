import { defineConfig, devices } from "@playwright/test";

const liveBaseUrl = process.env.CAIRN_E2E_BASE_URL?.trim();
const fixturePort = Number(process.env.CAIRN_E2E_PORT || "18787");
const baseURL = liveBaseUrl || `http://127.0.0.1:${fixturePort}`;
const runAiVisualQa = process.env.CAIRN_E2E_AI === "1";
const runAiExplore = process.env.CAIRN_E2E_EXPLORE === "1";

export default defineConfig({
  testDir: "./e2e",
  testMatch: runAiExplore
    ? "**/explorer.ai.spec.ts"
    : runAiVisualQa
      ? "**/visual-qa.ai.spec.ts"
      : "**/*.spec.ts",
  testIgnore: runAiExplore || runAiVisualQa ? undefined : "**/*.ai.spec.ts",
  fullyParallel: runAiExplore,
  forbidOnly: Boolean(process.env.CI),
  retries: process.env.CI ? 1 : 0,
  workers: runAiExplore ? 3 : 1,
  timeout: 45_000,
  expect: {
    timeout: 12_000,
  },
  reporter: [
    ["list"],
    ["html", { open: "never", outputFolder: "playwright-report" }],
  ],
  use: {
    baseURL,
    viewport: { width: 1440, height: 900 },
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
    video: "retain-on-failure",
    actionTimeout: 12_000,
    navigationTimeout: 20_000,
  },
  projects: [
    {
      name: "chromium",
      use: { ...devices["Desktop Chrome"] },
    },
  ],
  ...(liveBaseUrl
    ? {}
    : {
        webServer: {
          command: `uv run python ../scripts/e2e_fixture_server.py --port ${fixturePort}`,
          url: `${baseURL}/api/health`,
          reuseExistingServer: !process.env.CI,
          timeout: 30_000,
          stdout: "pipe",
          stderr: "pipe",
        },
      }),
});
