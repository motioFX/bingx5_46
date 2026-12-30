# -*- coding: utf-8 -*-
"""BingX Bot #4 (ls_basket_12h): Cross-Sectional Altcoin L/S Basket Bot.

Model: LS3 (MOM168 + OF168 / Hyst 4->6 / 12h) on U21厳選アルト + Dynamic F7 Exclusion Lock.
CLI:
  python3 -u bingx_ls_bot.py --demo --loop        # VST Demo Real API daemon
  python3 -u bingx_ls_bot.py --air --once         # AIR paper single rebalance check
  python3 -u bingx_ls_bot.py --dry-run            # Read-only ranking & plan preview
  python3 -u bingx_ls_bot.py --demo --once --force-rebalance
"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import ls_config as cfg
from bingx_ls_api import BingXLSAPI, _calc_slippage_bps, compute_qty_for_notional
from discord_notifier import LSDiscordNotifier
from ls_data import (
    compute_med_daily_vol_from_1h_map,
    fetch_btc_eth_trend_inputs_binance,
    fetch_btc_return_binance,
    fetch_market_top80_vitality_inputs,
    fetch_universe_1h_orderflow,
    refresh_monthly_dynamic_universe,
)
from ls_order_guard import (
    StrategyLedgerGuard,
    build_client_order_id,
    check_candle_freshness,
    evaluate_catastrophic_single_leg,
    evaluate_delta_imbalance,
    evaluate_portfolio_risk_guards,
    is_bot4_client_order_id,
)
from ls_strategy import (
    compute_effective_basket_sizing,
    compute_fresh_listing_vitality,
    compute_plan3_e1_side_leverage,
    compute_plan3_market_inputs,
    compute_plan3_side_leverage,
    compute_plan4_side_leverage,
    compute_symbol_features,
    compute_vol_target_side_leverage,
    plan_rebalance_actions,
    select_rebalance_targets,
)

JST = timezone(timedelta(hours=9))


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _append_jsonl(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, ensure_ascii=False) + "\n")


def _supports_kwarg(fn: Callable[..., Any], kwarg_name: str) -> bool:
    if hasattr(fn, "assert_called") or hasattr(fn, "assert_awaited"):
        return True
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for p in sig.parameters.values():
        if p.kind == inspect.Parameter.VAR_KEYWORD or p.name == kwarg_name:
            return True
    return False


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _is_hb_fresh(hb: Dict[str, Any], max_age_sec: float = 1800.0) -> bool:
    raw_ts = hb.get("timestamp")
    if raw_ts is None or raw_ts == "":
        return True
    ts_val: Optional[float] = None
    if isinstance(raw_ts, (int, float)):
        ts_val = float(raw_ts)
    elif isinstance(raw_ts, str):
        try:
            ts_val = float(raw_ts)
        except ValueError:
            try:
                dt = datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
                ts_val = (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
            except Exception:
                return False
    if ts_val is None or ts_val <= 0.0:
        return False
    return (time.time() - ts_val) <= max_age_sec


def collect_bot1_locked_symbols(
    bot1_state_path: Path = cfg.BOT1_STATE_PATH,
    bot1_hb_path: Path = cfg.BOT1_HEARTBEAT_PATH,
    exchange_positions: Optional[Dict[str, Dict[str, Any]]] = None,
    bot4_owned_symbols: Optional[Set[str]] = None,
) -> Set[str]:
    """Collect symbols currently active/pending in Bot #1 (F7) so Bot #4 never collides."""
    locked: Set[str] = set()
    st1 = _load_json(bot1_state_path, {})
    if isinstance(st1, dict):
        for key in ("active_positions", "pending_entry_orders"):
            bucket = st1.get(key)
            if isinstance(bucket, dict):
                for s in bucket.keys():
                    locked.add(str(s).strip().upper())

    hb1 = _load_json(bot1_hb_path, {})
    if isinstance(hb1, dict) and _is_hb_fresh(hb1):
        for s in (hb1.get("active_symbols") or []):
            locked.add(str(s).strip().upper())

    # Any live exchange position not owned by Bot #4 is treated as externally locked
    owned = {str(s).strip().upper() for s in (bot4_owned_symbols or set())}
    for sym in (exchange_positions or {}).keys():
        su = str(sym).strip().upper()
        if su not in owned:
            locked.add(su)

    return locked


def current_rebalance_slot_id(now_utc: datetime) -> Optional[str]:
    """Return 'YYYY-MM-DDTHH' slot ID when inside a valid 12h rebalance window (>= HH:05 UTC)."""
    hours = sorted({int(h) % 24 for h in (cfg.REBALANCE_UTC_HOURS or (5, 17))})
    minute_req = int(cfg.REBALANCE_UTC_MINUTE)
    cur_h = now_utc.hour
    cur_m = now_utc.minute
    if cur_h in hours and cur_m < minute_req:
        return None
    eligible = [h for h in hours if h <= cur_h]
    if eligible:
        slot_hr = eligible[-1]
        slot_day = now_utc
    else:
        slot_hr = hours[-1]
        slot_day = now_utc - timedelta(days=1)
    return f"{slot_day.strftime('%Y-%m-%d')}T{slot_hr:02d}"


def _fmt_px(px: float) -> str:
    v = float(px or 0.0)
    if v <= 0.0:
        return "-"
    if v >= 100.0:
        return f"{v:.2f}"
    if v >= 10.0:
        return f"{v:.3f}"
    if v >= 0.5:
        return f"{v:.4f}"
    return f"{v:.5f}"


def _next_rebalance_jst_label(now_jst: datetime) -> str:
    """Return next 12h rebalance time label in JST derived dynamically from cfg.REBALANCE_UTC_HOURS."""
    jst_hours = sorted({(int(h) + 9) % 24 for h in (cfg.REBALANCE_UTC_HOURS or (5, 17))})
    minute_req = int(cfg.REBALANCE_UTC_MINUTE)
    mins = now_jst.hour * 60 + now_jst.minute
    for jh in jst_hours:
        if mins < (jh * 60 + minute_req):
            return f"{jh:02d}:{minute_req:02d} JST"
    return f"翌{jst_hours[0]:02d}:{minute_req:02d} JST"


