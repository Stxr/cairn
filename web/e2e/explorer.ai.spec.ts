import fs from "node:fs";
import path from "node:path";
import type { Page } from "@playwright/test";
import { MIDSCENE_STATUS, aiTest } from "./midscene-fixture";
import { attachErrorSentinel } from "./helpers";

interface WorkspaceTarget {
  path: string;
  name: string;
  exploreHint: string;
}

/**
 * Full workspace catalog for autonomous human-like QA exploration.
 * No bug-specific assertions — every page runs the exact same generic human QA loop.
 */
const WORKSPACES: readonly WorkspaceTarget[] = [
  {
    path: "/markets",
    name: "全球市场行情",
    exploreHint: "尝试点击某个行情卡片展开 K 线图并切换周期，或点开一个「?」帮助按钮查看说明",
  },
  {
    path: "/research",
    name: "大盘与历史研究",
    exploreHint: "尝试切换一个技术指标芯片或周期/指数快捷按钮，查看 K 线图与指标变化",
  },
  {
    path: "/intel",
    name: "资讯与 AI 投研",
    exploreHint: "尝试浏览市场温度、资讯列表或切换子视图（严禁点击消耗真实 AI 研判或修改配置按钮）",
  },
  {
    path: "/backtest",
    name: "单标的回测",
    exploreHint: "尝试点击策略旁的「?」帮助按钮查看说明，并检查回测参数区与结果图表/KPI",
  },
  {
    path: "/portfolio",
    name: "多标的组合回测",
    exploreHint: "尝试点击「组合统一策略」旁的「?」帮助按钮查看解读，并检查预设模板与参数说明",
  },
  {
    path: "/compare",
    name: "策略与标的横评",
    exploreHint: "尝试切换横评模式标签或点击某个「?」帮助图标，检查对比配置与说明文案",
  },
  {
    path: "/grid",
    name: "参数网格寻优",
    exploreHint: "尝试查看策略与 X/Y 参数轴配置、点击一个「?」帮助按钮，检查文案与布局",
  },
  {
    path: "/monitor",
    name: "实时监控看板",
    exploreHint: "仅做只读浏览：尝试切换信号/订单/事件子标签（严禁点击启动/停止监控、删除观察池或发送测试通知）",
  },
  {
    path: "/cache",
    name: "缓存与配额",
    exploreHint: "仅做只读浏览：尝试在搜索框筛选或查看缓存水位与配额账本（严禁点击在线同步/补登按钮）",
  },
  {
    path: "/ops",
    name: "运维中心",
    exploreHint: "仅做只读浏览：查看守护状态、定时任务、缺口扫描与错误日志（严禁点击安装/卸载定时任务、补洞、备份或告警测试）",
  },
  {
    path: "/system",
    name: "连接与体检",
    exploreHint: "仅做只读浏览：检查连接状态、OAuth/Token 配置显示与密钥脱敏（严禁修改凭证或发起授权）",
  },
];

interface Finding {
  severity: "P0" | "P1" | "P2";
  category: string;
  title: string;
  detail: string;
  repro: string;
}

interface PageExploreReport {
  route: string;
  name: string;
  checkedAt: string;
  actionsTaken: string[];
  runtimeErrors: {
    pageErrors: string[];
    consoleErrors: string[];
    serverErrors: string[];
    clientErrors: string[];
  };
  findings: Finding[];
  overallImpression: string;
}

/**
 * Extracts compact visible UI metadata (including native HTML `title` tooltips that
 * headless Chromium does not paint into screenshots) so the VLM can cross-check them
 * against what it visually sees on screen.
 */
