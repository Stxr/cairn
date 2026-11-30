import { expect, test } from "@playwright/test";
import { IS_LIVE_MODE, assertCanvasHasContent, attachErrorSentinel } from "./helpers";

const ALL_ROUTES = [
  { path: "/markets", titlePart: "全球市场行情" },
  { path: "/research", titlePart: "大盘与历史研究" },
  { path: "/intel", titlePart: "资讯与 AI 投研" },
  { path: "/backtest", titlePart: "单标的回测" },
  { path: "/portfolio", titlePart: "多标的组合回测" },
  { path: "/compare", titlePart: "策略与标的横评" },
  { path: "/grid", titlePart: "参数网格寻优" },
  { path: "/monitor", titlePart: "实时监控看板" },
  { path: "/cache", titlePart: "缓存与配额" },
  { path: "/ops", titlePart: "运维中心" },
  { path: "/system", titlePart: "连接与体检" },
] as const;

test.describe("1. SPA 缓存策略与安全护栏", () => {
  test("index.html 必须禁用浏览器缓存，防止升级后加载旧 bundle", async ({ request }) => {
    const res = await request.get("/markets");
    expect(res.status()).toBe(200);
    const cacheControl = (res.headers()["cache-control"] || "").toLowerCase();
    expect(cacheControl).toContain("no-cache");
    expect(cacheControl).toContain("no-store");
  });

  test("健康检查与总览接口保持 A 股只读硬锁定且不泄露密钥", async ({ request }) => {
    const healthRes = await request.get("/api/health");
    expect(healthRes.status()).toBe(200);
    const health = await healthRes.json();
    expect(health.status).toBe("ok");
    expect(health.cn_hard_locked).toBe(true);

    const ovRes = await request.get("/api/overview");
    expect(ovRes.status()).toBe(200);
    const rawText = await ovRes.text();
    expect(rawText).not.toContain("e2e_secret_must_never_leak");
  });
});

test.describe("2. 十一大工作区全量零报错巡检（Zero-Error Sentinel）", () => {
  test("根路径 / 自动规范化到默认首页 /markets 且无报错", async ({ page }) => {
    const sentinel = attachErrorSentinel(page);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page).toHaveURL(/\/markets$/);
    await expect(page).toHaveTitle(/全球市场行情/);
    await page.waitForTimeout(1_200);
    sentinel.assertClean("root -> /markets");
  });

  for (const route of ALL_ROUTES) {
    test(`工作区 ${route.path} (${route.titlePart}) 加载正常且零报错`, async ({ page }) => {
      const sentinel = attachErrorSentinel(page);
      await page.goto(route.path, { waitUntil: "domcontentloaded" });
      await expect(page).toHaveURL(new RegExp(`${route.path.replace("/", "\\/")}(\\?.*)?$`));
      await expect(page).toHaveTitle(new RegExp(route.titlePart));
      // Wait for initial async fetches & React effects to settle
      // (/monitor opens a persistent SSE stream, so avoid waiting for networkidle there)
      if (route.path !== "/monitor") {
        await page.waitForLoadState("networkidle", { timeout: 8_000 }).catch(() => {});
      }
      await page.waitForTimeout(800);
      // Verify meaningful visible content rendered (not blank page)
      const bodyTextLen = await page.evaluate(() => (document.body.innerText || "").trim().length);
      expect(bodyTextLen, `${route.path} should render non-empty content`).toBeGreaterThan(40);
      sentinel.assertClean(route.path);
    });
  }
});

