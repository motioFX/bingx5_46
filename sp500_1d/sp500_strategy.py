# -*- coding: utf-8 -*-
"""
Single Source of Truth (SSoT) strategy module for Bot #3:
SP500_DIP_EMA100_RSI2 (S&P 500 Weekday Daily DipBuy: Close > EMA100 & RSI(2) < 25 -> Exit Close > EMA5 / SL 1.5*ATR14).

Shared identically between BingX (bingx5_46/sp500_1d) and Hyperliquid (hype5_45/sp500_1d).
Strictly causal: only uses closed weekday 1d bars (UTC Sat/Sun excluded).
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd


def filter_weekday_daily_bars(df_1d: pd.DataFrame, skip_weekend: bool = True) -> pd.DataFrame:
    """確定1d足DataFrameからUTC土日足(dayofweek 5,6)を除外し、時系列昇順・重複なしで返す."""
    if df_1d is None or df_1d.empty:
        return pd.DataFrame(columns=["time_ms", "timestamp", "open", "high", "low", "close", "volume"])
    df = df_1d.copy()
    if "time_ms" not in df.columns:
        raise ValueError("df_1d requires 'time_ms' column")
    df["time_ms"] = df["time_ms"].astype("int64")
    for col in ("open", "high", "low", "close"):
        df[col] = df[col].astype(float)
    if "volume" not in df.columns:
        df["volume"] = 0.0
    else:
        df["volume"] = df["volume"].astype(float)
    df = df.sort_values("time_ms").drop_duplicates(subset=["time_ms"]).reset_index(drop=True)
    dt_utc = pd.to_datetime(df["time_ms"], unit="ms", utc=True)
    df["timestamp"] = dt_utc
    if skip_weekend:
        df = df[dt_utc.dt.dayofweek < 5].reset_index(drop=True)
    return df[["time_ms", "timestamp", "open", "high", "low", "close", "volume"]]


def calc_ema_np(arr: np.ndarray, span: int) -> np.ndarray:
    """Causal EMA with exact warmup NaN masking (matches backtest SSoT)."""
    n = len(arr)
    out = np.full(n, np.nan, dtype=np.float64)
    if n == 0 or span <= 0:
        return out
    alpha = 2.0 / (float(span) + 1.0)
    val = float(arr[0])
    out[0] = val
    for i in range(1, n):
        val = alpha * float(arr[i]) + (1.0 - alpha) * val
        out[i] = val
    if span > 1:
        out[: min(span - 1, n)] = np.nan
    return out


def calc_wilder_rsi_np(close: np.ndarray, period: int = 2) -> np.ndarray:
    """Causal Wilder RSI(period) matching backtest SSoT."""
    n = len(close)
    rsi = np.full(n, np.nan, dtype=np.float64)
    if n <= period or period <= 0:
        return rsi
    diff = np.diff(close.astype(np.float64))
    gain = np.where(diff > 0.0, diff, 0.0)
    loss = np.where(diff < 0.0, -diff, 0.0)
    ag = float(np.mean(gain[:period]))
    al = float(np.mean(loss[:period]))
    for i in range(period, n):
        if i > period:
            ag = (ag * (period - 1) + float(gain[i - 1])) / period
            al = (al * (period - 1) + float(loss[i - 1])) / period
        if al <= 1e-12:
            rsi[i] = 100.0 if ag > 1e-12 else 50.0
        else:
            rs = ag / al
            rsi[i] = 100.0 - (100.0 / (1.0 + rs))
    return rsi


def calc_wilder_atr_np(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14) -> np.ndarray:
    """Causal Wilder ATR(period) matching backtest SSoT."""
    n = len(close)
    atr = np.full(n, np.nan, dtype=np.float64)
    if n == 0 or period <= 0:
        return atr
    h = high.astype(np.float64)
    l = low.astype(np.float64)
    c = close.astype(np.float64)
    tr = np.empty(n, dtype=np.float64)
    tr[0] = h[0] - l[0]
    if n > 1:
        pc = c[:-1]
        tr[1:] = np.maximum(h[1:] - l[1:], np.maximum(np.abs(h[1:] - pc), np.abs(l[1:] - pc)))
    if n >= period:
        alpha = 1.0 / float(period)
        val = float(np.mean(tr[:period]))
        atr[period - 1] = val
        for i in range(period, n):
            val = val * (1.0 - alpha) + float(tr[i]) * alpha
            atr[i] = val
    return atr


def compute_sl_levels(
    entry_px: float,
    atr_1d: float,
    sl_atr_mult: float = 1.5,
    min_risk_pct: float = 0.008,
) -> Dict[str, float]:
    """ロング単方向の初期 SL 価格とリスク幅を算出する."""
    epx = float(entry_px)
    atr_risk = max(0.0, float(atr_1d)) * float(sl_atr_mult)
    risk = max(atr_risk, epx * float(min_risk_pct))
    sl_price = max(0.01, epx - risk)
    return {"sl_price": sl_price, "risk": risk}


def compute_loss_streak(trades_history: Optional[List[Dict[str, Any]]]) -> int:
    """確定済みトレード履歴の末尾から連続敗北数(net_pnl <= 0)を集計する."""
    if not trades_history:
        return 0
    streak = 0
    for row in reversed(trades_history):
        if not isinstance(row, dict):
            continue
        pnl = None
        for key in ("est_net_pnl_usdt", "net_pnl_usdc", "net_pnl", "pnl"):
            if key in row and row[key] is not None:
                try:
                    pnl = float(row[key])
                    break
                except (TypeError, ValueError):
                    pass
        if pnl is None:
            continue
        if pnl <= 0.0:
            streak += 1
        else:
            break
    return streak


def compute_sp500_dip_context(
    df_1d: pd.DataFrame,
    trend_ema_period: int = 100,
    exit_ema_period: int = 5,
    rsi_period: int = 2,
    rsi_entry_threshold: float = 25.0,
    atr_period: int = 14,
    skip_weekend: bool = True,
) -> Dict[str, Any]:
    """確定1d足（平日フィルタ済み）から最新スナップショット指標を算出する."""
    df = filter_weekday_daily_bars(df_1d, skip_weekend=skip_weekend)
    n = len(df)
    if n == 0:
        return {"ready": False, "reason": "no_bars", "weekday_bars": 0}

    h = df["high"].to_numpy(dtype=np.float64)
    l = df["low"].to_numpy(dtype=np.float64)
    c = df["close"].to_numpy(dtype=np.float64)
    ts = df["time_ms"].to_numpy(dtype=np.int64)

    ema_trend = calc_ema_np(c, trend_ema_period)
    ema_exit = calc_ema_np(c, exit_ema_period)
    rsi = calc_wilder_rsi_np(c, rsi_period)
    atr = calc_wilder_atr_np(h, l, c, atr_period)

    i = n - 1
    bar_ms = int(ts[i])
    bar_date_utc = pd.to_datetime(bar_ms, unit="ms", utc=True).strftime("%Y-%m-%d")
    c_val = float(c[i])
    e_tr = float(ema_trend[i]) if not np.isnan(ema_trend[i]) else float("nan")
    e_ex = float(ema_exit[i]) if not np.isnan(ema_exit[i]) else float("nan")
    rsi_val = float(rsi[i]) if not np.isnan(rsi[i]) else float("nan")
    atr_val = float(atr[i]) if not np.isnan(atr[i]) else float("nan")

    ready = all(math.isfinite(x) for x in (c_val, e_tr, e_ex, rsi_val, atr_val)) and atr_val > 0.0
    above_ema100 = bool(ready and c_val > e_tr)
    entry_cond = bool(ready and above_ema100 and rsi_val < float(rsi_entry_threshold))
    exit_cond = bool(ready and c_val > e_ex)

    return {
        "ready": ready,
        "reason": "ok" if ready else f"insufficient_warmup(bars={n}<{trend_ema_period})",
        "weekday_bars": n,
        "latest_bar_ms": bar_ms,
        "latest_bar_date_utc": bar_date_utc,
        "close": c_val,
        "high": float(h[i]),
        "low": float(l[i]),
        "ema100": e_tr,
        "ema5": e_ex,
        "rsi2": rsi_val,
        "atr14": atr_val,
        "above_ema100": above_ema100,
        "entry_signal": entry_cond,
        "exit_signal": exit_cond,
        "df_weekday": df,
        "ema5_series": ema_exit,
    }


def evaluate_entry_signal(
    df_1d: pd.DataFrame,
    last_traded_bar_ms: int = 0,
    trend_ema_period: int = 100,
    exit_ema_period: int = 5,
    rsi_period: int = 2,
    rsi_entry_threshold: float = 25.0,
    atr_period: int = 14,
    sl_atr_mult: float = 1.5,
    min_risk_pct: float = 0.008,
    skip_weekend: bool = True,
) -> Dict[str, Any]:
    """新規ロング押し目エントリー判定（厳格因果・同一確定足重複抑止）."""
    ctx = compute_sp500_dip_context(
        df_1d,
        trend_ema_period=trend_ema_period,
        exit_ema_period=exit_ema_period,
        rsi_period=rsi_period,
        rsi_entry_threshold=rsi_entry_threshold,
        atr_period=atr_period,
        skip_weekend=skip_weekend,
    )
    if not ctx.get("ready"):
        return {"should_place_limit": False, "reason": ctx.get("reason", "not_ready"), "context": ctx}

    bar_ms = int(ctx["latest_bar_ms"])
    if int(last_traded_bar_ms) >= bar_ms:
        return {"should_place_limit": False, "reason": "already_traded_this_daily_bar", "context": ctx}

    if not ctx["above_ema100"]:
        return {
            "should_place_limit": False,
            "reason": f"below_ema100(C={ctx['close']:.2f} <= EMA100={ctx['ema100']:.2f})",
            "context": ctx,
        }

    if not ctx["entry_signal"]:
        return {
            "should_place_limit": False,
            "reason": f"rsi2_not_oversold(RSI2={ctx['rsi2']:.1f} >= {rsi_entry_threshold:.1f})",
            "context": ctx,
        }

    lvls = compute_sl_levels(
        entry_px=float(ctx["close"]),
        atr_1d=float(ctx["atr14"]),
        sl_atr_mult=sl_atr_mult,
        min_risk_pct=min_risk_pct,
    )
    reason = (
        f"S&P500平日日足押し目LONG (C={ctx['close']:.2f} > EMA100={ctx['ema100']:.2f} | "
        f"RSI2={ctx['rsi2']:.1f} < {rsi_entry_threshold:.0f} | ATR14={ctx['atr14']:.2f})"
    )
    return {
        "should_place_limit": True,
        "side": "long",
        "bar_ms": bar_ms,
        "bar_date_utc": ctx["latest_bar_date_utc"],
        "ref_close": float(ctx["close"]),
        "atr_1d": float(ctx["atr14"]),
        "sl_price": float(lvls["sl_price"]),
        "risk": float(lvls["risk"]),
        "ema100": float(ctx["ema100"]),
        "ema5": float(ctx["ema5"]),
        "rsi2": float(ctx["rsi2"]),
        "reason": reason,
        "context": ctx,
    }


def evaluate_position_exit(
    pos: Dict[str, Any],
    df_1d: pd.DataFrame,
    live_bid: Optional[float] = None,
    exit_ema_period: int = 5,
    skip_weekend: bool = True,
) -> Dict[str, Any]:
    """保有中ロングポジションの SL（優先・保守判定）または 平日確定日足 Close > EMA5 利確判定."""
    if not pos:
        return {"should_exit": False, "reason": "no_position"}

    df = filter_weekday_daily_bars(df_1d, skip_weekend=skip_weekend)
    sl_px = float(pos.get("sl_price", 0.0) or 0.0)
    entry_bar_ms = int(pos.get("entry_bar_ms", 0) or 0)

    # 1) リアルタイム BBO または 約定後確定足での SL 貫通を最優先チェック
    if sl_px > 0.0 and live_bid is not None and float(live_bid) <= sl_px:
        return {
            "should_exit": True,
            "exit_type": "SL",
            "exit_price": sl_px,
            "reason": f"SL到達 (live_bid={float(live_bid):.2f} <= SL={sl_px:.2f})",
        }

    if df.empty:
        return {"should_exit": False, "reason": "no_bars"}

    c = df["close"].to_numpy(dtype=np.float64)
    l = df["low"].to_numpy(dtype=np.float64)
    ts = df["time_ms"].to_numpy(dtype=np.int64)
    ema5 = calc_ema_np(c, exit_ema_period)

    after_idx = np.where(ts > entry_bar_ms)[0]
    for idx in after_idx:
        if sl_px > 0.0 and float(l[idx]) <= sl_px:
            return {
                "should_exit": True,
                "exit_type": "SL",
                "exit_price": sl_px,
                "bar_ms": int(ts[idx]),
                "reason": f"確定日足SL到達 (low={float(l[idx]):.2f} <= SL={sl_px:.2f})",
            }
        if not np.isnan(ema5[idx]) and float(c[idx]) > float(ema5[idx]):
            ex_px = float(live_bid) if (live_bid is not None and float(live_bid) > 0) else float(c[idx])
            return {
                "should_exit": True,
                "exit_type": "EMA5",
                "exit_price": ex_px,
                "bar_ms": int(ts[idx]),
                "ema5": float(ema5[idx]),
                "reason": f"平日確定日足EMA5反発決済 (C={float(c[idx]):.2f} > EMA5={float(ema5[idx]):.2f})",
            }

    return {"should_exit": False, "reason": "hold"}


def check_air_maker_fill(
    pending: Dict[str, Any],
    live_bid: Optional[float],
    live_ask: Optional[float],
    now_ts: float,
    strict_penetration: float = 0.0002,
) -> Dict[str, Any]:
    """AIRモード用 厳格Maker買い指値の約定/TTL期限チェック."""
    if not pending:
        return {"status": "none"}
    expire_ts = float(pending.get("expire_ts", 0.0) or 0.0)
    if expire_ts > 0.0 and float(now_ts) >= expire_ts:
        return {"status": "expired", "reason": "Maker待機TTL満了 (2時間)"}

    limit_px = float(pending.get("limit_price", 0.0) or 0.0)
    if limit_px <= 0.0:
        return {"status": "expired", "reason": "invalid_limit_price"}

    trigger_px = limit_px * (1.0 - float(strict_penetration))
    # 売り気配(ask)または買い気配(bid)が指値より貫通したらMaker約定と判定
    if (live_ask is not None and float(live_ask) <= trigger_px) or (
        live_bid is not None and float(live_bid) <= trigger_px
    ):
        return {"status": "filled", "fill_price": limit_px}

    return {"status": "waiting"}