class BingXLSBot:
    """Independent 4th Bot: 12h Cross-Sectional Altcoin L/S Basket."""

    def __init__(
        self,
        mode: str = "demo",
        is_air: bool = False,
        dry_run: bool = False,
        state_path: Path = cfg.STATE_PATH,
        trades_path: Path = cfg.TRADES_HISTORY_PATH,
        heartbeat_path: Path = cfg.HEARTBEAT_PATH,
        sizing_mode: Optional[str] = None,
        audit_jsonl_path: Optional[Path] = None,
        dynamic_universe: Optional[bool] = None,
        fresh_gate: Optional[bool] = None,
        short_min_age: Optional[bool] = None,
        short_min_vol: Optional[bool] = None,
        dynamic_universe_state_path: Optional[Path] = None,
    ) -> None:
        self.mode = "live" if (mode == "live" and cfg.ALLOW_LIVE_TRADING) else "demo"
        self.is_air = bool(is_air)
        self.dry_run = bool(dry_run)
        self.state_path = state_path
        self.trades_path = trades_path
        self.heartbeat_path = heartbeat_path
        if audit_jsonl_path is not None:
            self.audit_jsonl_path = audit_jsonl_path
        elif state_path != cfg.STATE_PATH:
            self.audit_jsonl_path = state_path.parent / "ls_rebalance_audit.jsonl"
        else:
            self.audit_jsonl_path = cfg.REBALANCE_AUDIT_JSONL_PATH
        if dynamic_universe_state_path is not None:
            self.dynamic_universe_state_path = dynamic_universe_state_path
        elif state_path != cfg.STATE_PATH:
            self.dynamic_universe_state_path = state_path.parent / "dynamic_universe_state.json"
        else:
            self.dynamic_universe_state_path = cfg.DYNAMIC_UNIVERSE_STATE_PATH
        self._sizing_mode_override: Optional[str] = self._normalize_sizing_mode(sizing_mode) if sizing_mode else None
        self._dynamic_universe_override: Optional[bool] = (bool(dynamic_universe) if dynamic_universe is not None else None)
        self._fresh_gate_override: Optional[bool] = (bool(fresh_gate) if fresh_gate is not None else None)
        self._short_min_age_override: Optional[bool] = (bool(short_min_age) if short_min_age is not None else None)
        self._short_min_vol_override: Optional[bool] = (bool(short_min_vol) if short_min_vol is not None else None)

        self.api = BingXLSAPI(mode=self.mode, is_air=(self.is_air or self.dry_run))
        self._in_daemon_loop: bool = False
        self.order_guard = StrategyLedgerGuard()
        mode_tag = "AIR" if self.is_air else ("DRY" if self.dry_run else ("LIVE" if self.mode == "live" else "DEMO"))
        self.mode_tag = mode_tag
        self.notifier = LSDiscordNotifier(prefix=f"⚖️ [BingX L/S 4号機/{mode_tag}]", enabled=(not self.dry_run))

        self.state: Dict[str, Any] = self._load_state()
        self.trades_history: List[Dict[str, Any]] = _load_json(self.trades_path, [])
        if not isinstance(self.trades_history, list):
            self.trades_history = []

    @staticmethod
    def _normalize_sizing_mode(raw_mode: Optional[str]) -> str:
        val = str(raw_mode or getattr(cfg, "SIZING_MODE", "VT15")).strip().upper()
        if val in ("PLAN4", "P4", "PLAN4_HIGH_RET", "PLAN4_EDGE"):
            return "PLAN4"
        if val in ("PLAN3_E1", "E1", "PLAN3_BE_KER7", "PLAN3_E1_BOOST", "BE_KER7"):
            return "PLAN3_E1"
        if val in ("PLAN3", "PLAN3_EDGE", "EDGE", "P3"):
            return "PLAN3_EDGE"
        if val in ("VT25", "VOL25", "LEGACY_VT25"):
            return "VT25"
        return "VT15"

    def _resolve_sizing_mode(self) -> str:
        if self._sizing_mode_override:
            return self._sizing_mode_override
        return self._normalize_sizing_mode(getattr(cfg, "SIZING_MODE", "VT15"))

    def _is_dynamic_universe_enabled(self) -> bool:
        if self._dynamic_universe_override is not None:
            return self._dynamic_universe_override
        return bool(getattr(cfg, "DYNAMIC_UNIVERSE_ENABLED", False))

    def _is_fresh_gate_enabled(self) -> bool:
        if self._fresh_gate_override is not None:
            return self._fresh_gate_override
        return bool(getattr(cfg, "FRESH_LISTING_GATE_ENABLED", False))

    def _is_short_min_age_enabled(self) -> bool:
        if self._short_min_age_override is not None:
            return self._short_min_age_override
        return bool(getattr(cfg, "ASYM_SHORT_MIN_AGE_ENABLED", False))

    def _is_short_min_vol_enabled(self) -> bool:
        if self._short_min_vol_override is not None:
            return self._short_min_vol_override
        return bool(getattr(cfg, "SHORT_MIN_MED_DAILY_VOL_ENABLED", False))

    def _load_state(self) -> Dict[str, Any]:
        default_state = {
            "strategy": cfg.STRATEGY_NAME,
            "mode": self.mode_tag,
            "last_rebalance_slot": "",
            "last_rebalance_utc": "",
            "slot_retry_slot": "",
            "slot_retry_count": 0,
            "slot_last_retry_ts": 0.0,
            "daily_cb_day": "",
            "daily_realized_pnl": 0.0,
            "virtual_equity_usdt": float(cfg.BASE_EQUITY_USDT),
            "last_slot_equity_usdt": float(cfg.BASE_EQUITY_USDT),
            "last_slot_side_lev": float(cfg.DEFAULT_SIDE_LEVERAGE),
            "current_side_lev": float(cfg.DEFAULT_SIDE_LEVERAGE),
            "realized_ann_vol": None,
            "slot_base_returns": [],
            "fr_coverage_pct": None,
            "last_hourly_report_hour_jst": "",
            "graduation_start_slot": "",
            "graduation_start_utc": "",
            "graduation_slots_completed": 0,
            "last_fr_sync_ms": 0,
            "seen_fr_tran_ids": [],
            "cum_funding_pnl_usdt": 0.0,
            "last_slot_funding_pnl_usdt": 0.0,
            "prev_active_symbols": [],
            "positions": {},  # {SYMBOL: {side, qty, entry_price, notional_usdt, opened_at_jst, score}}
            "active_symbols": [],
            "pending_symbols": [],
            "pending_symbols_updated_at": 0.0,
            "orphan_watch_symbols": [],
            "peak_mtm_equity_usdt": float(cfg.BASE_EQUITY_USDT),
            "kill_switch_triggered": False,
            "kill_switch_reason": "",
            "kill_switch_at_utc": "",
        }
        loaded = _load_json(self.state_path, default_state)
        if not isinstance(loaded, dict):
            return default_state
        prev_strategy = str(loaded.get("strategy") or "")
        for k, v in default_state.items():
            loaded.setdefault(k, v)
        if prev_strategy and prev_strategy != cfg.STRATEGY_NAME:
            # Strategy version upgraded (e.g. E7-ASYM-EQ VT25/U59 -> PLAN4+B2+G10+S90d):
            # reset return buffer, graduation counter & peak MTM baseline cleanly while preserving open positions
            loaded["slot_base_returns"] = []
            loaded["realized_ann_vol"] = None
            loaded["current_side_lev"] = float(cfg.DEFAULT_SIDE_LEVERAGE)
            loaded["last_slot_side_lev"] = float(cfg.DEFAULT_SIDE_LEVERAGE)
            loaded["graduation_start_slot"] = ""
            loaded["graduation_start_utc"] = ""
            loaded["graduation_slots_completed"] = 0
            loaded["cum_funding_pnl_usdt"] = 0.0
            loaded["last_slot_funding_pnl_usdt"] = 0.0
            loaded["last_fr_sync_ms"] = 0
            loaded["seen_fr_tran_ids"] = []
            cur_veq = float(loaded.get("virtual_equity_usdt", cfg.BASE_EQUITY_USDT) or cfg.BASE_EQUITY_USDT)
            cur_upnl = sum(
                float((p or {}).get("unrealized_pnl_usdt", 0.0) or 0.0)
                for p in (loaded.get("positions") or {}).values()
                if isinstance(p, dict)
            )
            cur_mtm = round(max(10.0, cur_veq + cur_upnl), 4)
            loaded["peak_mtm_equity_usdt"] = cur_mtm
            loaded["last_slot_equity_usdt"] = cur_mtm
        loaded["strategy"] = cfg.STRATEGY_NAME
        return loaded

    def _save_state(self) -> None:
        if self.dry_run:
            return
        pos = self.state.get("positions") or {}
        self.state["active_symbols"] = sorted(pos.keys())
        self.state["mode"] = self.mode_tag
        _atomic_write_json(self.state_path, self.state)

    def _save_trades(self) -> None:
        if self.dry_run:
            return
        _atomic_write_json(self.trades_path, self.trades_history[-1000:])

    def _write_heartbeat(self, note: str = "OK") -> None:
        if self.dry_run:
            return
        pos = self.state.get("positions") or {}
        longs = sorted([s for s, p in pos.items() if str(p.get("side", "")).upper() == "LONG"])
        shorts = sorted([s for s, p in pos.items() if str(p.get("side", "")).upper() == "SHORT"])
        l_notional = 0.0
        s_notional = 0.0
        upnl_sum = 0.0
        for p in pos.values():
            side = str(p.get("side", "LONG")).upper()
            qty = float(p.get("qty", 0.0) or 0.0)
            epx = float(p.get("entry_price", 0.0) or 0.0)
            lpx = float(p.get("last_price") or epx or 0.0)
            notional = float(p.get("notional_usdt") or (qty * lpx))
            upnl = p.get("unrealized_pnl_usdt")
            if upnl is None and qty > 0.0 and epx > 0.0 and lpx > 0.0:
                upnl = ((lpx - epx) * qty) if side == "LONG" else ((epx - lpx) * qty)
            if side == "LONG":
                l_notional += notional
            else:
                s_notional += notional
            upnl_sum += float(upnl or 0.0)
        payload = {
            "timestamp": time.time(),
            "updated_at_jst": datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S"),
            "bot": "ls_basket_12h",
            "strategy": cfg.STRATEGY_NAME,
            "mode": self.mode_tag,
            "long_count": len(longs),
            "short_count": len(shorts),
            "long_notional_usdt": round(l_notional, 2),
            "short_notional_usdt": round(s_notional, 2),
            "unrealized_pnl_usdt": round(upnl_sum, 4),
            "long_symbols": longs,
            "short_symbols": shorts,
            "active_symbols": sorted(pos.keys()),
            "last_rebalance_slot": self.state.get("last_rebalance_slot", ""),
            "sizing_mode": self._resolve_sizing_mode(),
            "dynamic_universe_enabled": self._is_dynamic_universe_enabled(),
            "fresh_gate_enabled": self._is_fresh_gate_enabled(),
            "short_min_age_enabled": self._is_short_min_age_enabled(),
            "short_min_vol_enabled": self._is_short_min_vol_enabled(),
            "hyst_exit_k": int(getattr(cfg, "HYST_EXIT_K", 25)),
            "kill_switch_dd_pct": float(getattr(cfg, "MAX_DD_KILL_SWITCH_PCT", 0.30)),
            "daily_realized_pnl": round(float(self.state.get("daily_realized_pnl", 0.0) or 0.0), 4),
            "virtual_equity_usdt": round(float(self.state.get("virtual_equity_usdt", cfg.BASE_EQUITY_USDT) or cfg.BASE_EQUITY_USDT), 2),
            "peak_mtm_equity_usdt": round(float(self.state.get("peak_mtm_equity_usdt", cfg.BASE_EQUITY_USDT) or cfg.BASE_EQUITY_USDT), 2),
            "current_side_lev": round(float(self.state.get("current_side_lev", cfg.DEFAULT_SIDE_LEVERAGE) or cfg.DEFAULT_SIDE_LEVERAGE), 3),
            "realized_ann_vol": self.state.get("realized_ann_vol"),
            "fr_coverage_pct": self.state.get("fr_coverage_pct"),
            "hv10_fr180": (self.state.get("fresh_listing_vitality") or {}).get("hv10_fr180"),
            "cum_funding_pnl_usdt": round(float(self.state.get("cum_funding_pnl_usdt", 0.0) or 0.0), 4),
            "graduation_start_slot": self.state.get("graduation_start_slot", ""),
            "graduation_slots_completed": int(self.state.get("graduation_slots_completed", 0) or 0),
            "graduation_target_slots": int(getattr(cfg, "GRADUATION_TARGET_SLOTS", 28)),
            "note": note,
        }
        _atomic_write_json(self.heartbeat_path, payload)

    async def _sync_exchange_funding_fees(
        self,
        now_utc: datetime,
        owned_pos: Dict[str, Dict[str, Any]],
    ) -> float:
        """Idempotently sync newly settled BingX FUNDING_FEE for Bot #4's held symbols into virtual_equity_usdt."""
        if (
            self.is_air
            or self.dry_run
            or (not bool(getattr(cfg, "SYNC_EXCHANGE_FUNDING_FEE", True)))
            or (not hasattr(self.api, "get_income_history"))
        ):
            return 0.0
        now_ms = int(now_utc.timestamp() * 1000)
        last_ms = int(self.state.get("last_fr_sync_ms", 0) or 0)
        if last_ms <= 0:
            # First run / strategy reset: establish watermark without retroactively crediting legacy FR
            self.state["last_fr_sync_ms"] = now_ms
            self.state["last_slot_funding_pnl_usdt"] = 0.0
            return 0.0

        # Filter strictly to symbols owned by Bot #4 in the current or previous slot (never interfere with Bot #1)
        held_union: Set[str] = {str(s).strip().upper() for s in (owned_pos or {}).keys()}
        held_union |= {str(s).strip().upper() for s in (self.state.get("prev_active_symbols") or [])}
        if not held_union:
            self.state["last_fr_sync_ms"] = now_ms
            self.state["last_slot_funding_pnl_usdt"] = 0.0
            return 0.0

        rows = await self.api.get_income_history(start_ms=max(0, last_ms - 60_000), end_ms=now_ms)
        if rows is None:
            return 0.0

        seen_list: List[str] = [str(x) for x in (self.state.get("seen_fr_tran_ids") or [])]
        seen_set: Set[str] = set(seen_list)
        fr_delta = 0.0
        max_seen_ms = last_ms
        for r in rows:
            if not isinstance(r, dict):
                continue
            if str(r.get("incomeType") or "").strip().upper() != "FUNDING_FEE":
                continue
            sym = str(r.get("symbol") or "").strip().upper()
            if sym not in held_union:
                continue
            t_ms = int(r.get("time") or 0)
            raw_tid = str(r.get("tranId") or "").strip()
            dedup_id = raw_tid if raw_tid else f"{t_ms}:{sym}:{r.get('income')}"
            if dedup_id in seen_set:
                continue
            try:
                val = float(r.get("income") or 0.0)
            except (TypeError, ValueError):
                continue
            fr_delta += val
            seen_set.add(dedup_id)
            seen_list.append(dedup_id)
            if t_ms > max_seen_ms:
                max_seen_ms = t_ms

        self.state["seen_fr_tran_ids"] = seen_list[-500:]
        self.state["last_fr_sync_ms"] = max(now_ms, max_seen_ms)
        self.state["last_slot_funding_pnl_usdt"] = round(fr_delta, 4)
        if abs(fr_delta) > 1e-9:
            cur_veq = float(self.state.get("virtual_equity_usdt", cfg.BASE_EQUITY_USDT) or cfg.BASE_EQUITY_USDT)
            self.state["virtual_equity_usdt"] = round(max(10.0, cur_veq + fr_delta), 4)
            cum_fr = float(self.state.get("cum_funding_pnl_usdt", 0.0) or 0.0)
            self.state["cum_funding_pnl_usdt"] = round(cum_fr + fr_delta, 4)
        return round(fr_delta, 4)

    def _reset_daily_cb_if_needed(self, now_utc: datetime) -> None:
        today = now_utc.strftime("%Y-%m-%d")
        if self.state.get("daily_cb_day") != today:
            self.state["daily_cb_day"] = today
            self.state["daily_realized_pnl"] = 0.0

    def _record_closed_leg(
        self,
        symbol: str,
        pos: Dict[str, Any],
        exit_price: float,
        reason: str,
        now_utc: datetime,
        exit_slippage_bps: float = 0.0,
        exit_order_type: str = "",
    ) -> float:
        side = str(pos.get("side", "LONG")).upper()
        qty = float(pos.get("qty", 0.0) or 0.0)
        epx = float(pos.get("entry_price", 0.0) or 0.0)
        if qty <= 0.0 or epx <= 0.0 or exit_price <= 0.0:
            return 0.0
        gross = (exit_price - epx) * qty if side == "LONG" else (epx - exit_price) * qty
        entry_otype = str(pos.get("entry_order_type", "") or "").upper()
        entry_fee_r = cfg.MAKER_FEE_RATE if (not entry_otype or "MAKER" in entry_otype) else cfg.TAKER_FEE_RATE
        exit_otype_u = str(exit_order_type or "").upper()
        exit_fee_r = cfg.MAKER_FEE_RATE if ("MAKER" in exit_otype_u and "PARTIAL" not in exit_otype_u) else cfg.TAKER_FEE_RATE
        fee_est = (epx * qty * entry_fee_r) + (exit_price * qty * exit_fee_r)
        net = gross - fee_est

        self._reset_daily_cb_if_needed(now_utc)
        self.state["daily_realized_pnl"] = round(float(self.state.get("daily_realized_pnl", 0.0)) + net, 4)
        cur_veq = float(self.state.get("virtual_equity_usdt", cfg.BASE_EQUITY_USDT) or cfg.BASE_EQUITY_USDT)
        self.state["virtual_equity_usdt"] = round(max(10.0, cur_veq + net), 4)

        rec = {
            "symbol": symbol,
            "side": side,
            "qty": round(qty, 6),
            "entry_price": round(epx, 6),
            "exit_price": round(exit_price, 6),
            "gross_pnl_usdt": round(gross, 4),
            "est_net_pnl_usdt": round(net, 4),
            "entry_order_type": pos.get("entry_order_type", ""),
            "entry_slippage_bps": round(float(pos.get("entry_slippage_bps", 0.0) or 0.0), 2),
            "exit_slippage_bps": round(float(exit_slippage_bps or 0.0), 2),
            "reason": reason,
            "opened_at_jst": pos.get("opened_at_jst", ""),
            "closed_at_jst": now_utc.astimezone(JST).strftime("%Y-%m-%d %H:%M:%S"),
            "mode": self.mode_tag,
        }
        self.trades_history.append(rec)
        return net

    async def _reconcile_orphan_positions(
        self,
        ex_legs: Dict[Tuple[str, str], Dict[str, Any]],
        owned: Dict[str, Dict[str, Any]],
        now_utc: datetime,
    ) -> List[str]:
        """Recover Bot #4 fills orphaned by crash/timeout before collect_bot1_locked_symbols() runs."""
        watch_syms: Set[str] = {
            str(s).strip().upper()
            for s in (self.state.get("pending_symbols") or [])
            if str(s).strip()
        }
        watch_syms |= {
            str(s).strip().upper()
            for s in (self.state.get("orphan_watch_symbols") or [])
            if str(s).strip()
        }

        # Also inspect open orders carrying Bot #4 deterministic clientOrderId (`LS4-...`)
        if (not self.is_air) and (not self.dry_run) and hasattr(self.api, "get_open_orders"):
            try:
                open_orders = await self.api.get_open_orders()
                for od in (open_orders or []):
                    if is_bot4_client_order_id(od.get("clientOrderId") or od.get("clientOrderID")):
                        sym_o = str(od.get("symbol") or "").strip().upper()
                        if sym_o:
                            watch_syms.add(sym_o)
            except Exception:
                pass

        if not watch_syms:
            return []

        # Explicitly owned Bot #1 symbols must never be claimed as Bot #4 orphans
        bot1_explicit: Set[str] = set()
        st1 = _load_json(cfg.BOT1_STATE_PATH, {})
        if isinstance(st1, dict):
            for key in ("active_positions", "pending_entry_orders"):
                bucket = st1.get(key)
                if isinstance(bucket, dict):
                    for s in bucket.keys():
                        bot1_explicit.add(str(s).strip().upper())

        recovered: List[str] = []
        pend_set = {str(s).strip().upper() for s in (self.state.get("pending_symbols") or [])}
        watch_state_set = {str(s).strip().upper() for s in (self.state.get("orphan_watch_symbols") or [])}

        for (sym, ex_side), ep in ex_legs.items():
            su = str(sym).strip().upper()
            if su in owned or su not in watch_syms or su in bot1_explicit:
                continue
            qty = float(ep.get("qty", 0.0) or 0.0)
            if qty <= 0.0:
                continue
            epx = float(ep.get("entry_price") or ep.get("mark_price") or 0.0)
            mpx = float(ep.get("mark_price") or epx or 0.0)
            owned[su] = {
                "side": str(ex_side).upper(),
                "qty": qty,
                "entry_price": epx,
                "last_price": mpx,
                "notional_usdt": round(qty * mpx, 2),
                "unrealized_pnl_usdt": round(float(ep.get("unrealized_pnl", 0.0) or 0.0), 4),
                "score": 0.0,
                "entry_order_type": "RECOVERED_ORPHAN",
                "entry_slippage_bps": 0.0,
                "recovered_orphan": True,
                "opened_at_jst": now_utc.astimezone(JST).strftime("%Y-%m-%d %H:%M:%S"),
            }
            pend_set.discard(su)
            watch_state_set.discard(su)
            recovered.append(f"{su.replace('-USDT','')}({ex_side[:1]}:${qty*mpx:.1f})")

        # Clear watch entries that are confirmed flat on exchange
        ex_sym_set = {str(s).strip().upper() for (s, _) in ex_legs.keys()}
        for su in list(watch_state_set):
            if su not in ex_sym_set:
                watch_state_set.discard(su)

        self.state["pending_symbols"] = sorted(pend_set)
        if not pend_set:
            self.state["pending_symbols_updated_at"] = 0.0
        self.state["orphan_watch_symbols"] = sorted(watch_state_set)
        if recovered:
            self.state["positions"] = owned
            self._save_state()
            self.notifier.send(f"♻️ 孤児ポジションを4号機台帳へ自動回収: {', '.join(recovered)}", force_send=True)
        return recovered

    async def sync_positions_with_exchange(self) -> Dict[str, Dict[str, Any]]:
        """Reconcile Bot #4 owned positions with live VST/Live exchange positions by (symbol, side)."""
        if hasattr(self.api, "get_all_positions_by_leg"):
            ex_legs = await self.api.get_all_positions_by_leg()
            if ex_legs is None:
                return {}
            ex_pos = {sym: info for (sym, _side), info in ex_legs.items()}
        else:
            ex_pos = await self.api.get_all_positions()
            if ex_pos is None:
                return {}
            ex_legs = {(sym, str(info.get("side", "")).upper()): info for sym, info in ex_pos.items()}

        if self.is_air or self.dry_run:
            return ex_pos

        owned = self.state.get("positions") or {}
        now_utc = datetime.now(timezone.utc)
        # Recover any Bot #4 fills orphaned by prior crash/timeout BEFORE external lock classification
        await self._reconcile_orphan_positions(ex_legs, owned, now_utc)

        ext_notes: List[str] = []
        for sym in list(owned.keys()):
            pos = owned[sym]
            owned_side = str(pos.get("side", "LONG")).upper()
            ep = ex_legs.get((sym, owned_side))
            if ep is None:
                bid, ask = await self.api.fetch_book_ticker_async(sym)
                est_px = (bid if owned_side == "LONG" else ask) or float(pos.get("last_price") or pos.get("entry_price") or 0.0)
                net = self._record_closed_leg(sym, pos, est_px, "EXTERNAL_CLOSE", now_utc)
                owned.pop(sym, None)
                ext_notes.append(f"{sym.replace('-USDT','')}({owned_side[:1]}:Est {net:+.2f})")
            else:
                owned[sym]["qty"] = float(ep["qty"])
                if float(ep.get("entry_price", 0.0)) > 0.0:
                    owned[sym]["entry_price"] = float(ep["entry_price"])
                owned[sym]["side"] = str(ep["side"]).upper()
                if "unrealized_pnl" in ep:
                    owned[sym]["unrealized_pnl_usdt"] = round(float(ep["unrealized_pnl"]), 4)
        if ext_notes:
            self._save_trades()
        self.state["positions"] = owned
        self._save_state()
        if ext_notes:
            self.notifier.send(f"⚠️ 取引所側で既に決済済みのレッグを同期・記録: {', '.join(ext_notes)}", force_send=True)
        return ex_pos

    async def flatten_all_bot4_positions(
        self,
        reason: str,
        now_utc: Optional[datetime] = None,
        halt_bot: bool = True,
    ) -> Dict[str, Any]:
        """Flatten ONLY Bot #4 ledger-owned positions via StrategyLedgerGuard and optionally engage kill switch."""
        now_t = now_utc or datetime.now(timezone.utc)
        owned = self.state.get("positions") or {}
        slot_tag = now_t.strftime("%Y%m%d%H")
        closed: List[str] = []
        failed: List[str] = []
        realized = 0.0

        for idx, (sym, pos) in enumerate(list(owned.items()), start=1):
            side = str(pos.get("side", "LONG")).upper()
            qty = float(pos.get("qty", 0.0) or 0.0)
            ref_px = float(pos.get("last_price") or pos.get("entry_price") or 0.0)
            spec = self.api.get_spec(sym) if hasattr(self.api, "get_spec") else {}
            guard = self.order_guard.validate_order(
                "FLATTEN", sym, side, qty, ref_px, owned, spec=spec,
            )
            if not guard["allowed"]:
                failed.append(f"{sym}({guard['reason']})")
                continue
            cid = build_client_order_id(slot_tag, "FLATTEN", sym, seq=idx)
            close_fn = self.api.close_position_market
            if _supports_kwarg(close_fn, "client_order_id"):
                res = await close_fn(sym, side, guard["qty"], ref_px, client_order_id=cid)
            else:
                res = await close_fn(sym, side, guard["qty"], ref_px)
            if res.get("ok"):
                fill_px = float(res.get("fill_price") or ref_px)
                net = self._record_closed_leg(
                    sym, pos, fill_px, f"KILL_FLATTEN:{reason}", now_t,
                    exit_slippage_bps=float(res.get("slippage_bps", 0.0) or 0.0),
                    exit_order_type=str(res.get("order_type") or "MARKET_CLOSE"),
                )
                realized += net
                owned.pop(sym, None)
                self.state["positions"] = owned
                self._save_trades()
                self._save_state()
                closed.append(f"{sym.replace('-USDT','')}({side[:1]}:{net:+.2f})")
            else:
                failed.append(f"{sym}({res.get('msg', 'ERR')})")
            if not self.is_air:
                await asyncio.sleep(0.2)

        if halt_bot:
            self.state["kill_switch_triggered"] = True
            self.state["kill_switch_reason"] = str(reason)
            self.state["kill_switch_at_utc"] = now_t.isoformat()
        self.state["positions"] = owned
        self._save_state()
        self._write_heartbeat("KILL_SWITCH_HALTED" if halt_bot else "FLATTENED")
        self.notifier.send(
            f"🛑 **4号機緊急フラット化{'＋自動停止' if halt_bot else ''}** | 理由: `{reason}` | "
            f"決済: `{len(closed)}` ({', '.join(closed) or 'なし'}) | 失敗: `{len(failed)}` ({', '.join(failed) or 'なし'}) | "
            f"確定損益: `{realized:+.2f} USDT`",
            force_send=True,
        )
        return {"closed": closed, "failed": failed, "realized_pnl": round(realized, 4), "halted": halt_bot}

    async def check_emergency_stops(self) -> None:
        """Refresh MTM uPnL, enforce catastrophic single-leg hard cap (-45%), and MTM CB (-10%) / Peak DD (-25%) flatten."""
        pos_map = self.state.get("positions") or {}
        if not pos_map:
            return
        now_utc = datetime.now(timezone.utc)
        self._reset_daily_cb_if_needed(now_utc)
        triggered: List[str] = []
        marked_any = False
        slot_tag = now_utc.strftime("%Y%m%d%H")

        for idx, (sym, pos) in enumerate(list(pos_map.items()), start=1):
            epx = float(pos.get("entry_price", 0.0) or 0.0)
            if epx <= 0.0:
                continue
            bid, ask = await self.api.fetch_book_ticker_async(sym)
            side = str(pos.get("side", "LONG")).upper()
            cur_px = (bid if side == "LONG" else ask) or 0.0
            if cur_px <= 0.0:
                continue
            qty = float(pos.get("qty", 0.0) or 0.0)
            pos["last_price"] = round(cur_px, 6)
            pos["notional_usdt"] = round(qty * cur_px, 2)
            pos["unrealized_pnl_usdt"] = round(((cur_px - epx) * qty) if side == "LONG" else ((epx - cur_px) * qty), 4)
            marked_any = True

            hard_hit, ret = evaluate_catastrophic_single_leg(side, epx, cur_px)
            legacy_sl_hit = bool(getattr(cfg, "EMERGENCY_SINGLE_LEG_SL_ENABLED", False)) and (ret <= -abs(cfg.EMERGENCY_SINGLE_LEG_SL_PCT))
            catastrophic_hit = bool(getattr(cfg, "CATASTROPHIC_HARD_CAP_ENABLED", True)) and hard_hit
            if catastrophic_hit or legacy_sl_hit:
                reason_lbl = (
                    f"CATASTROPHIC_HARD_CAP_{int(round(cfg.CATASTROPHIC_SINGLE_LEG_LOSS_PCT*100))}PCT"
                    if catastrophic_hit
                    else f"EMERGENCY_SL_{int(round(cfg.EMERGENCY_SINGLE_LEG_SL_PCT*100))}PCT"
                )
                spec = self.api.get_spec(sym) if hasattr(self.api, "get_spec") else {}
                guard = self.order_guard.validate_order("HARDCAP", sym, side, qty, cur_px, pos_map, spec=spec)
                if not guard["allowed"]:
                    continue
                cid = build_client_order_id(slot_tag, "HARDCAP", sym, seq=idx)
                close_fn = self.api.close_position_market
                if _supports_kwarg(close_fn, "client_order_id"):
                    res = await close_fn(sym, side, guard["qty"], cur_px, client_order_id=cid)
                else:
                    res = await close_fn(sym, side, guard["qty"], cur_px)
                if res.get("ok"):
                    fill_px = float(res.get("fill_price") or cur_px)
                    net = self._record_closed_leg(
                        sym, pos, fill_px, reason_lbl, now_utc,
                        exit_slippage_bps=float(res.get("slippage_bps", 0.0) or 0.0),
                        exit_order_type=str(res.get("order_type") or "MARKET_CLOSE"),
                    )
                    pos_map.pop(sym, None)
                    self.state["positions"] = pos_map
                    self._save_trades()
                    self._save_state()
                    triggered.append(f"{sym}({side}, {ret*100:+.1f}%, Net {net:+.2f})")

        if triggered or marked_any:
            self.state["positions"] = pos_map
            self._save_state()
            self._write_heartbeat("CATASTROPHIC_HARD_CAP" if triggered else "RUNNING")
        if triggered:
            self.notifier.send(f"🚨 異常破綻ハードキャップ発動: {', '.join(triggered)}", force_send=True)

        # Exchange truth check: immediately alert on any ISOLATED leg or unexpectedly vanished (liquidated) leg
        if pos_map and (not self.is_air) and (not self.dry_run) and hasattr(self.api, "get_all_positions_by_leg"):
            try:
                ex_legs = await self.api.get_all_positions_by_leg()
            except Exception:
                ex_legs = None
            if ex_legs is not None:
                iso_syms: List[str] = []
                vanished_syms: List[str] = []
                for sym, pos in sorted(pos_map.items()):
                    su = str(sym).upper()
                    sd = str(pos.get("side", "LONG")).upper()
                    ex_info = ex_legs.get((su, sd))
                    if ex_info is None:
                        vanished_syms.append(f"{su.replace('-USDT', '')}({sd[0]})")
                    elif ex_info.get("isolated") is True:
                        liq_px = float(ex_info.get("liquidation_price") or 0.0)
                        iso_syms.append(f"{su.replace('-USDT', '')}({sd[0]}, liq=${liq_px:.4g})")
                alert_hour_key = now_utc.strftime("%Y-%m-%d %H")
                if iso_syms:
                    iso_key = f"{alert_hour_key}|{','.join(iso_syms)}"
                    if self.state.get("last_isolated_alert_key") != iso_key:
                        self.state["last_isolated_alert_key"] = iso_key
                        self._save_state()
                        self.notifier.send(
                            f"🚨 **【緊急警告】分離マージン(ISOLATED)建玉を検知**: {', '.join(iso_syms)}\n"
                            f"クロスマージン化が必要です（放置すると約10%逆行で強制決済リスクあり）。",
                            force_send=True,
                        )
                if vanished_syms:
                    van_key = f"{alert_hour_key}|{','.join(vanished_syms)}"
                    if self.state.get("last_vanished_alert_key") != van_key:
                        self.state["last_vanished_alert_key"] = van_key
                        self._save_state()
                        self.notifier.send(
                            f"⚠️ **【取引所建玉消滅検知】** 内部台帳にある銘柄が取引所上で不在です: {', '.join(vanished_syms)}\n"
                            f"強制決済または手動決済の可能性があります（次回リバランスで自動同期）。",
                            force_send=True,
                        )

        # Portfolio MTM Daily CB (-10%) & Cumulative Peak MTM DD Kill Switch (-25%)
        if pos_map and (not self.dry_run):
            upnl_tot = sum(float(p.get("unrealized_pnl_usdt", 0.0) or 0.0) for p in pos_map.values())
            risk = evaluate_portfolio_risk_guards(
                daily_realized_pnl=float(self.state.get("daily_realized_pnl", 0.0) or 0.0),
                unrealized_pnl=upnl_tot,
                virtual_equity_usdt=float(self.state.get("virtual_equity_usdt", cfg.BASE_EQUITY_USDT) or cfg.BASE_EQUITY_USDT),
                peak_mtm_equity_usdt=float(self.state.get("peak_mtm_equity_usdt", cfg.BASE_EQUITY_USDT) or cfg.BASE_EQUITY_USDT),
            )
            self.state["peak_mtm_equity_usdt"] = risk["peak_mtm_equity"]
            self._save_state()
            if risk["should_flatten_and_halt"]:
                await self.flatten_all_bot4_positions(risk["reason"], now_utc=now_utc, halt_bot=True)

    async def run_rebalance_cycle(self, force: bool = False) -> Dict[str, Any]:
        try:
            return await self._run_rebalance_cycle_impl(force=force)
        finally:
            if (not self._in_daemon_loop) and hasattr(self.api, "close"):
                await self.api.close()

    async def _run_rebalance_cycle_impl(self, force: bool = False) -> Dict[str, Any]:
        now_utc = datetime.now(timezone.utc)
        self._reset_daily_cb_if_needed(now_utc)
        slot_id = current_rebalance_slot_id(now_utc) or now_utc.strftime("%Y-%m-%dT%H")

        if (not force) and (not self.dry_run):
            if bool(self.state.get("kill_switch_triggered", False)):
                self._write_heartbeat("KILL_SWITCH_HALTED")
                return {
                    "executed": False,
                    "reason": "KILL_SWITCH_HALTED",
                    "kill_switch_reason": self.state.get("kill_switch_reason", ""),
                }
            if current_rebalance_slot_id(now_utc) is None:
                self._write_heartbeat("WAITING_SLOT")
                return {"executed": False, "reason": "BEFORE_REBALANCE_MINUTE"}
            if self.state.get("last_rebalance_slot") == slot_id:
                self._write_heartbeat("SLOT_ALREADY_DONE")
                return {"executed": False, "reason": "SLOT_ALREADY_DONE"}
            if self.state.get("slot_retry_slot") == slot_id:
                retry_cnt = int(self.state.get("slot_retry_count", 0) or 0)
                last_try = float(self.state.get("slot_last_retry_ts", 0.0) or 0.0)
                if retry_cnt > 0 and (time.time() - last_try) < 180.0:
                    self._write_heartbeat("RETRY_COOLDOWN")
                    return {"executed": False, "reason": "RETRY_COOLDOWN"}

        # Fetch live exchange equity & availableMargin ONLY in LIVE real-money mode (never in VST Demo/AIR)
        live_equity: Optional[float] = None
        available_margin_usdt: Optional[float] = None
        if (
            self.mode == "live"
            and (not self.is_air)
            and (not self.dry_run)
            and bool(getattr(cfg, "LIVE_SYNC_EXCHANGE_EQUITY", True))
            and hasattr(self.api, "get_account_balance")
        ):
            bal_info = await self.api.get_account_balance()
            if isinstance(bal_info, dict) and float(bal_info.get("equity", 0.0) or 0.0) > 0.0:
                live_equity = float(bal_info["equity"])
                if bal_info.get("available_margin") is not None:
                    available_margin_usdt = float(bal_info["available_margin"])
                cap = float(getattr(cfg, "LIVE_EQUITY_CAP_USDT", 0.0) or 0.0)
                if cap > 0.0:
                    live_equity = min(live_equity, cap)

        # 1) Sync owned positions (including orphan recovery) & detect Bot #1 locked symbols + exchange tradable universe
        ex_pos = await self.sync_positions_with_exchange()
        owned_pos = self.state.get("positions") or {}
        locked_syms: Set[str] = set()
        if cfg.DYNAMIC_F7_LOCK:
            locked_syms = collect_bot1_locked_symbols(
                exchange_positions=ex_pos,
                bot4_owned_symbols=set(owned_pos.keys()),
            )

        tradable_set: Set[str] = set()
        if hasattr(self.api, "fetch_tradable_symbols") and (not self.is_air):
            tradable_set = self.api.fetch_tradable_symbols()

        use_dyn_u = self._is_dynamic_universe_enabled()
        use_fresh_gate = self._is_fresh_gate_enabled()
        use_short_min_age = self._is_short_min_age_enabled()
        use_short_min_vol = self._is_short_min_vol_enabled()
        dyn_info: Dict[str, Any] = {}
        universe_source = "STATIC_U59"
        if use_dyn_u:
            try:
                dyn_info = refresh_monthly_dynamic_universe(
                    tradable_symbols=(tradable_set or None),
                    state_path=self.dynamic_universe_state_path,
                    now_utc=now_utc,
                )
                raw_pool = list(dyn_info.get("symbols") or cfg.UNIVERSE_SYMBOLS)
                universe_source = str(dyn_info.get("source") or "MONTHLY_B2")
            except Exception as exc:
                print(f"[BingX LS Bot] dynamic universe refresh fallback: {exc}")
                raw_pool = list(cfg.UNIVERSE_SYMBOLS)
                universe_source = "FALLBACK_STATIC_U59"
        else:
            raw_pool = list(cfg.UNIVERSE_SYMBOLS)

        if tradable_set:
            universe_pool = [s for s in raw_pool if str(s).strip().upper() in tradable_set]
        else:
            universe_pool = list(raw_pool)

        # 2) Fetch strictly closed 1h OHLCV + OrderFlow + 7d Funding Rate for universe
        ohlcv_map = fetch_universe_1h_orderflow(universe_pool, limit=cfg.CANDLE_FETCH_HOURS)
        if bool(getattr(cfg, "STALE_CANDLE_GUARD_ENABLED", True)) and (not self.is_air):
            fresh_info = check_candle_freshness(
                ohlcv_map,
                now_utc_ts=now_utc.timestamp(),
                strict_wall_clock=(not force),
            )
            if not fresh_info["fresh"]:
                self._write_heartbeat("STALE_CANDLE_DATA")
                self.notifier.send(
                    f"⚠️ データ鮮度ガード発動 (新鮮={fresh_info['fresh_count']}/{fresh_info['total_count']}, "
                    f"中央遅延={fresh_info['median_age_sec']}s) のためリバランス見送り",
                    force_send=True,
                )
                return {"executed": False, "reason": "STALE_CANDLE_DATA", "freshness": fresh_info}
        features = compute_symbol_features(ohlcv_map, excluded_symbols=locked_syms)
        fr_ok_cnt = sum(1 for f in features.values() if f.get("factor_count", 2.0) >= 3.0)
        fr_cov_pct = round((fr_ok_cnt / max(1, len(features))) * 100.0, 1) if features else 0.0
        self.state["fr_coverage_pct"] = fr_cov_pct

        # 2b) Fresh-Listing Vitality (HV10_Fr180 / BN_new90d), Short Liquidity Filter (A20 >= $20M) & Short Age metadata
        vitality_info: Optional[Dict[str, Any]] = None
        short_excluded_syms: Set[str] = set()
        short_vol_excluded_syms: Set[str] = set()
        med_vol_1h_map: Dict[str, float] = compute_med_daily_vol_from_1h_map(ohlcv_map) if (use_short_min_vol or use_dyn_u) else {}
        if use_short_min_vol and med_vol_1h_map:
            min_short_vol_usd = float(getattr(cfg, "SHORT_MIN_MED_DAILY_VOL_USD", 20_000_000.0))
            for sym_f in features.keys():
                mv_f = med_vol_1h_map.get(str(sym_f).strip().upper())
                if mv_f is None or (not (mv_f >= min_short_vol_usd)):
                    short_vol_excluded_syms.add(sym_f)
            short_excluded_syms |= short_vol_excluded_syms
        want_vitality = use_fresh_gate or use_short_min_age or (bool(getattr(cfg, "FRESH_LISTING_MONITOR_ENABLED", True)) and (not self.is_air))
        if want_vitality:
            try:
                if use_dyn_u and dyn_info.get("ok"):
                    vit_syms = list(universe_pool)
                    vit_ob = dict(dyn_info.get("onboard_sec_by_sym") or {})
                    vit_med = dict(dyn_info.get("med_daily_vol_usd_by_sym") or {})
                    # Overlay freshly computed 30d median daily vol from 1h bars (zero extra API calls)
                    vit_med.update(med_vol_1h_map)
                    vit_all_ob = list(dyn_info.get("all_alt_onboard_secs") or [])
                    vit_api_ok = len(vit_ob) > 0
                else:
                    mkt_vit = fetch_market_top80_vitality_inputs(now_ts_sec=now_utc.timestamp())
                    vit_syms = list(mkt_vit.get("universe_symbols") or [])
                    vit_ob = dict(mkt_vit.get("onboard_sec_by_sym") or {})
                    vit_med = dict(mkt_vit.get("med_daily_vol_usd_by_sym") or {})
                    vit_all_ob = list(mkt_vit.get("all_alt_onboard_secs") or [])
                    vit_api_ok = bool(mkt_vit.get("api_ok", False))

                vitality_info = compute_fresh_listing_vitality(
                    universe_symbols=vit_syms,
                    onboard_sec_by_sym=vit_ob,
                    med_daily_vol_usd_by_sym=vit_med,
                    all_alt_onboard_secs=vit_all_ob,
                    now_ts_sec=now_utc.timestamp(),
                    gate_enabled=use_fresh_gate,
                    api_ok=vit_api_ok,
                )
                self.state["fresh_listing_vitality"] = vitality_info
                if use_short_min_age and vit_api_ok and vit_ob:
                    s_min_age = float(getattr(cfg, "SHORT_MIN_LISTING_AGE_DAYS", 90.0))
                    now_s_chk = now_utc.timestamp()
                    for sym_f in features.keys():
                        ob_f = vit_ob.get(sym_f)
                        if ob_f is not None and ((now_s_chk - float(ob_f)) / 86400.0) < s_min_age:
                            short_excluded_syms.add(sym_f)
            except Exception as exc:
                print(f"[BingX LS Bot] fresh-listing vitality monitor fallback: {exc}")
                vitality_info = compute_fresh_listing_vitality(
                    universe_symbols=[],
                    onboard_sec_by_sym={},
                    med_daily_vol_usd_by_sym={},
                    all_alt_onboard_secs=[],
                    now_ts_sec=now_utc.timestamp(),
                    gate_enabled=use_fresh_gate,
                    api_ok=False,
                )
                self.state["fresh_listing_vitality"] = vitality_info

        # Update mark-to-market virtual equity & record causal slot base return for VT25 (once per new slot)
        upnl_now = 0.0
        for sym, pos in owned_pos.items():
            px = float((features.get(sym) or {}).get("close") or pos.get("last_price") or pos.get("entry_price") or 0.0)
            if px > 0.0:
                pos["last_price"] = px
                qty_p = float(pos.get("qty", 0.0) or 0.0)
                epx_p = float(pos.get("entry_price", 0.0) or 0.0)
                side_p = str(pos.get("side", "LONG")).upper()
                pos["notional_usdt"] = round(qty_p * px, 2)
                upnl_p = ((px - epx_p) * qty_p) if side_p == "LONG" else ((epx_p - px) * qty_p)
                pos["unrealized_pnl_usdt"] = round(upnl_p, 4)
                upnl_now += upnl_p

        # Bootstrap virtual equity from live exchange balance on brand-new LIVE launch (clean state)
        prev_slot_id = str(self.state.get("last_rebalance_slot", "") or "")
        if live_equity is not None and (not prev_slot_id) and (not owned_pos):
            self.state["virtual_equity_usdt"] = round(live_equity, 4)
            self.state["last_slot_equity_usdt"] = round(live_equity, 4)
            self.state["peak_mtm_equity_usdt"] = round(live_equity, 4)

        # Idempotently sync real settled BingX FUNDING_FEE for Bot #4's held legs BEFORE MTM/VT25 calculation
        slot_fr_pnl = await self._sync_exchange_funding_fees(now_utc, owned_pos)

        # MTM-inclusive Daily CB (-10%) & Cumulative Peak MTM DD Kill Switch (-25%) -> Flatten & Halt
        risk_guard = evaluate_portfolio_risk_guards(
            daily_realized_pnl=float(self.state.get("daily_realized_pnl", 0.0) or 0.0),
            unrealized_pnl=upnl_now,
            virtual_equity_usdt=float(self.state.get("virtual_equity_usdt", cfg.BASE_EQUITY_USDT) or cfg.BASE_EQUITY_USDT),
            peak_mtm_equity_usdt=float(self.state.get("peak_mtm_equity_usdt", cfg.BASE_EQUITY_USDT) or cfg.BASE_EQUITY_USDT),
            live_equity=live_equity,
        )
        self.state["peak_mtm_equity_usdt"] = risk_guard["peak_mtm_equity"]
        if (not force) and (not self.dry_run) and risk_guard["should_flatten_and_halt"]:
            flat_res = await self.flatten_all_bot4_positions(risk_guard["reason"], now_utc=now_utc, halt_bot=True)
            return {
                "executed": False,
                "reason": risk_guard["reason"],
                "flattened": True,
                "flatten_result": flat_res,
            }

        mtm_equity = max(10.0, float(self.state.get("virtual_equity_usdt", cfg.BASE_EQUITY_USDT)) + upnl_now)
        # In LIVE mode, size positions strictly from actual exchange equity while preserving pure Bot #4 VT25 return tracking
        sizing_equity = max(10.0, live_equity) if (live_equity is not None and live_equity > 0.0) else mtm_equity
        slot_hist: List[float] = list(self.state.get("slot_base_returns") or [])
        if prev_slot_id and prev_slot_id != slot_id and (not self.dry_run):
            raw_prev_lev = self.state.get("last_slot_side_lev", cfg.DEFAULT_SIDE_LEVERAGE)
            prev_lev_val = float(cfg.DEFAULT_SIDE_LEVERAGE if raw_prev_lev is None else raw_prev_lev)
            # Do not pollute VT25 / Sh28 return history with flat 0.0 returns from G10 STANDBY pause slots
            if prev_lev_val > 1e-6:
                prev_eq = max(10.0, float(self.state.get("last_slot_equity_usdt", mtm_equity) or mtm_equity))
                prev_lev = max(0.25, prev_lev_val)
                slot_base_ret = ((mtm_equity - prev_eq) / prev_eq) / prev_lev
                slot_hist.append(round(float(slot_base_ret), 6))
                slot_hist = slot_hist[-max(int(cfg.VOL_TARGET_LOOKBACK_SLOTS) * 2, 60):]

        cur_longs = [s for s, p in owned_pos.items() if str(p.get("side", "")).upper() == "LONG"]
        cur_shorts = [s for s, p in owned_pos.items() if str(p.get("side", "")).upper() == "SHORT"]
        min_valid_req = min(cfg.MIN_VALID_SYMBOLS, max(10, len(universe_pool) // 2))

        eff_sizing_mode = self._resolve_sizing_mode()
        realized_vol: Optional[float] = None
        plan3_meta: Optional[Dict[str, Any]] = None
        fresh_gate_mult = float((vitality_info or {}).get("applied_gate_mult", 1.0))
        fresh_gate_paused = bool((vitality_info or {}).get("should_pause", False))

        if fresh_gate_paused:
            side_lev = 0.0
            eff_side_notional = 0.0
            eff_top_k = 0
            eff_exit_k = 0
            sizing = {"side_notional_usdt": 0.0, "top_k": 0, "hyst_exit_k": 0, "effective_side_lev": 0.0}
            self.state["sizing_mode"] = eff_sizing_mode
            self.state["current_side_lev"] = 0.0
            self.state["realized_ann_vol"] = None
            sel = {
                "ready": True,
                "reason": "FRESH_GATE_DRY_STANDBY",
                "k_eff": 0,
                "exit_k": 0,
                "valid_symbols": len(features),
                "long_targets": {},
                "short_targets": {},
                "ranked_symbols": [],
                "ranked_short_symbols": [],
            }
        elif eff_sizing_mode in ("PLAN4", "PLAN3_EDGE", "PLAN3_E1"):
            # Match Colab SSoT order: select preliminary 6L+6S basket -> evaluate short-basket FR24 & BTC(+ETH) -> size
            pre_sel = select_rebalance_targets(
                features=features,
                current_long_syms=cur_longs,
                current_short_syms=cur_shorts,
                top_k=cfg.TOP_K,
                hyst_exit_k=cfg.HYST_EXIT_K,
                side_notional=cfg.SIDE_NOTIONAL_USDT,
                min_leg_notional=cfg.MIN_LEG_NOTIONAL_USDT,
                min_valid_symbols=min_valid_req,
                short_excluded_symbols=short_excluded_syms,
            )
            if not pre_sel.get("ready"):
                self._write_heartbeat(f"SKIP:{pre_sel.get('reason')}")
                self.notifier.send(f"⚠️ リバランス見送り: {pre_sel.get('reason')}", force_send=True)
                return {"executed": False, "reason": pre_sel.get("reason")}

            xs_med_ret_24h, fr_short_min_24h = compute_plan3_market_inputs(
                features=features,
                short_syms=list(pre_sel["short_targets"].keys()),
            )
            if eff_sizing_mode == "PLAN3_E1":
                be_inputs = fetch_btc_eth_trend_inputs_binance(
                    btc_symbol=cfg.PLAN3_BTC_SYMBOL,
                    eth_symbol=cfg.PLAN3_E1_ETH_SYMBOL,
                    ret_lookback_hours=cfg.PLAN3_BTC_LOOKBACK_HOURS,
                    ker_lookback_hours=cfg.PLAN3_E1_KER_LOOKBACK_HOURS,
                )
                side_lev, plan3_meta = compute_plan3_e1_side_leverage(
                    slot_base_returns=slot_hist,
                    btc_ret_336h=be_inputs.get("btc_ret_336h"),
                    btc_abs_ker_168=be_inputs.get("btc_abs_ker_168"),
                    eth_abs_ker_168=be_inputs.get("eth_abs_ker_168"),
                    xs_med_ret_24h=xs_med_ret_24h,
                    fr_short_min_24h=fr_short_min_24h,
                )
            elif eff_sizing_mode == "PLAN4":
                btc_ret_336h = fetch_btc_return_binance(
                    symbol=cfg.PLAN3_BTC_SYMBOL,
                    lookback_hours=cfg.PLAN3_BTC_LOOKBACK_HOURS,
                )
                side_lev, plan3_meta = compute_plan4_side_leverage(
                    slot_base_returns=slot_hist,
                    btc_ret_336h=btc_ret_336h,
                    xs_med_ret_24h=xs_med_ret_24h,
                    fr_short_min_24h=fr_short_min_24h,
                )
            else:
                btc_ret_336h = fetch_btc_return_binance(
                    symbol=cfg.PLAN3_BTC_SYMBOL,
                    lookback_hours=cfg.PLAN3_BTC_LOOKBACK_HOURS,
                )
                side_lev, plan3_meta = compute_plan3_side_leverage(
                    slot_base_returns=slot_hist,
                    btc_ret_336h=btc_ret_336h,
                    xs_med_ret_24h=xs_med_ret_24h,
                    fr_short_min_24h=fr_short_min_24h,
                )
            if fresh_gate_mult < 1.0:
                side_lev = round(side_lev * fresh_gate_mult, 4)
            sizing = compute_effective_basket_sizing(
                equity_usdt=sizing_equity,
                side_leverage=side_lev,
                max_top_k=cfg.TOP_K,
                hyst_exit_k=cfg.HYST_EXIT_K,
                min_leg_notional=cfg.MIN_LEG_NOTIONAL_USDT,
                n_valid=len(features),
            )
            eff_side_notional = float(sizing["side_notional_usdt"])
            eff_top_k = int(sizing["top_k"])
            eff_exit_k = int(sizing["hyst_exit_k"])
            self.state["sizing_mode"] = eff_sizing_mode
            self.state["current_side_lev"] = side_lev
            self.state["realized_ann_vol"] = None
            self.state["plan3_sizing_meta"] = plan3_meta

            sel = select_rebalance_targets(
                features=features,
                current_long_syms=cur_longs,
                current_short_syms=cur_shorts,
                top_k=eff_top_k,
                hyst_exit_k=eff_exit_k,
                side_notional=eff_side_notional,
                min_leg_notional=cfg.MIN_LEG_NOTIONAL_USDT,
                min_valid_symbols=min_valid_req,
                short_excluded_symbols=short_excluded_syms,
            )
            if not sel.get("ready"):
                self._write_heartbeat(f"SKIP:{sel.get('reason')}")
                self.notifier.send(f"⚠️ リバランス見送り: {sel.get('reason')}", force_send=True)
                return {"executed": False, "reason": sel.get("reason")}
        else:
            if eff_sizing_mode == "VT25":
                side_lev, realized_vol = compute_vol_target_side_leverage(
                    slot_hist,
                    target_ann_vol=float(getattr(cfg, "VT25_TARGET_ANNUAL", 0.25)),
                    default_lev=float(getattr(cfg, "VT25_DEFAULT_SIDE_LEV", 0.90)),
                    min_lev=float(getattr(cfg, "VT25_MIN_SIDE_LEV", 0.45)),
                    max_lev=float(getattr(cfg, "VT25_MAX_SIDE_LEV", 1.20)),
                )
            else:
                side_lev, realized_vol = compute_vol_target_side_leverage(
                    slot_hist,
                    target_ann_vol=float(cfg.VOL_TARGET_ANNUAL),
                    default_lev=float(cfg.DEFAULT_SIDE_LEVERAGE),
                    min_lev=float(cfg.VOL_TARGET_MIN_SIDE_LEV),
                    max_lev=float(cfg.VOL_TARGET_MAX_SIDE_LEV),
                )
            if fresh_gate_mult < 1.0:
                side_lev = round(side_lev * fresh_gate_mult, 4)
            sizing = compute_effective_basket_sizing(
                equity_usdt=sizing_equity,
                side_leverage=side_lev,
                max_top_k=cfg.TOP_K,
                hyst_exit_k=cfg.HYST_EXIT_K,
                min_leg_notional=cfg.MIN_LEG_NOTIONAL_USDT,
                n_valid=len(features),
            )
            eff_side_notional = float(sizing["side_notional_usdt"])
            eff_top_k = int(sizing["top_k"])
            eff_exit_k = int(sizing["hyst_exit_k"])
            self.state["sizing_mode"] = eff_sizing_mode
            self.state["current_side_lev"] = side_lev
            self.state["realized_ann_vol"] = realized_vol

            sel = select_rebalance_targets(
                features=features,
                current_long_syms=cur_longs,
                current_short_syms=cur_shorts,
                top_k=eff_top_k,
                hyst_exit_k=eff_exit_k,
                side_notional=eff_side_notional,
                min_leg_notional=cfg.MIN_LEG_NOTIONAL_USDT,
                min_valid_symbols=min_valid_req,
                short_excluded_symbols=short_excluded_syms,
            )
            if not sel.get("ready"):
                self._write_heartbeat(f"SKIP:{sel.get('reason')}")
                self.notifier.send(f"⚠️ リバランス見送り: {sel.get('reason')}", force_send=True)
                return {"executed": False, "reason": sel.get("reason")}

        plan = plan_rebalance_actions(
            current_positions=owned_pos,
            long_targets=sel["long_targets"],
            short_targets=sel["short_targets"],
            resize_threshold_usdt=cfg.RESIZE_DIFF_THRESHOLD_USDT,
            resize_threshold_pct=cfg.RESIZE_DIFF_PCT,
        )

        # Print / dry-run preview
        l_str = ", ".join(f"{s.replace('-USDT','')}(${v['notional_usdt']:.1f})" for s, v in sel["long_targets"].items())
        s_str = ", ".join(f"{s.replace('-USDT','')}(${v['notional_usdt']:.1f})" for s, v in sel["short_targets"].items())
        lock_str = ", ".join(sorted(locked_syms)) if locked_syms else "なし"
        if eff_sizing_mode in ("PLAN4", "PLAN3_EDGE", "PLAN3_E1") and plan3_meta is not None:
            b_pct = f"{plan3_meta['btc_ret_336h']*100:+.1f}%" if plan3_meta.get("btc_ret_336h") is not None else "N/A"
            sh_lbl = f"{plan3_meta['sh28']:+.2f}" if plan3_meta.get("sh28") is not None else f"WU {plan3_meta['sh_slots']}/{cfg.PLAN3_SH_MIN_SLOTS}"
            if eff_sizing_mode == "PLAN3_E1":
                k_val = f"{plan3_meta['be_abs_ker_168']:.3f}" if plan3_meta.get("be_abs_ker_168") is not None else "N/A"
                sizing_tag = "PLAN3_E1"
                vt_str = (
                    f"{side_lev:.2f}x ("
                    f"BTC14d {b_pct}->{plan3_meta['btc_mult']:.2f}x, "
                    f"BEaKER7 {k_val}[{plan3_meta.get('ker7_source','?')}]->{plan3_meta['ker7_mult']:.2f}x, "
                    f"Sqz {plan3_meta['sqz_mult']:.2f}x, "
                    f"Sh28 {sh_lbl}->{plan3_meta['sh_mult']:.2f}x)"
                )
            else:
                sizing_tag = "PLAN4" if eff_sizing_mode == "PLAN4" else "PLAN3"
                vt_str = (
                    f"{side_lev:.2f}x ("
                    f"BTC14d {b_pct}->{plan3_meta['btc_mult']:.2f}x, "
                    f"Sqz {plan3_meta['sqz_mult']:.2f}x, "
                    f"Sh28 {sh_lbl}->{plan3_meta['sh_mult']:.2f}x)"
                )
        else:
            sizing_tag = "VT25" if eff_sizing_mode == "VT25" else "VT15"
            vt_str = f"{side_lev:.2f}x (年率ボラ {realized_vol*100:.1f}%)" if realized_vol is not None else f"{side_lev:.2f}x (ウォームアップ {len(slot_hist)}/{cfg.VOL_TARGET_MIN_SLOTS})"

        vit_str = ""
        if vitality_info is not None:
            g_lbl = (
                f"有効({vitality_info['applied_gate_mult']:.2f}x{' 待機' if fresh_gate_paused else ''})"
                if use_fresh_gate
                else f"監視のみ(実効1.00x / G10推奨{vitality_info['raw_gate_mult']:.2f}x)"
            )
            vit_str = (
                f"HV10_Fr180={vitality_info['hv10_fr180']}[{vitality_info['regime']}] / "
                f"BN90={vitality_info['bn_new90d']} / VSh={vitality_info['fr180_vsh_pct']:.1f}% | Gate={g_lbl}"
            )

        if self.dry_run:
            print(f"[DRY-RUN] Strategy={cfg.STRATEGY_NAME} | Universe={universe_source}({len(universe_pool)}) | Sizing={sizing_tag} | Hyst={eff_exit_k} | Slot={slot_id} | Valid={sel['valid_symbols']}/{len(universe_pool)} | FR充足={fr_cov_pct:.0f}% | F7排他={lock_str}")
            print(f"  Equity=${mtm_equity:.2f} | {sizing_tag}={vt_str} | SideNotional=${eff_side_notional:.1f} ({eff_top_k}L+{eff_top_k}S)")
            if vit_str or use_short_min_vol:
                a20_lbl = f" | ShortVol20M除外={len(short_vol_excluded_syms)}" if use_short_min_vol else ""
                s90_lbl = f" | ShortAge90d除外={len(short_excluded_syms - short_vol_excluded_syms)}" if use_short_min_age else ""
                print(f"  FreshVitality: {vit_str or 'N/A'}{a20_lbl}{s90_lbl}")
            print(f"  LONG  ({len(sel['long_targets'])}枠): {l_str or '待機(0枠)'}")
            print(f"  SHORT ({len(sel['short_targets'])}枠): {s_str or '待機(0枠)'}")
            print(f"  Actions: close={len(plan['closes'])}, open={len(plan['opens'])}, resize={len(plan['resizes'])}, hold={len(plan['holds'])}")
            return {
                "executed": False, "dry_run": True, "selection": sel, "plan": plan,
                "locked": sorted(locked_syms), "sizing": sizing, "sizing_mode": eff_sizing_mode,
                "plan3_meta": plan3_meta, "universe_source": universe_source, "vitality": vitality_info,
                "short_excluded_count": len(short_excluded_syms),
                "short_vol_excluded_count": len(short_vol_excluded_syms),
            }

        # Cross-exchange FR divergence monitor (Binance signal FR vs BingX execution FR, non-blocking)
        cross_fr_max_div_bps: Optional[float] = None
        cross_fr_warn_syms: List[str] = []
        if (not self.is_air) and (not self.dry_run) and hasattr(self.api, "fetch_bingx_funding_rates_async"):
            try:
                bingx_fr_map = await self.api.fetch_bingx_funding_rates_async()
                if bingx_fr_map:
                    target_syms = list(sel["long_targets"].keys()) + list(sel["short_targets"].keys())
                    warn_bps = float(getattr(cfg, "CROSS_EXCHANGE_FR_DIVERGENCE_WARN_BPS", 5.0))
                    max_div = 0.0
                    for sym_f in target_syms:
                        bx_fr = bingx_fr_map.get(sym_f.upper())
                        df_f = ohlcv_map.get(sym_f)
                        if bx_fr is None or df_f is None:
                            continue
                        bn_fr24 = df_f.attrs.get("fr_sum_24h")
                        bn_fr168 = df_f.attrs.get("fr_sum_168h")
                        bn_8h = (float(bn_fr24) / 3.0) if bn_fr24 is not None else ((float(bn_fr168) / 21.0) if bn_fr168 is not None else None)
                        if bn_8h is None:
                            continue
                        div_bps = abs(float(bx_fr) - bn_8h) * 10000.0
                        if div_bps > max_div:
                            max_div = div_bps
                        if div_bps >= warn_bps:
                            cross_fr_warn_syms.append(f"{sym_f.replace('-USDT','')}:{div_bps:.1f}bps")
                    cross_fr_max_div_bps = round(max_div, 2)
                    if cross_fr_warn_syms:
                        print(f"[BingX LS Bot] Cross-exchange FR divergence alert (>= {warn_bps:.1f}bps/8h): {', '.join(cross_fr_warn_syms)}")
            except Exception as exc:
                print(f"[BingX LS Bot] Cross-exchange FR check warning: {exc}")

        # 3) Execute Phase 1: CLOSE removed/flipped legs first (with ledger guard, clientOrderId & per-leg save)
        exec_started_ts = time.time()
        realized_sum = 0.0
        closed_notes: List[str] = []
        close_failed_syms: Set[str] = set()
        exec_order_types: List[str] = []
        slippages_bps: List[float] = []
        is_costs_bps: List[float] = []
        order_seq = 0

        def _next_cid(act_name: str, sym_name: str) -> str:
            nonlocal order_seq
            order_seq += 1
            return build_client_order_id(slot_id, act_name, sym_name, seq=order_seq)

        def _refresh_rebal_heartbeat(note_lbl: str = "REBALANCING_MAKER") -> None:
            if self.state.get("pending_symbols"):
                self.state["pending_symbols_updated_at"] = time.time()
                self._save_state()
            self._write_heartbeat(note_lbl)

        close_tasks: List[Dict[str, Any]] = []
        close_meta: Dict[str, Tuple[Dict[str, Any], Dict[str, Any], float]] = {}
        for act in plan["closes"]:
            sym = act["symbol"]
            pos = owned_pos.get(sym)
            if not pos:
                continue
            ref_px = float((features.get(sym) or {}).get("close") or pos.get("last_price") or pos.get("entry_price") or 0.0)
            spec = self.api.get_spec(sym) if hasattr(self.api, "get_spec") else {}
            guard = self.order_guard.validate_order(
                "CLOSE", sym, pos["side"], float(pos["qty"]), ref_px, owned_pos, spec=spec,
            )
            if not guard["allowed"]:
                close_failed_syms.add(sym)
                self.notifier.send(f"🛡️ クローズガード遮断 {sym}: {guard['reason']}", force_send=True)
                continue
            close_tasks.append({
                "symbol": sym,
                "position_side": pos["side"],
                "action": "CLOSE",
                "qty": guard["qty"],
                "ref_price": ref_px,
                "client_order_id": _next_cid("CLOSE", sym),
            })
            close_meta[sym] = (act, pos, ref_px)

        def _apply_close_result(sym: str, act: Dict[str, Any], pos: Dict[str, Any], ref_px: float, res: Dict[str, Any]) -> None:
            nonlocal realized_sum
            if res.get("ok"):
                fill_px = float(res.get("fill_price") or ref_px)
                otype = str(res.get("order_type") or "")
                slip_bps = float(res.get("slippage_bps", 0.0) or 0.0)
                close_order_side = "SELL" if str(pos["side"]).upper() == "LONG" else "BUY"
                is_bps = _calc_slippage_bps(fill_px, ref_px, close_order_side)
                if otype and otype != "ALREADY_FLAT":
                    exec_order_types.append(otype)
                slippages_bps.append(slip_bps)
                is_costs_bps.append(is_bps)
                net = self._record_closed_leg(
                    sym, pos, fill_px, act["reason"], now_utc,
                    exit_slippage_bps=slip_bps, exit_order_type=otype,
                )
                realized_sum += net
                owned_pos.pop(sym, None)
                self.state["positions"] = owned_pos
                self._save_trades()
                self._save_state()
                closed_notes.append(f"{sym.replace('-USDT','')}({pos['side'][:1]}:{net:+.2f})")
            else:
                close_failed_syms.add(sym)
                self.notifier.send(f"⚠️ クローズ失敗 {sym}: {res.get('msg')}", force_send=True)

        exec_mode = str(getattr(cfg, "EXECUTION_MODE", "MARKET")).upper()
        use_parallel_close = (
            (not self.is_air)
            and (exec_mode != "MARKET")
            and bool(getattr(cfg, "POSTONLY_PARALLEL_MAKER_CLOSE", False))
            and hasattr(self.api, "execute_parallel_maker_batch")
            and ("close_position_market" not in getattr(self.api, "__dict__", {}))
        )
        if close_tasks:
            if use_parallel_close:
                close_chase_s = float(getattr(cfg, "POSTONLY_CLOSE_CHASE_INTERVAL_SECONDS", 10.0))
                close_poll_s = min(float(getattr(cfg, "POSTONLY_POLL_SECONDS", 10.0)), close_chase_s)
                close_results = await self.api.execute_parallel_maker_batch(
                    close_tasks,
                    max_wait_seconds=float(getattr(cfg, "POSTONLY_CLOSE_MAX_WAIT_SECONDS", 300.0)),
                    chase_interval_seconds=close_chase_s,
                    poll_interval_seconds=close_poll_s,
                    market_fallback=True,
                    heartbeat_cb=lambda: _refresh_rebal_heartbeat("REBALANCING_CLOSE_MAKER"),
                )
                for sym, (act, pos, ref_px) in close_meta.items():
                    _apply_close_result(sym, act, pos, ref_px, close_results.get(sym) or {"ok": False, "msg": "NO_CLOSE_RESULT"})
            else:
                close_fn = self.api.close_position_market
                pass_cid = _supports_kwarg(close_fn, "client_order_id")
                for t in close_tasks:
                    sym_c = t["symbol"]
                    if pass_cid:
                        res_c = await close_fn(
                            sym_c, t["position_side"], t["qty"], t["ref_price"],
                            client_order_id=t["client_order_id"],
                        )
                    else:
                        res_c = await close_fn(sym_c, t["position_side"], t["qty"], t["ref_price"])
                    act_c, pos_c, ref_px_c = close_meta[sym_c]
                    _apply_close_result(sym_c, act_c, pos_c, ref_px_c, res_c or {"ok": False, "msg": "NO_CLOSE_RESULT"})
                    if not self.is_air:
                        await asyncio.sleep(0.4)

        # Save trades BEFORE saving state (Write-Before-Release invariant so Bot #1 income sync sees Bot #4 closes first)
        self._save_trades()
        self.state["positions"] = owned_pos

        # Reserve all planned OPEN symbols BEFORE sending any exchange order to prevent Bot #1 TOCTOU hijacking
        pending_open_syms: Set[str] = {
            str(act["symbol"]).upper()
            for act in plan["opens"]
            if str(act["symbol"]).upper() not in close_failed_syms
        }
        self.state["pending_symbols"] = sorted(pending_open_syms)
        self.state["pending_symbols_updated_at"] = time.time() if pending_open_syms else 0.0
        self._save_state()

        # 4) Execute Phase 2: OPEN new legs + RESIZE held legs (with ledger guard, availableMargin check & per-leg save)
        opened_notes: List[str] = []
        open_failed_syms: Set[str] = set()
        resized_notes: List[str] = []
        rem_avail_margin: Optional[float] = available_margin_usdt
        orphan_watch_set: Set[str] = {str(s).strip().upper() for s in (self.state.get("orphan_watch_symbols") or [])}
        try:
            open_tasks: List[Dict[str, Any]] = []
            open_meta: Dict[str, Tuple[Dict[str, Any], float, float]] = {}
            for act in plan["opens"]:
                sym = act["symbol"]
                side = act["side"]
                if sym in close_failed_syms:
                    open_failed_syms.add(sym)
                    self.notifier.send(f"⚠️ クローズ未完了のため {sym}({side}) の新規発注をスキップ", force_send=True)
                    continue
                if cfg.DYNAMIC_F7_LOCK:
                    fresh_locked = collect_bot1_locked_symbols(
                        exchange_positions=ex_pos,
                        bot4_owned_symbols=set(owned_pos.keys()),
                    )
                    if sym in fresh_locked:
                        pending_open_syms.discard(sym.upper())
                        self.state["pending_symbols"] = sorted(pending_open_syms)
                        self.state["pending_symbols_updated_at"] = time.time() if pending_open_syms else 0.0
                        self._save_state()
                        self.notifier.send(f"🔒 [{sym}] リバランス中の1号機(F7)新規取得を検知したため発注回避", force_send=True)
                        continue
                ref_px = float(act["close"])
                spec = self.api.get_spec(sym)
                qty = compute_qty_for_notional(ref_px, float(act["notional_usdt"]), spec)
                if qty <= 0.0:
                    pending_open_syms.discard(sym.upper())
                    self.state["pending_symbols"] = sorted(pending_open_syms)
                    self.state["pending_symbols_updated_at"] = time.time() if pending_open_syms else 0.0
                    self._save_state()
                    continue
                guard = self.order_guard.validate_order(
                    "OPEN", sym, side, qty, ref_px, owned_pos, spec=spec,
                    available_margin_usdt=rem_avail_margin,
                    leverage=cfg.LEVERAGE,
                    margin_safety_mult=float(getattr(cfg, "MARGIN_SAFETY_MULTIPLIER", 1.25)),
                )
                if not guard["allowed"]:
                    open_failed_syms.add(sym)
                    pending_open_syms.discard(sym.upper())
                    self.state["pending_symbols"] = sorted(pending_open_syms)
                    self._save_state()
                    self.notifier.send(f"🛡️ 発注ガード遮断 {sym}({side}): {guard['reason']}", force_send=True)
                    continue
                if rem_avail_margin is not None:
                    rem_avail_margin = max(0.0, rem_avail_margin - float(guard["required_margin_usdt"]))
                open_tasks.append({
                    "symbol": sym,
                    "position_side": side,
                    "action": "OPEN",
                    "qty": guard["qty"],
                    "ref_price": ref_px,
                    "client_order_id": _next_cid("OPEN", sym),
                })
                open_meta[sym] = (act, guard["qty"], ref_px)

            # Collect eligible RESIZE tasks (dust-trim guarded by StrategyLedgerGuard)
            resize_tasks: List[Dict[str, Any]] = []
            resize_meta: Dict[str, Tuple[Dict[str, Any], Dict[str, Any], str, float, float]] = {}
            for act in plan["resizes"]:
                sym = act["symbol"]
                pos = owned_pos.get(sym)
                if not pos or sym in open_meta:
                    continue
                side = act["side"]
                delta = float(act["delta_notional"])
                ref_px = float(act["close"])
                spec = self.api.get_spec(sym)
                if delta > 0.0:
                    add_qty = compute_qty_for_notional(ref_px, delta, spec)
                    if add_qty > 0.0 and (add_qty * ref_px) >= float(spec.get("min_usdt", 5.0)):
                        guard = self.order_guard.validate_order(
                            "ADD", sym, side, add_qty, ref_px, owned_pos, spec=spec,
                            available_margin_usdt=rem_avail_margin,
                            leverage=cfg.LEVERAGE,
                            margin_safety_mult=float(getattr(cfg, "MARGIN_SAFETY_MULTIPLIER", 1.25)),
                        )
                        if guard["allowed"]:
                            if rem_avail_margin is not None:
                                rem_avail_margin = max(0.0, rem_avail_margin - float(guard["required_margin_usdt"]))
                            resize_tasks.append({
                                "symbol": sym, "position_side": side, "action": "OPEN",
                                "qty": guard["qty"], "ref_price": ref_px,
                                "client_order_id": _next_cid("ADD", sym),
                            })
                            resize_meta[sym] = (act, pos, "ADD", guard["qty"], ref_px)
                elif delta < 0.0:
                    red_qty = compute_qty_for_notional(ref_px, abs(delta), spec)
                    cur_qty = float(pos["qty"])
                    if 0.0 < red_qty < cur_qty * 0.85 and (red_qty * ref_px) >= float(spec.get("min_usdt", 5.0)):
                        guard = self.order_guard.validate_order(
                            "TRIM", sym, side, red_qty, ref_px, owned_pos, spec=spec,
                        )
                        if guard["allowed"]:
                            resize_tasks.append({
                                "symbol": sym, "position_side": side, "action": "CLOSE",
                                "qty": guard["qty"], "ref_price": ref_px,
                                "client_order_id": _next_cid("TRIM", sym),
                            })
                            resize_meta[sym] = (act, pos, "TRIM", guard["qty"], ref_px)

            def _apply_open_result(sym: str, act: Dict[str, Any], qty: float, ref_px: float, res: Dict[str, Any]) -> None:
                side = act["side"]
                if res.get("ok"):
                    fpx = float(res.get("fill_price") or ref_px)
                    fqty = float(res.get("qty") or qty)
                    otype = str(res.get("order_type") or "")
                    oslip = float(res.get("slippage_bps", 0.0) or 0.0)
                    open_order_side = "BUY" if str(side).upper() == "LONG" else "SELL"
                    is_bps = _calc_slippage_bps(fpx, ref_px, open_order_side)
                    if otype:
                        exec_order_types.append(otype)
                    slippages_bps.append(oslip)
                    is_costs_bps.append(is_bps)
                    owned_pos[sym] = {
                        "side": side,
                        "qty": fqty,
                        "entry_price": fpx,
                        "last_price": fpx,
                        "notional_usdt": round(fpx * fqty, 2),
                        "unrealized_pnl_usdt": 0.0,
                        "score": act["score"],
                        "entry_order_type": otype,
                        "entry_slippage_bps": round(oslip, 2),
                        "opened_at_jst": now_utc.astimezone(JST).strftime("%Y-%m-%d %H:%M:%S"),
                    }
                    opened_notes.append(f"{sym.replace('-USDT','')}({side[:1]}:${fpx*fqty:.1f})")
                    orphan_watch_set.discard(sym.upper())
                else:
                    open_failed_syms.add(sym)
                    err_msg = str(res.get("msg") or "")
                    err_low = err_msg.lower()
                    if any(k in err_low for k in ("timeout", "unknown", "no_response", "connection", "reset", "eof")):
                        orphan_watch_set.add(sym.upper())
                    self.notifier.send(f"⚠️ エントリー失敗 {sym}({side}): {err_msg}", force_send=True)
                pending_open_syms.discard(sym.upper())
                self.state["pending_symbols"] = sorted(pending_open_syms)
                self.state["pending_symbols_updated_at"] = time.time() if pending_open_syms else 0.0
                self.state["orphan_watch_symbols"] = sorted(orphan_watch_set)
                self.state["positions"] = owned_pos
                self._save_state()

            def _apply_resize_result(sym: str, act: Dict[str, Any], pos: Dict[str, Any], rtype: str, rqty: float, ref_px: float, res: Dict[str, Any]) -> None:
                nonlocal realized_sum
                if not res.get("ok"):
                    return
                fpx = float(res.get("fill_price") or ref_px)
                fqty = float(res.get("qty") or rqty)
                otype = str(res.get("order_type") or "")
                oslip = float(res.get("slippage_bps", 0.0) or 0.0)
                if otype:
                    exec_order_types.append(otype)
                slippages_bps.append(oslip)
                if rtype == "ADD":
                    old_qty = float(pos["qty"])
                    old_epx = float(pos["entry_price"])
                    new_qty = old_qty + fqty
                    pos["entry_price"] = (old_epx * old_qty + fpx * fqty) / new_qty if new_qty > 0 else fpx
                    pos["qty"] = new_qty
                    pos["notional_usdt"] = round(new_qty * ref_px, 2)
                    resized_notes.append(f"{sym.replace('-USDT','')}(+${fqty*fpx:.1f})")
                else:
                    cur_qty = float(pos["qty"])
                    partial_pos = dict(pos, qty=fqty)
                    net = self._record_closed_leg(
                        sym, partial_pos, fpx, "WEIGHT_TRIM", now_utc,
                        exit_slippage_bps=oslip, exit_order_type=otype,
                    )
                    realized_sum += net
                    pos["qty"] = max(0.0, cur_qty - fqty)
                    pos["notional_usdt"] = round(pos["qty"] * ref_px, 2)
                    resized_notes.append(f"{sym.replace('-USDT','')}(-${fqty*fpx:.1f})")
                    self._save_trades()
                self.state["positions"] = owned_pos
                self._save_state()

            use_parallel_open = (
                (not self.is_air)
                and (exec_mode != "MARKET")
                and hasattr(self.api, "execute_parallel_maker_batch")
                and ("place_entry_order" not in getattr(self.api, "__dict__", {}))
                and ("close_position_market" not in getattr(self.api, "__dict__", {}))
            )

            combined_tasks = open_tasks + resize_tasks
            if combined_tasks:
                if use_parallel_open:
                    batch_results = await self.api.execute_parallel_maker_batch(
                        combined_tasks,
                        max_wait_seconds=float(getattr(cfg, "POSTONLY_WAIT_SECONDS", 600.0)),
                        chase_interval_seconds=float(getattr(cfg, "POSTONLY_CHASE_INTERVAL_SECONDS", 60.0)),
                        poll_interval_seconds=float(getattr(cfg, "POSTONLY_POLL_SECONDS", 10.0)),
                        market_fallback=True,
                        heartbeat_cb=lambda: _refresh_rebal_heartbeat("REBALANCING_OPEN_MAKER"),
                    )
                    for sym, (act, qty, ref_px) in open_meta.items():
                        _apply_open_result(sym, act, qty, ref_px, batch_results.get(sym) or {"ok": False, "msg": "NO_OPEN_RESULT"})
                    for sym, (act, pos, rtype, rqty, ref_px) in resize_meta.items():
                        _apply_resize_result(sym, act, pos, rtype, rqty, ref_px, batch_results.get(sym) or {"ok": False})
                else:
                    use_direct_market_open = (
                        (not self.is_air)
                        and (exec_mode == "MARKET")
                        and hasattr(self.api, "place_market_order_guarded")
                        and ("place_entry_order" not in getattr(self.api, "__dict__", {}))
                    )
                    for t in combined_tasks:
                        su_t = t["symbol"]
                        cid_t = t.get("client_order_id")
                        if t["action"] == "OPEN":
                            if use_direct_market_open:
                                fn = self.api.place_market_order_guarded
                                res_t = (
                                    await fn(su_t, t["position_side"], "OPEN", t["qty"], t["ref_price"], client_order_id=cid_t)
                                    if _supports_kwarg(fn, "client_order_id")
                                    else await fn(su_t, t["position_side"], "OPEN", t["qty"], t["ref_price"])
                                )
                            else:
                                fn = self.api.place_entry_order
                                res_t = (
                                    await fn(su_t, t["position_side"], t["qty"], t["ref_price"], market_fallback=True, client_order_id=cid_t)
                                    if _supports_kwarg(fn, "client_order_id")
                                    else await fn(su_t, t["position_side"], t["qty"], t["ref_price"], market_fallback=True)
                                )
                        else:
                            fn = self.api.close_position_market
                            res_t = (
                                await fn(su_t, t["position_side"], t["qty"], t["ref_price"], client_order_id=cid_t)
                                if _supports_kwarg(fn, "client_order_id")
                                else await fn(su_t, t["position_side"], t["qty"], t["ref_price"])
                            )
                        # Persist state IMMEDIATELY after each individual leg completes (zero state loss on kill -9)
                        if su_t in open_meta:
                            act_o, qty_o, ref_o = open_meta[su_t]
                            _apply_open_result(su_t, act_o, qty_o, ref_o, res_t or {"ok": False, "msg": "NO_OPEN_RESULT"})
                        elif su_t in resize_meta:
                            act_r, pos_r, rt_r, rq_r, ref_r = resize_meta[su_t]
                            _apply_resize_result(su_t, act_r, pos_r, rt_r, rq_r, ref_r, res_t or {"ok": False})
                        if not self.is_air:
                            await asyncio.sleep(0.25)
        finally:
            self.state["pending_symbols"] = []
            self.state["pending_symbols_updated_at"] = 0.0
            self.state["orphan_watch_symbols"] = sorted(orphan_watch_set)
            self.state["positions"] = owned_pos
            self._save_state()

        # 5) Post-rebalance Delta Imbalance Guard (|Long - Short| / target > 25% -> Auto-Neutralize or Flatten+Halt)
        delta_info = evaluate_delta_imbalance(owned_pos, eff_side_notional)
        neutralized_notes: List[str] = []
        delta_flattened = False
        if delta_info["imbalanced"] and (not self.dry_run):
            heavy_side = delta_info["heavy_side"]
            # Close excess legs on the heavier side (largest notional first) until imbalance <= 25%
            heavy_legs = sorted(
                [(s, p) for s, p in owned_pos.items() if str(p.get("side", "")).upper() == heavy_side],
                key=lambda kv: float(kv[1].get("notional_usdt") or 0.0),
                reverse=True,
            )
            close_fn = self.api.close_position_market
            pass_cid = _supports_kwarg(close_fn, "client_order_id")
            for sym_h, pos_h in heavy_legs:
                delta_info = evaluate_delta_imbalance(owned_pos, eff_side_notional)
                if not delta_info["imbalanced"]:
                    break
                qty_h = float(pos_h.get("qty", 0.0) or 0.0)
                ref_h = float((features.get(sym_h) or {}).get("close") or pos_h.get("last_price") or pos_h.get("entry_price") or 0.0)
                spec_h = self.api.get_spec(sym_h) if hasattr(self.api, "get_spec") else {}
                guard_h = self.order_guard.validate_order("NEUTRALIZE", sym_h, heavy_side, qty_h, ref_h, owned_pos, spec=spec_h)
                if not guard_h["allowed"]:
                    continue
                cid_h = _next_cid("NEUTRALIZE", sym_h)
                res_h = (
                    await close_fn(sym_h, heavy_side, guard_h["qty"], ref_h, client_order_id=cid_h)
                    if pass_cid
                    else await close_fn(sym_h, heavy_side, guard_h["qty"], ref_h)
                )
                if res_h.get("ok"):
                    fpx_h = float(res_h.get("fill_price") or ref_h)
                    net_h = self._record_closed_leg(
                        sym_h, pos_h, fpx_h, "DELTA_NEUTRALIZE", now_utc,
                        exit_slippage_bps=float(res_h.get("slippage_bps", 0.0) or 0.0),
                        exit_order_type=str(res_h.get("order_type") or "MARKET_CLOSE"),
                    )
                    realized_sum += net_h
                    owned_pos.pop(sym_h, None)
                    self.state["positions"] = owned_pos
                    self._save_trades()
                    self._save_state()
                    neutralized_notes.append(f"{sym_h.replace('-USDT','')}({heavy_side[:1]})")

            delta_info = evaluate_delta_imbalance(owned_pos, eff_side_notional)
            if delta_info["imbalanced"]:
                # Unresolvable delta collapse -> Flatten all Bot #4 positions & halt
                await self.flatten_all_bot4_positions(
                    f"DELTA_COLLAPSE({delta_info['imbalance_ratio']*100:.1f}%>{cfg.DELTA_IMBALANCE_MAX_RATIO*100:.0f}%)",
                    now_utc=now_utc,
                    halt_bot=True,
                )
                delta_flattened = True
            elif neutralized_notes:
                self.notifier.send(
                    f"⚖️ 片張り不均衡を自動中立化: {', '.join(neutralized_notes)} 決済 -> 残差 `{delta_info['imbalance_ratio']*100:.1f}%`",
                    force_send=True,
                )

        has_failures = bool(close_failed_syms or open_failed_syms)
        self.state["positions"] = owned_pos
        if has_failures:
            prev_slot = self.state.get("slot_retry_slot")
            retry_cnt = (int(self.state.get("slot_retry_count", 0) or 0) + 1) if prev_slot == slot_id else 1
            self.state["slot_retry_slot"] = slot_id
            self.state["slot_retry_count"] = retry_cnt
            self.state["slot_last_retry_ts"] = time.time()
            if retry_cnt >= 3:
                self.state["last_rebalance_slot"] = slot_id
                self.state["last_rebalance_utc"] = now_utc.isoformat()
                failed_str = ", ".join(sorted(close_failed_syms | open_failed_syms))
                self.notifier.send(
                    f"🚨 リバランス3回リトライ上限到達 (`{slot_id} UTC`) | 未完了銘柄: {failed_str}",
                    force_send=True,
                )
        else:
            is_new_slot = (self.state.get("last_rebalance_slot") != slot_id)
            self.state["last_rebalance_slot"] = slot_id
            self.state["last_rebalance_utc"] = now_utc.isoformat()
            self.state["slot_base_returns"] = slot_hist
            self.state["last_slot_equity_usdt"] = round(mtm_equity, 4)
            self.state["last_slot_side_lev"] = side_lev
            self.state["prev_active_symbols"] = sorted(owned_pos.keys())
            if not self.state.get("graduation_start_slot"):
                self.state["graduation_start_slot"] = slot_id
                self.state["graduation_start_utc"] = now_utc.isoformat()
                self.state["graduation_slots_completed"] = 1
            elif is_new_slot:
                self.state["graduation_slots_completed"] = int(self.state.get("graduation_slots_completed", 0) or 0) + 1
            self.state["slot_retry_slot"] = ""
            self.state["slot_retry_count"] = 0
            self.state["slot_last_retry_ts"] = 0.0

        self._save_state()
        self._save_trades()
        self._write_heartbeat("REBALANCE_PARTIAL_RETRY" if has_failures and int(self.state.get("slot_retry_count", 0)) < 3 else "REBALANCED")

        maker_n = sum(
            1
            for t in exec_order_types
            if t in ("MAKER", "MAKER_PARTIAL", "MAKER_CLOSE", "AIR_MAKER", "AIR_MAKER_CLOSE", "SPREAD_GUARD_MAKER", "SPREAD_GUARD_MAKER_CLOSE")
        )
        total_n = len(exec_order_types)
        avg_slip = round(sum(slippages_bps) / len(slippages_bps), 2) if slippages_bps else 0.0
        avg_is_bps = round(sum(is_costs_bps) / len(is_costs_bps), 2) if is_costs_bps else 0.0
        exec_elapsed_s = round(time.time() - exec_started_ts, 1)

        # Persist immutable structured rebalance audit record (immune to log rotation/restart)
        try:
            audit_rec = {
                "slot": slot_id,
                "ts_utc": now_utc.isoformat(),
                "mode": self.mode_tag,
                "strategy": cfg.STRATEGY_NAME,
                "sizing_mode": eff_sizing_mode,
                "partial": bool(has_failures),
                "equity": round(sizing_equity, 4),
                "side_lev": round(side_lev, 4),
                "side_notional": round(eff_side_notional, 2),
                "longs": {s: round(float(v["notional_usdt"]), 2) for s, v in sel["long_targets"].items()},
                "shorts": {s: round(float(v["notional_usdt"]), 2) for s, v in sel["short_targets"].items()},
                "avg_slip_bps": avg_slip,
                "avg_is_bps": avg_is_bps,
                "duration_sec": exec_elapsed_s,
                "maker_rate_pct": round((maker_n / total_n) * 100.0, 1) if total_n > 0 else 100.0,
                "realized_pnl": round(realized_sum, 4),
                "slot_fr_pnl": round(slot_fr_pnl, 4),
                "delta_imbalance_ratio": delta_info["imbalance_ratio"],
                "delta_flattened": delta_flattened,
                "cross_fr_max_div_bps": cross_fr_max_div_bps,
                "plan3_meta": plan3_meta,
                "universe_source": universe_source,
                "universe_count": len(universe_pool),
                "fresh_gate_paused": fresh_gate_paused,
                "fresh_listing_vitality": vitality_info,
                "short_excluded_count": len(short_excluded_syms),
                "short_vol_excluded_count": len(short_vol_excluded_syms),
                "hyst_exit_k": eff_exit_k,
            }
            _append_jsonl(self.audit_jsonl_path, audit_rec)
        except Exception as exc:
            print(f"[BingX LS Bot] audit JSONL append warning: {exc}")
        grad_done = int(self.state.get("graduation_slots_completed", 0) or 0)
        grad_tgt = int(getattr(cfg, "GRADUATION_TARGET_SLOTS", 28))
        cum_fr = float(self.state.get("cum_funding_pnl_usdt", 0.0) or 0.0)
        w_lbl = "等金額1/K" if str(getattr(cfg, "WEIGHT_SCHEME", "EQUAL")).upper() == "EQUAL" else "逆ボラ"
        msg_lines = [
            f"🔄 **12h リバランス{'待機(新規上場枯渇)' if fresh_gate_paused else ('一部未完了(再試行予定)' if has_failures else '完了')}** (`{slot_id} UTC` | 対象 `{sel['valid_symbols']}/{len(universe_pool)}` 銘柄 | FR `{fr_cov_pct:.0f}%` | 卒業進捗 `{grad_done}/{grad_tgt}` | F7排他: {lock_str})",
            f"- **資金/{sizing_tag}**: 基準残高 `${sizing_equity:.2f}`{'(実口座連動)' if live_equity is not None else ''} | 動的片側レバ `{vt_str}` | 片側 `${eff_side_notional:.1f}` (`{eff_top_k}L+{eff_top_k}S` / {w_lbl})",
            f"- **LONG ({len(sel['long_targets'])}枠)**: {l_str or '待機(0枠)'}",
            f"- **SHORT ({len(sel['short_targets'])}枠)**: {s_str or '待機(0枠)'}",
            f"- **実行**: 決済 {len(closed_notes)} ({', '.join(closed_notes) or 'なし'}) | 新規 {len(opened_notes)} ({', '.join(opened_notes) or 'なし'}) | 調整 {len(resized_notes)}",
        ]
        if vit_str or use_short_min_vol:
            extra_s = []
            if use_short_min_vol:
                extra_s.append(f"`A20(<$20M)除外:{len(short_vol_excluded_syms)}`")
            if use_short_min_age:
                extra_s.append(f"`S>=90d除外:{len(short_excluded_syms - short_vol_excluded_syms)}`")
            extra_txt = (" | " + " | ".join(extra_s)) if extra_s else ""
            msg_lines.append(f"- **フィルタ/供給**: `{vit_str or 'N/A'}`{extra_txt}")
        if total_n > 0:
            if exec_mode == "MARKET" and maker_n == 0:
                msg_lines.append(f"- **執行品質**: 全成行 {total_n}/{total_n} | 平均スリッページ `{avg_slip:+.2f} bps` | 所要 `{exec_elapsed_s:.0f}秒`")
            else:
                maker_pct = (maker_n / total_n) * 100.0
                msg_lines.append(f"- **執行品質**: Maker {maker_n}/{total_n} ({maker_pct:.0f}%) | 平均スリッページ `{avg_slip:+.2f} bps` | 所要 `{exec_elapsed_s:.0f}秒`")
        msg_lines.append(
            f"- **今回確定損益**: `{realized_sum:+.2f} USDT` | **実FR同期**: `{slot_fr_pnl:+.4f}` (累計 `{cum_fr:+.4f}`) | **当日累計**: `{self.state['daily_realized_pnl']:+.2f} USDT`"
        )
        self.notifier.send("\n".join(msg_lines), force_send=True)
        return {
            "executed": True,
            "partial_failure": has_failures,
            "slot": slot_id,
            "closed": len(closed_notes),
            "opened": len(opened_notes),
            "realized_pnl": realized_sum,
            "sizing_equity": round(sizing_equity, 2),
            "side_notional": eff_side_notional,
            "top_k": eff_top_k,
            "maker_rate_pct": round((maker_n / total_n) * 100.0, 1) if total_n > 0 else 100.0,
            "avg_slippage_bps": avg_slip,
        }

    def format_hourly_position_report(
        self,
        now_utc: datetime,
        ex_legs: Optional[Dict[Tuple[str, str], Dict[str, Any]]] = None,
    ) -> str:
        """Format 1-hour Discord position status report using live exchange legs (with safe cache fallback)."""
        now_jst = now_utc.astimezone(JST)
        owned_pos = self.state.get("positions") or {}
        use_live = (not self.is_air) and (ex_legs is not None)

        rows: List[Dict[str, Any]] = []
        missing_legs: List[str] = []
        l_cnt, s_cnt = 0, 0
        l_not, s_not = 0.0, 0.0
        l_upnl, s_upnl = 0.0, 0.0

        for sym, pos in sorted(owned_pos.items()):
            su = str(sym).upper()
            side = str(pos.get("side", "LONG")).upper()
            if use_live:
                ex = (ex_legs or {}).get((su, side))
                if not ex:
                    missing_legs.append(f"{su.replace('-USDT', '')}({side[0]})")
                    continue
                qty = float(ex.get("qty", 0.0) or 0.0)
                epx = float(ex.get("entry_price") or pos.get("entry_price") or 0.0)
                mpx = float(ex.get("mark_price") or pos.get("last_price") or epx or 0.0)
                upnl = float(ex.get("unrealized_pnl", 0.0) or 0.0)
                notional = qty * mpx if (qty > 0.0 and mpx > 0.0) else float(pos.get("notional_usdt", 0.0) or 0.0)
                iso = ex.get("isolated")
                margin_lbl = "ISO" if iso is True else ("CROSS" if iso is False else "-")
            else:
                qty = float(pos.get("qty", 0.0) or 0.0)
                epx = float(pos.get("entry_price", 0.0) or 0.0)
                mpx = float(pos.get("last_price") or epx or 0.0)
                notional = float(pos.get("notional_usdt") or (qty * mpx))
                raw_u = pos.get("unrealized_pnl_usdt")
                if raw_u is not None:
                    upnl = float(raw_u)
                elif qty > 0.0 and epx > 0.0 and mpx > 0.0:
                    upnl = ((mpx - epx) * qty) if side == "LONG" else ((epx - mpx) * qty)
                else:
                    upnl = 0.0
                margin_lbl = "AIR" if self.is_air else "-"

            if side == "LONG":
                l_cnt += 1
                l_not += notional
                l_upnl += upnl
            else:
                s_cnt += 1
                s_not += notional
                s_upnl += upnl

            rows.append({
                "ticker": su.replace("-USDT", ""),
                "side": side,
                "entry": epx,
                "mark": mpx,
                "notional": notional,
                "upnl": upnl,
                "margin": margin_lbl,
            })

        rows.sort(key=lambda r: (0 if r["side"] == "LONG" else 1, r["ticker"]))
        tot_upnl = l_upnl + s_upnl
        net_not = l_not - s_not
        daily_real = float(self.state.get("daily_realized_pnl", 0.0) or 0.0)
        next_reb = _next_rebalance_jst_label(now_jst)
        src_tag = "" if (use_live or self.is_air) else " (キャッシュ参照)"

        lines = [
            f"⏰ **【4号機 L/S 毎時ポジション状況 ({now_jst.strftime('%H:%M')} JST)】**{src_tag}",
        ]
        if rows:
            lines.append(
                f"📊 実保有: `L:{l_cnt} (${l_not:.1f} / {l_upnl:+.2f})` / "
                f"`S:{s_cnt} (${s_not:.1f} / {s_upnl:+.2f})` | 純差: `${net_not:+.1f}`"
            )
            lines.append(
                f"💰 含み損益: **`{tot_upnl:+.2f} USDT`** | 当日確定(UTC): `{daily_real:+.2f} USDT` | 次回リバランス: `{next_reb}`"
            )
        else:
            lines.append(
                f"📊 実保有: **ノーポジ** (`0L / 0S`) | 当日確定(UTC): `{daily_real:+.2f} USDT` | 次回リバランス: `{next_reb}`"
            )

        if missing_legs:
            lines.append(f"⚠️ 取引所側消滅検知: `{', '.join(missing_legs)}` (次回リバランスで自動同期)")

        if rows:
            lines.append("```text")
            lines.append(f"{'銘柄':<8} {'方向':<5} {'建値':>8} {'現在値':>8} {'元本':>6} {'含み':>7} {'方式':<5}")
            lines.append("─" * 54)
            for r in rows:
                lines.append(
                    f"{r['ticker']:<8} {r['side']:<5} {_fmt_px(r['entry']):>8} {_fmt_px(r['mark']):>8} "
                    f"${r['notional']:>5.1f} {r['upnl']:>+7.3f} {r['margin']:<5}"
                )
            lines.append("```")

        return "\n".join(lines)

    async def maybe_send_hourly_status_report(
        self,
        now_utc: Optional[datetime] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Send 1-hour Discord position status report at HH:01 JST (once per JST hour)."""
        if (not force) and (not bool(getattr(cfg, "HOURLY_REPORT_ENABLED", True))):
            return {"sent": False, "reason": "disabled"}

        now = now_utc or datetime.now(timezone.utc)
        now_jst = now.astimezone(JST)
        hour_key = now_jst.strftime("%Y-%m-%d %H")
        target_min = int(getattr(cfg, "HOURLY_REPORT_JST_MINUTE", 1))

        if not force:
            if now_jst.minute < target_min:
                return {"sent": False, "reason": "before_minute"}
            if str(self.state.get("last_hourly_report_hour_jst", "")) == hour_key:
                return {"sent": False, "reason": "already_sent"}

        ex_legs: Optional[Dict[Tuple[str, str], Dict[str, Any]]] = None
        if not self.is_air:
            try:
                ex_legs = await self.api.get_all_positions_by_leg()
            except Exception as exc:
                print(f"[BingX LS Hourly Report Warning] position fetch failed: {exc}")
                ex_legs = None

        msg = self.format_hourly_position_report(now, ex_legs=ex_legs)
        sent = self.notifier.send(msg, force_send=True)
        self.state["last_hourly_report_hour_jst"] = hour_key
        self._save_state()
        return {"sent": bool(sent), "hour_key": hour_key, "message": msg}

    async def run_forever(self) -> None:
        cross_note = "AIR" if self.is_air else "ON_DEMAND_CROSSED"
        exec_mode = str(getattr(cfg, "EXECUTION_MODE", "MARKET")).upper()
        if exec_mode == "MARKET":
            sp_pct = float(getattr(cfg, "MARKET_SPREAD_GUARD_PCT", 0.005)) * 100.0
            sp_wait = int(round(float(getattr(cfg, "MARKET_SPREAD_WAIT_MAX_SECONDS", 60.0))))
            sp_lim = "最良PostOnly待機" if bool(getattr(cfg, "MARKET_SPREAD_GUARD_USE_LIMIT", True)) else "待機"
            exec_lbl = f"全成行MARKET(異常スプレッド>{sp_pct:.1f}%時{sp_lim}最大{sp_wait}s)"
        else:
            open_chase_s = int(round(float(getattr(cfg, "POSTONLY_CHASE_INTERVAL_SECONDS", 60.0))))
            open_m = int(round(float(getattr(cfg, "POSTONLY_WAIT_SECONDS", 600.0)) / 60.0))
            close_chase_s = int(round(float(getattr(cfg, "POSTONLY_CLOSE_CHASE_INTERVAL_SECONDS", 10.0))))
            close_m = int(round(float(getattr(cfg, "POSTONLY_CLOSE_MAX_WAIT_SECONDS", 300.0)) / 60.0))
            exec_lbl = f"並列PostOnly(決済:{close_chase_s}s追随/最大{close_m}m・新規:{open_chase_s}s追随/最大{open_m}m)"
        utc_hrs = sorted({int(h) % 24 for h in (cfg.REBALANCE_UTC_HOURS or (5, 17))})
        jst_hrs = sorted({(h + 9) % 24 for h in utc_hrs})
        m_req = int(cfg.REBALANCE_UTC_MINUTE)
        utc_lbl = " / ".join(f"{h:02d}:{m_req:02d}" for h in utc_hrs)
        jst_lbl = " / ".join(f"{h:02d}:{m_req:02d}" for h in jst_hrs)
        w_lbl = "完全等金額(1/K)" if str(getattr(cfg, "WEIGHT_SCHEME", "EQUAL")).upper() == "EQUAL" else "逆ボラ加重"
        cap_val = float(getattr(cfg, "LIVE_EQUITY_CAP_USDT", 0.0) or 0.0)
        cap_lbl = f" / 本番上限`${cap_val:.0f}`" if cap_val > 0.0 else ""
        eff_sm = self._resolve_sizing_mode()
        if eff_sm == "PLAN4":
            sm_lbl = f"PLAN4 (`{cfg.PLAN4_MIN_SIDE_LEV:.2f}x〜{cfg.PLAN4_MAX_SIDE_LEV:.2f}x`, base `{cfg.PLAN4_BASE_LEV:.2f}x`, `{cfg.TOP_K}L+{cfg.TOP_K}S`)"
        elif eff_sm == "PLAN3_E1":
            sm_lbl = f"PLAN3_E1 (`{cfg.PLAN3_MIN_SIDE_LEV:.2f}x〜{cfg.PLAN3_E1_MAX_SIDE_LEV:.2f}x`, base `{cfg.PLAN3_BASE_LEV:.2f}x` + BE_aKER7 boost `1.00x〜{cfg.PLAN3_E1_MULT_HIGH:.2f}x`, `{cfg.TOP_K}L+{cfg.TOP_K}S`)"
        elif eff_sm == "PLAN3_EDGE":
            sm_lbl = f"PLAN3_EDGE (`{cfg.PLAN3_MIN_SIDE_LEV:.2f}x〜{cfg.PLAN3_MAX_SIDE_LEV:.2f}x`, base `{cfg.PLAN3_BASE_LEV:.2f}x`, `{cfg.TOP_K}L+{cfg.TOP_K}S`)"
        elif eff_sm == "VT25":
            sm_lbl = f"VT25 (`{getattr(cfg, 'VT25_MIN_SIDE_LEV', 0.45):.2f}x〜{getattr(cfg, 'VT25_MAX_SIDE_LEV', 1.20):.2f}x`, `{cfg.TOP_K}L+{cfg.TOP_K}S`)"
        else:
            sm_lbl = f"VT15 (`{cfg.VOL_TARGET_MIN_SIDE_LEV:.2f}x〜{cfg.VOL_TARGET_MAX_SIDE_LEV:.2f}x`, init `{cfg.DEFAULT_SIDE_LEVERAGE:.2f}x`, `{cfg.TOP_K}L+{cfg.TOP_K}S`/Hyst`{cfg.HYST_EXIT_K}`/`${cfg.MIN_LEG_NOTIONAL_USDT:.1f}`自動K縮小)"
        univ_lbl = (
            f"動的B2 Top{int(getattr(cfg, 'DYNAMIC_UNIVERSE_TOP_N', 80))}(30d中央値/フォールバックU{len(cfg.UNIVERSE_SYMBOLS)})"
            if self._is_dynamic_universe_enabled()
            else f"固定 {len(cfg.UNIVERSE_SYMBOLS)} 銘柄"
        )
        a20_lbl = f"ON(>={float(getattr(cfg, 'SHORT_MIN_MED_DAILY_VOL_USD', 20_000_000.0))/1e6:.0f}M)" if self._is_short_min_vol_enabled() else "OFF"
        g10_lbl = "ON" if self._is_fresh_gate_enabled() else "監視のみ"
        ks_lbl = f"-{int(round(float(getattr(cfg, 'MAX_DD_KILL_SWITCH_PCT', 0.30)) * 100))}%"
        self.notifier.send(
            f"🚀 起動完了 | 戦略: `{cfg.STRATEGY_NAME}` | 配分: `{w_lbl}` | 基準資金 `${cfg.BASE_EQUITY_USDT:.0f}`{cap_lbl} + {sm_lbl} | "
            f"ユニバース: `{univ_lbl}` | ショート出来高A20: `{a20_lbl}` | G10: `{g10_lbl}` | KS: `{ks_lbl}` | 執行: `{exec_lbl}` | リバランス: `{utc_lbl} UTC` (`{jst_lbl} JST`) | 動的F7排他ロック: `ON` | マージン: `{cross_note}`",
            force_send=True,
        )
        last_emg_ts = 0.0
        self._in_daemon_loop = True
        try:
            while True:
                try:
                    now_ts = time.time()
                    if (now_ts - last_emg_ts) >= 300:
                        await self.check_emergency_stops()
                        last_emg_ts = now_ts
                    await self.run_rebalance_cycle(force=False)
                    await self.maybe_send_hourly_status_report()
                    self._write_heartbeat("RUNNING")
                except Exception as exc:
                    print(f"[BingX LS Bot Loop Error] {exc}")
                    self._write_heartbeat(f"ERR:{type(exc).__name__}")
                await asyncio.sleep(cfg.LOOP_POLL_SECONDS)
        finally:
            self._in_daemon_loop = False
            if hasattr(self.api, "close"):
                await self.api.close()


async def _async_main() -> None:
    is_air = ("--air" in sys.argv) or ("--mock" in sys.argv)
    dry_run = "--dry-run" in sys.argv
    mode = "live" if ("--live" in sys.argv and cfg.ALLOW_LIVE_TRADING) else "demo"
    once = ("--once" in sys.argv) or dry_run
    force = "--force-rebalance" in sys.argv
    hourly_only = "--hourly-report" in sys.argv
    sizing_mode_arg: Optional[str] = None
    for idx_a, arg in enumerate(sys.argv[1:], start=1):
        if arg.startswith("--sizing-mode="):
            sizing_mode_arg = arg.split("=", 1)[1].strip()
        elif arg == "--sizing-mode" and idx_a + 1 < len(sys.argv):
            sizing_mode_arg = sys.argv[idx_a + 1].strip()

    dyn_u_arg: Optional[bool] = True if "--dynamic-universe" in sys.argv else None
    fresh_gate_arg: Optional[bool] = True if "--fresh-gate" in sys.argv else None
    short_age_arg: Optional[bool] = True if "--short-min-age" in sys.argv else None
    short_vol_arg: Optional[bool] = True if "--short-min-vol" in sys.argv else None

    bot = BingXLSBot(
        mode=mode,
        is_air=is_air,
        dry_run=dry_run,
        sizing_mode=sizing_mode_arg,
        dynamic_universe=dyn_u_arg,
        fresh_gate=fresh_gate_arg,
        short_min_age=short_age_arg,
        short_min_vol=short_vol_arg,
    )
    if hourly_only:
        await bot.maybe_send_hourly_status_report(force=True)
    elif once:
        await bot.run_rebalance_cycle(force=(force or dry_run or is_air))
    else:
        await bot.run_forever()


if __name__ == "__main__":
    asyncio.run(_async_main())
