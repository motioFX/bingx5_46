# -*- coding: utf-8 -*-
"""Deterministic Backend Order Guard & Risk Harness for BingX Bot #4 (ls_basket_12h).

Implements PROJECT_RULES.md §10 Pre-Live Mandatory Fixes & Fetalia_lumin (2026) Multi-Bot Guard:
  - Deterministic clientOrderId (`LS4-...`, <=36 chars) for strategy attribution & orphan recovery
  - StrategyLedgerGuard: `strategy_tag x (symbol, side)` ownership verification, close qty cap,
    dust-trim prevention, single-order notional ceiling, and availableMargin pre-check
  - Post-rebalance delta imbalance detector (`|L - S| / target > 25%`)
  - MTM-inclusive Daily CB (`-10%`) & Cumulative Peak MTM DD Kill Switch (`-25%`) evaluator
  - Catastrophic single-leg hard cap (`-45%`) evaluator
  - Stale candle freshness guard (`<= 15 min` behind expected closed 1h candle)
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

import ls_config as cfg

STRATEGY_TAG: str = "BOT4_LS_12H"
CLIENT_ORDER_PREFIX: str = "LS4"

_ACT_CODE_MAP = {
    "OPEN": "OP",
    "CLOSE": "CL",
    "ADD": "AD",
    "TRIM": "TR",
    "FLATTEN": "FL",
    "HARDCAP": "HC",
    "NEUTRALIZE": "NZ",
    "SL": "SL",
}


def build_client_order_id(
    slot_id: str,
    action: str,
    symbol: str,
    seq: int = 0,
) -> str:
    """Build deterministic BingX-compatible clientOrderId (alphanumeric + hyphen, <=36 chars)."""
    s_clean = re.sub(r"[^0-9A-Za-z]", "", str(slot_id or ""))
    # Compact YYYYMMDDHH -> YYMMDDHH if 10 digits (e.g. 2026122005 -> 26122005)
    if len(s_clean) == 10 and s_clean.isdigit():
        s_clean = s_clean[2:]
    s_part = (s_clean[:10] if s_clean else "NOSLOT").upper()

    act_u = str(action or "OP").strip().upper()
    act_part = _ACT_CODE_MAP.get(act_u, re.sub(r"[^A-Z0-9]", "", act_u)[:2] or "OP")

    base_sym = str(symbol or "SYM").strip().upper().replace("-USDT", "")
    sym_part = re.sub(r"[^A-Z0-9]", "", base_sym)[:12] or "SYM"

    seq_part = f"{max(0, int(seq)) % 1000:02d}"
    cid = f"{CLIENT_ORDER_PREFIX}-{s_part}-{act_part}-{sym_part}-{seq_part}"
    return cid[:36]


def is_bot4_client_order_id(client_order_id: Any) -> bool:
    """Return True if clientOrderId belongs to Bot #4."""
    return str(client_order_id or "").strip().upper().startswith(f"{CLIENT_ORDER_PREFIX}-")