test.describe("3. 路由别名、深链接、历史导航与持久化回归", () => {
  test("路由别名自动规范化（/global -> /markets, /doctor -> /system, /quota -> /cache）", async ({ page }) => {
    const sentinel = attachErrorSentinel(page);

    await page.goto("/global", { waitUntil: "domcontentloaded" });
    await expect(page).toHaveURL(/\/markets$/);

    await page.goto("/doctor", { waitUntil: "domcontentloaded" });
    await expect(page).toHaveURL(/\/system$/);

    await page.goto("/quota", { waitUntil: "domcontentloaded" });
    await expect(page).toHaveURL(/\/cache(\?.*)?$/);

    sentinel.assertClean("route aliases");
  });

  test("大盘与历史研究深链接加载 K 线 Canvas 且手动选股刷新保留所选标的", async ({ page }) => {
    const sentinel = attachErrorSentinel(page);

    // 1. Deep-link renders chart cleanly without mutating saved user prefs
    await page.goto("/research?symbol=700.HK&period=day", { waitUntil: "domcontentloaded" });
    await expect(page).toHaveTitle(/大盘与历史研究/);
    await assertCanvasHasContent(page.locator("canvas"), "/research deep-link K-line canvas");

    // 2. Clicking a quick index chip persists symbol into localStorage & survives bare reload
    const shChip = page.getByRole("button", { name: /上证指数/ }).first();
    await expect(shChip).toBeVisible();
    await shChip.click();
    await assertCanvasHasContent(page.locator("canvas"), "/research 000001.SH K-line canvas");

    const persisted = await page.evaluate(() => window.localStorage.getItem("cairn.research.prefs.v2") || "");
    expect(persisted).toContain("000001.SH");

    await page.goto("/research", { waitUntil: "domcontentloaded" });
    await assertCanvasHasContent(page.locator("canvas"), "/research reloaded K-line canvas");
    sentinel.assertClean("/research deep-link & persistence");
  });

  test("侧边栏切换与浏览器前进/后退 Keep-Alive 无异常", async ({ page }) => {
    const sentinel = attachErrorSentinel(page);

    await page.goto("/markets", { waitUntil: "domcontentloaded" });
    await page.waitForLoadState("networkidle").catch(() => {});

    // Click sidebar link to Research, then Cache
    await page.locator('a[href^="/research"]').first().click();
    await expect(page).toHaveURL(/\/research/);
    await assertCanvasHasContent(page.locator("canvas"), "sidebar -> /research");

    await page.locator('a[href^="/cache"]').first().click();
    await expect(page).toHaveURL(/\/cache/);

    // Browser Back & Forward
    await page.goBack();
    await expect(page).toHaveURL(/\/research/);
    await page.goForward();
    await expect(page).toHaveURL(/\/cache/);

    sentinel.assertClean("sidebar + history back/forward");
  });
});

test.describe("4. 核心可视化与量化实验室端到端闭环", () => {
  test("全球市场行情展开资产 K 线图、切换周期并验证 Canvas 正常渲染", async ({ page }) => {
    const sentinel = attachErrorSentinel(page);
    await page.goto("/markets", { waitUntil: "domcontentloaded" });
    await page.waitForLoadState("networkidle").catch(() => {});

    // Open an asset K-line panel by clicking the first quote card button containing 上证指数 or 黄金
    const assetCard = page.getByText(/上证指数|黄金\/美元/).first();
    await expect(assetCard).toBeVisible();
    await assetCard.click();

    await assertCanvasHasContent(page.locator("canvas"), "/markets expanded K-line canvas");

    // Verify URL synced asset param
    await expect(page).toHaveURL(/asset=/);
    sentinel.assertClean("/markets expanded chart");
  });

  test("单标的回测端到端执行并渲染 K 线 + ECharts 绩效图表", async ({ page }) => {
    const sentinel = attachErrorSentinel(page);
    await page.goto("/backtest?symbol=700.HK&period=day&strategy=ema_cross", {
      waitUntil: "domcontentloaded",
    });
    await page.waitForLoadState("networkidle").catch(() => {});

    // Click the run backtest button
    const runBtn = page.getByRole("button", { name: /运行单标的回测/ }).first();
    await expect(runBtn).toBeVisible();
    await runBtn.click();

    // Wait for backtest API completion & rendered canvases (Lightweight Charts + ECharts)
    await page.waitForLoadState("networkidle").catch(() => {});
    await assertCanvasHasContent(page.locator("canvas"), "/backtest charts");

    // Verify KPI metrics are visible
    await expect(page.getByText(/总收益|夏普|最大回撤/).first()).toBeVisible();
    sentinel.assertClean("/backtest E2E run");
  });

  test("参数网格寻优端到端执行并渲染热力图", async ({ page }) => {
    test.skip(IS_LIVE_MODE, "Live mode skips compute-heavy grid sweep to keep live server fast");
    const sentinel = attachErrorSentinel(page);
    await page.goto("/grid?symbol=700.HK&period=day&strategy=ema_cross", {
      waitUntil: "domcontentloaded",
    });
    await page.waitForLoadState("networkidle").catch(() => {});

    const runBtn = page.getByRole("button", { name: /启动参数网格寻优/ }).first();
    await expect(runBtn).toBeVisible();
    await runBtn.click();

    await page.waitForLoadState("networkidle").catch(() => {});
    await assertCanvasHasContent(page.locator("canvas"), "/grid ECharts heatmap");
    sentinel.assertClean("/grid E2E run");
  });
});
