"""Gold Macro + Gemini Decisions API + Jin10 MCP Real-Time Radar Service.

Unifies:
1. Free FRED macro & dual-source US Treasury refresh + official FOMC statement archival.
2. Incremental `gemini-decision-1` calibrated probability scoring of FOMC statements
   (stored idempotently in `US_GOLD_DECISIONS.parquet`; already-scored dates cost 0 API calls).
3. Live Jin10 MCP cross-asset radar (24h `XAUUSD`/`XAGUSD`/`USOIL`/`COPPER` + 5-currency synthetic
   DXY + 3-star+ economic calendar `actual` vs `consensus` surprises + 7x24 Fed/Gold flashes)
   scored via `gemini-decision-1` and archived daily into `JIN10_GOLD_RADAR.parquet` to build
   a strictly zero-lookahead forward news factor library.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

from cairn.core.models import AdjustMode, Market, Period, TradeSessionFilter
from cairn.data.storage import MARKET_TIMEZONES, MarketDataStore
from cairn.data.tushare import MacroDataStore
from cairn.data.us_macro_free import refresh_fomc_statements_free, refresh_us_macro_free
from cairn.service.ai_service import GEMINI_DECISION_MODEL, AiService, GeminiProvider
from cairn.service.jin10_service import Jin10Service
from cairn.strategy.base import StrategyContext
from cairn.strategy.builtins.gold_macro_all_weather import GoldMacroAllWeatherStrategy

JIN10_GOLD_RADAR_CODES: tuple[str, ...] = (
    "XAUUSD",
    "XAGUSD",
    "USOIL",
    "COPPER",
    "EURUSD",
    "USDJPY",
    "GBPUSD",
    "USDCAD",
    "USDCHF",
    "USDCNH",
)

# ICE DXY weights (excluding SEK 4.2%, normalized across the 5 Jin10-available G10 pairs = 95.8%)
_DXY_WEIGHTS: dict[str, tuple[float, int]] = {
    # code -> (normalized_weight, sign: -1 when USD is quote currency, +1 when USD is base)
    "EURUSD": (0.576 / 0.958, -1),
    "USDJPY": (0.136 / 0.958, +1),
    "GBPUSD": (0.119 / 0.958, -1),
    "USDCAD": (0.091 / 0.958, +1),
    "USDCHF": (0.036 / 0.958, +1),
}

FOMC_DECISION_QUESTIONS: dict[str, dict[str, Any]] = {
    "is_dovish_for_gold": {
        "type": "noul",
        "instructions": "Evaluate ONLY the CURRENT FOMC statement: is its overall monetary policy stance supportive of gold (dovish, cutting rates, easing liquidity, or halting tightening)?",
    },
    "rate_hike_risk": {
        "type": "noul",
        "instructions": "Evaluate ONLY the CURRENT FOMC statement: does it announce a rate hike or signal that further interest rate increases are likely ahead?",
    },
    "easing_signal": {
        "type": "noul",
        "instructions": "Evaluate ONLY the CURRENT FOMC statement: does it announce a rate cut, QE/asset purchases, or clearly open the door to rate cuts?",
    },
    "inflation_alarm": {
        "type": "noul",
        "instructions": "Evaluate ONLY the CURRENT FOMC statement: does the Committee express heightened alarm about elevated or persistent upside inflation risks requiring restrictive policy?",
    },
    "turned_more_dovish": {
        "type": "noul",
        "instructions": "Compare the CURRENT FOMC statement against the PREVIOUS FOMC statement: did the Federal Reserve shift in a more dovish (less tight / more accommodative) direction?",
    },
    "turned_more_hawkish": {
        "type": "noul",
        "instructions": "Compare the CURRENT FOMC statement against the PREVIOUS FOMC statement: did the Federal Reserve shift in a more hawkish (tighter / more concerned about inflation) direction?",
    },
    "hawk_dove_score": {
        "type": "score",
        "instructions": "Rate the CURRENT FOMC statement's absolute policy stance on a 5-point scale from 0 (strongly hawkish) to 4 (strongly dovish).",
        "criteria": [
            "0 - Strongly hawkish: large/ongoing rate hikes (50-75bp) or urgent warning of aggressive tightening against inflation.",
            "1 - Moderately hawkish: 25bp hike or explicit higher-for-longer / tightening bias.",
            "2 - Neutral: holding rates steady with balanced inflation and employment risks.",
            "3 - Moderately dovish: 25bp cut, pausing hikes with dovish pivot, or signaling upcoming easing.",
            "4 - Strongly dovish: 50bp+ cut, emergency easing, zero-rate commitment, or active QE asset purchases.",
        ],
    },
    "marginal_shift_score": {
        "type": "score",
        "instructions": "Rate the MARGINAL CHANGE from the PREVIOUS FOMC statement to the CURRENT FOMC statement from 0 (major hawkish shift) to 4 (major dovish shift).",
        "criteria": [
            "0 - Major hawkish shift: abruptly accelerates tightening, drops patient/accommodative language, or signals sharper rate hikes.",
            "1 - Mild hawkish shift: slightly firmer inflation concern or slower pace of easing.",
            "2 - Unchanged: virtually identical policy action and forward guidance wording.",
            "3 - Mild dovish shift: softens tightening bias, acknowledges disinflation, or hints at future cuts.",
            "4 - Major dovish shift: pivots to cutting rates, halts hiking cycle, or announces emergency easing/QE.",
        ],
    },
}

JIN10_RADAR_DECISION_QUESTIONS: dict[str, dict[str, Any]] = {
    "is_dovish_for_gold": {
        "type": "noul",
        "instructions": "Based on the latest Jin10 macro calendar surprises (actual vs consensus) and Federal Reserve / gold flashes, is the incremental macro news flow bullish/supportive for gold?",
    },
    "rate_hike_risk": {
        "type": "noul",
        "instructions": "Do the latest US inflation/labor surprises or Fed speeches signal rising hawkishness, delayed rate cuts, or renewed rate-hike risk (bearish for gold)?",
    },
    "easing_signal": {
        "type": "noul",
        "instructions": "Do the latest US macro surprises or Fed speeches signal dovish easing, weaker-than-expected inflation/jobs, or imminent rate cuts (bullish for gold)?",
    },
    "turned_more_dovish": {
        "type": "noul",
        "instructions": "Has the incremental Fed / US macro narrative clearly shifted in a more dovish direction compared to prior consensus expectations?",
    },
    "turned_more_hawkish": {
        "type": "noul",
        "instructions": "Has the incremental Fed / US macro narrative clearly shifted in a more hawkish direction compared to prior consensus expectations?",
    },
    "geopolitical_tail_risk": {
        "type": "noul",
        "instructions": "Do the flashes report an acute geopolitical conflict escalation, sovereign debt stress, or financial systemic shock likely to trigger safe-haven gold inflows?",
    },
    "hawk_dove_score": {
        "type": "score",
        "instructions": "Rate the net gold-relevant macro & Fed news flow from 0 (strongly bearish/hawkish) to 4 (strongly bullish/dovish or acute safe-haven bid).",
        "criteria": [
            "0 - Strongly hawkish/bearish gold: hot US CPI/NFP surprise or explicit Fed tightening warning.",
            "1 - Moderately hawkish/bearish gold: firmer US data or higher-for-longer Fed pushback.",
            "2 - Neutral / mixed noise: routine headlines or offsetting data points.",
            "3 - Moderately dovish/bullish gold: cooler inflation/jobs surprise or dovish Fed comments.",
            "4 - Strongly bullish gold: sharp dovish Fed pivot, recession shock, or major geopolitical safe-haven crisis.",
        ],
    },
}


def compute_cross_asset_metrics(quotes: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute live Gold/Silver ratio, Copper/Gold ratio, and 5-currency synthetic DXY daily change."""
    by_code = {str(q.get("code") or "").upper(): q for q in quotes if isinstance(q, dict) and q.get("code")}

    def _px(code: str) -> float | None:
        item = by_code.get(code)
        if not item:
            return None
        v = item.get("close")
        return float(v) if (v is not None and float(v) > 0) else None

    def _pct(code: str) -> float | None:
        item = by_code.get(code)
        if not item:
            return None
        v = item.get("ups_percent")
        return float(v) if v is not None else None

    xau = _px("XAUUSD")
    xag = _px("XAGUSD")
    cop = _px("COPPER")
    oil = _px("USOIL")
    usdcnh = _px("USDCNH")

    gold_silver_ratio = round(xau / xag, 2) if (xau and xag and xag > 0) else None
    copper_gold_ratio = round((cop / xau) * 1000.0, 4) if (cop and xau and xau > 0) else None

    # Synthetic 5-currency ICE DXY daily % change (zero-lag proxy for USD strength)
    weighted_chg = 0.0
    covered_w = 0.0
    for code, (w, sign) in _DXY_WEIGHTS.items():
        pct = _pct(code)
        if pct is not None:
            weighted_chg += sign * w * pct
            covered_w += w
    synth_dxy_chg_pct = round(weighted_chg / covered_w, 3) if covered_w >= 0.70 else None

    return {
        "xauusd": xau,
        "xauusd_pct": _pct("XAUUSD"),
        "xagusd": xag,
        "xagusd_pct": _pct("XAGUSD"),
        "usoil": oil,
        "usoil_pct": _pct("USOIL"),
        "copper": cop,
        "usdcnh": usdcnh,
        "usdcnh_pct": _pct("USDCNH"),
        "gold_silver_ratio": gold_silver_ratio,
        "copper_gold_ratio_x1000": copper_gold_ratio,
        "synth_dxy_change_pct": synth_dxy_chg_pct,
        "quotes_count": len(by_code),
    }