class StrategyLedgerGuard:
    """Fetalia_lumin-style backend order guard enforcing Bot #4 `(symbol, side)` ledger boundaries."""

    def __init__(self, strategy_tag: str = STRATEGY_TAG) -> None:
        self.strategy_tag = strategy_tag

    def validate_order(
        self,
        action: str,
        symbol: str,
        position_side: str,
        req_qty: float,
        ref_price: float,
        owned_positions: Dict[str, Dict[str, Any]],
        spec: Optional[Dict[str, float]] = None,
        available_margin_usdt: Optional[float] = None,
        leverage: int = cfg.LEVERAGE,
        max_order_notional_usdt: Optional[float] = None,
        margin_safety_mult: float = 1.25,
    ) -> Dict[str, Any]:
        """Validate and optionally cap order quantity against Bot #4 ledger & risk bounds.

        Returns {'allowed': bool, 'qty': float, 'reason': str, 'required_margin_usdt': float}.
        """
        su = str(symbol or "").strip().upper()
        pside = str(position_side or "").strip().upper()
        act = str(action or "OPEN").strip().upper()
        q = float(req_qty or 0.0)
        px = float(ref_price or 0.0)
        s = spec or {}
        min_usdt = float(s.get("min_usdt", 5.0))
        min_qty = float(s.get("min_qty", 0.0))

        if q <= 0.0 or px <= 0.0 or pside not in ("LONG", "SHORT"):
            return {"allowed": False, "qty": 0.0, "reason": "INVALID_ORDER_PARAMS", "required_margin_usdt": 0.0}

        if act in ("CLOSE", "TRIM", "FLATTEN", "HARDCAP", "NEUTRALIZE", "SL"):
            pos = owned_positions.get(su)
            if not isinstance(pos, dict):
                return {"allowed": False, "qty": 0.0, "reason": "NOT_IN_BOT4_LEDGER", "required_margin_usdt": 0.0}
            owned_side = str(pos.get("side", "")).strip().upper()
            if owned_side != pside:
                return {"allowed": False, "qty": 0.0, "reason": "SIDE_MISMATCH_IN_LEDGER", "required_margin_usdt": 0.0}
            owned_qty = float(pos.get("qty", 0.0) or 0.0)
            if owned_qty <= 0.0:
                return {"allowed": False, "qty": 0.0, "reason": "LEDGER_QTY_ZERO", "required_margin_usdt": 0.0}

            capped_qty = min(q, owned_qty)
            if act == "TRIM":
                rem_qty = max(0.0, owned_qty - capped_qty)
                if (capped_qty * px) < min_usdt or (min_qty > 0.0 and capped_qty < min_qty):
                    return {"allowed": False, "qty": 0.0, "reason": "TRIM_BELOW_MIN_NOTIONAL", "required_margin_usdt": 0.0}
                if rem_qty <= 0.0 or (rem_qty * px) < min_usdt or (min_qty > 0.0 and rem_qty < min_qty):
                    return {"allowed": False, "qty": 0.0, "reason": "TRIM_LEAVES_DUST", "required_margin_usdt": 0.0}

            return {"allowed": True, "qty": capped_qty, "reason": "OK", "required_margin_usdt": 0.0}

        # OPEN / ADD checks
        notional = q * px
        eff_max_notional = float(
            max_order_notional_usdt
            if max_order_notional_usdt is not None
            else getattr(cfg, "MAX_SINGLE_ORDER_NOTIONAL_USDT", 500.0)
        )
        if eff_max_notional > 0.0 and notional > eff_max_notional:
            return {
                "allowed": False,
                "qty": 0.0,
                "reason": f"SINGLE_ORDER_NOTIONAL_CAP({notional:.2f}>{eff_max_notional:.2f})",
                "required_margin_usdt": 0.0,
            }

        req_margin = (notional / max(1.0, float(leverage))) * max(1.0, float(margin_safety_mult))
        if available_margin_usdt is not None and float(available_margin_usdt) < req_margin:
            return {
                "allowed": False,
                "qty": 0.0,
                "reason": f"INSUFFICIENT_AVAILABLE_MARGIN(avail={float(available_margin_usdt):.2f}<req={req_margin:.2f})",
                "required_margin_usdt": req_margin,
            }

        return {"allowed": True, "qty": q, "reason": "OK", "required_margin_usdt": req_margin}


