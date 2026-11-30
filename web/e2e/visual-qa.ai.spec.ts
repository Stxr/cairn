import { expect } from "@playwright/test";
import { MIDSCENE_STATUS, aiTest } from "./midscene-fixture";
import { assertCanvasHasContent } from "./helpers";

aiTest.describe("Midscene.js AI 视觉与语义 QA 巡检", () => {
  aiTest.skip(
    !MIDSCENE_STATUS.configured,
    "未检测到 MIDSCENE_MODEL_API_KEY 或 ~/.cairn/.env 中的 GEMINI_API_KEY，跳过 AI 视觉巡检",
  );

  aiTest.setTimeout(120_000);

  aiTest("复现验证：/portfolio 选中策略名 vs 帮助弹窗标题/正文 vs 预设模板的跨状态语义一致性", async ({
    page,
    aiQuery,
    aiAssert,
  }) => {
    await page.goto("/portfolio", { waitUntil: "domcontentloaded" });
    await page.waitForLoadState("networkidle", { timeout: 10_000 }).catch(() => {});

    // Step 1 (弹窗打开前): 让 Midscene 视觉读取当前下拉框中选中的策略名与预设模板卡片
    const beforeState = await aiQuery<{
      selectedStrategyName: string;
      templateLabels: string[];
    }>(
      '{ selectedStrategyName: string, templateLabels: string[] }, 读取页面左侧「组合统一策略」下拉框当前选中的策略完整名称，以及页面上方所有预设组合模板按钮的标题文案',
    );
    console.log("[Midscene Step 1 - Before Popover]:", JSON.stringify(beforeState, null, 2));

    // Step 2: 同时读取 "?" 按钮的原生 title 悬停提示，并点击打开帮助弹窗
    const helpBtn = page
      .locator("label, div")
      .filter({ hasText: /^组合统一策略/ })
      .locator("button")
      .first();
    await expect(helpBtn).toBeVisible();
    const nativeTooltipTitle = (await helpBtn.getAttribute("title")) || "";
    console.log("[Native HTML title Tooltip]:", nativeTooltipTitle);

    await helpBtn.click();
    await page.waitForTimeout(400);

    // Step 3 (弹窗打开后): 让 Midscene 视觉审查弹窗标题与正文，并对照 Step 1 看到的选中策略名判断矛盾
    const afterAudit = await aiQuery<{
      popoverTitle: string;
      popoverDimensionsMentioned: string;
      inconsistencies: string[];
    }>(
      `{ popoverTitle: string, popoverDimensionsMentioned: string, inconsistencies: string[] }, 刚才未打开弹窗前，左侧「组合统一策略」下拉框选中的策略名是「${beforeState.selectedStrategyName}」，悬停提示 title 是「${nativeTooltipTitle}」，页面上方预设模板包含 ${JSON.stringify(beforeState.templateLabels)}。请阅读现在打开的帮助弹窗标题和正文，列出所有在名称、维度数量、仓位分档描述上前后不一致或自相矛盾的地方。`,
    );
    console.log("[Midscene Step 3 - Popover Semantic Audit]:", JSON.stringify(afterAudit, null, 2));

    // Step 4: 通用视觉+语义断言（不含任何硬编码 Bug 字眼，只传 Step 1 实时看到的策略名）
    await aiAssert(
      `现在打开的帮助弹窗标题、弹窗正文描述（含维度数与选票权重），以及悬停提示「${nativeTooltipTitle}」，都与下拉框当前选中的策略「${beforeState.selectedStrategyName}」完全一致，不存在维度数量或策略名称前后矛盾`,
    );
  });

  aiTest("对照组（正常页面）：/markets 全球市场行情布局与展开 K 线图视觉健康", async ({
    page,
    aiAssert,
  }) => {
    await page.goto("/markets", { waitUntil: "domcontentloaded" });
    await page.waitForLoadState("networkidle", { timeout: 10_000 }).catch(() => {});

    const assetCard = page.getByText(/上证指数|黄金\/美元/).first();
    await expect(assetCard).toBeVisible();
    await assetCard.click();

    const canvases = page.locator("canvas");
    await assertCanvasHasContent(canvases, "/markets K-line for AI QA");

    // Scroll the expanded K-line chart into the viewport so the VLM actually sees the candlesticks
    await canvases.first().scrollIntoViewIfNeeded();
    await page.waitForTimeout(300);

    await aiAssert(
      "这是一个暗色主题的金融行情终端页面，当前视野内展开的 K 线图正常绘制了蜡烛图、均线/指标与价格时间坐标轴，界面无空白塌陷、乱码或明显报错弹窗",
    );
  });
});
