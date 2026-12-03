/**
 * Beginner-friendly Chinese glossary for strategies, technical indicators, and backtest KPIs.
 * Used by `?` HelpPopover buttons across Backtest, Market Research, Compare, and Grid pages.
 */

export interface HelpEntry {
  title: string;
  subtitle?: string;
  badge?: string;
  summary: string;
  sections: {
    label: string;
    text: string;
  }[];
  tip?: string;
}

export interface CommonIndicatorOption {
  id: string;
  label: string;
  shortDesc: string;
  pane: "main" | "sub";
}

export const COMMON_INDICATOR_OPTIONS: CommonIndicatorOption[] = [
  { id: "ma", label: "MA 均线", shortDesc: "5 / 10 / 20 / 60", pane: "main" },
  { id: "ema", label: "EMA 指数均线", shortDesc: "12 / 26 / 60", pane: "main" },
  { id: "boll", label: "BOLL 布林带", shortDesc: "20, 2σ 通道", pane: "main" },
  { id: "vwap", label: "VWAP 均价线", shortDesc: "机构成本线", pane: "main" },
  { id: "vol", label: "VOL 成交量", shortDesc: "量柱 + MA5/20", pane: "sub" },
  { id: "macd", label: "MACD", shortDesc: "12, 26, 9", pane: "sub" },
  { id: "rsi", label: "RSI 强弱", shortDesc: "14 周期", pane: "sub" },
  { id: "kdj", label: "KDJ 随机", shortDesc: "9, 3, 3", pane: "sub" },
  { id: "mfi", label: "MFI 资金流", shortDesc: "量价版 RSI", pane: "sub" },
  { id: "rvol", label: "RVOL 量比", shortDesc: "放量倍数", pane: "sub" },
];

