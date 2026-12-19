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
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import ls_config as cfg
from bingx_ls_api import BingXLSAPI, compute_qty_for_notional
from discord_notifier import LSDiscordNotifier
from ls_data import fetch_btc_return_binance, fetch_universe_1h_orderflow
from ls_strategy import (
    compute_effective_basket_sizing,
    compute_plan3_market_inputs,
    compute_plan3_side_leverage,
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
    ) -> None:
        self.mode = "live" if (mode == "live" and cfg.ALLOW_LIVE_TRADING) else "demo"
        self.is_air = bool(is_air)
        self.dry_run = bool(dry_run)
        self.state_path = state_path
        self.trades_path = trades_path
        self.heartbeat_path = heartbeat_path
        self._sizing_mode_override: Optional[str] = self._normalize_sizing_mode(sizing_mode) if sizing_mode else None

        self.api = BingXLSAPI(mode=self.mode, is_air=(self.is_air or self.dry_run))
        mode_tag = "AIR" if self.is_air else ("DRY" if self.dry_run else ("LIVE" if self.mode == "live" else "DEMO"))
        self.mode_tag = mode_tag
        self.notifier = LSDiscordNotifier(prefix=f"⚖️ [BingX L/S 4号機/{mode_tag}]", enabled=(not self.dry_run))

        self.state: Dict[str, Any] = self._load_state()
        self.trades_history: List[Dict[str, Any]] = _load_json(self.trades_path, [])
        if not isinstance(self.trades_history, list):
            self.trades_history = []

    @staticmethod
    def _normalize_sizing_mode(raw_mode: Optional[str]) -> str:
        val = str(raw_mode or "VT25").strip().upper()
        if val in ("PLAN3", "PLAN3_EDGE", "EDGE", "P3"):
            return "PLAN3_EDGE"
        return "VT25"

    def _resolve_sizing_mode(self) -> str:
        if self._sizing_mode_override:
            return self._sizing_mode_override
        return self._normalize_sizing_mode(getattr(cfg, "SIZING_MODE", "VT25"))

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
        }
        loaded = _load_json(self.state_path, default_state)
        if not isinstance(loaded, dict):
            return default_state
        prev_strategy = str(loaded.get("strategy") or "")
        for k, v in default_state.items():
            loaded.setdefault(k, v)
        if prev_strategy and prev_strategy != cfg.STRATEGY_NAME:
            # Strategy version upgraded (e.g. E7 1/vol -> E7-ASYM-EQ):
            # reset VT25 return buffer & 14-day graduation counter cleanly while preserving open positions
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
            "daily_realized_pnl": round(float(self.state.get("daily_realized_pnl", 0.0) or 0.0), 4),
            "virtual_equity_usdt": round(float(self.state.get("virtual_equity_usdt", cfg.BASE_EQUITY_USDT) or cfg.BASE_EQUITY_USDT), 2),
            "current_side_lev": round(float(self.state.get("current_side_lev", cfg.DEFAULT_SIDE_LEVERAGE) or cfg.DEFAULT_SIDE_LEVERAGE), 3),
            "realized_ann_vol": self.state.get("realized_ann_vol"),
            "fr_coverage_pct": self.state.get("fr_coverage_pct"),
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
        ext_notes: List[str] = []
        for sym in list(owned.keys()):
            pos = owned[sym]
            owned_side = str(pos.get("side", "LONG")).upper()
            ep = ex_legs.get((sym, owned_side))
            if ep is None:
                bid, ask = self.api.fetch_book_ticker(sym)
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

    async def check_emergency_stops(self) -> None:
        """Refresh live mark-to-market notional/uPnL and close any single leg exceeding -15% adverse move."""
        pos_map = self.state.get("positions") or {}
        if not pos_map:
            return
        now_utc = datetime.now(timezone.utc)
        triggered: List[str] = []
        marked_any = False
        for sym, pos in list(pos_map.items()):
            epx = float(pos.get("entry_price", 0.0) or 0.0)
            if epx <= 0.0:
                continue
            bid, ask = self.api.fetch_book_ticker(sym)
            side = str(pos.get("side", "LONG")).upper()
            cur_px = (bid if side == "LONG" else ask) or 0.0
            if cur_px <= 0.0:
                continue
            qty = float(pos.get("qty", 0.0) or 0.0)
            pos["last_price"] = round(cur_px, 6)
            pos["notional_usdt"] = round(qty * cur_px, 2)
            pos["unrealized_pnl_usdt"] = round(((cur_px - epx) * qty) if side == "LONG" else ((epx - cur_px) * qty), 4)
            marked_any = True

            ret = ((cur_px - epx) / epx) if side == "LONG" else ((epx - cur_px) / epx)
            if bool(getattr(cfg, "EMERGENCY_SINGLE_LEG_SL_ENABLED", False)) and ret <= -abs(cfg.EMERGENCY_SINGLE_LEG_SL_PCT):
                res = await self.api.close_position_market(sym, side, qty, cur_px)
                if res.get("ok"):
                    fill_px = float(res.get("fill_price") or cur_px)
                    net = self._record_closed_leg(
                        sym, pos, fill_px, f"EMERGENCY_SL_{int(round(cfg.EMERGENCY_SINGLE_LEG_SL_PCT*100))}PCT", now_utc,
                        exit_slippage_bps=float(res.get("slippage_bps", 0.0) or 0.0),
                    )
                    pos_map.pop(sym, None)
                    triggered.append(f"{sym}({side}, {ret*100:+.1f}%, Net {net:+.2f})")
        if triggered:
            self._save_trades()
        if triggered or marked_any:
            self.state["positions"] = pos_map
            self._save_state()
            self._write_heartbeat("EMERGENCY_SL" if triggered else "RUNNING")
        if triggered:
            self.notifier.send(f"🚨 異常損切り発動 (-15%): {', '.join(triggered)}", force_send=True)

    async def run_rebalance_cycle(self, force: bool = False) -> Dict[str, Any]:
        now_utc = datetime.now(timezone.utc)
        self._reset_daily_cb_if_needed(now_utc)
        slot_id = current_rebalance_slot_id(now_utc) or now_utc.strftime("%Y-%m-%dT%H")

        if (not force) and (not self.dry_run):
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

        # Fetch live exchange equity ONLY when running in LIVE real-money mode (never in VST Demo/AIR)
        live_equity: Optional[float] = None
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
                cap = float(getattr(cfg, "LIVE_EQUITY_CAP_USDT", 0.0) or 0.0)
                if cap > 0.0:
                    live_equity = min(live_equity, cap)

        # Daily CB check (relative to effective equity: live exchange equity in LIVE mode, virtual equity in DEMO/AIR)
        daily_pnl = float(self.state.get("daily_realized_pnl", 0.0) or 0.0)
        base_veq = float(self.state.get("virtual_equity_usdt", cfg.BASE_EQUITY_USDT) or cfg.BASE_EQUITY_USDT)
        cb_ref_eq = live_equity if (live_equity is not None and live_equity > 0.0) else base_veq
        cb_limit = max(1.0, cb_ref_eq * float(getattr(cfg, "DAILY_CB_LOSS_PCT", 0.10)))
        if live_equity is None:
            cb_limit = max(float(cfg.DAILY_CB_LOSS_USDT), cb_limit)
        if (not force) and daily_pnl <= -abs(cb_limit):
            self._write_heartbeat("DAILY_CB_PAUSED")
            self.notifier.send(f"🛑 日次損失CB発動中 (当日 {daily_pnl:+.2f} <= -{cb_limit:.2f} USDT) のためリバランス見送り", force_send=True)
            return {"executed": False, "reason": "DAILY_CB_PAUSED"}

        # 1) Sync owned positions & detect Bot #1 locked symbols + exchange tradable universe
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
        if tradable_set:
            universe_pool = [s for s in cfg.UNIVERSE_SYMBOLS if str(s).strip().upper() in tradable_set]
        else:
            universe_pool = list(cfg.UNIVERSE_SYMBOLS)

        # 2) Fetch strictly closed 1h OHLCV + OrderFlow + 7d Funding Rate for universe
        ohlcv_map = fetch_universe_1h_orderflow(universe_pool, limit=cfg.CANDLE_FETCH_HOURS)
        features = compute_symbol_features(ohlcv_map, excluded_symbols=locked_syms)
        fr_ok_cnt = sum(1 for f in features.values() if f.get("factor_count", 2.0) >= 3.0)
        fr_cov_pct = round((fr_ok_cnt / max(1, len(features))) * 100.0, 1) if features else 0.0
        self.state["fr_coverage_pct"] = fr_cov_pct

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

        # Idempotently sync real settled BingX FUNDING_FEE for Bot #4's held legs BEFORE MTM/VT25 calculation
        slot_fr_pnl = await self._sync_exchange_funding_fees(now_utc, owned_pos)

        mtm_equity = max(10.0, float(self.state.get("virtual_equity_usdt", cfg.BASE_EQUITY_USDT)) + upnl_now)
        # In LIVE mode, size positions strictly from actual exchange equity while preserving pure Bot #4 VT25 return tracking
        sizing_equity = max(10.0, live_equity) if (live_equity is not None and live_equity > 0.0) else mtm_equity
        slot_hist: List[float] = list(self.state.get("slot_base_returns") or [])
        if prev_slot_id and prev_slot_id != slot_id and (not self.dry_run):
            prev_eq = max(10.0, float(self.state.get("last_slot_equity_usdt", mtm_equity) or mtm_equity))
            prev_lev = max(0.25, float(self.state.get("last_slot_side_lev", cfg.DEFAULT_SIDE_LEVERAGE) or cfg.DEFAULT_SIDE_LEVERAGE))
            slot_base_ret = ((mtm_equity - prev_eq) / prev_eq) / prev_lev
            slot_hist.append(round(float(slot_base_ret), 6))
            slot_hist = slot_hist[-max(int(cfg.VOL_TARGET_LOOKBACK_SLOTS) * 2, 60):]

        cur_longs = [s for s, p in owned_pos.items() if str(p.get("side", "")).upper() == "LONG"]
        cur_shorts = [s for s, p in owned_pos.items() if str(p.get("side", "")).upper() == "SHORT"]
        min_valid_req = min(cfg.MIN_VALID_SYMBOLS, max(10, len(universe_pool) // 2))

        eff_sizing_mode = self._resolve_sizing_mode()
        realized_vol: Optional[float] = None
        plan3_meta: Optional[Dict[str, Any]] = None

        if eff_sizing_mode == "PLAN3_EDGE":
            # Match Colab Cell 9 SSoT order: select preliminary 6L+6S basket -> evaluate short-basket FR24 & BTC14d -> size
            pre_sel = select_rebalance_targets(
                features=features,
                current_long_syms=cur_longs,
                current_short_syms=cur_shorts,
                top_k=cfg.TOP_K,
                hyst_exit_k=cfg.HYST_EXIT_K,
                side_notional=cfg.SIDE_NOTIONAL_USDT,
                min_leg_notional=cfg.MIN_LEG_NOTIONAL_USDT,
                min_valid_symbols=min_valid_req,
            )
            if not pre_sel.get("ready"):
                self._write_heartbeat(f"SKIP:{pre_sel.get('reason')}")
                self.notifier.send(f"⚠️ リバランス見送り: {pre_sel.get('reason')}", force_send=True)
                return {"executed": False, "reason": pre_sel.get("reason")}

            btc_ret_336h = fetch_btc_return_binance(
                symbol=cfg.PLAN3_BTC_SYMBOL,
                lookback_hours=cfg.PLAN3_BTC_LOOKBACK_HOURS,
            )
            xs_med_ret_24h, fr_short_min_24h = compute_plan3_market_inputs(
                features=features,
                short_syms=list(pre_sel["short_targets"].keys()),
            )
            side_lev, plan3_meta = compute_plan3_side_leverage(
                slot_base_returns=slot_hist,
                btc_ret_336h=btc_ret_336h,
                xs_med_ret_24h=xs_med_ret_24h,
                fr_short_min_24h=fr_short_min_24h,
            )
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
            )
            if not sel.get("ready"):
                self._write_heartbeat(f"SKIP:{sel.get('reason')}")
                self.notifier.send(f"⚠️ リバランス見送り: {sel.get('reason')}", force_send=True)
                return {"executed": False, "reason": sel.get("reason")}
        else:
            side_lev, realized_vol = compute_vol_target_side_leverage(slot_hist)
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
            self.state["sizing_mode"] = "VT25"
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
        if eff_sizing_mode == "PLAN3_EDGE" and plan3_meta is not None:
            b_pct = f"{plan3_meta['btc_ret_336h']*100:+.1f}%" if plan3_meta.get("btc_ret_336h") is not None else "N/A"
            sh_lbl = f"{plan3_meta['sh28']:+.2f}" if plan3_meta.get("sh28") is not None else f"WU {plan3_meta['sh_slots']}/{cfg.PLAN3_SH_MIN_SLOTS}"
            sizing_tag = "PLAN3"
            vt_str = (
                f"{side_lev:.2f}x ("
                f"BTC14d {b_pct}->{plan3_meta['btc_mult']:.2f}x, "
                f"Sqz {plan3_meta['sqz_mult']:.2f}x, "
                f"Sh28 {sh_lbl}->{plan3_meta['sh_mult']:.2f}x)"
            )
        else:
            sizing_tag = "VT25"
            vt_str = f"{side_lev:.2f}x (年率ボラ {realized_vol*100:.1f}%)" if realized_vol is not None else f"{side_lev:.2f}x (ウォームアップ {len(slot_hist)}/{cfg.VOL_TARGET_MIN_SLOTS})"

        if self.dry_run:
            print(f"[DRY-RUN] Strategy={cfg.STRATEGY_NAME} | Sizing={sizing_tag} | Slot={slot_id} | Valid={sel['valid_symbols']}/{len(universe_pool)} | FR充足={fr_cov_pct:.0f}% | F7排他={lock_str}")
            print(f"  Equity=${mtm_equity:.2f} | {sizing_tag}={vt_str} | SideNotional=${eff_side_notional:.1f} ({eff_top_k}L+{eff_top_k}S)")
            print(f"  LONG  ({len(sel['long_targets'])}枠): {l_str}")
            print(f"  SHORT ({len(sel['short_targets'])}枠): {s_str}")
            print(f"  Actions: close={len(plan['closes'])}, open={len(plan['opens'])}, resize={len(plan['resizes'])}, hold={len(plan['holds'])}")
            return {"executed": False, "dry_run": True, "selection": sel, "plan": plan, "locked": sorted(locked_syms), "sizing": sizing, "sizing_mode": eff_sizing_mode, "plan3_meta": plan3_meta}

        # 3) Execute Phase 1: CLOSE removed/flipped legs first (Parallel PostOnly Maker Chase -> Market fallback)
        exec_started_ts = time.time()
        realized_sum = 0.0
        closed_notes: List[str] = []
        close_failed_syms: Set[str] = set()
        exec_order_types: List[str] = []
        slippages_bps: List[float] = []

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
            close_tasks.append({
                "symbol": sym,
                "position_side": pos["side"],
                "action": "CLOSE",
                "qty": float(pos["qty"]),
                "ref_price": ref_px,
            })
            close_meta[sym] = (act, pos, ref_px)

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
            else:
                close_results = {}
                for t in close_tasks:
                    close_results[t["symbol"]] = await self.api.close_position_market(
                        t["symbol"], t["position_side"], t["qty"], t["ref_price"],
                    )
                    if not self.is_air:
                        await asyncio.sleep(0.4)

            for sym, (act, pos, ref_px) in close_meta.items():
                res = close_results.get(sym) or {"ok": False, "msg": "NO_CLOSE_RESULT"}
                if res.get("ok"):
                    fill_px = float(res.get("fill_price") or ref_px)
                    otype = str(res.get("order_type") or "")
                    slip_bps = float(res.get("slippage_bps", 0.0) or 0.0)
                    if otype and otype != "ALREADY_FLAT":
                        exec_order_types.append(otype)
                    slippages_bps.append(slip_bps)
                    net = self._record_closed_leg(
                        sym, pos, fill_px, act["reason"], now_utc,
                        exit_slippage_bps=slip_bps, exit_order_type=otype,
                    )
                    realized_sum += net
                    owned_pos.pop(sym, None)
                    closed_notes.append(f"{sym.replace('-USDT','')}({pos['side'][:1]}:{net:+.2f})")
                else:
                    close_failed_syms.add(sym)
                    self.notifier.send(f"⚠️ クローズ失敗 {sym}: {res.get('msg')}", force_send=True)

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

        # 4) Execute Phase 2: OPEN new legs + RESIZE held legs (Parallel PostOnly Maker Chase -> Market fallback)
        opened_notes: List[str] = []
        open_failed_syms: Set[str] = set()
        resized_notes: List[str] = []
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
                open_tasks.append({
                    "symbol": sym,
                    "position_side": side,
                    "action": "OPEN",
                    "qty": qty,
                    "ref_price": ref_px,
                })
                open_meta[sym] = (act, qty, ref_px)

            # Collect eligible RESIZE tasks into the same parallel Maker window (disjoint symbols from OPENs)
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
                        resize_tasks.append({
                            "symbol": sym, "position_side": side, "action": "OPEN", "qty": add_qty, "ref_price": ref_px,
                        })
                        resize_meta[sym] = (act, pos, "ADD", add_qty, ref_px)
                elif delta < 0.0:
                    red_qty = compute_qty_for_notional(ref_px, abs(delta), spec)
                    cur_qty = float(pos["qty"])
                    if 0.0 < red_qty < cur_qty * 0.85 and (red_qty * ref_px) >= float(spec.get("min_usdt", 5.0)):
                        resize_tasks.append({
                            "symbol": sym, "position_side": side, "action": "CLOSE", "qty": red_qty, "ref_price": ref_px,
                        })
                        resize_meta[sym] = (act, pos, "TRIM", red_qty, ref_px)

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
                else:
                    use_direct_market_open = (
                        (not self.is_air)
                        and (exec_mode == "MARKET")
                        and hasattr(self.api, "place_market_order_guarded")
                        and ("place_entry_order" not in getattr(self.api, "__dict__", {}))
                    )
                    batch_results = {}
                    for t in combined_tasks:
                        su_t = t["symbol"]
                        if t["action"] == "OPEN":
                            if use_direct_market_open:
                                batch_results[su_t] = await self.api.place_market_order_guarded(
                                    su_t, t["position_side"], "OPEN", t["qty"], t["ref_price"],
                                )
                            else:
                                batch_results[su_t] = await self.api.place_entry_order(
                                    su_t, t["position_side"], t["qty"], t["ref_price"], market_fallback=True,
                                )
                        else:
                            batch_results[su_t] = await self.api.close_position_market(
                                su_t, t["position_side"], t["qty"], t["ref_price"],
                            )
                        if not self.is_air:
                            await asyncio.sleep(0.25)

                # Apply OPEN results
                for sym, (act, qty, ref_px) in open_meta.items():
                    side = act["side"]
                    res = batch_results.get(sym) or {"ok": False, "msg": "NO_OPEN_RESULT"}
                    if res.get("ok"):
                        fpx = float(res.get("fill_price") or ref_px)
                        fqty = float(res.get("qty") or qty)
                        otype = str(res.get("order_type") or "")
                        oslip = float(res.get("slippage_bps", 0.0) or 0.0)
                        if otype:
                            exec_order_types.append(otype)
                        slippages_bps.append(oslip)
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
                    else:
                        open_failed_syms.add(sym)
                        self.notifier.send(f"⚠️ エントリー失敗 {sym}({side}): {res.get('msg')}", force_send=True)
                    pending_open_syms.discard(sym.upper())

                # Apply RESIZE results
                for sym, (act, pos, rtype, rqty, ref_px) in resize_meta.items():
                    res = batch_results.get(sym) or {"ok": False}
                    if not res.get("ok"):
                        continue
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
        finally:
            self.state["pending_symbols"] = []
            self.state["pending_symbols_updated_at"] = 0.0
            self.state["positions"] = owned_pos
            self._save_state()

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
        exec_elapsed_s = round(time.time() - exec_started_ts, 1)
        grad_done = int(self.state.get("graduation_slots_completed", 0) or 0)
        grad_tgt = int(getattr(cfg, "GRADUATION_TARGET_SLOTS", 28))
        cum_fr = float(self.state.get("cum_funding_pnl_usdt", 0.0) or 0.0)
        w_lbl = "等金額1/K" if str(getattr(cfg, "WEIGHT_SCHEME", "EQUAL")).upper() == "EQUAL" else "逆ボラ"
        msg_lines = [
            f"🔄 **12h リバランス{'一部未完了(再試行予定)' if has_failures else '完了'}** (`{slot_id} UTC` | 対象 `{sel['valid_symbols']}/{len(universe_pool)}` 銘柄 | FR `{fr_cov_pct:.0f}%` | 卒業進捗 `{grad_done}/{grad_tgt}` | F7排他: {lock_str})",
            f"- **資金/{sizing_tag}**: 基準残高 `${sizing_equity:.2f}`{'(実口座連動)' if live_equity is not None else ''} | 動的片側レバ `{vt_str}` | 片側 `${eff_side_notional:.1f}` (`{eff_top_k}L+{eff_top_k}S` / {w_lbl})",
            f"- **LONG ({len(sel['long_targets'])}枠)**: {l_str}",
            f"- **SHORT ({len(sel['short_targets'])}枠)**: {s_str}",
            f"- **実行**: 決済 {len(closed_notes)} ({', '.join(closed_notes) or 'なし'}) | 新規 {len(opened_notes)} ({', '.join(opened_notes) or 'なし'}) | 調整 {len(resized_notes)}",
        ]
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
        if eff_sm == "PLAN3_EDGE":
            sm_lbl = f"PLAN3_EDGE (`{cfg.PLAN3_MIN_SIDE_LEV:.2f}x〜{cfg.PLAN3_MAX_SIDE_LEV:.2f}x`, base `{cfg.PLAN3_BASE_LEV:.2f}x`, `{cfg.TOP_K}L+{cfg.TOP_K}S`)"
        else:
            sm_lbl = f"VT25 (`{cfg.VOL_TARGET_MIN_SIDE_LEV:.2f}x〜{cfg.VOL_TARGET_MAX_SIDE_LEV:.2f}x`, `{cfg.TOP_K}L+{cfg.TOP_K}S`)"
        self.notifier.send(
            f"🚀 起動完了 | 戦略: `{cfg.STRATEGY_NAME}` | 配分: `{w_lbl}` | 基準資金 `${cfg.BASE_EQUITY_USDT:.0f}`{cap_lbl} + {sm_lbl} | "
            f"対象 `{len(cfg.UNIVERSE_SYMBOLS)}` 銘柄 | 執行: `{exec_lbl}` | リバランス: `{utc_lbl} UTC` (`{jst_lbl} JST`) | 動的F7排他ロック: `ON` | マージン: `{cross_note}`",
            force_send=True,
        )
        last_emg_ts = 0.0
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

    bot = BingXLSBot(mode=mode, is_air=is_air, dry_run=dry_run, sizing_mode=sizing_mode_arg)
    if hourly_only:
        await bot.maybe_send_hourly_status_report(force=True)
    elif once:
        await bot.run_rebalance_cycle(force=(force or dry_run or is_air))
    else:
        await bot.run_forever()


if __name__ == "__main__":
    asyncio.run(_async_main())
