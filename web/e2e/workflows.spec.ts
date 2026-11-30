import { expect, test } from "@playwright/test";
import { IS_LIVE_MODE, assertCanvasHasContent, attachErrorSentinel } from "./helpers";

test.describe("5. 深度图表交互、缩放刷新与 Keep-Alive 保活回归", () => {
  test("全球市场行情展开 K 线图：周期切换、滚轮缩放后手动刷新保持渲染且零报错", async ({ page }) => {
    const sentinel = attachErrorSentinel(page);
    await page.goto("/markets", { waitUntil: "domcontentloaded" });
    await page.waitForLoadState("networkidle", { timeout: 10_000 }).catch(() => {});

    // 1. Expand an asset K-line panel
    const assetCard = page.getByText(/上证指数|黄金\/美元/).first();
    await expect(assetCard).toBeVisible();
    await assetCard.click();

    const canvases = page.locator("canvas");
    await assertCanvasHasContent(canvases, "/markets expanded K-line");

    // 2. Switch period tab (1h -> day)
    const hourBtn = page.getByRole("button", { name: /小时线|1h/ }).first();
    if (await hourBtn.isVisible().catch(() => false)) {
      await hourBtn.click();
      await page.waitForTimeout(500);
      await assertCanvasHasContent(canvases, "/markets 1h K-line");
    }

    const dayBtn = page.getByRole("button", { name: /^日线/ }).first();
    if (await dayBtn.isVisible().catch(() => false)) {
      await dayBtn.click();
      await page.waitForTimeout(500);
      await assertCanvasHasContent(canvases, "/markets day K-line");
    }

    // 3. Simulate user wheel zoom + drag on the K-line canvas, then click refresh
    const firstCanvas = canvases.first();
    const box = await firstCanvas.boundingBox();
    expect(box).not.toBeNull();
    if (box) {
      const cx = box.x + box.width * 0.6;
      const cy = box.y + box.height * 0.5;
      await page.mouse.move(cx, cy);
      await page.mouse.wheel(0, -240);
      await page.waitForTimeout(200);
      await page.mouse.down();
      await page.mouse.move(cx - 80, cy, { steps: 5 });
      await page.mouse.up();
      await page.waitForTimeout(200);
    }

    // Trigger manual refresh on the page and verify chart stays expanded & rendered
    const refreshBtn = page.getByRole("button", { name: /刷新/ }).first();
    if (await refreshBtn.isVisible().catch(() => false)) {
      await refreshBtn.click();
      await page.waitForTimeout(800);
    }

    await expect(page).toHaveURL(/asset=/);
    await assertCanvasHasContent(canvases, "/markets chart after zoom + refresh");
    sentinel.assertClean("/markets zoom + period + refresh");
  });

  test("Keep-Alive 跨工作区切换后，全球行情已展开 K 线面板保持活跃不丢失", async ({ page }) => {
    const sentinel = attachErrorSentinel(page);
    await page.goto("/markets", { waitUntil: "domcontentloaded" });
    await page.waitForLoadState("networkidle", { timeout: 10_000 }).catch(() => {});

    const assetCard = page.getByText(/上证指数|黄金\/美元/).first();
    await expect(assetCard).toBeVisible();
    await assetCard.click();
    await expect(page).toHaveURL(/asset=/);
    const urlBefore = page.url();

    // Switch to /research then back to /markets via sidebar
    await page.locator('a[href^="/research"]').first().click();
    await expect(page).toHaveURL(/\/research/);
    await assertCanvasHasContent(page.locator("canvas"), "Keep-Alive -> /research");

    await page.locator('a[href^="/markets"]').first().click();
    await expect(page).toHaveURL(/\/markets/);
    // Keep-Alive preserves expanded panel & query params
    await expect(page).toHaveURL(/asset=/);
    expect(page.url()).toContain(new URL(urlBefore).searchParams.get("asset") || "");
    await assertCanvasHasContent(page.locator("canvas"), "Keep-Alive return -> /markets");

    sentinel.assertClean("Keep-Alive cross-tab state preservation");
  });

  test("全球市场时间轴历史日期回溯与 URL 同步无报错", async ({ page }) => {
    const sentinel = attachErrorSentinel(page);
    await page.goto("/markets?as_of=2026-11-15", { waitUntil: "domcontentloaded" });
    await page.waitForLoadState("networkidle", { timeout: 10_000 }).catch(() => {});
    await expect(page).toHaveURL(/as_of=2026-11-15/);

    // Verify historical snapshot content renders cleanly
    const bodyTextLen = await page.evaluate(() => (document.body.innerText || "").trim().length);
    expect(bodyTextLen).toBeGreaterThan(80);
    sentinel.assertClean("/markets timeline as_of");
  });

  test("全球市场红心收藏切换并在刷新后持久保留（离线隔离模式）", async ({ page }) => {
    test.skip(IS_LIVE_MODE, "Live mode skips mutating user's SQLite favorites");
    const sentinel = attachErrorSentinel(page);
    await page.goto("/markets", { waitUntil: "domcontentloaded" });
    await page.waitForLoadState("networkidle", { timeout: 10_000 }).catch(() => {});

    const favBtn = page.locator('button[aria-label*="收藏"]').first();
    await expect(favBtn).toBeVisible();
    const beforeLabel = (await favBtn.getAttribute("aria-label")) || "";

    await favBtn.click();
    await page.waitForTimeout(500);
    const afterLabel = (await favBtn.getAttribute("aria-label")) || "";
    expect(afterLabel).not.toEqual(beforeLabel);

    // Reload and verify SQLite persisted the toggled favorite state
    await page.reload({ waitUntil: "domcontentloaded" });
    await page.waitForLoadState("networkidle", { timeout: 10_000 }).catch(() => {});
    const reloadedLabel = (await page.locator('button[aria-label*="收藏"]').first().getAttribute("aria-label")) || "";
    expect(reloadedLabel).toEqual(afterLabel);

    sentinel.assertClean("/markets favorites SQLite persistence");
  });
});