def evaluate_delta_imbalance(
    owned_positions: Dict[str, Dict[str, Any]],
    target_side_notional: float,
    max_imbalance_ratio: Optional[float] = None,
) -> Dict[str, Any]:
    """Evaluate |Long_notional - Short_notional| / denom imbalance after rebalance."""
    thresh = float(
        getattr(cfg, "DELTA_IMBALANCE_MAX_RATIO", 0.25)
        if max_imbalance_ratio is None
        else max_imbalance_ratio
    )
    long_not = 0.0
    short_not = 0.0
    long_cnt = 0
    short_cnt = 0
    for pos in (owned_positions or {}).values():
        side = str(pos.get("side", "")).strip().upper()
        qty = float(pos.get("qty", 0.0) or 0.0)
        px = float(pos.get("last_price") or pos.get("entry_price") or 0.0)
        notional = float(pos.get("notional_usdt") or (qty * px))
        if notional <= 0.0:
            continue
        if side == "LONG":
            long_not += notional
            long_cnt += 1
        elif side == "SHORT":
            short_not += notional
            short_cnt += 1

    net_delta = long_not - short_not
    if long_not <= 0.0 and short_not <= 0.0:
        return {
            "imbalanced": False,
            "long_notional": 0.0,
            "short_notional": 0.0,
            "long_count": 0,
            "short_count": 0,
            "net_delta": 0.0,
            "imbalance_ratio": 0.0,
            "heavy_side": None,
            "excess_usdt": 0.0,
        }

    denom = max(float(target_side_notional or 0.0), max(long_not, short_not), 1e-9)
    ratio = abs(net_delta) / denom
    heavy_side = "LONG" if net_delta > 0.0 else ("SHORT" if net_delta < 0.0 else None)
    return {
        "imbalanced": bool(ratio > thresh),
        "long_notional": round(long_not, 2),
        "short_notional": round(short_not, 2),
        "long_count": long_cnt,
        "short_count": short_cnt,
        "net_delta": round(net_delta, 2),
        "imbalance_ratio": round(ratio, 4),
        "heavy_side": heavy_side,
        "excess_usdt": round(abs(net_delta), 2),
    }


def evaluate_portfolio_risk_guards(
    daily_realized_pnl: float,
    unrealized_pnl: float,
    virtual_equity_usdt: float,
    peak_mtm_equity_usdt: float,
    live_equity: Optional[float] = None,
    daily_cb_pct: Optional[float] = None,
    daily_cb_min_usdt: Optional[float] = None,
    max_dd_kill_pct: Optional[float] = None,
) -> Dict[str, Any]:
    """Evaluate MTM-inclusive Daily CB (-10%) and Cumulative Peak MTM DD Kill Switch (-25%)."""
    cb_pct = float(getattr(cfg, "DAILY_CB_LOSS_PCT", 0.10) if daily_cb_pct is None else daily_cb_pct)
    cb_min = float(getattr(cfg, "DAILY_CB_LOSS_USDT", 10.0) if daily_cb_min_usdt is None else daily_cb_min_usdt)
    dd_pct_lim = float(getattr(cfg, "MAX_DD_KILL_SWITCH_PCT", 0.25) if max_dd_kill_pct is None else max_dd_kill_pct)

    veq = float(virtual_equity_usdt or cfg.BASE_EQUITY_USDT)
    upnl = float(unrealized_pnl or 0.0)
    daily_real = float(daily_realized_pnl or 0.0)
    daily_mtm_pnl = daily_real + upnl

    cur_mtm = float(live_equity) if (live_equity is not None and float(live_equity) > 0.0) else max(0.0, veq + upnl)
    cb_ref_eq = float(live_equity) if (live_equity is not None and float(live_equity) > 0.0) else veq
    cb_limit = max(1.0, cb_ref_eq * abs(cb_pct))
    if live_equity is None:
        cb_limit = max(abs(cb_min), cb_limit)

    prev_peak = float(peak_mtm_equity_usdt or 0.0)
    if prev_peak <= 0.0:
        prev_peak = max(veq, cur_mtm, float(cfg.BASE_EQUITY_USDT))
    new_peak = max(prev_peak, cur_mtm)
    dd_pct = ((cur_mtm - new_peak) / new_peak) if new_peak > 0.0 else 0.0

    daily_cb_triggered = bool(daily_mtm_pnl <= -abs(cb_limit))
    max_dd_triggered = bool(dd_pct <= -abs(dd_pct_lim))

    reason = ""
    if max_dd_triggered:
        reason = f"MAX_DD_KILL_SWITCH({dd_pct*100:.2f}%<=-{abs(dd_pct_lim)*100:.1f}%)"
    elif daily_cb_triggered:
        reason = f"DAILY_MTM_CB({daily_mtm_pnl:+.2f}<=-{cb_limit:.2f}USDT)"

    return {
        "cur_mtm_equity": round(cur_mtm, 4),
        "peak_mtm_equity": round(new_peak, 4),
        "dd_pct": round(dd_pct, 6),
        "daily_mtm_pnl": round(daily_mtm_pnl, 4),
        "cb_limit_usdt": round(cb_limit, 4),
        "daily_cb_triggered": daily_cb_triggered,
        "max_dd_kill_triggered": max_dd_triggered,
        "should_flatten_and_halt": bool(daily_cb_triggered or max_dd_triggered),
        "reason": reason,
    }