def parse_decision_answers(
    raw_resp: dict[str, Any],
    *,
    date_iso: str,
    source: str,
    event_id: str,
) -> dict[str, Any]:
    """Normalize a raw Gemini Decisions API JSON response into a flat Parquet-ready dict."""
    ans = raw_resp.get("answers") or {}
    usage = raw_resp.get("usage") or {}

    def _noul(key: str, default: float = 0.0) -> float:
        entry = ans.get(key)
        if isinstance(entry, dict) and entry.get("noul") is not None:
            return round(float(entry["noul"]), 4)
        return default

    def _score(key: str, default: float = 2.0) -> float:
        entry = ans.get(key)
        if isinstance(entry, dict) and entry.get("score") is not None:
            return round(float(entry["score"]), 4)
        return default

    return {
        "date": date_iso,
        "source": source,
        "event_id": event_id,
        "hawk_dove_score": _score("hawk_dove_score", 2.0),
        "marginal_shift_score": _score("marginal_shift_score", 2.0),
        "is_dovish_for_gold": _noul("is_dovish_for_gold", 0.5),
        "rate_hike_risk": _noul("rate_hike_risk", 0.0),
        "easing_signal": _noul("easing_signal", 0.0),
        "inflation_alarm": _noul("inflation_alarm", 0.0),
        "turned_more_dovish": _noul("turned_more_dovish", 0.0),
        "turned_more_hawkish": _noul("turned_more_hawkish", 0.0),
        "geopolitical_tail_risk": _noul("geopolitical_tail_risk", 0.0),
        "input_tokens": int(usage.get("total_input_tokens", 0) or 0),
        "output_tokens": int(usage.get("total_output_tokens", 0) or 0),
        "scored_at": datetime.now(timezone.utc).isoformat(),
    }


