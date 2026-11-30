import { expect, type Locator, type Page, type Response } from "@playwright/test";

export const IS_LIVE_MODE = Boolean(process.env.CAIRN_E2E_BASE_URL?.trim());

export interface ApiFailure {
  method: string;
  url: string;
  status: number;
  bodyPreview: string;
}

export interface SentinelReport {
  pageErrors: string[];
  consoleErrors: string[];
  serverErrors: ApiFailure[];
  clientErrors: ApiFailure[];
  failedRequests: string[];
}

export interface SentinelOptions {
  /** Allowlist of regex patterns for expected non-2xx API responses (e.g. unauthenticated endpoints). */
  allowClientErrorUrls?: RegExp[];
  /** Allowlist of regex patterns for expected console errors (if any). */
  allowConsoleErrors?: RegExp[];
}

export function attachErrorSentinel(page: Page, options: SentinelOptions = {}) {
  const report: SentinelReport = {
    pageErrors: [],
    consoleErrors: [],
    serverErrors: [],
    clientErrors: [],
    failedRequests: [],
  };

  const allowClient = options.allowClientErrorUrls ?? [];
  const allowConsole = options.allowConsoleErrors ?? [];

  page.on("pageerror", (err) => {
    report.pageErrors.push(`${err.name}: ${err.message}`);
  });

  page.on("console", (msg) => {
    if (msg.type() !== "error") return;
    const text = msg.text();
    if (allowConsole.some((re) => re.test(text))) return;
    // Ignore browser-level network log duplicates when already tracked by response listener
    if (text.startsWith("Failed to load resource: the server responded with a status of")) return;
    report.consoleErrors.push(text);
  });

  page.on("requestfailed", (req) => {
    const errText = req.failure()?.errorText ?? "unknown";
    // Ignore aborted requests triggered by navigation / SSE cleanup / rapid switching
    if (errText.includes("ERR_ABORTED")) return;
    report.failedRequests.push(`${req.method()} ${req.url()} -> ${errText}`);
  });

  page.on("response", async (res: Response) => {
    const status = res.status();
    if (status < 400) return;
    const url = res.url();
    const method = res.request().method();
    let bodyPreview = "";
    try {
      const text = await res.text();
      bodyPreview = text.slice(0, 240);
    } catch {
      bodyPreview = "<unreadable>";
    }
    const item: ApiFailure = { method, url, status, bodyPreview };
    if (status >= 500) {
      report.serverErrors.push(item);
      return;
    }
    if (allowClient.some((re) => re.test(url))) return;
    report.clientErrors.push(item);
  });

  return {
    report,
    reset() {
      report.pageErrors.length = 0;
      report.consoleErrors.length = 0;
      report.serverErrors.length = 0;
      report.clientErrors.length = 0;
      report.failedRequests.length = 0;
    },
    assertClean(contextLabel: string) {
      const issues: string[] = [];
      if (report.pageErrors.length > 0) {
        issues.push(`Uncaught pageerror:\n  - ${report.pageErrors.join("\n  - ")}`);
      }
      if (report.consoleErrors.length > 0) {
        issues.push(`Console errors:\n  - ${report.consoleErrors.join("\n  - ")}`);
      }
      if (report.failedRequests.length > 0) {
        issues.push(`Failed network requests:\n  - ${report.failedRequests.join("\n  - ")}`);
      }
      if (report.serverErrors.length > 0) {
        issues.push(
          `HTTP 5xx errors:\n  - ${report.serverErrors
            .map((e) => `${e.status} ${e.method} ${e.url} :: ${e.bodyPreview}`)
            .join("\n  - ")}`,
        );
      }
      if (report.clientErrors.length > 0) {
        issues.push(
          `Unexpected HTTP 4xx errors:\n  - ${report.clientErrors
            .map((e) => `${e.status} ${e.method} ${e.url} :: ${e.bodyPreview}`)
            .join("\n  - ")}`,
        );
      }
      expect(issues, `[${contextLabel}] Error sentinel detected issues:\n${issues.join("\n")}`).toEqual([]);
    },
  };
}

/**
 * Verifies that at least one <canvas> matching the locator is visibly sized and contains
 * non-uniform rendered pixels (catches blank/broken Lightweight Charts & ECharts canvases).
 */
export async function assertCanvasHasContent(canvasLocator: Locator, label: string) {
  await expect
    .poll(
      async () => {
        const count = await canvasLocator.count();
        for (let i = 0; i < count; i++) {
          const el = canvasLocator.nth(i);
          if (!(await el.isVisible().catch(() => false))) continue;
          const box = await el.boundingBox();
          if (!box || box.width < 80 || box.height < 60) continue;
          const hasPixels = await el.evaluate((node) => {
            const canvas = node as HTMLCanvasElement;
            if (!canvas.width || !canvas.height) return false;
            try {
              const ctx = canvas.getContext("2d");
              if (!ctx) return canvas.toDataURL().length > 1200;
              const w = Math.min(canvas.width, 300);
              const h = Math.min(canvas.height, 200);
              const data = ctx.getImageData(0, 0, w, h).data;
              let firstR = -1;
              let firstG = -1;
              let firstB = -1;
              let diffCount = 0;
              for (let p = 0; p < data.length; p += 16) {
                const a = data[p + 3];
                if (a === 0) continue;
                const r = data[p];
                const g = data[p + 1];
                const b = data[p + 2];
                if (firstR === -1) {
                  firstR = r;
                  firstG = g;
                  firstB = b;
                } else if (Math.abs(r - firstR) + Math.abs(g - firstG) + Math.abs(b - firstB) > 12) {
                  diffCount++;
                  if (diffCount >= 12) return true;
                }
              }
              return false;
            } catch {
              return canvas.width > 80 && canvas.height > 60;
            }
          });
          if (hasPixels) return true;
        }
        return false;
      },
      { message: `${label}: expected at least one visible non-blank rendered <canvas>`, timeout: 12_000 },
    )
    .toBe(true);
}