async function collectVisibleUiContext(page: Page): Promise<string> {
  return page.evaluate(() => {
    const isVisible = (el: Element): boolean => {
      const rect = el.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return false;
      const style = window.getComputedStyle(el);
      return style.visibility !== "hidden" && style.display !== "none" && style.opacity !== "0";
    };

    const tooltips: string[] = [];
    for (const el of Array.from(document.querySelectorAll("[title]"))) {
      if (!isVisible(el)) continue;
      const t = (el.getAttribute("title") || "").trim();
      if (t && !tooltips.includes(t)) tooltips.push(t);
      if (tooltips.length >= 25) break;
    }

    const selects: string[] = [];
    for (const sel of Array.from(document.querySelectorAll("select"))) {
      if (!isVisible(sel)) continue;
      const opt = (sel as HTMLSelectElement).selectedOptions?.[0]?.textContent?.trim();
      if (opt) selects.push(opt);
    }

    const customSelectBtns: string[] = [];
    for (const btn of Array.from(document.querySelectorAll('button[aria-haspopup="listbox"]'))) {
      if (!isVisible(btn)) continue;
      const txt = (btn.textContent || "").trim().replace(/\s+/g, " ");
      if (txt) customSelectBtns.push(txt.slice(0, 80));
    }

    return JSON.stringify(
      {
        url: window.location.pathname + window.location.search,
        pageTitle: document.title,
        selectedControls: [...selects, ...customSelectBtns].slice(0, 15),
        nativeTitleTooltips: tooltips,
      },
      null,
      2,
    );
  });
}

function getSelectedWorkspaces(): WorkspaceTarget[] {
  const filterRaw = process.env.CAIRN_EXPLORE_PAGES?.trim();
  if (!filterRaw) return [...WORKSPACES];
  const wanted = new Set(
    filterRaw
      .split(",")
      .map((s) => s.trim().toLowerCase())
      .filter(Boolean),
  );
  return WORKSPACES.filter(
    (w) => wanted.has(w.path.toLowerCase()) || wanted.has(w.path.slice(1).toLowerCase()),
  );
}

const REPORT_DIR = path.resolve(process.cwd(), "midscene_run", "explore");