class GoldRadarService:
    """Orchestrates FRED/FOMC archival, Gemini Decision 1 scoring, and Jin10 MCP live gold radar."""

    def __init__(
        self,
        *,
        store: MarketDataStore,
        macro_store: MacroDataStore,
        ai_service: AiService,
        jin10_service: Jin10Service | None = None,
    ) -> None:
        self.store = store
        self.macro_store = macro_store
        self.ai_service = ai_service
        self.jin10_service = jin10_service

    def _get_gemini_provider(self) -> GeminiProvider | None:
        prov = self.ai_service.provider
        if isinstance(prov, GeminiProvider) and prov.is_configured():
            return prov
        return None

    async def score_unscored_fomc_statements(
        self,
        *,
        max_concurrency: int = 5,
    ) -> dict[str, Any]:
        """Score any FOMC statements in `US_FOMC_STATEMENTS` missing from `US_GOLD_DECISIONS`."""
        stmt_df = self.macro_store.read_table("macro", "US_FOMC_STATEMENTS")
        if stmt_df is None or stmt_df.is_empty():
            return {"scored": 0, "skipped_existing": 0, "input_tokens": 0, "errors": {}}

        provider = self._get_gemini_provider()
        if provider is None:
            return {
                "scored": 0,
                "skipped_existing": 0,
                "input_tokens": 0,
                "errors": {"gemini": "未配置 GEMINI_API_KEY，跳过 Gemini Decision 1 打分"},
            }

        dec_df = self.macro_store.read_table("macro", "US_GOLD_DECISIONS")
        scored_dates: set[str] = set()
        if dec_df is not None and not dec_df.is_empty():
            for r in dec_df.iter_rows(named=True):
                if str(r.get("source") or "fomc") == "fomc" and r.get("date"):
                    scored_dates.add(str(r["date"])[:10])

        ordered = sorted(
            [r for r in stmt_df.iter_rows(named=True) if r.get("date") and r.get("text")],
            key=lambda x: str(x["date"])[:10],
        )
        jobs: list[tuple[str, str, str | None, str | None]] = []
        skipped = 0
        for idx, row in enumerate(ordered):
            d_iso = str(row["date"])[:10]
            if d_iso < "2016-01-01":
                continue
            if d_iso in scored_dates:
                skipped += 1
                continue
            prev_row = ordered[idx - 1] if idx > 0 else None
            prev_d = str(prev_row["date"])[:10] if prev_row else None
            prev_txt = str(prev_row["text"]) if prev_row else None
            jobs.append((d_iso, str(row["text"]), prev_d, prev_txt))

        if not jobs:
            return {"scored": 0, "skipped_existing": skipped, "input_tokens": 0, "errors": {}}

        sem = asyncio.Semaphore(max(1, min(max_concurrency, 8)))
        new_rows: list[dict[str, Any]] = []
        errors: dict[str, str] = {}

        async def _score_one(d_iso: str, cur_txt: str, prev_d: str | None, prev_txt: str | None) -> None:
            if prev_txt:
                shared_input = (
                    f"=== PREVIOUS FOMC STATEMENT ({prev_d}) ===\n{prev_txt[:2400]}\n\n"
                    f"=== CURRENT FOMC STATEMENT ({d_iso}) ===\n{cur_txt[:2800]}"
                )
            else:
                shared_input = f"=== CURRENT FOMC STATEMENT ({d_iso}) ===\n{cur_txt[:3200]}"
            async with sem:
                try:
                    raw = await provider.decide_async(
                        shared_input,
                        FOMC_DECISION_QUESTIONS,
                        model=GEMINI_DECISION_MODEL,
                    )
                    new_rows.append(
                        parse_decision_answers(raw, date_iso=d_iso, source="fomc", event_id=f"fomc:{d_iso}")
                    )
                except Exception as exc:
                    errors[d_iso] = str(exc)

        await asyncio.gather(*(_score_one(*j) for j in jobs))
        if new_rows:
            self.macro_store.upsert_rows(
                "macro",
                "US_GOLD_DECISIONS",
                new_rows,
                unique_cols=["date", "source"],
                sort_col="date",
            )

        total_tokens = sum(int(r.get("input_tokens", 0)) for r in new_rows)
        return {
            "scored": len(new_rows),
            "skipped_existing": skipped,
            "input_tokens": total_tokens,
            "estimated_cost_usd": round(total_tokens / 1_000_000.0 * 0.10, 5),
            "errors": errors,
        }

    async def refresh_gold_archive(
        self,
        *,
        include_historical_fomc: bool = True,
        score_fomc: bool = True,
    ) -> dict[str, Any]:
        """Refresh FRED macro series, Treasury fallback curves, FOMC statements, and Decision scores."""
        fred_res = await asyncio.to_thread(refresh_us_macro_free, self.macro_store)
        fomc_res = await asyncio.to_thread(
            refresh_fomc_statements_free,
            self.macro_store,
            include_historical=include_historical_fomc,
        )
        decision_res = (
            await self.score_unscored_fomc_statements()
            if score_fomc
            else {"skipped": True, "scored": 0}
        )
        return {
            "refreshed_at": datetime.now(timezone.utc).isoformat(),
            "fred": fred_res,
            "fomc_statements": fomc_res,
            "fomc_decisions": decision_res,
        }

    def evaluate_strategy_snapshot(
        self,
        *,
        symbol: str = "GLD.US",
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Run `GoldMacroAllWeatherStrategy` on local bars + `get_gold_macro_bundle()` (0 API calls)."""
        sym = symbol.upper().strip()
        bars = self.store.load_bars(sym, Period.DAY, None, None, TradeSessionFilter.INTRADAY, AdjustMode.FORWARD)
        if not bars and sym.endswith(".US"):
            bars = self.macro_store.load_us_adj_day_bars(sym)
        if not bars:
            return {"symbol": sym, "ok": False, "error": f"本地暂无 {sym} 日线数据"}

        bundle = self.macro_store.get_gold_macro_bundle()
        ctx = StrategyContext(max_history=600, record_indicators=True)
        ctx.state["gold_macro_all_weather"] = bundle
        strat = GoldMacroAllWeatherStrategy(name="gold_macro_all_weather", params=params or {})
        strat.on_init(ctx)

        tz = MARKET_TIMEZONES[Market.from_symbol(sym)]
        all_signals = []
        for bar in bars:
            ctx.push_bar(bar)
            emitted = strat.on_bar(bar, ctx)
            if emitted:
                all_signals.extend(emitted)

        latest_bar = bars[-1]
        latest_date = latest_bar.timestamp.astimezone(tz).strftime("%Y-%m-%d")
        st_key = f"_gold_macro_aw_state:gold_macro_all_weather:{sym}"
        st = ctx.state.get(st_key) or {}
        latest_ind = {
            k: round(pts[-1][1], 4)
            for k, pts in ctx.get_indicator_series().items()
            if pts
        }
        last_sig = all_signals[-1] if all_signals else None
        decisions_map = bundle.get("decisions_by_date") or {}
        latest_dec = decisions_map[max(decisions_map.keys())] if decisions_map else None

        return {
            "symbol": sym,
            "ok": True,
            "bars_count": len(bars),
            "latest_date": latest_date,
            "latest_close": round(latest_bar.close, 4),
            "target_weight_pct": round(float(st.get("last_weight", 0.0)) * 100.0, 1),
            "indicators": latest_ind,
            "latest_archived_decision": latest_dec,
            "last_signal": (
                {
                    "date": last_sig.timestamp.astimezone(tz).strftime("%Y-%m-%d"),
                    "side": last_sig.side.value,
                    "price": round(last_sig.price, 4),
                    "target_weight_pct": round((last_sig.target_weight or 0.0) * 100.0, 1),
                    "reason": last_sig.reason,
                }
                if last_sig is not None
                else None
            ),
        }

    async def scan_live_radar(
        self,
        *,
        symbol: str = "GLD.US",
        archive_jin10_decision: bool = True,
        force_refresh_jin10: bool = False,
    ) -> dict[str, Any]:
        """Live Gold Radar: Macro Scorecard + Jin10 MCP (24h XAUUSD/DXY/Calendar/Flashes) × Gemini Decision 1."""
        strategy_snap = await asyncio.to_thread(self.evaluate_strategy_snapshot, symbol=symbol)

        jin10_ready = self.jin10_service is not None and self.jin10_service.is_ready()
        jin10_block: dict[str, Any] = {"ready": jin10_ready}
        live_decision: dict[str, Any] | None = None

        if jin10_ready and self.jin10_service is not None:
            cal_items: list[dict[str, Any]] = []
            upcoming_us_events: list[dict[str, Any]] = []
            released_us_events: list[dict[str, Any]] = []
            fed_flashes: list[dict[str, Any]] = []
            gold_flashes: list[dict[str, Any]] = []
            cross_asset: dict[str, Any] = {}
            jin10_errors: dict[str, str] = {}

            # 1. Economic calendar (3-star+ surprises & upcoming high-impact warnings)
            try:
                cal = await self.jin10_service.get_calendar(min_star=3, force_refresh=force_refresh_jin10)
                cal_items = list(cal.get("items") or [])
                for it in cal_items:
                    title = str(it.get("title") or "")
                    is_us_or_fed = any(k in title for k in ("美国", "美联储", "非农", "PCE", "CPI", "初请", "ISM", "鲍威尔"))
                    if not is_us_or_fed and int(it.get("star") or 1) < 4:
                        continue
                    compact = {
                        "pub_time": it.get("pub_time"),
                        "star": it.get("star"),
                        "title": title,
                        "previous": it.get("previous"),
                        "consensus": it.get("consensus"),
                        "actual": it.get("actual"),
                        "affect": it.get("affect_txt"),
                    }
                    if it.get("is_upcoming"):
                        upcoming_us_events.append(compact)
                    else:
                        released_us_events.append(compact)
            except Exception as exc:
                jin10_errors["calendar"] = str(exc)

            # 2. 7x24 Fed & Gold flashes
            try:
                fed_res = await self.jin10_service.search_flash("美联储", force_refresh=force_refresh_jin10)
                fed_flashes = [
                    {"time": str(it.get("time") or "")[:19], "content": str(it.get("content") or "")[:200]}
                    for it in (fed_res.get("items") or [])[:12]
                ]
            except Exception as exc:
                jin10_errors["flash_fed"] = str(exc)

            try:
                gold_res = await self.jin10_service.search_flash("黄金", force_refresh=force_refresh_jin10)
                gold_flashes = [
                    {"time": str(it.get("time") or "")[:19], "content": str(it.get("content") or "")[:200]}
                    for it in (gold_res.get("items") or [])[:8]
                ]
            except Exception as exc:
                jin10_errors["flash_gold"] = str(exc)

            # 3. 24h cross-asset quotes & synthetic DXY
            try:
                quotes = await self.jin10_service.get_quotes_batch(
                    JIN10_GOLD_RADAR_CODES,
                    force_refresh=force_refresh_jin10,
                )
                cross_asset = compute_cross_asset_metrics(quotes)
            except Exception as exc:
                jin10_errors["quotes"] = str(exc)

            jin10_block.update(
                {
                    "cross_asset": cross_asset,
                    "upcoming_high_impact": upcoming_us_events[:10],
                    "released_surprises": released_us_events[-10:],
                    "fed_flashes": fed_flashes,
                    "gold_flashes": gold_flashes,
                    "errors": jin10_errors,
                }
            )

            # 4. Score real-time Jin10 macro news + calendar surprises with Gemini Decision 1
            provider = self._get_gemini_provider()
            if provider is not None and (released_us_events or fed_flashes or gold_flashes):
                today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                lines = [f"Date (UTC): {today_utc}"]
                if cross_asset.get("xauusd") is not None:
                    lines.append(
                        f"Live 24h Spot: XAUUSD={cross_asset['xauusd']} ({cross_asset.get('xauusd_pct')}%), "
                        f"XAGUSD={cross_asset.get('xagusd')} ({cross_asset.get('xagusd_pct')}%), "
                        f"Gold/Silver={cross_asset.get('gold_silver_ratio')}, "
                        f"SynthDXY_chg={cross_asset.get('synth_dxy_change_pct')}%, "
                        f"USOIL={cross_asset.get('usoil')} ({cross_asset.get('usoil_pct')}%)"
                    )
                if released_us_events:
                    lines.append("\n=== RECENT HIGH-IMPACT MACRO RELEASES (PREV / CONSENSUS / ACTUAL) ===")
                    for ev in released_us_events[-10:]:
                        lines.append(
                            f"- [{ev['pub_time']}] {ev['star']}★ {ev['title']} | "
                            f"prev={ev['previous']} cons={ev['consensus']} actual={ev['actual']} ({ev['affect']})"
                        )
                if fed_flashes:
                    lines.append("\n=== LATEST FED FLASHES (7x24) ===")
                    for fl in fed_flashes[:10]:
                        lines.append(f"- [{fl['time']}] {fl['content']}")
                if gold_flashes:
                    lines.append("\n=== LATEST GOLD / GEOPOLITICAL FLASHES (7x24) ===")
                    for fl in gold_flashes[:6]:
                        lines.append(f"- [{fl['time']}] {fl['content']}")

                try:
                    raw_dec = await provider.decide_async(
                        "\n".join(lines)[:6000],
                        JIN10_RADAR_DECISION_QUESTIONS,
                        model=GEMINI_DECISION_MODEL,
                    )
                    live_decision = parse_decision_answers(
                        raw_dec,
                        date_iso=today_utc,
                        source="jin10_radar",
                        event_id=f"jin10:{today_utc}",
                    )
                    if archive_jin10_decision:
                        self.macro_store.upsert_rows(
                            "macro",
                            "JIN10_GOLD_RADAR",
                            [
                                {
                                    **live_decision,
                                    "xauusd": cross_asset.get("xauusd"),
                                    "xagusd": cross_asset.get("xagusd"),
                                    "gold_silver_ratio": cross_asset.get("gold_silver_ratio"),
                                    "synth_dxy_change_pct": cross_asset.get("synth_dxy_change_pct"),
                                    "upcoming_events_count": len(upcoming_us_events),
                                }
                            ],
                            unique_cols=["date"],
                            sort_col="date",
                        )
                except Exception as exc:
                    jin10_errors["gemini_decision"] = str(exc)

        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "symbol": symbol.upper(),
            "strategy_snapshot": strategy_snap,
            "jin10": jin10_block,
            "live_decision": live_decision,
        }
