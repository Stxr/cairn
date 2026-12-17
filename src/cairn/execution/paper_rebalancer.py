"""Paper-only target-weight portfolio rebalancer & campaign P&L tracker.

Safety guardrails (non-negotiable):
1. PAPER ONLY: hard-rejects LIVE / SIGNAL_ONLY and OAuth auth mode; verifies `lb_papertrading`
   channel via `stock_positions()` before submitting ANY order.
2. A-SHARE HARD BLOCK: never submits `.SH` / `.SZ` orders.
3. PRESERVED MANUAL HOLDINGS: skips user's manual positions (`preserve_symbols`, e.g. `AGQ.US`).
4. CLOSE-FIRST ORDERING: closes/trims exits before opening new longs/shorts to free buying power.
5. LIVE MARGIN & SHORTABILITY CHECK: queries `estimate_max_purchase_quantity()` before every
   new BUY or SHORT SELL to prevent broker rejections or accidental unshortable orders.
6. PORTFOLIO DRAWDOWN BRAKE: tracks peak campaign NAV and automatically scales down leverage
   on drawdown (and stops new opens on hard drawdown kill threshold).
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from longbridge.openapi import (
    AsyncQuoteContext,
    AsyncTradeContext,
    OrderSide,
    OrderType,
    OutsideRTH,
    TimeInForceType,
)

from cairn.broker.auth import resolve_effective_quote
from cairn.core.config import CairnSettings
from cairn.core.models import ExecutionMode, Market, SignalSide
from cairn.data.quota import AsyncSlidingWindowLimiter, StateDatabase, make_trade_api_limiter
from cairn.data.storage import MarketDataStore
from cairn.execution.oms import OUTSIDE_RTH_MAP, _estimate_paper_fees, _round_limit_price
from cairn.research.alpha_campaign import AlphaCampaignConfig, AlphaPlan, build_alpha_plan

USD_TO_HKD_DEFAULT = 7.78
_ACTIVE_ORDER_STATUSES = {
    "NOTREPORTED",
    "REPLACEDNOTREPORTED",
    "PROTECTEDNOTREPORTED",
    "VARIETIESNOTREPORTED",
    "WAITTONEW",
    "NEW",
    "WAITTOREPLACE",
    "PENDINGREPLACE",
    "WAITTOCANCEL",
    "PARTIALFILLED",
}
_TERMINAL_ORDER_STATUSES = {
    "FILLED",
    "CANCELED",
    "CANCELLED",
    "REJECTED",
    "EXPIRED",
    "PARTIALWITHDRAWAL",
}


def _normalize_order_status(status: Any) -> str:
    raw = str(status or "").strip()
    if "." in raw:
        raw = raw.rsplit(".", 1)[-1]
    return raw.upper()


def load_campaign_state(state_path: Path, config: AlphaCampaignConfig) -> dict[str, Any]:
    if state_path.exists():
        try:
            raw = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                raw.setdefault("baseline_nav_hkd", config.baseline_nav_hkd)
                raw.setdefault("peak_nav_hkd", config.baseline_nav_hkd)
                raw.setdefault("nav_history", [])
                raw.setdefault("rebalance_history", [])
                return raw
        except Exception:
            pass
    return {
        "campaign_name": config.campaign_name,
        "start_date": config.start_date,
        "end_date": config.end_date,
        "baseline_nav_hkd": config.baseline_nav_hkd,
        "target_profit_hkd": config.target_profit_hkd,
        "peak_nav_hkd": config.baseline_nav_hkd,
        "latest_nav_hkd": config.baseline_nav_hkd,
        "nav_history": [],
        "rebalance_history": [],
        "last_rebalance_by_market": {},
    }


def save_campaign_state(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, state_path)


def compute_current_drawdown_pct(state: dict[str, Any], current_nav_hkd: float) -> float:
    peak = max(float(state.get("peak_nav_hkd") or 0.0), float(state.get("baseline_nav_hkd") or 0.0), current_nav_hkd)
    if peak <= 0:
        return 0.0
    return max(0.0, (peak - current_nav_hkd) / peak)


def compute_rebalance_deltas(
    *,
    nav_hkd: float,
    usd_to_hkd: float,
    target_weights: dict[str, float],
    current_positions: dict[str, int],
    prices: dict[str, float],
    lot_sizes: dict[str, int],
    preserve_symbols: set[str],
    markets: set[str],
    min_trade_notional_hkd: float = 8_000.0,
) -> list[dict[str, Any]]:
    """Pure, deterministic target-weight to signed share-delta calculator (closes first, opens second)."""
    nav_usd = nav_hkd / max(usd_to_hkd, 1.0)
    all_syms = sorted(set(target_weights) | set(current_positions))
    closes_or_trims: list[dict[str, Any]] = []
    opens_or_adds: list[dict[str, Any]] = []

    for sym in all_syms:
        s_up = sym.upper()
        if s_up in preserve_symbols:
            continue
        if s_up.endswith((".SH", ".SZ")):
            continue
        mkt = Market.from_symbol(s_up)
        if mkt.value not in markets:
            continue
        px = float(prices.get(s_up) or 0.0)
        if px <= 0:
            continue

        cur_qty = int(current_positions.get(s_up, 0))
        tw = float(target_weights.get(s_up, 0.0))

        if mkt == Market.HK:
            lot = max(1, int(lot_sizes.get(s_up) or 100))
            raw_shares = (tw * nav_hkd) / px
            tgt_qty = int(round(raw_shares / lot)) * lot
            # HK paper account does not support shorting: floor at 0
            tgt_qty = max(0, tgt_qty)
            notional_hkd_per_sh = px
        else:
            raw_shares = (tw * nav_usd) / px
            tgt_qty = int(round(raw_shares))
            notional_hkd_per_sh = px * usd_to_hkd

        delta = tgt_qty - cur_qty
        if delta == 0:
            continue

        trade_notional_hkd = abs(delta) * notional_hkd_per_sh
        # Always allow full closes even if below min_trade_notional_hkd; skip tiny re-drift trims
        is_full_close = (tgt_qty == 0 and cur_qty != 0)
        if not is_full_close and trade_notional_hkd < min_trade_notional_hkd:
            continue

        item = {
            "symbol": s_up,
            "market": mkt.value,
            "current_qty": cur_qty,
            "target_qty": tgt_qty,
            "delta_qty": delta,
            "side": "BUY" if delta > 0 else "SELL",
            "qty": abs(delta),
            "ref_price": px,
            "est_notional_hkd": round(trade_notional_hkd, 2),
            "target_weight": round(tw, 4),
            "is_closing": (cur_qty > 0 and delta < 0 and tgt_qty >= 0) or (cur_qty < 0 and delta > 0 and tgt_qty <= 0),
            "is_opening_short": tgt_qty < 0 and delta < 0,
        }
        if item["is_closing"] or is_full_close:
            closes_or_trims.append(item)
        else:
            opens_or_adds.append(item)

    # Sort closes first (largest first to free buying power), then opens (largest conviction first)
    closes_or_trims.sort(key=lambda x: x["est_notional_hkd"], reverse=True)
    opens_or_adds.sort(key=lambda x: abs(x["target_weight"]), reverse=True)
    return closes_or_trims + opens_or_adds


class PaperPortfolioRebalancer:
    """Executes target-weight alpha plans against the verified Longbridge paper account."""

    def __init__(
        self,
        *,
        settings: CairnSettings,
        state_db: StateDatabase,
        store: MarketDataStore,
        trade_ctx: AsyncTradeContext,
        quote_ctx: AsyncQuoteContext,
        config: AlphaCampaignConfig | None = None,
        limiter: AsyncSlidingWindowLimiter | None = None,
    ) -> None:
        self.settings = settings
        self.state_db = state_db
        self.store = store
        self.trade_ctx = trade_ctx
        self.quote_ctx = quote_ctx
        self.config = config or AlphaCampaignConfig()
        self.limiter = limiter or make_trade_api_limiter()
        self.state_path = settings.cairn_data_dir / "alpha_campaign_state.json"

    def _assert_paper_safety(self) -> None:
        if self.settings.cairn_execution_mode != ExecutionMode.PAPER:
            raise RuntimeError(
                f"安全拦截：PaperPortfolioRebalancer 仅允许在 CAIRN_EXECUTION_MODE=paper 下运行"
                f"（当前为 {self.settings.cairn_execution_mode.value}）。"
            )
        if self.settings.cairn_auth_mode.lower().strip() != "token":
            raise RuntimeError(
                "安全拦截：严禁在 OAuth 模式下运行模拟盘调仓（Longbridge 服务端会直连实盘）。"
            )

    async def fetch_account_snapshot(self) -> dict[str, Any]:
        """Fetch live paper account NAV, cash, margin, and positions; verify paper channel."""
        self._assert_paper_safety()
        bals = await self.trade_ctx.account_balance()
        nav_hkd = 0.0
        buy_power_hkd = 0.0
        max_finance_hkd = 0.0
        cash_by_ccy: dict[str, float] = {}
        for b in bals:
            if str(b.currency).upper() == "HKD":
                nav_hkd = float(b.net_assets)
                buy_power_hkd = float(b.buy_power)
                max_finance_hkd = float(b.max_finance_amount)
            for ci in getattr(b, "cash_infos", []):
                cash_by_ccy[str(ci.currency).upper()] = float(ci.available_cash)

        pos_resp = await self.trade_ctx.stock_positions()
        positions: dict[str, dict[str, Any]] = {}
        verified_paper = False
        for ch in getattr(pos_resp, "channels", []):
            ch_name = str(getattr(ch, "account_channel", "") or "").lower()
            if ch_name:
                if "paper" not in ch_name:
                    raise RuntimeError(
                        f"安全拦截：检测到非模拟账户通道 '{ch_name}'，拒绝执行！"
                    )
                verified_paper = True
            for p in getattr(ch, "positions", []):
                sym = str(p.symbol).upper()
                positions[sym] = {
                    "symbol": sym,
                    "quantity": int(Decimal(str(p.quantity))),
                    "available_quantity": int(Decimal(str(p.available_quantity))),
                    "cost_price": float(p.cost_price),
                    "currency": str(p.currency),
                }

        return {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "verified_paper": verified_paper,
            "nav_hkd": round(nav_hkd, 2),
            "buy_power_hkd": round(buy_power_hkd, 2),
            "max_finance_hkd": round(max_finance_hkd, 2),
            "cash_by_ccy": cash_by_ccy,
            "positions": positions,
        }

    async def _fetch_inflight_symbols(self) -> set[str]:
        """Return symbols that currently have active in-flight orders today to avoid duplicate submits."""
        inflight: set[str] = set()
        if not hasattr(self.trade_ctx, "today_orders"):
            return inflight
        try:
            orders = await self.trade_ctx.today_orders()
        except Exception:
            return inflight
        for o in orders or []:
            st = _normalize_order_status(getattr(o, "status", ""))
            if st in _ACTIVE_ORDER_STATUSES:
                sym = str(getattr(o, "symbol", "") or "").upper()
                if sym:
                    inflight.add(sym)
        return inflight

    async def _wait_for_orders_settlement(
        self,
        order_ids: list[str],
        *,
        timeout_sec: float = 12.0,
        poll_interval_sec: float = 1.5,
    ) -> dict[str, str]:
        """Wait briefly for closing orders to reach terminal status so freed buying power settles."""
        if not order_ids or timeout_sec <= 0 or not hasattr(self.trade_ctx, "order_detail"):
            return {}
        deadline = time.monotonic() + timeout_sec
        statuses: dict[str, str] = {oid: "UNKNOWN" for oid in order_ids}
        while True:
            pending = [oid for oid, st in statuses.items() if st not in _TERMINAL_ORDER_STATUSES]
            if not pending:
                break
            for oid in pending:
                try:
                    detail = await self.trade_ctx.order_detail(oid)
                    statuses[oid] = _normalize_order_status(getattr(detail, "status", ""))
                except Exception:
                    pass
            if all(st in _TERMINAL_ORDER_STATUSES for st in statuses.values()):
                break
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(min(poll_interval_sec, max(0.1, deadline - time.monotonic())))
        return statuses

    async def execute_rebalance(
        self,
        *,
        markets: set[str] | None = None,
        execute: bool = False,
        usd_to_hkd: float = USD_TO_HKD_DEFAULT,
        force_close_symbols: set[str] | None = None,
        only_symbols: set[str] | None = None,
        outside_rth: str = "RTH_ONLY",
        close_settle_timeout_sec: float = 12.0,
    ) -> dict[str, Any]:
        """Compute target weights and optionally submit marketable LO rebalance orders to paper account."""
        self._assert_paper_safety()
        eff_markets = {m.upper() for m in (markets or {"US", "HK"}) if m.upper() in {"US", "HK"}}
        acct = await self.fetch_account_snapshot()
        nav_hkd = float(acct["nav_hkd"])

        state = load_campaign_state(self.state_path, self.config)
        if nav_hkd > float(state.get("peak_nav_hkd") or 0.0):
            state["peak_nav_hkd"] = nav_hkd
        state["latest_nav_hkd"] = nav_hkd
        dd_pct = compute_current_drawdown_pct(state, nav_hkd)

        live_soxx_quote: dict[str, Any] | None = None
        if "HK" in eff_markets and hasattr(self.quote_ctx, "quote"):
            try:
                sq_list = await self.quote_ctx.quote(["SOXX.US"])
                if sq_list:
                    sq = sq_list[0]
                    ts = getattr(sq, "timestamp", None)
                    td_ny = ""
                    if isinstance(ts, datetime):
                        dt_aware = ts.astimezone(ZoneInfo("America/New_York")) if ts.tzinfo else ts.astimezone().astimezone(ZoneInfo("America/New_York"))
                        td_ny = dt_aware.strftime("%Y%m%d")
                    live_soxx_quote = {
                        "last_done": float(getattr(sq, "last_done", 0.0) or 0.0),
                        "prev_close": float(getattr(sq, "prev_close", 0.0) or 0.0),
                        "trade_date": td_ny,
                    }
            except Exception:
                live_soxx_quote = None

        plan: AlphaPlan = build_alpha_plan(
            self.store,
            self.config,
            current_drawdown_pct=dd_pct,
            live_soxx_quote=live_soxx_quote,
        )
        merged = plan.merged_weights(markets=eff_markets)
        target_weights = {sym: leg.target_weight for sym, leg in merged.items()}
        if force_close_symbols:
            for fs in force_close_symbols:
                target_weights.pop(fs.upper(), None)

        cur_pos_qty = {sym: int(p["quantity"]) for sym, p in acct["positions"].items()}
        eff_preserve = set(self.config.preserve_symbols)
        if only_symbols:
            only_up = {s.upper() for s in only_symbols}
            for sym in list(target_weights):
                if sym not in only_up:
                    target_weights.pop(sym, None)
            for sym in cur_pos_qty:
                if sym not in only_up:
                    eff_preserve.add(sym)
        quote_syms = sorted(
            {
                s
                for s in (set(target_weights) | set(cur_pos_qty))
                if s not in eff_preserve
                and not s.endswith((".SH", ".SZ"))
                and Market.from_symbol(s).value in eff_markets
            }
        )

        # Fetch live quotes (0 history quota consumed!); use extended-hours quote when US outside-RTH is enabled
        us_rth_mode = (outside_rth or "RTH_ONLY").upper().strip()
        prices: dict[str, float] = {}
        if quote_syms:
            for i in range(0, len(quote_syms), 50):
                batch = quote_syms[i : i + 50]
                qs = await self.quote_ctx.quote(batch)
                for q in qs:
                    q_sym = str(q.symbol).upper()
                    if q_sym.endswith(".US") and us_rth_mode != "RTH_ONLY":
                        resolved = resolve_effective_quote(q)
                        px = float(resolved["effective_price"] or 0.0)
                    else:
                        px = float(q.last_done)
                        if px <= 0:
                            px = float(q.prev_close)
                    prices[q_sym] = px

        # Resolve HK lot sizes from static DB (fallback to live static_info)
        lot_sizes: dict[str, int] = {}
        missing_static: list[str] = []
        for sym in quote_syms:
            if sym.endswith(".HK"):
                st = self.state_db.get_static(sym)
                if st and st.lot_size > 0:
                    lot_sizes[sym] = int(st.lot_size)
                else:
                    missing_static.append(sym)
        if missing_static:
            try:
                infos = await self.quote_ctx.static_info(missing_static)
                for info in infos:
                    lot_sizes[str(info.symbol).upper()] = int(getattr(info, "lot_size", 100) or 100)
            except Exception:
                pass

        # IM-budget proportional scaling: prevent high-IM (1.00) symbols from starving later longs/shorts
        if hasattr(self.trade_ctx, "margin_ratio") and target_weights and nav_hkd > 0 and not only_symbols:
            im_map: dict[str, float] = {}
            all_im_syms = sorted(set(target_weights) | set(cur_pos_qty))
            for sym in all_im_syms:
                if sym.endswith((".SH", ".SZ")):
                    continue
                try:
                    mr = await self.trade_ctx.margin_ratio(sym)
                    im_val = float(getattr(mr, "im_factor", 0.5) or 0.5)
                    im_map[sym] = max(0.20, min(1.0, im_val))
                except Exception:
                    im_map[sym] = 0.50

            # Compute IM already tied up in markets NOT being rebalanced right now (e.g. HK held during US night)
            other_mkt_im = 0.0
            for sym, qty in cur_pos_qty.items():
                if qty == 0 or sym in target_weights:
                    continue
                mkt_s = Market.from_symbol(sym)
                if mkt_s.value in eff_markets and sym not in eff_preserve:
                    continue  # will be closed in this rebalance
                px_s = float(prices.get(sym) or acct["positions"].get(sym, {}).get("cost_price") or 0.0)
                if px_s <= 0:
                    continue
                notional_hkd = abs(qty) * px_s * (1.0 if mkt_s == Market.HK else usd_to_hkd)
                other_mkt_im += (notional_hkd / nav_hkd) * im_map.get(sym, 0.50)

            req_im = sum(abs(w) * im_map.get(sym, 0.50) for sym, w in target_weights.items())
            avail_im_budget = max(0.25, 0.92 - other_mkt_im)
            if req_im > avail_im_budget and req_im > 0:
                # Margin-efficiency weighting: gently tilt away from IM=1.00 non-marginable names
                # so one cash-only stock doesn't choke the whole portfolio's deployed leverage
                adj_w = {
                    sym: w / (im_map.get(sym, 0.50) ** 0.75)
                    for sym, w in target_weights.items()
                }
                adj_im = sum(abs(w) * im_map.get(sym, 0.50) for sym, w in adj_w.items())
                im_scale = avail_im_budget / max(adj_im, 1e-9)
                cap_w = float(self.config.max_single_position_weight)
                target_weights = {
                    sym: round(max(-cap_w, min(cap_w, w * im_scale)), 5)
                    for sym, w in adj_w.items()
                }
                # Final safety pass in case capping left residual or exceeded budget
                final_im = sum(abs(w) * im_map.get(sym, 0.50) for sym, w in target_weights.items())
                if final_im > avail_im_budget and final_im > 0:
                    s2 = avail_im_budget / final_im
                    target_weights = {sym: round(w * s2, 5) for sym, w in target_weights.items()}

        orders_plan = compute_rebalance_deltas(
            nav_hkd=nav_hkd,
            usd_to_hkd=usd_to_hkd,
            target_weights=target_weights,
            current_positions=cur_pos_qty,
            prices=prices,
            lot_sizes=lot_sizes,
            preserve_symbols=eff_preserve,
            markets=eff_markets,
        )

        execution_results: list[dict[str, Any]] = []
        now_tag = datetime.now(timezone.utc).strftime("%Y%m%d%H%M")

        if execute and orders_plan:
            # Re-verify paper channel right before live submission
            pos_check = await self.trade_ctx.stock_positions()
            for ch in getattr(pos_check, "channels", []):
                ch_name = str(getattr(ch, "account_channel", "") or "").lower()
                if ch_name and "paper" not in ch_name:
                    raise RuntimeError(f"安全拦截：非模拟通道 '{ch_name}'，终止下单！")

            inflight_symbols = await self._fetch_inflight_symbols()
            closing_order_ids: list[str] = []
            waited_for_closes = False

            for item in orders_plan:
                sym = item["symbol"]
                mkt = Market.from_symbol(sym)
                if mkt == Market.CN or sym.endswith((".SH", ".SZ")):
                    continue
                if sym in inflight_symbols:
                    execution_results.append(
                        {**item, "accepted": False, "status": "SKIPPED_INFLIGHT", "reason": "当日已有在途挂单，跳过防重复提交"}
                    )
                    continue
                # Transition from closing phase to opening phase: wait briefly for closing fills to release buying power
                if not item.get("is_closing") and closing_order_ids and not waited_for_closes:
                    waited_for_closes = True
                    await self._wait_for_orders_settlement(
                        closing_order_ids,
                        timeout_sec=close_settle_timeout_sec,
                    )
                side_enum = SignalSide.BUY if item["side"] == "BUY" else SignalSide.SELL
                lb_side = OrderSide.Buy if side_enum == SignalSide.BUY else OrderSide.Sell
                ref_px = float(item["ref_price"])
                eff_rth = us_rth_mode if mkt == Market.US else "RTH_ONLY"
                limit_px = _round_limit_price(mkt, ref_px, side_enum, outside_rth=eff_rth)
                qty = int(item["qty"])

                # Cap by live broker max purchase / shortable quantity
                try:
                    est = await self.trade_ctx.estimate_max_purchase_quantity(
                        symbol=sym,
                        order_type=OrderType.LO,
                        side=lb_side,
                        price=Decimal(str(limit_px)),
                    )
                    max_allowed = int(max(Decimal(est.cash_max_qty), Decimal(est.margin_max_qty)))
                    if side_enum == SignalSide.SELL and not item["is_opening_short"]:
                        # Closing a long position: allow up to available_quantity
                        avail = int(acct["positions"].get(sym, {}).get("available_quantity", 0))
                        max_allowed = max(max_allowed, avail)
                    if max_allowed <= 0:
                        execution_results.append(
                            {**item, "accepted": False, "status": "BROKER_QTY_ZERO", "reason": "账户可用额度/可空股数为 0"}
                        )
                        continue
                    if qty > max_allowed:
                        if mkt == Market.HK:
                            lot = max(1, lot_sizes.get(sym, 100))
                            qty = (max_allowed // lot) * lot
                        else:
                            qty = max_allowed
                    if qty <= 0:
                        execution_results.append(
                            {**item, "accepted": False, "status": "ROUNDED_ZERO", "reason": "按最小手数截断后为 0"}
                        )
                        continue
                except Exception as exc:
                    execution_results.append(
                        {**item, "accepted": False, "status": "ESTIMATE_ERROR", "reason": str(exc)}
                    )
                    continue

                req_id = str(
                    uuid.uuid5(
                        uuid.NAMESPACE_URL,
                        f"cairn:campaign:{self.config.campaign_name}:{sym}:{item['side']}:{now_tag}",
                    )
                )
                rth_key = outside_rth.upper().strip()
                lb_rth_map = {
                    "RTH_ONLY": OutsideRTH.RTHOnly,
                    "ANY_TIME": OutsideRTH.AnyTime,
                    "OVERNIGHT": OutsideRTH.Overnight,
                }
                if mkt == Market.US and rth_key not in lb_rth_map:
                    raise ValueError(f"无效的 outside_rth 参数 '{outside_rth}'，可选: RTH_ONLY / ANY_TIME / OVERNIGHT")
                await self.limiter.acquire()
                try:
                    # Strictly OrderType.LO (never MO) to comply with US extended/23h overnight rules
                    resp = await self.trade_ctx.submit_order(
                        symbol=sym,
                        order_type=OrderType.LO,
                        side=lb_side,
                        submitted_quantity=Decimal(qty),
                        time_in_force=TimeInForceType.Day,
                        submitted_price=Decimal(str(limit_px)),
                        outside_rth=lb_rth_map[rth_key] if mkt == Market.US else None,
                        remark=f"cairn:alpha_campaign:{merged[sym].sleeve if sym in merged else 'exit'}"[:64],
                        client_request_id=req_id,
                    )
                    order_id = str(getattr(resp, "order_id", ""))
                    if item.get("is_closing") and order_id:
                        closing_order_ids.append(order_id)
                    inflight_symbols.add(sym)
                    self.state_db.log_order(
                        client_request_id=req_id,
                        order_id=order_id,
                        mode=ExecutionMode.PAPER.value,
                        symbol=sym,
                        market=mkt.value,
                        side=side_enum.value,
                        quantity=qty,
                        price=limit_px,
                        order_type="LO",
                        status="SUBMITTED",
                        message=f"alpha_campaign target_w={item['target_weight']:+.2%}",
                    )
                    ccy = "HKD" if mkt == Market.HK else "USD"
                    est_fee = _estimate_paper_fees(mkt, sym, side_enum, qty, ref_px)
                    self.state_db.record_paper_ledger_trade(
                        trade_id=req_id,
                        strategy=f"campaign_{merged[sym].sleeve if sym in merged else 'rebal'}",
                        symbol=sym,
                        market=mkt.value,
                        currency=ccy,
                        side=side_enum.value,
                        quantity=qty,
                        fill_price=ref_px,
                        fees=est_fee,
                        broker_order_id=order_id,
                        broker_status="SUBMITTED",
                        reason=merged[sym].reason if sym in merged else "调仓平仓离场",
                        executed_at=datetime.now(timezone.utc).isoformat(),
                    )
                    execution_results.append(
                        {
                            **item,
                            "submitted_qty": qty,
                            "limit_price": limit_px,
                            "order_id": order_id,
                            "accepted": True,
                            "status": "SUBMITTED",
                        }
                    )
                except Exception as exc:
                    self.state_db.log_order(
                        client_request_id=req_id,
                        order_id=None,
                        mode=ExecutionMode.PAPER.value,
                        symbol=sym,
                        market=mkt.value,
                        side=side_enum.value,
                        quantity=qty,
                        price=limit_px,
                        order_type="LO",
                        status="ERROR",
                        message=str(exc),
                    )
                    execution_results.append(
                        {**item, "submitted_qty": qty, "limit_price": limit_px, "accepted": False, "status": "ERROR", "reason": str(exc)}
                    )

        # Record NAV snapshot & campaign progress
        profit_hkd = nav_hkd - float(state["baseline_nav_hkd"])
        progress_pct = (profit_hkd / float(state["target_profit_hkd"])) * 100.0 if state["target_profit_hkd"] > 0 else 0.0
        nav_entry = {
            "ts_utc": datetime.now(timezone.utc).isoformat(),
            "nav_hkd": round(nav_hkd, 2),
            "profit_hkd": round(profit_hkd, 2),
            "progress_pct": round(progress_pct, 2),
            "drawdown_pct": round(dd_pct * 100.0, 2),
            "leverage_scale": plan.leverage_scale,
            "markets": sorted(eff_markets),
            "executed": execute,
            "orders_submitted": sum(1 for r in execution_results if r.get("accepted")),
        }
        state["nav_history"] = (state.get("nav_history") or [])[-299:] + [nav_entry]
        if execute:
            for m in eff_markets:
                state.setdefault("last_rebalance_by_market", {})[m] = nav_entry["ts_utc"]
            state["rebalance_history"] = (state.get("rebalance_history") or [])[-99:] + [
                {"ts_utc": nav_entry["ts_utc"], "markets": sorted(eff_markets), "results": execution_results}
            ]
        save_campaign_state(self.state_path, state)

        return {
            "campaign": self.config.campaign_name,
            "execute": execute,
            "markets": sorted(eff_markets),
            "account": acct,
            "profit_hkd": round(profit_hkd, 2),
            "target_profit_hkd": self.config.target_profit_hkd,
            "progress_pct": round(progress_pct, 2),
            "drawdown_pct": round(dd_pct * 100.0, 2),
            "plan": plan.to_dict(),
            "orders_plan": orders_plan,
            "execution_results": execution_results,
        }