export const STRATEGY_GLOSSARY: Record<string, HelpEntry> = {
  vwap_reversion: {
    title: "VWAP 量价通道回归",
    subtitle: "vwap_reversion",
    badge: "量价结合 · 均值回归",
    summary: "把机构当天的平均成交成本线（VWAP）当作“橡皮筋中心”，价格跌离太远且成交量放大时低吸，弹回均价线或涨过头上轨时止盈。",
    sections: [
      {
        label: "什么时候买 / 卖",
        text: "买入：价格明显跌破 VWAP 下轨，同时量比（RVOL）放大说明有承接盘进场。卖出：价格反弹回归 VWAP 中轨/上轨，或跌破保护条件止损。",
      },
      {
        label: "适合什么行情",
        text: "适合流动性好、日内来回拉锯的震荡行情（如大盘指数 ETF、苹果、腾讯、英伟达 5m / 15m 分钟线）。",
      },
      {
        label: "关键参数怎么调",
        text: "通道倍数越大 → 交易次数越少但每次偏离越极端；量比阈值越高 → 过滤掉缩量阴跌，只抓放量抄底。",
      },
    ],
    tip: "新手避坑：遇到重大利空引发单边暴跌时，“抄底回归”可能会接飞刀，回测时重点看「最大回撤」。",
  },
  overnight_intraday_div: {
    title: "隔夜-日内背离低吸",
    subtitle: "overnight_intraday_div",
    badge: "短线因子 · 隔夜机构流",
    summary:
      "将日线收益拆解为「隔夜收益（机构/财报信息流）」与「日内收益（散户情绪/盘中洗盘）」，在近 N 日隔夜持续强于日内且当日盘中再次回撤时低吸，3~5 日或日内强势修复时止盈。",
    sections: [
      {
        label: "目标研究标的与周期",
        text: "专用于日线（day）。实证重点研究标的：SNDK.US（闪迪）、USAR.US、TSLA.US、PLTR.US、6869.HK（长飞光纤）、981.HK（中芯国际）等高波动科技/存储/成长股。",
      },
      {
        label: "什么时候买 / 卖",
        text: "买入：近 N 日累计(隔夜-日内)收益差 ≥ 下限且当日隔夜强于日内。卖出：持仓满设定天数、单日日内涨幅达到修复止盈线，或触及可选硬止损。",
      },
    ],
    tip: "避坑提示：不建议单独用于 2x 杠杆 ETF（如 7709.HK / 7747.HK）或极低流动性仙股；杠杆 ETF 请优先使用「高波防损耗快趋势」或「VPA 量价动能突破」。",
  },
  trend_pullback_swing: {
    title: "强势趋势回踩短线",
    subtitle: "trend_pullback_swing",
    badge: "短线因子 · 趋势回踩",
    summary:
      "在主趋势均线（EMA20）保持向上的前提下，捕捉 1~3 日 ATR 波动率归一化回撤或极低收盘位置（IBS）的洗盘低点，反弹至高 IBS 或持有期满快速止盈，兼顾高胜率与低回撤。",
    sections: [
      {
        label: "目标研究标的与周期",
        text: "专用于日线（day）。实证重点研究标的：MU.US（美光科技）、SNDK.US（闪迪）、PLTR.US、6869.HK（长飞光纤）、7226.HK（南方两倍做多恒生科技）。",
      },
      {
        label: "什么时候买 / 卖",
        text: "买入：收盘价守住 EMA 趋势线附近，同时近 3 日回撤超过设定 ATR 倍数或当日 IBS 低于低吸阈值。卖出：反弹至高 IBS、满最大持有天数或收盘跌破趋势保护位止损。",
      },
    ],
    tip: "实盘特征：在 MU.US 等趋势清晰的高波科技股上可大幅压缩最大回撤并维持较高胜率；单边熊市下跌段会自动减少交易频次。",
  },
  fast_trend_guard: {
    title: "高波防损耗快趋势",
    subtitle: "fast_trend_guard",
    badge: "短线风控 · 杠杆防损耗 + 防崩止损",
    summary:
      "专为年化波动率 80%–190% 的 2x 杠杆 ETF 与超高弹性科技股设计：EMA5/EMA20 右侧确认 + 浮盈安全垫过滤洗盘 + 均线死叉/ATR 深破离场，并内置高潮期与全天候盘中移动止损（STOP_PRICE），主升浪多吃肉、见顶闪崩及时逃。",
    sections: [
      {
        label: "目标研究标的与周期",
        text: "专用于日线（day）。实证重点研究标的：7709.HK（南方东英两倍做多 SK 海力士）、7747.HK（南方两倍做多三星电子）、AGQ.US（2x 做多白银 ETF）、SNDK.US（闪迪）、MU.US（美光科技）、6869.HK（长飞光纤）。",
      },
      {
        label: "什么时候买 / 卖",
        text: "买入：快线 EMA5 高于慢线 EMA20 且收盘站稳快线；乖离在满仓阈值内满仓，超出时先半仓试探并在乖离收敛后补满。卖出：未达浮盈安全垫前破慢线即止损；坐稳主升浪后仅在快慢线死叉或深破 EMA慢线-k×ATR14 时离场；若进入加速高潮（乖离≥35%）或开启常驻防崩止损，自动在主图绘制盘中移动止损线 STOP_PRICE，盘中触及即自动止损。",
      },
    ],
    tip: "实盘与对比技巧：将急跌深破 ATR 倍数、高潮移动止损、常驻防崩止损设为 0 并将慢线调回 15，即可一键对比旧版单日破慢线逻辑；港美股实盘可将推送的 STOP_PRICE 挂为券商端 MIT 触价单防跳空闪崩。",
  },
  open_momentum_intraday: {
    title: "日内开盘动量（零隔夜）",
    subtitle: "open_momentum_intraday",
    badge: "短线高频 · 零隔夜风险",
    summary:
      "统计每个交易日开盘前 N 分钟（默认 15m）涨幅，确认盘初机构资金单边定调后顺势做多，盘中附带硬止损保护，并于收盘前 5 分钟强制平仓，彻底剥离隔夜跳空风险。",
    sections: [
      {
        label: "目标研究标的与周期",
        text: "专用于美股/港股 T+0 日内分钟线（1m / 5m）。实证重点研究标的：SNDK.US（闪迪）、TSLA.US（特斯拉）、6869.HK（长飞光纤）、7709.HK（仅建议日线多头阶段顺势配合）。",
      },
      {
        label: "什么时候买 / 卖",
        text: "买入：开盘前 N 分钟窗口结束时涨幅落在最小~最大阈值区间内。卖出：触发盘中硬止损，或于收盘前指定分钟（如 15:55）强制平仓。",
      },
    ],
    tip: "避坑提示：不适用于 A 股 T+1 市场，也不适用于盘初更容易均值回归的 MU.US / NVDA.US / GOOGL.US；请务必在 1m 或 5m 分钟线周期下使用。",
  },
  vpa_breakout: {
    title: "VPA 量价动能突破",
    subtitle: "vpa_breakout",
    badge: "量价结合 · 趋势突破",
    summary: "经典“放量突破才算真突破”思路：只有当价格创出近期新高、成交量显著放大且资金流（CMF）净流入时才顺势追进。",
    sections: [
      {
        label: "什么时候买 / 卖",
        text: "买入：收盘价突破唐奇安通道上轨（近 N 根最高价）+ 相对量比达标 + CMF 资金流为正。卖出：跌破移动止损通道下轨或资金显著流出。",
      },
      {
        label: "适合什么行情",
        text: "适合单边主升浪、财报季放量突破或大盘趋势行情（15m / 1h / 日线效果通常比 1m 更稳）。",
      },
      {
        label: "关键参数怎么调",
        text: "突破周期越长 → 信号越少但抓的是大波段；量比倍数越高 → 越能过滤假突破，但可能错过缩量慢牛。",
      },
    ],
    tip: "新手避坑：在窄幅横盘震荡市里，突破策略容易出现“刚突破买进去就跌回来”的反复小亏（胜率偏低，靠大赚小亏取胜）。",
  },
  mfi_flow: {
    title: "MFI 资金流量共振",
    subtitle: "mfi_flow",
    badge: "量价结合 · 波段共振",
    summary: "用“带成交量权重的 RSI（MFI）”判断资金是否过度恐慌或狂热，同时用长期 EMA 均线顺大势过滤，做到“大趋势向上时逢恐慌低吸”。",
    sections: [
      {
        label: "什么时候买 / 卖",
        text: "买入：MFI 跌到低位（如 <20~30 超卖区）后拐头向上，且配合量比确认资金回流（顺势模式还会要求价格站稳 EMA 趋势线）。卖出：MFI 冲入高位超买区（如 >75~80）获利了结。",
      },
      {
        label: "适合什么行情",
        text: "适合慢牛回调或宽幅波段行情，比如纳指/道指、科技龙头股的 15m / 1h / 日线。",
      },
      {
        label: "关键参数怎么调",
        text: "超卖阈值调低（如 20）更保守；趋势 EMA 周期越长（如 30/50），过滤逆势抄底的能力越强。",
      },
    ],
    tip: "新手避坑：MFI 指标在强单边拉升中会长时间停在 80 以上，可能让你卖飞主升浪的后半段。",
  },
  ai_fusion: {
    title: "AI 量价资讯融合",
    subtitle: "ai_fusion",
    badge: "AI 融合 · 多维研判",
    summary: "先把 K 线量价拐点筛出来，再把当前时点的技术特征 + 历史上已经发布的长桥资讯交给大模型综合投票，决定买入、卖出还是观望。",
    sections: [
      {
        label: "什么时候买 / 卖",
        text: "只在放量或资金流拐点触发 AI（避免每根 K 线都调用），AI 输出 BUY/SELL 且置信度超过设定阈值才真正下单。",
      },
      {
        label: "防作弊保障",
        text: "严格过滤「发布时间 ≤ 当前 K 线时间」的资讯，绝不偷看未来新闻（零未来函数）。",
      },
      {
        label: "适合什么行情",
        text: "适合消息面驱动明显的个股（财报、政策、行业催化），如科技股、港股互联网龙头。",
      },
    ],
    tip: "新手提示：该策略需要配置 AI API Key，且受冷却期和最大调用次数保护，不支持 200 组参数网格暴力扫描。",
  },
  macro_all_weather: {
    title: "五维宏观全天候打分卡",
    subtitle: "macro_all_weather",
    badge: "宏观经济 · 全天候多因子",
    summary:
      "五维正交中国宏观经济全天候择时模型：股债性价比 ERP（估值赔率）+ M1 同比 3 个月拐头（货币活性）+ 社融信用脉冲（信用周期）+ 300ETF 国家队资金流/MA60 趋势（场内资金）+ CPI-PPI 盈利剪刀差（中下游盈利周期），五张选票等权投票决定 0%~100% 仓位（每项 +20%）。",
    sections: [
      {
        label: "五个支柱怎么打分",
        text: "1) ERP ≥ 5.0%（1/PE − 10Y国债）；2) M1 同比近 3 个月拐头向上；3) 社融滚动 12M 信用脉冲向上；4) 国家队脉冲护航或标的站上 MA60；5) CPI − PPI 剪刀差 ≥ 0%（中下游利润扩张/宽松窗口）。遇 300ETF 猛卖（Δ20d ≤ -0.15%）强制清仓至 0%。",
      },
      {
        label: "严格零未来函数滞后",
        text: "月频宏观数据（M1、社融次月 18 日；CPI/PPI 次月 15 日）均按真实公布节奏顺延生效，彻底杜绝用未公布数据偷看未来的伪回归。",
      },
      {
        label: "灵活降维与兼容模式",
        text: "缺少 CPI/PPI 数据或将「启用CPI-PPI盈利支柱」设为 0 时自动退化为四维模型（每项 +25%）；再关闭「启用资金/趋势支柱」则切为纯宏观因子决策。",
      },
    ],
    tip: "在有无国家队托市的两个时代均表现稳健，最推荐搭配「多标的组合回测」做 50% 沪深300 + 50% 创业板/科创50 日线配置。",
  },
  us_macro_all_weather: {
    title: "美股五维利率全天候打分卡",
    subtitle: "us_macro_all_weather",
    badge: "美股宏观 · 利率全天候",
    summary:
      "面向美股宽基与成长龙头（SPY / QQQ / 科技股）的五维零未来函数宏观全天候择时模型：52W-4W 国库券斜率 + 2Y 利率冲击 + TIPS 实际利率 + 10Y-2Y 收益率曲线 + 右侧均线趋势，等权投票决定 0%~100% 仓位。",
    sections: [
      {
        label: "五个支柱怎么看",
        text: "结合美债短端降息预期、2Y 利率上行压力、10Y TIPS 实际利率松紧度、10Y-2Y 曲线形态与标的 MA 趋势综合打分；右侧均线设为 0 时退化为纯美债宏观四维模型。",
      },
    ],
    tip: "建议用于美股宽基 ETF（SPY.US / QQQ.US）日线回测，避免在高波动小盘股上过度解读宏观利率信号。",
  },
  gold_macro_all_weather: {
    title: "黄金五维宏观+Decision全天候",
    subtitle: "gold_macro_all_weather",
    badge: "黄金宏观 · Decision融合",
    summary:
      "专为美股黄金 ETF（GLD.US）及跨境黄金设计的零未来函数宏观全天候策略：美联储短端斜率/2Y-DFF 转向信号 + 2Y 利率冲击 + 10Y-2Y 熊平防护 + 5Y5Y 远期通胀逼鹰防护 + 右侧 MA60 与 RV20 波动率过热刹车 + Gemini Decision 1 鹰鸽概率修正（Overlay ±20%）。",
    sections: [
      {
        label: "宏观底盘 + 消息面修正如何配合",
        text: "前四维美债与通胀支柱 + MA60 负责 75%~80% 的慢变量仓位底盘；当 20 日年化波动率超过 24% 时触发过热刹车防抛物线见顶；Gemini Decision 1 根据 FOMC 官方声明与金十雷达的边际转鹰/转鸽概率叠加 ±20% 修正。",
      },
      {
        label: "优雅降级机制",
        text: "无 FRED 数据时自动退回本地 10Y 盈亏平衡通胀；无 Decision 缓存或将修正设为 0 时自动退化为纯宏观+技术模型。",
      },
    ],
    tip: "最推荐用于 GLD.US 日线回测与盘后监控；空仓资金可停泊于短债 ETF（如 SGOV）进一步增厚夏普。",
  },
  cross_asset_rotation: {
    title: "跨资产 ETF 抗溢价动量轮动",
    subtitle: "cross_asset_rotation",
    badge: "跨资产 · 抗溢价动量",
    summary:
      "横跨 A 股宽基、美股/港股/黄金/债券等跨市场 ETF 的趋势动量轮动模型，引入盘中/日频折溢价过滤机制，避免在高溢价位置追买跨境 ETF。",
    sections: [
      {
        label: "核心风控逻辑",
        text: "仅在动量趋势向上且场内溢价率处于安全阈值内时持有，遇到极端高溢价或趋势跌破均线时主动降仓回避。",
      },
    ],
    tip: "最适合搭配「多标的组合回测」同时配置 A 股、美股、黄金与国债 ETF，分散单一市场回撤。",
  },
  etf_flow_regime: {
    title: "300ETF 宏观资金流双引擎",
    subtitle: "etf_flow_regime",
    badge: "宏观资金 · 分仓择时",
    summary:
      "基于四大头部沪深300 ETF（510300/510310/510330/159919）占沪深300流通市值比，识别国家队逆周期托底与撤退指纹，并与标的自身均线趋势组合成 0% / 50% / 100% 三档动态仓位。",
    sections: [
      {
        label: "什么时候加仓 / 减仓",
        text: "左侧托底（默认 50% 仓位）：近 20 日 300ETF 占比跳升 ≥ +0.15% 触发护航，跌破 -0.10% 或满 240 日撤离。右侧趋势（默认 50% 仓位）：标的收盘价站上 MA60 持有。强风控：占比 20 日回落 ≤ -0.15% 强制清仓至 0%。",
      },
      {
        label: "适合什么标的与周期",
        text: "专用于 A 股宽基 ETF 日线（day），如 510300.SH、159915.SZ、588000.SH、510500.SH；配合「多标的组合回测」50% 300 + 50% 创业板/科创50 效果最均衡。",
      },
      {
        label: "如何切换纯脉冲狙击模式",
        text: "把「右侧均线周期」设为 0 且「脉冲引擎仓位」设为 1.0，即切换为只在国家队大买窗口出手的纯脉冲狙击模式。",
      },
    ],
    tip: "该策略严格按交易日点对点读取本地宏观看板数据（零未来函数），建议在「日线（day）」周期下使用。",
  },
  ema_cross: {
    title: "EMA 双均线交叉",
    subtitle: "ema_cross",
    badge: "经典技术 · 趋势跟踪",
    summary: "最经典的量化入门策略：短期均线向上穿过长期均线（金叉）说明近期势头转强就买；向下穿破（死叉）说明势头转弱就卖。",
    sections: [
      {
        label: "什么时候买 / 卖",
        text: "买入：快线（如 EMA_10）上穿慢线（如 EMA_30）形成金叉，若设了量比过滤则要求放量确认。卖出：快线下穿慢线形成死叉平仓。",
      },
      {
        label: "适合什么行情",
        text: "大趋势明确、走势流畅的标的；新手第一次理解「量化策略回测」最推荐从它开始练手。",
      },
      {
        label: "关键参数怎么调",
        text: "快慢线周期越短 → 反应越灵敏但假信号越多；周期越长 → 更稳重但进出场会慢半拍。",
      },
    ],
    tip: "新手避坑：均线天生有滞后性，在横盘震荡期会频繁金叉死叉导致“来回挨耳光”，可以通过提高周期或搭配趋势股改善。",
  },
  orb_breakout: {
    title: "ORB 开盘区间突破",
    subtitle: "orb_breakout",
    badge: "经典技术 · 日内动量",
    summary: "华尔街经典的日内策略：先观察每天开盘前几根 K 线的最高价和最低价（多空试探区间），随后谁放量把区间打穿就顺着方向做。",
    sections: [
      {
        label: "什么时候买 / 卖",
        text: "买入：开盘观察期结束后，价格放量突破开盘区间上沿（ORB_HIGH）。卖出：跌破区间下沿止损，或按规则在尾盘平仓。",
      },
      {
        label: "适合什么行情",
        text: "仅适合日内分钟线（1m / 5m / 15m），特别是开盘波动剧烈的美股与港股活跃标的。",
      },
      {
        label: "关键参数怎么调",
        text: "开盘观察 K 线数（如 5m 选 6 根即前 30 分钟）决定了参考区间的宽窄。",
      },
    ],
    tip: "新手避坑：日线/周线没有“开盘前 N 分钟”的概念，请务必在分钟级周期（1m / 5m / 15m）下使用该策略。",
  },
  rsi_reversion: {
    title: "RSI + 布林带均值回归",
    subtitle: "rsi_reversion",
    badge: "经典技术 · 超跌反弹",
    summary: "双保险“低买高卖”策略：只有当价格跌穿布林带下轨（跌得太偏离均值）并且 RSI 进入超卖区（跌得太猛）时才出手低吸。",
    sections: [
      {
        label: "什么时候买 / 卖",
        text: "买入：价格触及或跌破布林带下轨 + RSI 低于超卖线（如 30）。卖出：RSI 回到超买线（如 70）或价格触及布林带上轨。",
      },
      {
        label: "适合什么行情",
        text: "箱体震荡、大盘指数或稳健蓝筹股的波段高抛低吸。",
      },
      {
        label: "关键参数怎么调",
        text: "布林带倍数调大（如 2.2）或 RSI 超卖线调低（如 25）会大幅减少出手频率，提高单次胜率。",
      },
    ],
    tip: "新手避坑：碰到持续阴跌的弱势股，RSI 可能一直钝化在 30 以下，切忌盲目扛单。",
  },
};

