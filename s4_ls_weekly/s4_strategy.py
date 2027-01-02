# -*- coding: utf-8 -*-
"""Pure-Python strategy & risk engine for BingX Bot #6 (s4_ls_weekly: S4_V2).

Zero pandas/numpy dependency. Implements:
- A9 (4v4 combo_sharpe_carry) and A7 (5v5 mom14_carry) cross-sectional ranking
- Minus-FR Short Guard (ban shorting when 8h avg 1h-equiv FR <= -0.20bp/h)
- Inverse-ATR24 leg weighting with 35% single-leg concentration cap (anti-INC-001)
- Causal 25% annualized portfolio Vol-Target + Continuous DD Brake (8%-25%)
- Emergency single-leg catastrophe stop (-45%) ONLY (no tight SL that breaks L/S hedge)
"""
from __future__ import annotations

import datetime
import math
from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN
from typing import Dict, List, Optional, Sequence, Tuple

import s4_config as cfg

UTC = datetime.timezone.utc
HOUR_MS = 3_600_000


@dataclass(frozen=True)
class CoinMetrics:
    symbol: str
    close_px: float
    qv24_usdt: float
    r14d: float
    r30d: float
    atr24_pct: float
    fr_ma8_1h: float
    fr_ma24_1h: float
    score: float


@dataclass(frozen=True)
class BasketTarget:
    preset: str
    side_leverage: float
    dd_brake_mult: float
    vol_target_mult: float
    long_targets: Dict[str, float]   # symbol -> target notional USDT
    short_targets: Dict[str, float]  # symbol -> target notional USDT
    short_fr_banned: List[str]
    ranked_pool_size: int


def quantize_qty(qty: float, qty_precision: int) -> float:
    q = float(qty)
    if q <= 0.0 or not math.isfinite(q):
        return 0.0
    dec = max(0, int(qty_precision))
    step = Decimal("1").scaleb(-dec) if dec > 0 else Decimal("1")
    return float(Decimal(str(q)).quantize(step, rounding=ROUND_DOWN))


def compute_wilder_atr_pct(bars_1h: Sequence[Dict[str, float]], period: int = 24) -> Optional[float]:
    n = len(bars_1h)
    if n < period + 2:
        return None
    trs: List[float] = []
    for i in range(1, n):
        h = float(bars_1h[i]["h"])
        l = float(bars_1h[i]["l"])
        pc = float(bars_1h[i - 1]["c"])
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    atr = sum(trs[:period]) / period
    for i in range(period, len(trs)):
        atr = (atr * (period - 1) + trs[i]) / period
    last_c = float(bars_1h[-1]["c"])
    if last_c <= 0.0 or atr <= 0.0:
        return None
    return max(atr / last_c, cfg.MIN_ATR24_PCT)


def compute_coin_metrics(
    symbol: str,
    bars_1h: Sequence[Dict[str, float]],
    fr_1h_series: Sequence[float],
    preset: str = cfg.STRATEGY_PRESET,
) -> Optional[CoinMetrics]:
    """Compute strictly causal 14d/30d returns, 24h quote volume, ATR24%, FR, and rank score."""
    if len(bars_1h) < 721:
        return None
    last = bars_1h[-1]
    c_now = float(last["c"])
    c_14d = float(bars_1h[-1 - 336]["c"])
    c_30d = float(bars_1h[-1 - 720]["c"])
    if c_now <= 0.0 or c_14d <= 0.0 or c_30d <= 0.0:
        return None

    qv24 = sum(float(b.get("qv", float(b.get("v", 0.0)) * float(b["c"]))) for b in bars_1h[-24:])
    if qv24 < cfg.MIN_24H_QUOTE_VOL_USDT:
        return None

    atr24_p = compute_wilder_atr_pct(bars_1h[-120:], period=24)
    if atr24_p is None:
        return None

    r14d = (c_now - c_14d) / c_14d
    r30d = (c_now - c_30d) / c_30d

    fr_tail8 = list(fr_1h_series[-8:]) if fr_1h_series else []
    fr_tail24 = list(fr_1h_series[-24:]) if fr_1h_series else []
    fr_ma8 = (sum(fr_tail8) / len(fr_tail8)) if fr_tail8 else 0.0
    fr_ma24 = (sum(fr_tail24) / len(fr_tail24)) if fr_tail24 else 0.0

    p = str(preset).upper()
    if p == "A7":
        score = r14d - fr_ma24 * 500.0
    else:
        # Default A9: combo_sharpe_carry
        score = 0.5 * (r14d / atr24_p) + 0.5 * (r30d / atr24_p) - (fr_ma24 * 10_000.0) * 1.5

    return CoinMetrics(
        symbol=symbol,
        close_px=c_now,
        qv24_usdt=qv24,
        r14d=r14d,
        r30d=r30d,
        atr24_pct=atr24_p,
        fr_ma8_1h=fr_ma8,
        fr_ma24_1h=fr_ma24,
        score=score,
    )