def evaluate_catastrophic_single_leg(
    side: str,
    entry_price: float,
    cur_price: float,
    hard_cap_pct: Optional[float] = None,
) -> Tuple[bool, float]:
    """Return (triggered, return_ratio) for catastrophic single-leg loss hard cap (-45%)."""
    epx = float(entry_price or 0.0)
    cpx = float(cur_price or 0.0)
    if epx <= 0.0 or cpx <= 0.0:
        return False, 0.0
    s = str(side or "LONG").strip().upper()
    ret = ((cpx - epx) / epx) if s == "LONG" else ((epx - cpx) / epx)
    cap = abs(float(getattr(cfg, "CATASTROPHIC_SINGLE_LEG_LOSS_PCT", 0.45) if hard_cap_pct is None else hard_cap_pct))
    return bool(ret <= -cap), float(ret)


def check_candle_freshness(
    ohlcv_map: Dict[str, Any],
    now_utc_ts: float,
    max_stale_sec: Optional[float] = None,
    min_fresh_ratio: float = 0.80,
    strict_wall_clock: bool = True,
) -> Dict[str, Any]:
    """Verify latest closed 1h candle close timestamp (`ts_utc + 3600`) is fresh.

    - `strict_wall_clock=True` (scheduled HH:05 rebalance): checks `now_utc_ts - bar_close_ts <= max_stale_sec` (default 900s = 15 min).
    - `strict_wall_clock=False` (manual `--force-rebalance` mid-hour): checks `expected_last_hour_close - bar_close_ts <= max_stale_sec`
      so missing 1h candles are still blocked while healthy HH:00 candles at HH:40 are accepted.
    """
    lim_sec = float(getattr(cfg, "STALE_CANDLE_MAX_AGE_SECONDS", 900.0) if max_stale_sec is None else max_stale_sec)
    if not ohlcv_map:
        return {"fresh": False, "fresh_count": 0, "total_count": 0, "fresh_ratio": 0.0, "max_age_sec": None, "stale_symbols": []}

    expected_close = float((int(now_utc_ts) // 3600) * 3600)
    ref_ts = float(now_utc_ts) if strict_wall_clock else expected_close

    fresh_cnt = 0
    total_cnt = 0
    stale_syms: List[str] = []
    ages: List[float] = []
    for sym, df in ohlcv_map.items():
        if df is None or len(df) == 0 or "ts_utc" not in df.columns:
            continue
        total_cnt += 1
        last_open_ts = float(df["ts_utc"].iloc[-1])
        last_close_ts = last_open_ts + 3600.0
        age = ref_ts - last_close_ts
        ages.append(age)
        # Fresh if age <= lim_sec and not impossibly far in the future (> 180s clock skew)
        if (-180.0 <= age <= lim_sec):
            fresh_cnt += 1
        else:
            stale_syms.append(str(sym))

    ratio = (fresh_cnt / total_cnt) if total_cnt > 0 else 0.0
    med_age = sorted(ages)[len(ages) // 2] if ages else None
    max_age = max(ages) if ages else None
    return {
        "fresh": bool(total_cnt > 0 and ratio >= float(min_fresh_ratio)),
        "fresh_count": fresh_cnt,
        "total_count": total_cnt,
        "fresh_ratio": round(ratio, 4),
        "median_age_sec": round(med_age, 1) if med_age is not None else None,
        "max_age_sec": round(max_age, 1) if max_age is not None else None,
        "stale_symbols": stale_syms[:10],
    }