export function getStrategyHelp(strategyType: string, fallbackName?: string, fallbackDesc?: string): HelpEntry {
  const hit = STRATEGY_GLOSSARY[strategyType.toLowerCase()];
  if (hit) {
    // Single Source of Truth: prefer backend strategy display_name when supplied
    return fallbackName ? { ...hit, title: fallbackName } : hit;
  }
  return {
    title: fallbackName || strategyType,
    subtitle: strategyType,
    badge: "量化策略",
    summary: fallbackDesc || "基于历史 K 线与指标信号生成买卖决策的量化策略模板。",
    sections: [
      {
        label: "使用建议",
        text: "建议先在「单标的回测」查看买卖点与回撤曲线，再用「策略与标的横评」对比不同标的的表现。",
      },
    ],
  };
}

export function getIndicatorHelp(rawKey: string): HelpEntry {
  const key = rawKey.trim().toLowerCase();
  const numMatch = key.match(/(\d+)/);
  const periodHint = numMatch ? `当前周期为 ${numMatch[1]} 根 K 线。` : "";

  if (key === "ma" || /^ma[_]?\d+$/.test(key) || key.startsWith("sma")) {
    return {
      title: numMatch ? `MA_${numMatch[1]} 简单移动平均线` : "MA 移动平均线",
      subtitle: "Moving Average · 趋势指标",
      badge: "主图叠加",
      summary: `把最近 N 根 K 线的收盘价求算术平均连成的线，用来过滤短期噪音、看清大方向。${periodHint}`,
      sections: [
        {
          label: "怎么看图",
          text: "均线向上且 K 线在均线上方 = 偏多头趋势；短均线（如 MA5/MA10）上穿长均线（如 MA20/MA60）叫「金叉」，反之叫「死叉」。",
        },
        {
          label: "常见周期含义",
          text: "MA5（1周短线）、MA10（2周）、MA20（1月生命线）、MA60（季度中期趋势线）。",
        },
      ],
      tip: "均线是滞后指标，最怕横盘震荡期反复缠绕；趋势越顺畅，均线支撑/压力越管用。",
    };
  }

  if (key === "ema" || key.startsWith("ema")) {
    return {
      title: numMatch ? `EMA_${numMatch[1]} 指数移动平均线` : "EMA 指数移动平均线",
      subtitle: "Exponential Moving Average · 趋势指标",
      badge: "主图叠加",
      summary: `MA 的“灵敏版”：给越近的价格赋予越高的权重，因此对刚发生的涨跌拐点反应比普通 MA 更快。${periodHint}`,
      sections: [
        {
          label: "怎么看图",
          text: "价格站稳 EMA 上方且 EMA 抬头向上，往往代表多头占优；回踩 EMA 不破常被视作顺势支撑位。",
        },
        {
          label: "和 MA 的区别",
          text: "EMA 转弯更快、适合抓启动点；但震荡期也比 MA 更容易出现小幅假穿。",
        },
      ],
      tip: "很多策略（如 MFI 资金流、双均线）会用 EMA_30 或 EMA_60 当作牛熊分界线，只在线上做多。",
    };
  }

  if (key === "boll" || key.startsWith("boll") || key.startsWith("bb_")) {
    const part = key.includes("upper")
      ? "上轨（压力带）"
      : key.includes("lower")
      ? "下轨（支撑带）"
      : key.includes("mid")
      ? "中轨（20 周期均线）"
      : "上中下三轨通道";
    return {
      title: `BOLL 布林带${part ? ` · ${part}` : ""}`,
      subtitle: "Bollinger Bands · 波动率通道",
      badge: "主图叠加",
      summary: "由中轨（均线）加上/减去 2 倍标准差构成的价格“跑道”，95% 左右的正常波动都会落在上下轨之间。",
      sections: [
        {
          label: "怎么看图",
          text: "价格触及下轨往往代表短期超跌、有反弹需求；触及上轨代表短期偏热。通道突然收口（变窄）常预示即将变盘大波动。",
        },
        {
          label: "通道开口含义",
          text: "开口变宽 = 波动加大、趋势启动；开口变窄 = 缩量横盘、蓄势待发。",
        },
      ],
      tip: "单边强趋势里，价格会沿着上轨“贴轨狂飙”或沿下轨“贴轨阴跌”，不要单凭摸到上轨就盲目做空。",
    };
  }

  if (key === "vwap" || key.startsWith("vwap")) {
    return {
      title: key.includes("upper")
        ? "VWAP 通道上轨"
        : key.includes("lower")
        ? "VWAP 通道下轨"
        : "VWAP 成交量加权均价",
      subtitle: "Volume Weighted Average Price · 机构成本线",
      badge: "主图叠加 · 量价",
      summary: "按成交量加权算出来的“真实平均成交价”，是华尔街机构和量化算法最常用的日内多空分水岭。",
      sections: [
        {
          label: "怎么看图",
          text: "K 线在 VWAP 上方说明今天买的人整体赚钱、多头控盘；在 VWAP 下方说明整体被套、空头占优。",
        },
        {
          label: "上下轨怎么用",
          text: "价格偏离 VWAP 超过 1.5~2 倍标准差（碰到上下轨）时，往往容易向 VWAP 均价线回抽回归。",
        },
      ],
      tip: "日内分钟线（1m/5m/15m）VWAP 每日开盘重置；日线及以上周期按滚动 20 根窗口计算。",
    };
  }

  if (key === "vol" || key.startsWith("vol_ma") || key === "volume") {
    return {
      title: key.startsWith("vol_ma") ? `${rawKey.toUpperCase()} 均量线` : "VOL 成交量",
      subtitle: "Volume · 市场活跃度",
      badge: "成交量副图",
      summary: "每根 K 线实际成交的股数（已将 A 股“手”统一换算为“股”），绿柱表示收涨、红柱表示收跌，叠加 5/20 均量线判断放量缩量。",
      sections: [
        {
          label: "怎么看图",
          text: "「量价齐升」（上涨且量柱高于均量线）最健康；「缩量上涨」要防动力不足；高位放出巨量长上影或大阴线要警惕主力派发。",
        },
        {
          label: "均量线用法",
          text: "当量柱连续站上 VOL_MA20，说明资金关注度明显升温；地量（持续远低于均量线）常出现在震荡洗盘末期。",
        },
      ],
      tip: "价格可以画出来，但真金白银砸出来的成交量最难造假，新手看图养成“先看 K 线再瞄一眼成交量”的习惯。",
    };
  }

  if (key === "macd" || key.startsWith("macd")) {
    return {
      title:
        key === "macd_dif"
          ? "MACD · DIF 快线"
          : key === "macd_dea"
          ? "MACD · DEA 慢线"
          : key === "macd_hist"
          ? "MACD 能量柱"
          : "MACD 指数平滑异同移动平均线",
      subtitle: "Moving Average Convergence Divergence · 趋势动能",
      badge: "独立副图",
      summary: "散户和机构都爱用的“指标之王”，通过快慢均线（12/26）的差值变化，同时看清趋势方向和上涨/下跌的加速度。",
      sections: [
        {
          label: "三条元素怎么看",
          text: "青色 DIF（快线）上穿琥珀色 DEA（慢线）叫「金叉」偏多；下穿叫「死叉」偏空。零轴上方代表多头市场，下方代表空头市场。",
        },
        {
          label: "红绿能量柱",
          text: "能量柱 = (DIF - DEA) × 2。绿柱变长代表多头加速，绿柱开始缩短说明涨势放缓（同理红柱缩短说明跌势减弱）。",
        },
      ],
      tip: "进阶用法叫「背离」：股价创新高但 MACD 能量柱却越来越矮（顶背离），往往是涨不动的前兆。",
    };
  }

  if (key === "rsi" || key.startsWith("rsi")) {
    return {
      title: numMatch ? `RSI_${numMatch[1]} 相对强弱指标` : "RSI 相对强弱指标",
      subtitle: "Relative Strength Index · 震荡指标 (0~100)",
      badge: "独立副图",
      summary: `衡量最近一段时间内“涨的力量”占总波动的百分比，用来判断当前是不是涨太猛（超买）或跌太狠（超卖）。${periodHint}`,
      sections: [
        {
          label: "关键刻度线",
          text: "70 以上 = 超买区（短期涨太急，追高性价比低）；30 以下 = 超卖区（短期跌太狠，容易出现技术反弹）；50 是多空分水岭。",
        },
      ],
      tip: "震荡市里 RSI 非常准；但在大牛股主升浪中，RSI 可能在 70~85 高位钝化很久，别一看到 70 就急着清仓。",
    };
  }

  if (key === "kdj" || key.startsWith("kdj")) {
    return {
      title:
        key === "kdj_k"
          ? "KDJ · K 线（快线）"
          : key === "kdj_d"
          ? "KDJ · D 线（慢线）"
          : key === "kdj_j"
          ? "KDJ · J 线（敏感线）"
          : "KDJ 随机指标",
      subtitle: "Stochastic Oscillator · 短线转折指标",
      badge: "独立副图",
      summary: "看当前收盘价落在最近 N 根 K 线高低点区间的哪个位置，对短线拐点极其敏感（比 RSI 更活泼）。",
      sections: [
        {
          label: "怎么看图",
          text: "K 线（青）在 20 下方上穿 D 线（橙）形成低位金叉偏多；在 80 上方下穿形成高位死叉偏空。粉色 J 线反应最快，常率先冲出 100 或跌破 0。",
        },
      ],
      tip: "KDJ 非常灵敏，因此震荡短线好用，但也容易发假信号，最好结合均线方向或成交量一起确认。",
    };
  }

  if (key === "mfi" || key.startsWith("mfi")) {
    return {
      title: numMatch ? `MFI_${numMatch[1]} 资金流量指标` : "MFI 资金流量指标",
      subtitle: "Money Flow Index · 量价版 RSI (0~100)",
      badge: "独立副图 · 量价",
      summary: `把“成交量”揉进 RSI 的升级版指标，衡量流入资金与流出资金的强弱对比，更能识别主力是否真的在进场或出货。${periodHint}`,
      sections: [
        {
          label: "关键刻度线",
          text: "80 以上 = 资金过热/超买（虚线标注）；20 以下 = 资金极度恐慌/超卖（虚线标注）。",
        },
        {
          label: "为什么比普通 RSI 强",
          text: "如果价格微跌但成交量极小，MFI 不会像 RSI 那样轻易暴跌，能过滤掉不少无量诱空。",
        },
      ],
      tip: "价格创新高但 MFI 拐头向下，说明上涨没有新资金跟进，属于典型的量价背离预警。",
    };
  }

  if (key === "rvol" || key === "vol_ratio" || key.startsWith("rvol")) {
    return {
      title: "RVOL 相对量比",
      subtitle: "Relative Volume · 放量倍数",
      badge: "独立副图 · 量价",
      summary: "当前这根 K 线的成交量 ÷ 过去 20 根平均成交量。一眼看出此刻是“冷清缩量”还是“资金抢筹放量”。",
      sections: [
        {
          label: "数值怎么读",
          text: "RVOL = 1.0 表示刚好等于平时均量；> 1.5 表示明显放量（资金异动）；> 2.0~3.0 属于显著爆量；< 0.7 表示缩量观望。",
        },
      ],
      tip: "放量本身不分好坏：上涨放量是真进攻，下跌放量可能是恐慌砸盘或底部换手，需要结合 K 线阴阳一起看。",
    };
  }

  if (key === "cmf" || key.startsWith("cmf")) {
    return {
      title: "CMF 蔡金资金流",
      subtitle: "Chaikin Money Flow (-1 ~ +1)",
      badge: "独立副图 · 量价",
      summary: "观察收盘价更靠近当根 K 线的最高价还是最低价，并用成交量加权，衡量一段时间内到底是“买盘主动扫货”还是“卖盘压着砸”。",
      sections: [
        {
          label: "零轴分水岭",
          text: "CMF > 0 代表资金持续净流入（多头吸筹）；CMF < 0 代表资金持续净流出（空头派发）。",
        },
      ],
      tip: "突破新高时如果 CMF 同步站稳 0 轴上方（如 > +0.05），真突破概率远高于 CMF 为负的假突破。",
    };
  }

  if (key.startsWith("dc_")) {
    return {
      title: key.includes("upper") ? "DC 唐奇安上轨（近期高点）" : "DC 唐奇安下轨（近期低点）",
      subtitle: "Donchian Channel · 突破通道",
      badge: "主图叠加",
      summary: "直接画出过去 N 根 K 线的最高价（上轨）和最低价（下轨），是经典海龟交易法则和 VPA 突破策略的核心参考线。",
      sections: [
        {
          label: "怎么看图",
          text: "价格向上冲破上轨 = 创出阶段新高，触发趋势突破；跌破下轨 = 走弱离场或移动止损。",
        },
      ],
    };
  }

  if (key.startsWith("orb_")) {
    return {
      title: key.includes("high") ? "ORB 开盘区间上沿" : "ORB 开盘区间下沿",
      subtitle: "Opening Range Breakout · 日内箱体",
      badge: "主图叠加 · 日内",
      summary: "记录每个交易日开盘前 N 根 K 线形成的最高价（上沿）与最低价（下沿），代表早盘多空博弈的初始箱体。",
      sections: [
        {
          label: "怎么看图",
          text: "放量突破上沿往往延续日内多头趋势；跌回或跌破下沿代表开盘突破失败，应及时止损。",
        },
      ],
    };
  }

  if (key.startsWith("obv")) {
    return {
      title: "OBV 能量潮",
      subtitle: "On-Balance Volume · 累积量能",
      badge: "独立副图 · 量价",
      summary: "收涨就把成交量加上、收跌就把成交量减去，用来追踪大资金是在偷偷吸筹还是慢慢撤离。",
      sections: [
        {
          label: "怎么看图",
          text: "绝对数值不重要，重点看趋势：股价横盘但 OBV 不断抬高，往往说明主力在暗中吸筹。",
        },
      ],
    };
  }

  return {
    title: rawKey.toUpperCase(),
    subtitle: "技术指标序列",
    badge: "策略指标",
    summary: `由 Python 策略引擎实时计算并输出的指标序列（${rawKey.toUpperCase()}），用于辅助判断买卖时机。${periodHint}`,
    sections: [
      {
        label: "怎么看图",
        text: "将鼠标移到 K 线上方，可结合主图价格形态与买卖点箭头对照观察该指标的变化位置。",
      },
    ],
  };
}