def compute_dd_brake_mult(current_equity: float, peak_equity: float) -> float:
    if peak_equity <= 0.0 or current_equity >= peak_equity:
        return 1.0
    dd = max(0.0, (peak_equity - current_equity) / peak_equity)
    if dd <= cfg.DD_BRAKE_START_PCT:
        return 1.0
    if dd >= cfg.DD_BRAKE_MAX_PCT:
        return cfg.DD_BRAKE_FLOOR
    frac = (dd - cfg.DD_BRAKE_START_PCT) / max(cfg.DD_BRAKE_MAX_PCT - cfg.DD_BRAKE_START_PCT, 1e-9)
    return 1.0 - frac * (1.0 - cfg.DD_BRAKE_FLOOR)


def compute_vol_target_side_lev(weekly_base_returns: Sequence[float]) -> Tuple[float, float]:
    """Causal portfolio Vol-Target 25% annualized -> returns (side_lev, vol_mult)."""
    if len(weekly_base_returns) < cfg.VOL_TARGET_MIN_WEEKS:
        return cfg.DEFAULT_SIDE_LEV, 1.0
    recent = [float(r) for r in weekly_base_returns[-cfg.VOL_TARGET_LOOKBACK_WEEKS :]]
    n = len(recent)
    mu = sum(recent) / n
    var = sum((x - mu) ** 2 for x in recent) / max(n - 1, 1)
    ann_vol = math.sqrt(max(var, 0.0)) * math.sqrt(52.0)
    if ann_vol <= 1e-6:
        return cfg.DEFAULT_SIDE_LEV, 1.0
    raw_mult = cfg.VOL_TARGET_ANNUAL / ann_vol
    side_lev = min(cfg.VOL_TARGET_MAX_SIDE_LEV, max(cfg.VOL_TARGET_MIN_SIDE_LEV, cfg.DEFAULT_SIDE_LEV * raw_mult))
    return side_lev, side_lev / cfg.DEFAULT_SIDE_LEV


def _capped_inv_vol_weights(items: Sequence[CoinMetrics], max_share: float = cfg.MAX_SINGLE_LEG_WEIGHT_SHARE) -> Dict[str, float]:
    """Inverse-ATR24 weights with iterative max single-leg share cap (anti-INC-001)."""
    if not items:
        return {}
    raw = {m.symbol: 1.0 / max(m.atr24_pct, cfg.MIN_ATR24_PCT) for m in items}
    cap = max(max_share, 1.0 / len(items) + 1e-6)
    fixed: Dict[str, float] = {}
    rem = dict(raw)

    for _ in range(len(items) + 2):
        rem_budget = max(0.0, 1.0 - sum(fixed.values()))
        s = sum(rem.values())
        if not rem or s <= 0.0 or rem_budget <= 1e-12:
            break
        over = [k for k, v in rem.items() if (v / s) * rem_budget > cap]
        if not over:
            for k, v in rem.items():
                fixed[k] = (v / s) * rem_budget
            rem.clear()
            break
        for k in over:
            fixed[k] = cap
            rem.pop(k, None)

    total = sum(fixed.values())
    return {k: v / total for k, v in fixed.items()} if total > 0 else {m.symbol: 1.0 / len(items) for m in items}