test.describe("6. 投研指标叠加与量化实验室全闭环（组合回测 / 策略横评）", () => {
  test("大盘与历史研究：自由叠加/取消技术指标芯片并同步 URL 且 Canvas 持续渲染", async ({ page }) => {
    const sentinel = attachErrorSentinel(page);
    await page.goto("/research?symbol=700.HK&period=day", { waitUntil: "domcontentloaded" });
    await assertCanvasHasContent(page.locator("canvas"), "/research initial canvas");

    // Toggle BOLL and RSI indicator chips
    const bollChip = page.getByRole("button", { name: /BOLL/i }).first();
    if (await bollChip.isVisible().catch(() => false)) {
      await bollChip.click();
      await page.waitForTimeout(500);
      await expect(page).toHaveURL(/ind=.*boll/i);
    }

    const rsiChip = page.getByRole("button", { name: /RSI/i }).first();
    if (await rsiChip.isVisible().catch(() => false)) {
      await rsiChip.click();
      await page.waitForTimeout(500);
    }

    await assertCanvasHasContent(page.locator("canvas"), "/research canvas after indicator toggles");
    sentinel.assertClean("/research indicators toggle");
  });

  test("多标的组合回测端到端执行并渲染净值/回撤 ECharts 图表", async ({ page }) => {
    const sentinel = attachErrorSentinel(page);
    await page.goto("/portfolio?allocs=510300.SH:50,700.HK:50&strategy=ema_cross&period=day", {
      waitUntil: "domcontentloaded",
    });
    await page.waitForLoadState("networkidle", { timeout: 10_000 }).catch(() => {});

    const runBtn = page.getByRole("button", { name: /运行多标的组合回测/ }).first();
    await expect(runBtn).toBeVisible();
    await runBtn.click();

    await page.waitForLoadState("networkidle", { timeout: 15_000 }).catch(() => {});
    await assertCanvasHasContent(page.locator("canvas"), "/portfolio ECharts canvas");
    await expect(page.getByText(/组合总收益|总收益|夏普|最大回撤/).first()).toBeVisible();
    sentinel.assertClean("/portfolio E2E run");
  });

  test("策略与标的横评端到端执行并渲染策略排名与图表", async ({ page }) => {
    const sentinel = attachErrorSentinel(page);
    await page.goto("/compare?mode=strategies&symbol=700.HK&period=day", {
      waitUntil: "domcontentloaded",
    });
    await page.waitForLoadState("networkidle", { timeout: 10_000 }).catch(() => {});

    const runBtn = page.getByRole("button", { name: /开始策略 PK/ }).first();
    await expect(runBtn).toBeVisible();
    await runBtn.click();

    await page.waitForLoadState("networkidle", { timeout: 15_000 }).catch(() => {});
    await assertCanvasHasContent(page.locator("canvas"), "/compare ECharts bar chart");
    await expect(page.getByText(/夏普|总收益|排名/).first()).toBeVisible();
    sentinel.assertClean("/compare E2E run");
  });
});
