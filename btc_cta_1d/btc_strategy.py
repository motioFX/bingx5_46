# -*- coding: utf-8 -*-
"""Pure-Python strategy & risk engine for BingX Bot #5 (BTC_1D_CONVEXITY_V1).

Zero pandas/numpy dependency. Strictly causal UTC 01:00 daily bar aggregation,
EMA50 + 20-day Donchian LONG/SHORT breakout, tight 1.5 ATR SL, +1.5 ATR BE lock,
monotonic 3.0 ATR daily trailing stop, Risk Parity 3.0%, and Continuous DD Brake.
"""
from __future__ import annotations

import datetime
import math
from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from typing import Dict, List, Optional, Sequence, Tuple

import btc_config as cfg

JST = datetime.timezone(datetime.timedelta(hours=9))
UTC = datetime.timezone.utc
HOUR_MS = 3_600_000


@dataclass(frozen=True)
class DailySignal:
    symbol: str
    side: str          # "LONG" or "SHORT"
    close_px: float
    ema50: float
    atr14: float
    channel_level: float
    bar_close_ms: int
    sl_px: float
    sl_pct: float


@dataclass(frozen=True)
class OrderSizing:
    notional_usdt: float
    qty: float
    eff_leverage: float
    exchange_leverage: int
    margin_required_usdt: float
    dd_brake_mult: float
    target_risk_pct: float


def quantize_price(price: float, price_precision: int, side_bias: str = "nearest") -> float:
    px = float(price)
    if px <= 0.0 or not math.isfinite(px):
        return 0.0
    dec = max(0, int(price_precision))
    scale = 10.0 ** dec
    if side_bias == "down":
        return math.floor(px * scale + 1e-12) / scale
    if side_bias == "up":
        return math.ceil(px * scale - 1e-12) / scale
    step = Decimal("1").scaleb(-dec) if dec > 0 else Decimal("1")
    return float(Decimal(str(px)).quantize(step, rounding=ROUND_HALF_UP))


def quantize_qty(qty: float, qty_precision: int) -> float:
    q = float(qty)
    if q <= 0.0 or not math.isfinite(q):
        return 0.0
    dec = max(0, int(qty_precision))
    step = Decimal("1").scaleb(-dec) if dec > 0 else Decimal("1")
    return float(Decimal(str(q)).quantize(step, rounding=ROUND_DOWN))


def jst_trading_day_str(ts_sec: Optional[float] = None) -> str:
    dt = datetime.datetime.now(JST) if ts_sec is None else datetime.datetime.fromtimestamp(ts_sec, JST)
    if dt.hour < cfg.DAILY_RESET_HOUR_JST:
        dt = dt - datetime.timedelta(days=1)
    return dt.strftime("%Y-%m-%d")


def has_contiguous_1h_bars(bars_1h: Sequence[Dict[str, float]], min_bars: int = cfg.MIN_CONTIGUOUS_1H_BARS) -> bool:
    if len(bars_1h) < min_bars:
        return False
    tail = bars_1h[-min_bars:]
    for i in range(1, len(tail)):
        if int(tail[i]["t"]) - int(tail[i - 1]["t"]) != HOUR_MS:
            return False
    return True


def aggregate_1h_to_daily_bars(
    bars_1h: Sequence[Dict[str, float]],
    eval_hour_utc: int = cfg.EVAL_HOUR_UTC,
    now_ms: Optional[int] = None,
) -> List[Dict[str, float]]:
    """Aggregate closed 1h bars into complete 24h UTC daily bars closing at `eval_hour_utc`."""
    if not bars_1h:
        return []
    ordered = sorted(bars_1h, key=lambda b: int(b["t"]))
    close_h_target = (int(eval_hour_utc) - 1) % 24

    daily: List[Dict[str, float]] = []
    bucket: List[Dict[str, float]] = []
    for b in ordered:
        t_open = int(b["t"])
        t_close = t_open + HOUR_MS
        if now_ms is not None and t_close > now_ms:
            break
        if bucket and (t_open - int(bucket[-1]["t"])) != HOUR_MS:
            bucket = []
        bucket.append(b)
        dt_open = datetime.datetime.fromtimestamp(t_open / 1000.0, tz=UTC)
        if dt_open.hour == close_h_target:
            if len(bucket) == 24:
                daily.append(
                    {
                        "t_open": int(bucket[0]["t"]),
                        "t_close": t_close,
                        "o": float(bucket[0]["o"]),
                        "h": max(float(x["h"]) for x in bucket),
                        "l": min(float(x["l"]) for x in bucket),
                        "c": float(bucket[-1]["c"]),
                        "v": sum(float(x.get("v", 0.0)) for x in bucket),
                    }
                )
            bucket = []
    return daily