export const KPI_GLOSSARY: Record<string, HelpEntry> = {
  total_return: {
    title: "策略总收益 & 超额收益 (α)",
    subtitle: "Total Return & Alpha",
    badge: "盈利能力",
    summary: "回测期间策略从头到尾一共赚/亏了百分之多少，并与「一直死拿不动（B&H 买入持有）」做对比。",
    sections: [
      {
        label: "B&H（买入持有基准）",
        text: "如果第一天满仓买进去一直躺平到最后一天，能赚多少。用来检验策略是不是“折腾半天不如躺平”。",
      },
      {
        label: "超额收益 α (Alpha)",
        text: "α = 策略总收益 − 买入持有收益。α > 0 说明策略跑赢了死拿；哪怕大盘跌了 -10%，策略只跌 -2%，α 也是 +8%（说明成功避险）。",
      },
    ],
    tip: "新手别只盯总收益！一定要同时看「超额 α」和「最大回撤」，赚 10% 但中途腰斩的策略实盘根本拿不住。",
  },
  sharpe: {
    title: "夏普比率 / 索提诺 / 卡玛",
    subtitle: "Sharpe · Sortino · Calmar",
    badge: "性价比指标",
    summary: "衡量“每承担 1 份波动风险，换来了多少回报”——就像买东西看性价比，越高说明赚钱越稳、心态越舒服。",
    sections: [
      {
        label: "夏普比率 (Sharpe)",
        text: "量化界最核心的综合打分：< 0 亏钱；0~1 表现一般；1.0~2.0 优秀；> 2.0 非常出色（样本太少时需防过拟合）。",
      },
      {
        label: "索提诺 (Sortino) & 卡玛 (Calmar)",
        text: "索提诺只惩罚“下跌波动”不惩罚暴涨，更贴近人类体感；卡玛 = 年化收益 ÷ 最大回撤，看赚的钱够不够弥补最惨时的回撤。",
      },
    ],
  },
  max_drawdown: {
    title: "最大回撤 & 年化收益",
    subtitle: "Max Drawdown & CAGR",
    badge: "风险底线",
    summary: "假设你最倒霉，在账户净值最高点入场、最低点离场，最多会亏掉百分之多少。这是量化风控的“生命线”。",
    sections: [
      {
        label: "怎么判断好坏",
        text: "回撤越小越容易在实盘坚持执行。一般稳健策略希望控制在 -5% ~ -15% 以内；如果回撤超过 -30%，实盘大概率心态崩溃提前割肉。",
      },
      {
        label: "年化收益",
        text: "把当前回测区间的收益折算成一年的速度，方便对比不同时长回测的效率（短窗口年化数字容易虚高，仅供参考）。",
      },
    ],
  },
  win_rate: {
    title: "胜率 & 盈亏比 (PF)",
    subtitle: "Win Rate & Profit Factor",
    badge: "交易质量",
    summary: "胜率看“10 笔里赢几笔”，盈亏比（Profit Factor）看“总共赚的钱 ÷ 总共亏的钱”。两者必须合在一起看！",
    sections: [
      {
        label: "为什么不能只看胜率",
        text: "趋势突破策略胜率经常只有 35%~45%，但靠“亏小钱、赚大钱”（PF > 1.5）照样很赚钱；反之胜率 80% 但一次亏光前面全部利润（PF < 1）反而是亏钱的。",
      },
      {
        label: "PF 盈亏比参考",
        text: "PF < 1.0 整体亏损；1.0~1.3 勉强打平；1.5 以上较健康；> 2.0 很强。同时注意「回合数」太少（如 < 5 笔）时统计意义不足。",
      },
    ],
  },
  final_equity: {
    title: "最终净值 & 成交统计",
    subtitle: "Final Equity & Executions",
    badge: "资金曲线",
    summary: "回测结束时账户总资产（现金 + 持仓市值），以及总共执行了多少笔买入/卖出和被交易规则拦下的拒单数。",
    sections: [
      {
        label: "为什么会有拒单",
        text: "Cairn 严格模拟真实三地交易所规则：港股必须按整手（如 100 股）、A 股遵守 T+1 当日买入次日才能卖且 100 股整数倍、资金不足买不起 1 手时会自动拒单。",
      },
    ],
  },
  friction_cost: {
    title: "摩擦成本（佣金 + 税 + 滑点）",
    subtitle: "Commission · Stamp Duty · Slippage",
    badge: "真实损耗",
    summary: "真实交易中每一次买卖都要交的“过路费”，很多回测好看但实盘亏钱的策略，往往就是被高频交易的摩擦成本吃光的。",
    sections: [
      {
        label: "包含哪三块",
        text: "佣金（券商+平台费）、印花税/交收费（港股双边印花税、A 股卖出印花税、美股 SEC/TAF）、滑点（真实下单成交价比 K 线收盘价略差一点的损耗）。",
      },
    ],
    tip: "如果摩擦成本占了利润的很大一部分，说明策略交易太频繁了，可以尝试拉大 K 线周期（如 1m 改 15m）或调宽参数。",
  },
};