aiTest.describe("Midscene.js 全站自主探索式 AI QA（模拟真人点击挑刺）", () => {
  aiTest.skip(
    !MIDSCENE_STATUS.configured,
    "未检测到 MIDSCENE_MODEL_API_KEY 或 ~/.cairn/.env 中的 GEMINI_API_KEY，跳过自主 AI 探索",
  );

  aiTest.setTimeout(180_000);

  aiTest.beforeAll(() => {
    fs.mkdirSync(REPORT_DIR, { recursive: true });
  });

  for (const target of getSelectedWorkspaces()) {
    aiTest(`自主探索巡检：${target.path} (${target.name})`, async ({ page, aiAct, aiQuery }) => {
      const sentinel = attachErrorSentinel(page);
      const actionsTaken: string[] = [];

      await page.goto(target.path, { waitUntil: "domcontentloaded" });
      if (target.path !== "/monitor") {
        await page.waitForLoadState("networkidle", { timeout: 10_000 }).catch(() => {});
      }
      await page.waitForTimeout(900);

      // 1. Capture pre-interaction UI context (including native tooltips & selected labels)
      const beforeUiCtx = await collectVisibleUiContext(page);

      // 2. Ask Midscene AI to autonomously perform 1 safe human-like read-only exploration action
      try {
        await aiAct(
          `你正在对「${target.name}」页面做真人探索式 QA 测试。请执行 1 次安全的只读探索点击：${target.exploreHint}。安全铁律：严禁点击删除、移除、清空、保存配置、启动/停止监控、发测试通知、安装/卸载定时任务、执行同步或备份等会修改数据的按钮；如果没有合适的只读按钮可点，只需轻轻向下滚动查看页面下方内容即可。`,
        );
        actionsTaken.push(`AI 自主探索交互 (${target.exploreHint})`);
      } catch (err) {
        const msg = err instanceof Error ? err.message.slice(0, 180) : String(err);
        actionsTaken.push(`AI 交互尝试异常（继续视觉审查）: ${msg}`);
      }
      await page.waitForTimeout(700);

      // 3. Capture post-interaction UI context
      const afterUiCtx = await collectVisibleUiContext(page);

      // 4. Unified generic VLM QA audit — zero hardcoded bug hints!
      const qaResult = await aiQuery<{
        findings: Finding[];
        overallImpression: string;
      }>(
        `{ findings: Array<{ severity: "P0" | "P1" | "P2", category: string, title: string, detail: string, repro: string }>, overallImpression: string },
你是一名挑剔的资深金融终端 QA 工程师，正在验收「${target.name} (${target.path})」页面。
请结合当前截图与交互前后的页面原生提示/选中控件上下文，只报告**真实、具体、有证据**的问题（不要编造，没问题就返回空数组 findings: []）：

重点排查 4 类问题：
1. 文案与语义矛盾（如选中策略名、原生 title 悬停提示、帮助弹窗标题/正文、预设模板、空状态说明之间的名称/维度数字/仓位分档不一致）
2. 数据与图表异常（如明显假数据、NaN/undefined/Invalid Date、空白图表、报错红条、断崖异常）
3. 视觉与排版缺陷（如文字严重重叠遮挡、关键文字截断看不清、暗色主题文字对比度极差、按钮/卡片溢出变形）
4. 交互与可用性问题（如点开弹窗后内容不匹配或错位、状态不同步）

严重度定义：
- P0: 功能崩溃/白屏/明显错误数据/密钥泄露
- P1: 明确的文案逻辑自相矛盾、图表显示异常、交互明显异常
- P2: 轻微视觉遮挡、截断或措辞小瑕疵

交互前页面控件与原生 title 上下文：
${beforeUiCtx}

交互后页面控件与原生 title 上下文：
${afterUiCtx}`,
      );

      const pageReport: PageExploreReport = {
        route: target.path,
        name: target.name,
        checkedAt: new Date().toISOString(),
        actionsTaken,
        runtimeErrors: {
          pageErrors: [...sentinel.report.pageErrors],
          consoleErrors: [...sentinel.report.consoleErrors],
          serverErrors: sentinel.report.serverErrors.map(
            (e) => `${e.status} ${e.method} ${e.url} :: ${e.bodyPreview}`,
          ),
          clientErrors: sentinel.report.clientErrors.map(
            (e) => `${e.status} ${e.method} ${e.url} :: ${e.bodyPreview}`,
          ),
        },
        findings: Array.isArray(qaResult?.findings) ? qaResult.findings : [],
        overallImpression: qaResult?.overallImpression || "",
      };

      const slug = target.path.replace(/^\//, "").replace(/[^a-z0-9_-]/gi, "_") || "root";
      fs.writeFileSync(
        path.join(REPORT_DIR, `${slug}.json`),
        JSON.stringify(pageReport, null, 2),
        "utf-8",
      );

      console.log(
        `\n[AI Explorer ${target.path} (${target.name})] findings=${pageReport.findings.length}, runtime5xx=${pageReport.runtimeErrors.serverErrors.length}\n` +
          pageReport.findings
            .map((f) => `  - [${f.severity}][${f.category}] ${f.title}: ${f.detail}`)
            .join("\n"),
      );

      // Fail only on hard runtime errors (5xx / uncaught pageerror); P1/P2 visual/copy findings are collected into the full report!
      sentinel.assertClean(`AI Explorer ${target.path}`);
    });
  }

  aiTest.afterAll(() => {
    if (!fs.existsSync(REPORT_DIR)) return;
    const files = fs
      .readdirSync(REPORT_DIR)
      .filter((f) => f.endsWith(".json"))
      .sort();
    const reports: PageExploreReport[] = files.map((f) =>
      JSON.parse(fs.readFileSync(path.join(REPORT_DIR, f), "utf-8")),
    );

    const lines: string[] = [
      `# Cairn Web 全站自主 AI 探索 QA 巡检报告`,
      ``,
      `- 生成时间：${new Date().toISOString()}`,
      `- 巡检页面数：${reports.length}`,
      `- 发现问题总数：${reports.reduce((acc, r) => acc + r.findings.length, 0)}`,
      ``,
      `## 按页面明细`,
      ``,
    ];

    for (const rep of reports) {
      lines.push(`### ${rep.route}（${rep.name}）`);
      lines.push(`- 总体观感：${rep.overallImpression || "无"}`);
      const rtErrCount =
        rep.runtimeErrors.pageErrors.length +
        rep.runtimeErrors.consoleErrors.length +
        rep.runtimeErrors.serverErrors.length +
        rep.runtimeErrors.clientErrors.length;
      lines.push(`- 运行时/接口异常数：${rtErrCount}`);
      if (rep.findings.length === 0) {
        lines.push(`- 视觉/语义发现：未发现明显问题`);
      } else {
        for (const f of rep.findings) {
          lines.push(`- **[${f.severity}][${f.category}] ${f.title}**：${f.detail}`);
          if (f.repro) lines.push(`  - 复现：${f.repro}`);
        }
      }
      lines.push("");
    }

    fs.writeFileSync(path.join(REPORT_DIR, "report.md"), lines.join("\n"), "utf-8");
  });
});