def compute_ema(values: Sequence[float], period: int) -> List[Optional[float]]:
    n = len(values)
    out: List[Optional[float]] = [None] * n
    if period <= 0 or n < period:
        return out
    k = 2.0 / (period + 1.0)
    ema = sum(float(v) for v in values[:period]) / period
    out[period - 1] = ema
    for i in range(period, n):
        ema = float(values[i]) * k + ema * (1.0 - k)
        out[i] = ema
    return out


def compute_wilder_atr(bars: Sequence[Dict[str, float]], period: int) -> List[Optional[float]]:
    n = len(bars)
    out: List[Optional[float]] = [None] * n
    if period <= 0 or n < period + 1:
        return out
    trs: List[float] = []
    for i in range(1, n):
        h = float(bars[i]["h"])
        l = float(bars[i]["l"])
        pc = float(bars[i - 1]["c"])
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    atr = sum(trs[:period]) / period
    out[period] = atr
    for i in range(period, len(trs)):
        atr = (atr * (period - 1) + trs[i]) / period
        out[i + 1] = atr
    return out


def compute_initial_sl(
    entry_px: float,
    atr_1d: float,
    side: str,
    price_precision: int = 1,
) -> Tuple[float, float]:
    epx = float(entry_px)
    if epx <= 0.0 or atr_1d <= 0.0:
        raise ValueError("entry_px and atr_1d must be positive")
    raw_pct = (cfg.INIT_SL_ATR_MULT * float(atr_1d)) / epx
    sl_pct = min(max(raw_pct, cfg.INIT_SL_MIN_PCT), cfg.INIT_SL_MAX_PCT)
    if side == "LONG":
        sl_px = quantize_price(epx * (1.0 - sl_pct), price_precision, side_bias="down")
    elif side == "SHORT":
        sl_px = quantize_price(epx * (1.0 + sl_pct), price_precision, side_bias="up")
    else:
        raise ValueError(f"Unsupported side: {side}")
    return sl_px, sl_pct