export const GLOBAL_ASSET_GLOSSARY: Record<string, HelpEntry> = {
  SZZS: {
    title: "上证指数 (000001.SH)",
    subtitle: "上海证券交易所综合指数",
    badge: "中国 A 股",
    summary: "反映上海证券交易所全部股票整体表现，银行、能源、央企等大盘蓝筹股权重最高，是 A 股的“总门面”。",
    sections: [{ label: "怎么看", text: "上证稳但创业板跌 = 大盘蓝筹护盘、中小成长失血；两者共振放量上涨才是普涨牛市信号。" }],
  },
  SZCZ: {
    title: "深证成指 (399001.SZ)",
    subtitle: "深圳证券交易所成份指数",
    badge: "中国 A 股",
    summary: "由深市 500 家最具代表性的龙头公司组成，制造业、消费电子、新能源、AI 硬件占比远高于上证。",
    sections: [{ label: "怎么看", text: "比上证指数更能反映 A 股民营龙头与成长制造板块的真实赚钱效应。" }],
  },
  CYBZ: {
    title: "创业板指 (399006.SZ)",
    subtitle: "ChiNext Index",
    badge: "中国 A 股 · 成长",
    summary: "深市创业板前 100 大公司（宁德时代、迈瑞医疗、中际旭创等），是 A 股高弹性成长风格的核心风向标。",
    sections: [{ label: "怎么看", text: "市场风险偏好高、流动性充裕时，创业板往往涨幅领先；市场避险时回调也更剧烈。" }],
  },
  HS300: {
    title: "沪深 300 (000300.SH)",
    subtitle: "CSI 300 Index",
    badge: "中国 A 股 · 核心资产",
    summary: "横跨沪深两市市值最大、流动性最好的 300 只股票，是公募基金、外资（北向资金）和量化对冲最常用的业绩基准。",
    sections: [{ label: "怎么看", text: "想看 A 股核心白马龙头整体强弱，看沪深 300 比看上证更准确。" }],
  },
  KC50: {
    title: "科创 50 (000688.SH)",
    subtitle: "STAR 50 Index",
    badge: "中国 A 股 · 硬科技",
    summary: "上交所科创板市值最大、流动性最好的 50 只硬科技股票，半导体芯片与国产替代占比极高。",
    sections: [{ label: "怎么看", text: "高度联动全球半导体景气度与国内科技政策催化，波动率显著高于主板。" }],
  },
  ZZ500: {
    title: "中证 500 (000905.SH)",
    subtitle: "CSI 500 Index",
    badge: "中国 A 股 · 中盘",
    summary: "剔除沪深 300 之后排名前 500 的中盘股代表，行业分布极均匀，是检验 A 股“是否真普涨”的试金石。",
    sections: [{ label: "怎么看", text: "如果沪深 300 涨但中证 500 跌，说明资金只抱团权重股，大多数个股并没有赚钱。" }],
  },
  HSI: {
    title: "恒生指数 (HSI.HK)",
    subtitle: "Hang Seng Index",
    badge: "香港市场",
    summary: "香港股市最权威的基准指数，同时受中国经济基本面与全球美元流动性双重影响。",
    sections: [{ label: "联动规律", text: "通常在离岸人民币升值（USD/CNH 下跌）且美债收益率回落时，港股更容易迎来外资回流大涨。" }],
  },
  HSTECH: {
    title: "恒生科技指数 (HSTECH.HK)",
    subtitle: "Hang Seng Tech Index",
    badge: "香港市场 · 互联网",
    summary: "涵盖腾讯、阿里、美团、小米、京东、快手、中芯国际等 30 家中国顶级科技互联网龙头，被称为“港版纳指”。",
    sections: [{ label: "怎么看", text: "弹性极大，对美联储利率预期、平台经济政策与 AI 财报非常敏感。" }],
  },
  HSCEI: {
    title: "恒生国企指数 (HSCEI.HK)",
    subtitle: "Hang Seng China Enterprises",
    badge: "香港市场 · 中资",
    summary: "追踪在香港上市的内地大型企业（H 股、红筹及民企龙头），是海外资金押注中国资产的核心渠道之一。",
    sections: [{ label: "怎么看", text: "与 A 股沪深 300 相关性很高，但在 A 股休市期间依然交易，可提前预判节后开盘情绪。" }],
  },
  SPX: {
    title: "标普 500 (.SPX.US)",
    subtitle: "S&P 500 Index",
    badge: "美国市场 · 全球总锚",
    summary: "美国市值最大的 500 家上市公司，代表全球权益资产定价总锚，巴菲特最常推荐的长期基准。",
    sections: [{ label: "怎么看", text: "标普 500 稳步走强时，全球多数风险资产氛围偏暖；标普大跌往往会拖累次日亚太开盘。" }],
  },
  IXIC: {
    title: "纳斯达克综合 (.IXIC.US)",
    subtitle: "NASDAQ Composite",
    badge: "美国市场 · 科技",
    summary: "纳斯达克交易所全部 3,000+ 家上市公司综合指数，科技股与创新成长企业占比最高。",
    sections: [{ label: "联动规律", text: "对 10 年期美债收益率极其敏感：利率下降利好科技股估值扩张，利率飙升则容易杀估值。" }],
  },
  NDX100: {
    title: "纳指 100 (.NDX.US)",
    subtitle: "NASDAQ-100",
    badge: "美国市场 · AI 巨头",
    summary: "剔除金融股后的纳斯达克前 100 大巨头（英伟达、苹果、微软、亚马逊、Meta、谷歌、特斯拉占比极高）。",
    sections: [{ label: "怎么看", text: "全球 AI 算力与科技巨头最纯粹的风向标，对应美股热门 ETF 为 QQQ。" }],
  },
  DJI: {
    title: "道琼斯工业平均 (.DJI.US)",
    subtitle: "Dow Jones Industrial Average",
    badge: "美国市场 · 蓝筹",
    summary: "仅包含 30 家美国传统大蓝筹巨头（金融、工业、消费、医药等），走势比纳指更稳健。",
    sections: [{ label: "怎么看", text: "若出现“道指涨、纳指跌”，往往说明华尔街正在发生「从高估值科技股切向价值蓝筹」的风格轮动。" }],
  },
  IWM: {
    title: "罗素 2000 ETF (IWM.US)",
    subtitle: "iShares Russell 2000 ETF",
    badge: "美国市场 · 中小盘",
    summary: "追踪美国 2,000 家中小市值公司，因为中小企业更依赖银行贷款，所以它是“美联储降息预期”最灵敏的晴雨表。",
    sections: [{ label: "怎么看", text: "罗素 2000 补涨通常意味着美股行情从“只涨七巨头”扩散到全面走牛。" }],
  },
  N225: {
    title: "日经 225 (N225)",
    subtitle: "Nikkei 225",
    badge: "亚太市场",
    summary: "日本股市核心代表，包含大量跨国出口与半导体设备巨头，与美元兑日元汇率高度联动。",
    sections: [{ label: "联动规律", text: "日元贬值（USD/JPY 上涨）通常利好日本出口企业业绩，推动日经走强；反之日元暴涨容易引发日股回调。" }],
  },
  KOSPI: {
    title: "韩国 KOSPI",
    subtitle: "Korea Composite Stock Price Index",
    badge: "亚太市场 · 半导体",
    summary: "三星电子与 SK 海力士合计权重极高，被称为“全球存储芯片与出口贸易金丝雀”。",
    sections: [{ label: "怎么看", text: "开盘时间比 A 股早 1.5 小时，经常能提前反映隔夜美股科技与半导体板块的亚太传导情绪。" }],
  },
  TWII: {
    title: "台湾加权指数 (TWII)",
    subtitle: "TAIEX",
    badge: "亚太市场 · AI 供应链",
    summary: "台积电一家权重就超三成，叠加鸿海、联发科、广达，是全球 AI 算力硬件供应链的核心风向标。",
    sections: [{ label: "怎么看", text: "跟踪英伟达及 A 股光模块/服务器产业链时，台湾加权指数具有极强的前瞻参考价值。" }],
  },
  GDAXI: {
    title: "德国 DAX 30 / 40",
    subtitle: "German DAX Index",
    badge: "欧洲市场",
    summary: "欧洲最大经济体德国的蓝筹股市代表（SAP、西门子、安联、奔驰等），反映欧洲制造业与工业景气。",
    sections: [{ label: "怎么看", text: "北京时间下午 15:00/16:00 欧盘开盘后，可作为观察欧美盘衔接情绪的窗口。" }],
  },
  FTSE: {
    title: "英国富时 100 (FTSE)",
    subtitle: "FTSE 100 Index",
    badge: "欧洲市场",
    summary: "伦敦交易所市值前 100 的跨国巨头，能源（壳牌/BP）、矿业、医药、金融权重很大，偏高股息防 御属性。",
    sections: [{ label: "怎么看", text: "在资源品/通胀走强时期，富时 100 往往表现比科技股主导的指数更抗跌。" }],
  },
  XAU: {
    title: "伦敦金 / 现货黄金 (XAU/USD)",
    subtitle: "Spot Gold · 美元/盎司",
    badge: "贵金属 · 避险之王",
    summary: "全球最核心的现货黄金基准价（美元/盎司），兼具避险、抗通胀与各国央行储备替代三大属性。",
    sections: [
      { label: "核心驱动", text: "通常与「美元指数 DXY」和「10年美债实际收益率」呈负相关：降息预期升温、地缘冲突升级或美元走弱时，黄金更容易上涨。" },
    ],
    tip: "点击卡片上方「去历史研究」可直接联动查看 GLD.US 黄金 ETF 并进行策略回测。",
  },
  GC: {
    title: "COMEX 黄金期货主力 (GC00Y)",
    subtitle: "COMEX Gold Futures",
    badge: "贵金属 · 期货",
    summary: "纽约商品交易所主力黄金期货合约，全球机构与量化资金成交最活跃的黄金定价中心。",
    sections: [{ label: "和伦敦金区别", text: "期货含持仓利息（基差），通常略高于现货伦敦金，但涨跌方向几乎完全一致。" }],
  },
  XAG: {
    title: "伦敦银 / 现货白银 (XAG/USD)",
    subtitle: "Spot Silver · 美元/盎司",
    badge: "贵金属 · 高弹性",
    summary: "既有黄金的避险金融属性，又有光伏电池、电子焊料等强工业需求属性。",
    sections: [{ label: "交易特征", text: "业内常说“黄金搭台，白银唱戏”——贵金属牛市后半段白银弹性往往是黄金的 1.5~2 倍，但回调时摔得也更狠。" }],
  },
  CL: {
    title: "WTI 原油 (CL00Y)",
    subtitle: "NYMEX West Texas Intermediate",
    badge: "能源 · 通胀之母",
    summary: "北美轻质原油期货基准价，原油价格直接传导到化工、航空、运费与全球 CPI 通胀数据。",
    sections: [{ label: "宏观影响", text: "油价暴涨会推升通胀预期，迫使美联储维持高利率（压制科技股）；油价温和回落则有助于释放降息空间。" }],
  },
  BRENT: {
    title: "布伦特原油 (B00Y)",
    subtitle: "ICE Brent Crude Oil",
    badge: "能源 · 国际基准",
    summary: "欧洲及全球三分之二以上国际原油贸易的定价基准，对中东地缘局势和 OPEC+ 减产决议更为敏感。",
    sections: [{ label: "怎么看", text: "通常比 WTI 略贵几美元，两者价差反映全球海运原油与美国本土供需的松紧。" }],
  },
  HG: {
    title: "COMEX 铜 (HG00Y)",
    subtitle: "Dr. Copper · 美元/磅",
    badge: "工业金属 · 经济晴雨表",
    summary: "因为铜广泛用于电网、新能源车、AI 数据中心供电和建筑，华尔街称它为“铜博士（Dr. Copper）”。",
    sections: [{ label: "怎么看", text: "铜价走强往往预示全球制造业复苏或 AI/电网资本开支旺盛；铜价急跌常是经济衰退担忧的早期预警。" }],
  },
  USDCNH: {
    title: "离岸人民币汇率 (USD/CNH)",
    subtitle: "1 美元兑换多少离岸人民币",
    badge: "外汇 · 外资风向标",
    summary: "香港等海外市场自由交易的人民币汇率，**注意看方向**：数字**变小（绿/跌）代表人民币升值**，数字**变大代表人民币贬值**！",
    sections: [{ label: "和股市的关系", text: "USD/CNH 下行（人民币升值）时，外资持有 A 股/港股既赚股价又赚汇兑收益，往往伴随港股与中概股大涨。" }],
  },
  DXY: {
    title: "美元指数 (DXY)",
    subtitle: "US Dollar Index",
    badge: "外汇 · 全球流动性总闸",
    summary: "衡量美元兑欧元、日元、英镑等一篮子主要货币的综合强弱，基准线在 100 附近。",
    sections: [{ label: "宏观规律", text: "美元指数大涨（强美元）= 全球流动性收紧，通常压制黄金、新兴市场与港股；美元走弱则利好非美资产与大宗商品。" }],
  },
  USDHKD: {
    title: "美元兑港币 (USD/HKD)",
    subtitle: "香港联系汇率区间 7.75 ~ 7.85",
    badge: "外汇 · 港股流动性",
    summary: "香港实行联系汇率制度，汇率被严格锁定在 7.75（强方兑换保证）至 7.85（弱方兑换保证）之间。",
    sections: [{ label: "怎么看", text: "靠近 7.75 说明大量资金涌入香港买资产（港股流动性宽裕）；贴近 7.85 说明资金外流、金管局需回笼港币流动性。" }],
  },
  USDJPY: {
    title: "美元兑日元 (USD/JPY)",
    subtitle: "1 美元兑换多少日元",
    badge: "外汇 · 套息交易风向标",
    summary: "全球规模最大的“日元套息交易（Carry Trade）”核心标尺：过去机构常借超低息日元去买美股科技股。",
    sections: [{ label: "风险提示", text: "若日本央行意外加息引发 USD/JPY 短期暴跌（日元急升），可能触发全球机构平仓套息交易，短线冲击美股与日股。" }],
  },
  EURUSD: {
    title: "欧元兑美元 (EUR/USD)",
    subtitle: "1 欧元兑换多少美元",
    badge: "外汇 · 全球第一大货币对",
    summary: "全球成交量最大的外汇品种，欧元在美元指数 DXY 中占了近 58% 权重，因此 EUR/USD 基本与美元指数呈镜像反向。",
    sections: [{ label: "怎么看", text: "EUR/USD 上涨说明美元走弱、欧央行相对鹰派或欧洲经济边际改善。" }],
  },
  US10Y: {
    title: "10 年期美债收益率 (US10Y)",
    subtitle: "US 10-Year Treasury Yield (%)",
    badge: "债市 · 全球资产定价之锚",
    summary: "全球金融市场最重要的“无风险利率基准”，几乎所有股票、债券、黄金、房产的估值模型都以它为分母！",
    sections: [
      { label: "新手必懂规律", text: "收益率飙升（如冲向 4.5%~5.0%）= 资金无风险利息变香，会抽血高估值科技股（纳指）并压制无息资产（黄金）；收益率回落则普遍利好股市与黄金。" },
    ],
    tip: "美债价格与收益率反向变动，点击联动「TLT.US」可对长端美债 ETF 做历史研究与回测。",
  },
  CN10Y: {
    title: "10 年期中国国债收益率 (CN10Y)",
    subtitle: "China 10-Year Government Bond Yield (%)",
    badge: "债市 · 国内利率锚",
    summary: "中国境内无风险利率基准，反映国内货币政策松紧、通胀预期与宏观经济增长预期。",
    sections: [{ label: "怎么看", text: "收益率走低（国债走牛）说明市场预期宽松降息、资金偏好高股息红利股；收益率企稳回升常伴随顺周期复苏预期。" }],
  },
  VXX: {
    title: "恐慌波动率 (VXX / VIX 代理)",
    subtitle: "短期波动率期货 ETN",
    badge: "情绪 · 华尔街恐慌指标",
    summary: "追踪美股标普 500 短期隐含波动率（VIX 恐慌指数期货），与美股大盘呈强烈负相关。",
    sections: [{ label: "怎么看", text: "平时阴跌代表市场平静乐观；突然单日暴涨 +10% 以上，说明市场出现突发恐慌踩踏事件。" }],
  },
  IBIT: {
    title: "比特币现货 ETF (IBIT.US)",
    subtitle: "贝莱德 iShares Bitcoin Trust",
    badge: "数字资产 · 流动性先遣",
    summary: "全球规模最大的合规比特币现货 ETF（贝莱德发行），实时锚定比特币价格，可直接用传统证券账户交易与回测。",
    sections: [{ label: "怎么看", text: "因为加密市场对全球美元流动性最敏感，机构常把比特币走势当作高风险偏好的先行风向标。" }],
  },
  MARKET_TEMP: {
    title: "三地市场温度计 (0 ~ 100)",
    subtitle: "长桥综合估值 + 市场情绪模型",
    badge: "情绪温度",
    summary: "把整个市场的「估值贵不贵」和「交易情绪热不热」合成一个 0~100 的温度打分，一眼判断市场冷暖。",
    sections: [
      {
        label: "温度区间参考",
        text: "< 35 偏冷/低估（适合定投或逐步布局）；35~65 适中震荡；65~75 偏热上行（顺势持有但控制追高）；> 75 过热（注意回撤风险、逐步兑现利润）。",
      },
      { label: "估值 vs 情绪", text: "「估值低 + 情绪升温」往往是最好的右侧起步阶段；「估值高 + 情绪过热」则容易出现剧烈回调。" },
    ],
  },
  CNN_FNG: {
    title: "CNN 美股恐慌与贪婪指数 (0 ~ 100)",
    subtitle: "CNN Fear & Greed Index",
    badge: "华尔街情绪锚",
    summary: "华尔街最知名的逆向情绪温度计，综合美股动量、股价广度、看跌/看涨期权比、垃圾债利差、VIX 波动率等 7 项指标。",
    sections: [
      { label: "怎么用（逆向思维）", text: "0~25 为「极度恐慌」（别人恐惧时往往接近阶段性底部）；75~100 为「极度贪婪」（市场过度亢奋，需防范短线回调）。" },
    ],
  },
  CRYPTO_FNG: {
    title: "加密市场恐慌与贪婪指数 (0 ~ 100)",
    subtitle: "Alternative.me Crypto Fear & Greed",
    badge: "7×24h 风险偏好",
    summary: "全天候追踪比特币与加密市场波动率、成交量、社交热度的情绪晴雨表，周末美股休市时也能提前感知全球风险偏好。",
    sections: [
      { label: "怎么用", text: "数值跌破 20 往往代表杠杆踩踏与极度悲观；冲破 80 代表 FOMO 情绪高涨、波动风险急剧放大。" },
    ],
  },
  GOLD_SILVER_RATIO: {
    title: "金银比 (Gold / Silver Ratio)",
    subtitle: "1 盎司黄金可兑换多少盎司白银",
    badge: "贵金属估值尺",
    summary: "用伦敦金价格除以伦敦银价格，历史长期中枢在 65~80 之间，是判断贵金属内部强弱与宏观避险强度的经典标尺。",
    sections: [
      { label: "怎么看", text: "金银比 > 85 说明资金只买黄金避险、白银相对极度便宜（后续常有白银补涨）；金银比回落到 65 以下说明工业景气或贵金属牛市进入高弹性阶段。" },
    ],
  },
  US_CN_SPREAD: {
    title: "中美 10 年期国债利差 (US10Y − CN10Y)",
    subtitle: "中美无风险利率差值",
    badge: "汇率与外资锚",
    summary: "美国 10 年期国债收益率减去中国 10 年期国债收益率，直接决定了跨境热钱的息差吸引力。",
    sections: [
      { label: "怎么看", text: "利差走阔（美债远高于中债）时，美元吸引力增强、人民币易承压；利差收窄（如美联储降息）通常带动人民币升值与外资回流港股/A 股。" },
    ],
  },
  US_CPI: {
    title: "美国 CPI 同比（美元通胀指数）",
    subtitle: "US Consumer Price Index YoY · 美联储降息/加息核心锚",
    badge: "美元通胀",
    summary: "衡量美国居民消费篮子物价相比去年同期的涨跌幅（月度公布），直接决定美联储货币政策松紧、美债收益率与黄金/美股估值。",
    sections: [
      { label: "名义 CPI vs 核心 CPI", text: "名义 CPI 包含食品与能源（受油价波动影响大）；核心 CPI 剔除食品与能源，更能反映长期粘性通胀，也是美联储最看重的参考。" },
      { label: "怎么看区间", text: "美联储长期目标为 2.0%。CPI 高于 3.0% 往往压制降息预期、推高美债收益率；回落向 2.0% 靠拢通常利好美股成长股与黄金。" },
    ],
    tip: "点击卡片即可展开近 3 年月度走势（默认看近 1 年），同屏对比名义 CPI 与核心 CPI 相对 2.0% 目标线的位置。",
  },
  US_PPI: {
    title: "美国核心 PPI 同比与剪刀差（生产端通胀）",
    subtitle: "US Producer Price Index · CPI 的上游领先指标",
    badge: "美国通胀",
    summary: "衡量美国工业品出厂与批发环节的价格涨幅，上游成本上涨通常会滞后 1~3 个月向居民消费端 CPI 传导。",
    sections: [
      { label: "核心 PPI − 核心 CPI 剪刀差", text: "剪刀差为正且走阔时，说明上游出厂价涨幅快于下游消费价，中下游企业利润率承压且通胀仍有二次传导风险；剪刀差回落则有利于消费/科技企业毛利修复。" },
      { label: "怎么看", text: "核心 PPI 持续走高往往压制降息预期与成长股估值；回落向 2% 靠拢通常利好美债与风险资产。" },
    ],
  },
  CN_CPI: {
    title: "中国 CPI 同比（居民消费物价）",
    subtitle: "China Consumer Price Index YoY",
    badge: "中国通胀",
    summary: "反映国内居民日常消费品与服务价格同比变化，是衡量内需冷暖与通缩/通胀风险的核心指标。",
    sections: [
      { label: "怎么看", text: "温和通胀（1%~3%）通常对应经济内需健康；接近或跌破 0% 反映消费需求偏弱，往往伴随货币与财政宽松预期。" },
    ],
  },
  CN_PPI: {
    title: "中国 PPI 同比（工业品出厂价）",
    subtitle: "China Producer Price Index · 工业企业盈利周期锚",
    badge: "中国通胀",
    summary: "衡量国内工业上游与制造环节出厂价格变化，与周期股盈利及 A 股企业整体营收增速高度相关。",
    sections: [
      { label: "PPI − CPI 剪刀差", text: "剪刀差为正且走阔时，上游资源品利润扩张、中游制造承压；PPI 由负转正往往预示库存周期触底复苏。" },
    ],
  },
  US_FED_RATE: {
    title: "美联储联邦基金目标利率",
    subtitle: "Federal Funds Target Rate · 全球资产定价总闸门",
    badge: "全球利率锚",
    summary: "美联储 FOMC 议息会议设定的银行间隔夜拆借利率目标区间（上限/下限），决定全球美元资金成本与无风险收益率中枢。",
    sections: [
      { label: "怎么看", text: "加息周期收紧流动性、压制高估值资产；降息周期释放流动性、通常利好黄金、美股成长股及新兴市场。" },
    ],
  },
  CN_M2: {
    title: "中国 M2 / M1 货币增速与剪刀差",
    subtitle: "广义货币 M2 · 狭义货币 M1 · A 股流动性风向标",
    badge: "国内流动性",
    summary: "M2 代表全社会广义货币存量增速，M1 代表企业活期存款与现金增速，二者之差（M1−M2）反映资金是“躺定期”还是“活起来投入经营/消费”。",
    sections: [
      { label: "M1 − M2 剪刀差", text: "历史经验显示，M1 增速向上拐头、M1−M2 剪刀差收敛或转正时，往往对应企业信心修复与 A 股估值扩张周期。" },
    ],
  },
  CN_PMI: {
    title: "中国 PMI（制造业 / 非制造业）",
    subtitle: "Purchasing Managers' Index · 宏观景气先行指标",
    badge: "中国景气度",
    summary: "国家统计局每月底率先公布的采购经理指数，以 50.0 为扩张与收缩的荣枯分界线。",
    sections: [
      { label: "怎么看", text: "高于 50 代表经济活动环比扩张，低于 50 代表收缩；连续站稳 50 上方且新订单回暖通常利好顺周期板块。" },
    ],
  },
  US_PMI: {
    title: "美国 ISM PMI（制造业 / 服务业）",
    subtitle: "ISM Manufacturing & Services PMI · 全球衰退/复苏晴雨表",
    badge: "美国景气度",
    summary: "美国供应管理协会发布的月度景气指标，由于服务业占美国 GDP 约 70%+，同时观察制造业与服务业 PMI 最能把握美国经济韧性。",
    sections: [
      { label: "怎么看", text: "50 为荣枯线：双双高于 50 代表经济扩张；跌破 45 往往触发市场对衰退的强烈定价。" },
    ],
  },
};

export function getGlobalAssetHelp(assetId: string, name: string, code: string): HelpEntry {
  const hit = GLOBAL_ASSET_GLOSSARY[assetId.toUpperCase()];
  if (hit) return hit;
  return {
    title: `${name} (${code})`,
    subtitle: "全球市场行情标的",
    badge: "全球行情",
    summary: `${name} 实时行情与历史 K 线走势，点击卡片可展开日线、小时线与当日分钟线分析。`,
    sections: [],
  };
}