def build_weekly_basket_targets(
    metrics_list: Sequence[CoinMetrics],
    equity_usdt: float,
    peak_equity_usdt: float,
    weekly_base_returns: Sequence[float],
    *,
    preset: str = cfg.STRATEGY_PRESET,
    excluded_symbols: Optional[Sequence[str]] = None,
) -> Optional[BasketTarget]:
    """Select Long & Short legs with Minus-FR Short Guard, inverse-ATR weights, VT25, and DD brake."""
    excl = {str(s).upper() for s in (excluded_symbols or ())}
    pool = [m for m in metrics_list if m.symbol.upper() not in excl]
    p = str(preset).upper()
    n_leg = 5 if p == "A7" else 4
    if len(pool) < n_leg * 2:
        return None

    ranked = sorted(pool, key=lambda m: (-m.score, m.symbol))
    longs = ranked[:n_leg]
    long_syms = {m.symbol for m in longs}

    short_fr_banned: List[str] = []
    short_cands: List[CoinMetrics] = []
    for m in reversed(ranked):
        if m.symbol in long_syms:
            continue
        if m.fr_ma8_1h <= cfg.SHORT_FR_GUARD_1H_RATE:
            short_fr_banned.append(m.symbol)
            continue
        short_cands.append(m)
        if len(short_cands) >= n_leg:
            break

    if len(short_cands) < n_leg:
        return None

    vt_side_lev, vt_mult = compute_vol_target_side_lev(weekly_base_returns)
    dd_mult = compute_dd_brake_mult(equity_usdt, max(equity_usdt, peak_equity_usdt))
    eff_side_lev = min(cfg.VOL_TARGET_MAX_SIDE_LEV, max(cfg.VOL_TARGET_MIN_SIDE_LEV * cfg.DD_BRAKE_FLOOR, vt_side_lev * dd_mult))
    side_notional = float(equity_usdt) * eff_side_lev

    # Auto-shrink K if equity is too small to satisfy MIN_LEG_NOTIONAL_USDT (BingX $5.50 rule)
    k_eff = n_leg
    while k_eff > 2 and (side_notional / k_eff) < cfg.MIN_LEG_NOTIONAL_USDT:
        k_eff -= 1
    longs_use = longs[:k_eff]
    shorts_use = short_cands[:k_eff]

    w_long = _capped_inv_vol_weights(longs_use)
    w_short = _capped_inv_vol_weights(shorts_use)

    long_targets = {sym: min(cfg.MAX_LEG_NOTIONAL_USDT, side_notional * w) for sym, w in w_long.items()}
    short_targets = {sym: min(cfg.MAX_LEG_NOTIONAL_USDT, side_notional * w) for sym, w in w_short.items()}

    return BasketTarget(
        preset=p,
        side_leverage=eff_side_lev,
        dd_brake_mult=dd_mult,
        vol_target_mult=vt_mult,
        long_targets=long_targets,
        short_targets=short_targets,
        short_fr_banned=short_fr_banned,
        ranked_pool_size=len(pool),
    )


def current_weekly_slot_key(now_utc: Optional[datetime.datetime] = None) -> str:
    """Return canonical ISO slot key 'YYYY-MM-DDT01:00Z' for the most recent Monday UTC 01:00."""
    dt = now_utc or datetime.datetime.now(UTC)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    else:
        dt = dt.astimezone(UTC)
    days_since_mon = (dt.weekday() - cfg.REBALANCE_WEEKDAY_UTC) % 7
    slot_dt = (dt - datetime.timedelta(days=days_since_mon)).replace(
        hour=cfg.REBALANCE_HOUR_UTC, minute=0, second=0, microsecond=0
    )
    if dt < slot_dt:
        slot_dt = slot_dt - datetime.timedelta(days=7)
    return slot_dt.strftime("%Y-%m-%dT%H:00Z")