def evaluate_daily_convexity_signal(
    daily_bars: Sequence[Dict[str, float]],
    symbol: str = cfg.SYMBOL,
    price_precision: int = 1,
) -> Optional[DailySignal]:
    """Strictly causal UTC 01:00 daily Donchian 20d + EMA50 signal."""
    min_needed = max(cfg.MIN_DAILY_BARS, cfg.EMA_PERIOD_1D + 1, cfg.DONCHIAN_LOOKBACK_1D + 1, cfg.ATR_PERIOD_1D + 2)
    if len(daily_bars) < min_needed:
        return None

    closes = [float(b["c"]) for b in daily_bars]
    ema50_arr = compute_ema(closes, cfg.EMA_PERIOD_1D)
    atr14_arr = compute_wilder_atr(daily_bars, cfg.ATR_PERIOD_1D)

    idx = len(daily_bars) - 1
    ema50 = ema50_arr[idx]
    atr14 = atr14_arr[idx]
    if ema50 is None or atr14 is None or atr14 <= 0.0:
        return None

    cur = daily_bars[idx]
    close_px = float(cur["c"])
    if close_px <= 0.0:
        return None

    lb_slice = daily_bars[idx - cfg.DONCHIAN_LOOKBACK_1D : idx]
    prior_hi = max(float(b["h"]) for b in lb_slice)
    prior_lo = min(float(b["l"]) for b in lb_slice)

    side: Optional[str] = None
    channel_level = 0.0
    if cfg.ALLOW_LONG and close_px > ema50 and close_px > prior_hi:
        side = "LONG"
        channel_level = prior_hi
    elif cfg.ALLOW_SHORT and close_px < ema50 and close_px < prior_lo:
        side = "SHORT"
        channel_level = prior_lo

    if side is None:
        return None

    sl_px, sl_pct = compute_initial_sl(close_px, atr14, side, price_precision=price_precision)
    return DailySignal(
        symbol=symbol,
        side=side,
        close_px=close_px,
        ema50=ema50,
        atr14=atr14,
        channel_level=channel_level,
        bar_close_ms=int(cur["t_close"]),
        sl_px=sl_px,
        sl_pct=sl_pct,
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


def compute_order_sizing(
    equity_usdt: float,
    peak_equity_usdt: float,
    entry_px: float,
    sl_pct: float,
    *,
    qty_precision: int = 4,
    min_qty: float = 0.0001,
    min_notional_usdt: float = cfg.MIN_NOTIONAL_USDT,
) -> Optional[OrderSizing]:
    eq = float(equity_usdt)
    epx = float(entry_px)
    slp = max(float(sl_pct), cfg.INIT_SL_MIN_PCT)
    if eq <= 0.0 or epx <= 0.0:
        return None

    dd_mult = compute_dd_brake_mult(eq, max(eq, float(peak_equity_usdt)))
    eff_risk = cfg.RISK_PER_TRADE_PCT * dd_mult
    raw_lev = eff_risk / slp
    eff_lev = min(cfg.MAX_EFFECTIVE_LEVERAGE, raw_lev)

    exch_lev = int(cfg.EXCHANGE_LEVERAGE)
    max_notional_by_margin = eq * exch_lev * cfg.MAX_MARGIN_USAGE_RATIO
    notional = min(eq * eff_lev, max_notional_by_margin, cfg.MAX_NOTIONAL_USDT)

    if notional < min_notional_usdt:
        # Floor to min_notional only if well within margin safety
        if min_notional_usdt <= min(max_notional_by_margin, eq * cfg.MAX_EFFECTIVE_LEVERAGE * 1.05):
            notional = min_notional_usdt
        else:
            return None

    qty = quantize_qty(notional / epx, qty_precision)
    if qty < min_qty or (qty * epx) < min_notional_usdt * 0.95:
        return None

    actual_notional = qty * epx
    return OrderSizing(
        notional_usdt=actual_notional,
        qty=qty,
        eff_leverage=actual_notional / eq,
        exchange_leverage=exch_lev,
        margin_required_usdt=actual_notional / exch_lev,
        dd_brake_mult=dd_mult,
        target_risk_pct=eff_risk,
    )


def compute_insurance_stop_px(soft_sl: float, side: str, price_precision: int = 1) -> float:
    if side == "LONG":
        return quantize_price(soft_sl * (1.0 - cfg.INSURANCE_SL_BUFFER_PCT), price_precision, side_bias="down")
    return quantize_price(soft_sl * (1.0 + cfg.INSURANCE_SL_BUFFER_PCT), price_precision, side_bias="up")


def update_daily_trailing_sl(
    pos: Dict[str, float | str],
    daily_bar: Dict[str, float],
    atr14_now: float,
    price_precision: int = 1,
) -> Tuple[float, bool]:
    """Monotonically tighten SL on closed daily bar (+1.5 ATR BE lock & 3.0 ATR trail)."""
    side = str(pos["side"]).upper()
    entry_px = float(pos["entry_px"])
    entry_atr = max(float(pos.get("entry_atr", atr14_now)), 1e-9)
    atr_use = max(float(atr14_now), 1e-9)
    old_sl = float(pos["soft_sl"])
    new_sl = old_sl

    if side == "LONG":
        peak = max(float(pos.get("peak_px", entry_px)), float(daily_bar["h"]))
        pos["peak_px"] = peak
        if (peak - entry_px) >= cfg.BE_TRIGGER_ATR_MULT * entry_atr:
            new_sl = max(new_sl, entry_px * (1.0 + cfg.BE_LOCK_PCT))
        new_sl = max(new_sl, peak - cfg.TRAIL_ATR_MULT * atr_use)
        new_sl = quantize_price(new_sl, price_precision, side_bias="down")
        moved = new_sl > old_sl
        new_sl = max(old_sl, new_sl)
    else:
        trough = min(float(pos.get("trough_px", entry_px)), float(daily_bar["l"]))
        pos["trough_px"] = trough
        if (entry_px - trough) >= cfg.BE_TRIGGER_ATR_MULT * entry_atr:
            new_sl = min(new_sl, entry_px * (1.0 - cfg.BE_LOCK_PCT))
        new_sl = min(new_sl, trough + cfg.TRAIL_ATR_MULT * atr_use)
        new_sl = quantize_price(new_sl, price_precision, side_bias="up")
        moved = new_sl < old_sl
        new_sl = min(old_sl, new_sl)

    pos["soft_sl"] = new_sl
    return new_sl, moved


def check_soft_sl_hit(pos: Dict[str, float | str], mark_px: float) -> bool:
    side = str(pos["side"]).upper()
    sl = float(pos["soft_sl"])
    if side == "LONG":
        return float(mark_px) <= sl
    return float(mark_px) >= sl
