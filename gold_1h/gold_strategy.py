# -*- coding: utf-8 -*-
"""Single Source of Truth strategy, daily optimizer, and causal live evaluators for gold_1h."""
from __future__ import annotations

import math
from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd

DEFAULT_MIN_DIR_DELTA_RATIO: float = 0.05  # 実証最適値 (Opt+Live統一: Long bar_dr>=+0.05 / Short bar_dr<=-0.05)


def check_directional_orderflow(
    side: str,
    bar_dr: Any,
    min_dir_dr: Optional[float] = DEFAULT_MIN_DIR_DELTA_RATIO,
) -> Tuple[bool, Optional[float], str]:
    """確定 1h 足の順方向成行デルタ比率 (`dir_dr`) ガード判定.

    - `min_dir_dr is None`: ガード無効（常に通過）
    - `bar_dr` が欠損 / NaN / 非有限値: フェイルセーフ安全透過
    - Long: `dir_dr = +bar_dr >= min_dir_dr`
    - Short: `dir_dr = -bar_dr >= min_dir_dr`
    """
    if min_dir_dr is None:
        return True, None, "OF_DISABLED"
    if bar_dr is None:
        return True, None, "OF_UNAVAILABLE_PASS"
    try:
        v = float(bar_dr)
    except (TypeError, ValueError):
        return True, None, "OF_UNAVAILABLE_PASS"
    if not math.isfinite(v):
        return True, None, "OF_UNAVAILABLE_PASS"

    dir_dr = v if str(side).lower() == "long" else -v
    thr = float(min_dir_dr)
    if dir_dr < thr:
        return False, dir_dr, f"OF_BLOCK(dir_dr={dir_dr:+.3f}<{thr:+.2f})"
    return True, dir_dr, f"OF_OK(dir_dr={dir_dr:+.3f}>={thr:+.2f})"


def calc_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """Compute Wilder ATR(period) series on closed OHLC bars."""
    high = df["high"].astype(float)
    low = df["low"].astype(float)
    close = df["close"].astype(float)
    prev_close = close.shift(1)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr.ewm(alpha=1.0 / float(period), adjust=False, min_periods=period).mean()


def calc_ma(close: pd.Series, period: int, ma_type: str) -> pd.Series:
    """Compute SMA or EMA series."""
    s = close.astype(float)
    kind = str(ma_type or "SMA").upper()
    if kind == "EMA":
        return s.ewm(span=int(period), adjust=False, min_periods=int(period)).mean()
    return s.rolling(window=int(period), min_periods=int(period)).mean()


def compute_cost_volatility_metrics(
    df_1h: pd.DataFrame,
    spread_abs: float,
    entry_fee_rate: float,
    exit_fee_rate: float,
    slippage_rate: float,
    atr_period: int = 14,
) -> Dict[str, float]:
    """Compute round-trip cost (USD/oz) and ATR / round-trip cost volatility ratios."""
    if df_1h is None or df_1h.empty or len(df_1h) < atr_period + 2:
        return {
            "price": 0.0,
            "spread_abs": float(max(0.0, spread_abs)),
            "round_trip_cost": 0.0,
            "atr_1h": 0.0,
            "atr_1d": 0.0,
            "vol_cost_ratio_1h": 0.0,
            "vol_cost_ratio_1d": 0.0,
        }

    work = df_1h.copy()
    last_close = float(work["close"].iloc[-1])
    eff_spread = float(max(0.0, spread_abs))
    round_trip_cost = eff_spread + last_close * (
        float(entry_fee_rate) + float(exit_fee_rate) + 2.0 * float(slippage_rate)
    )
    atr_1h_series = calc_atr(work, period=atr_period)
    atr_1h = float(atr_1h_series.iloc[-1]) if not np.isnan(atr_1h_series.iloc[-1]) else 0.0

    # 1h足から日足を作成し、ATR(14) を算出（不足時は 1h ATR * sqrt(24) フォールバック）
    atr_1d = 0.0
    if "timestamp" in work.columns:
        try:
            daily = (
                work.set_index("timestamp")
                .resample("1D")
                .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
                .dropna(subset=["high", "low", "close"])
            )
            if len(daily) >= atr_period + 1:
                atr_1d_s = calc_atr(daily, period=atr_period)
                val = float(atr_1d_s.iloc[-1])
                if not np.isnan(val) and val > 0:
                    atr_1d = val
        except Exception:
            atr_1d = 0.0
    if atr_1d <= 0.0 and atr_1h > 0.0:
        atr_1d = atr_1h * math.sqrt(24.0)

    denom = round_trip_cost if round_trip_cost > 0 else 1e-9
    return {
        "price": last_close,
        "spread_abs": eff_spread,
        "round_trip_cost": float(round_trip_cost),
        "atr_1h": float(atr_1h),
        "atr_1d": float(atr_1d),
        "vol_cost_ratio_1h": float(atr_1h / denom) if round_trip_cost > 0 else 0.0,
        "vol_cost_ratio_1d": float(atr_1d / denom) if round_trip_cost > 0 else 0.0,
    }


def _compute_initial_sl(side: str, entry_px: float, atr_val: float, dc_high: float, dc_low: float, atr_mult: float) -> float:
    """Compute tighter of ATR stop and opposite Donchian band."""
    if side == "long":
        atr_sl = entry_px - float(atr_val) * float(atr_mult)
        return float(max(atr_sl, dc_low))
    atr_sl = entry_px + float(atr_val) * float(atr_mult)
    return float(min(atr_sl, dc_high))


def backtest_donchian_ma(
    df_1h: pd.DataFrame,
    donchian_period: int,
    ma_period: int,
    ma_type: str,
    spread_abs: float,
    entry_fee_rate: float,
    exit_fee_rate: float,
    slippage_rate: float,
    notional_usdt: float = 15.0,
    lookback_bars: int = 720,
    atr_period: int = 14,
    spike_atr_mult: float = 2.5,
    init_sl_atr_mult: float = 2.0,
    min_dir_delta_ratio: Optional[float] = DEFAULT_MIN_DIR_DELTA_RATIO,
) -> Dict[str, Any]:
    """Causal 1h Donchian Breakout + advantageous-only MA trailing backtest."""
    if df_1h is None or len(df_1h) < max(donchian_period, ma_period, atr_period) + 10:
        return {
            "donchian_period": int(donchian_period),
            "ma_period": int(ma_period),
            "ma_type": str(ma_type).upper(),
            "trade_count": 0,
            "wins": 0,
            "win_rate": 0.0,
            "net_pnl_usdt": 0.0,
            "gross_pnl_usdt": 0.0,
            "pf": 0.0,
            "max_dd_usdt": 0.0,
        }

    work = df_1h.reset_index(drop=True)
    atr = calc_atr(work, period=atr_period).to_numpy(dtype=np.float64)
    dc_high = work["high"].astype(float).rolling(int(donchian_period)).max().shift(1).to_numpy(dtype=np.float64)
    dc_low = work["low"].astype(float).rolling(int(donchian_period)).min().shift(1).to_numpy(dtype=np.float64)
    ma = calc_ma(work["close"], int(ma_period), ma_type).to_numpy(dtype=np.float64)

    highs = work["high"].astype(float).to_numpy(dtype=np.float64)
    lows = work["low"].astype(float).to_numpy(dtype=np.float64)
    closes = work["close"].astype(float).to_numpy(dtype=np.float64)
    if "bar_dr" in work.columns:
        bar_drs = pd.to_numeric(work["bar_dr"], errors="coerce").to_numpy(dtype=np.float64)
    else:
        bar_drs = np.full(len(work), np.nan, dtype=np.float64)

    warmup = max(int(donchian_period) + 1, int(ma_period), int(atr_period) + 2)
    start_idx = max(warmup, len(work) - int(lookback_bars))

    pos_side: Optional[str] = None
    entry_px = 0.0
    sl_px = 0.0
    trades: List[float] = []

    def _record_exit(raw_exit_px: float) -> None:
        nonlocal pos_side
        assert pos_side is not None
        eff_in = entry_px + (spread_abs * 0.5 + entry_px * slippage_rate) if pos_side == "long" else entry_px - (spread_abs * 0.5 + entry_px * slippage_rate)
        eff_out = raw_exit_px - (spread_abs * 0.5 + raw_exit_px * slippage_rate) if pos_side == "long" else raw_exit_px + (spread_abs * 0.5 + raw_exit_px * slippage_rate)
        qty = float(notional_usdt) / max(eff_in, 1e-9)
        gross = (eff_out - eff_in) * qty if pos_side == "long" else (eff_in - eff_out) * qty
        fees = (eff_in * qty) * float(entry_fee_rate) + (eff_out * qty) * float(exit_fee_rate)
        trades.append(float(gross - fees))
        pos_side = None

    for i in range(start_idx, len(work)):
        c = closes[i]
        h = highs[i]
        l = lows[i]
        a = atr[i]
        dch = dc_high[i]
        dcl = dc_low[i]
        mv = ma[i]

        if np.isnan(a) or np.isnan(dch) or np.isnan(dcl) or np.isnan(mv) or a <= 0:
            continue

        # 1) 保有中ポジションの評価: 足内SLヒット ➔ 確定足MA抜け決済 ➔ 有利方向のみSL切上/切下
        if pos_side == "long":
            if l <= sl_px:
                _record_exit(sl_px)
            elif c <= mv:
                _record_exit(c)
            else:
                if mv > sl_px and mv < c:
                    sl_px = float(mv)
                continue
        elif pos_side == "short":
            if h >= sl_px:
                _record_exit(sl_px)
            elif c >= mv:
                _record_exit(c)
            else:
                if mv < sl_px and mv > c:
                    sl_px = float(mv)
                continue

        # 2) ノーポジ時のエントリー判定（異常スパイク足除外 ＋ 順方向約定フローガード）
        if pos_side is None:
            if (h - l) >= (a * float(spike_atr_mult)):
                continue
            if c > dch:
                of_ok, _, _ = check_directional_orderflow("long", bar_drs[i], min_dir_delta_ratio)
                if not of_ok:
                    continue
                pos_side = "long"
                entry_px = c
                sl_px = _compute_initial_sl("long", entry_px, a, dch, dcl, init_sl_atr_mult)
            elif c < dcl:
                of_ok, _, _ = check_directional_orderflow("short", bar_drs[i], min_dir_delta_ratio)
                if not of_ok:
                    continue
                pos_side = "short"
                entry_px = c
                sl_px = _compute_initial_sl("short", entry_px, a, dch, dcl, init_sl_atr_mult)

    # 検証窓終端の含み損益は評価ノイズ回避のため確定済みトレードのみで集計する
    arr = np.array(trades, dtype=np.float64)
    n = int(len(arr))
    if n == 0:
        return {
            "donchian_period": int(donchian_period),
            "ma_period": int(ma_period),
            "ma_type": str(ma_type).upper(),
            "trade_count": 0,
            "wins": 0,
            "win_rate": 0.0,
            "net_pnl_usdt": 0.0,
            "pf": 0.0,
            "max_dd_usdt": 0.0,
        }

    wins = int(np.sum(arr > 0.0))
    gross_win = float(np.sum(arr[arr > 0.0]))
    gross_loss = float(-np.sum(arr[arr < 0.0]))
    net_pnl = float(np.sum(arr))
    pf = (gross_win / gross_loss) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)

    cum = np.cumsum(arr)
    peak = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]
    dd = peak - cum
    max_dd = float(np.max(dd)) if len(dd) > 0 else 0.0

    return {
        "donchian_period": int(donchian_period),
        "ma_period": int(ma_period),
        "ma_type": str(ma_type).upper(),
        "trade_count": n,
        "wins": wins,
        "win_rate": float(wins / n * 100.0),
        "net_pnl_usdt": round(net_pnl, 4),
        "pf": round(pf, 4),
        "max_dd_usdt": round(max_dd, 4),
    }


def run_daily_optimization(
    df_1h: pd.DataFrame,
    spread_abs: float,
    entry_fee_rate: float,
    exit_fee_rate: float,
    slippage_rate: float,
    donchian_periods: Iterable[int] = (15, 20, 25, 30, 35, 40),
    ma_periods: Iterable[int] = (20, 30, 40, 50, 60),
    ma_types: Iterable[str] = ("SMA", "EMA"),
    notional_usdt: float = 15.0,
    lookback_bars: int = 720,
    min_pf: float = 1.15,
    min_trades: int = 3,
    min_vol_cost_ratio_1h: float = 0.80,
    min_dir_delta_ratio: Optional[float] = DEFAULT_MIN_DIR_DELTA_RATIO,
) -> Dict[str, Any]:
    """Run grid search over 60 parameter combinations and apply safety standby gate."""
    vol_metrics = compute_cost_volatility_metrics(
        df_1h,
        spread_abs=spread_abs,
        entry_fee_rate=entry_fee_rate,
        exit_fee_rate=exit_fee_rate,
        slippage_rate=slippage_rate,
    )

    of_covered_bars = 0
    if df_1h is not None and (not df_1h.empty) and ("bar_dr" in df_1h.columns):
        tail_dr = pd.to_numeric(df_1h["bar_dr"].tail(int(lookback_bars)), errors="coerce")
        of_covered_bars = int(np.isfinite(tail_dr.to_numpy(dtype=np.float64)).sum())

    candidates: List[Dict[str, Any]] = []
    for dp in donchian_periods:
        for mp in ma_periods:
            for mt in ma_types:
                res = backtest_donchian_ma(
                    df_1h=df_1h,
                    donchian_period=int(dp),
                    ma_period=int(mp),
                    ma_type=str(mt),
                    spread_abs=spread_abs,
                    entry_fee_rate=entry_fee_rate,
                    exit_fee_rate=exit_fee_rate,
                    slippage_rate=slippage_rate,
                    notional_usdt=notional_usdt,
                    lookback_bars=lookback_bars,
                    min_dir_delta_ratio=min_dir_delta_ratio,
                )
                candidates.append(res)

    qualified = [
        c
        for c in candidates
        if c["trade_count"] >= int(min_trades)
        and c["pf"] >= float(min_pf)
        and c["net_pnl_usdt"] > 0.0
    ]

    pool = qualified if qualified else candidates
    best = sorted(pool, key=lambda c: (-c["net_pnl_usdt"], -c["pf"], c["max_dd_usdt"]))[0]

    standby_reasons: List[str] = []
    if not qualified:
        standby_reasons.append(
            f"期待値基準未達 (best: PF={best['pf']:.2f} < {min_pf:.2f} / n={best['trade_count']} / Net=${best['net_pnl_usdt']:+.2f})"
        )
    if vol_metrics["vol_cost_ratio_1h"] < float(min_vol_cost_ratio_1h):
        standby_reasons.append(
            f"ボラティリティ対コスト不足 (vol_cost_ratio_1h={vol_metrics['vol_cost_ratio_1h']:.2f} < {min_vol_cost_ratio_1h:.2f})"
        )

    return {
        "donchian_period": int(best["donchian_period"]),
        "ma_period": int(best["ma_period"]),
        "ma_type": str(best["ma_type"]),
        "pf": float(best["pf"]),
        "net_pnl_usdt": float(best["net_pnl_usdt"]),
        "win_rate": float(best["win_rate"]),
        "trade_count": int(best["trade_count"]),
        "max_dd_usdt": float(best["max_dd_usdt"]),
        "qualified_count": len(qualified),
        "total_combos": len(candidates),
        "standby": bool(standby_reasons),
        "standby_reason": " / ".join(standby_reasons) if standby_reasons else "ACTIVE",
        "vol_metrics": vol_metrics,
        "lookback_bars": int(min(lookback_bars, len(df_1h))),
        "min_dir_delta_ratio": min_dir_delta_ratio,
        "of_covered_bars": of_covered_bars,
    }


def evaluate_live_entry(
    df_closed_1h: pd.DataFrame,
    opt_params: Dict[str, Any],
    spread_abs: float,
    entry_fee_rate: float,
    exit_fee_rate: float,
    slippage_rate: float,
    atr_period: int = 14,
    spike_atr_mult: float = 2.5,
    spread_atr_max_ratio: float = 0.15,
    init_sl_atr_mult: float = 2.0,
    min_vol_cost_ratio_1h: float = 0.80,
    min_dir_delta_ratio: Optional[float] = DEFAULT_MIN_DIR_DELTA_RATIO,
) -> Dict[str, Any]:
    """Evaluate closed 1h breakout entry signal with spike/spread/volatility filters."""
    if bool(opt_params.get("standby", False)):
        return {"should_enter": False, "reason": f"待機モード中: {opt_params.get('standby_reason', '')}"}

    dp = int(opt_params.get("donchian_period", 20))
    if df_closed_1h is None or len(df_closed_1h) < max(dp + 2, atr_period + 5):
        return {"should_enter": False, "reason": "確定1h足データ不足"}

    work = df_closed_1h.reset_index(drop=True)
    atr = float(calc_atr(work, period=atr_period).iloc[-1])
    if np.isnan(atr) or atr <= 0.0:
        return {"should_enter": False, "reason": "ATR算出不可"}

    # 直前 dp 本 (最新確定足 -1 より前の [-dp-1 : -1]) の高値/安値
    dc_high = float(work["high"].astype(float).iloc[-(dp + 1) : -1].max())
    dc_low = float(work["low"].astype(float).iloc[-(dp + 1) : -1].min())

    last_bar = work.iloc[-1]
    c = float(last_bar["close"])
    h = float(last_bar["high"])
    l = float(last_bar["low"])
    bar_range = h - l

    if bar_range >= atr * float(spike_atr_mult):
        return {"should_enter": False, "reason": f"異常スパイク足見送り (range={bar_range:.2f} >= {atr * spike_atr_mult:.2f})"}

    if float(spread_abs) > atr * float(spread_atr_max_ratio):
        return {"should_enter": False, "reason": f"スプレッド過大見送り (spread={spread_abs:.2f} > {atr * spread_atr_max_ratio:.2f})"}

    vol_m = compute_cost_volatility_metrics(
        work,
        spread_abs=spread_abs,
        entry_fee_rate=entry_fee_rate,
        exit_fee_rate=exit_fee_rate,
        slippage_rate=slippage_rate,
        atr_period=atr_period,
    )
    if vol_m["vol_cost_ratio_1h"] < float(min_vol_cost_ratio_1h):
        return {"should_enter": False, "reason": f"コスト対ボラ不足 (ratio={vol_m['vol_cost_ratio_1h']:.2f} < {min_vol_cost_ratio_1h:.2f})"}

    last_bar_dr = last_bar["bar_dr"] if "bar_dr" in work.columns else None
    last_of_src = str(last_bar["of_source"]) if "of_source" in work.columns else "none"

    if c > dc_high:
        of_ok, dir_dr, of_note = check_directional_orderflow("long", last_bar_dr, min_dir_delta_ratio)
        if not of_ok:
            return {
                "should_enter": False,
                "orderflow_blocked": True,
                "side": "long",
                "close": c,
                "bar_dr": float(last_bar_dr) if last_bar_dr is not None else None,
                "dir_dr": dir_dr,
                "of_source": last_of_src,
                "orderflow_note": of_note,
                "reason": f"約定フローガード見送り (LONG Donchian({dp})上抜け / {of_note} / src={last_of_src})",
            }
        init_sl = _compute_initial_sl("long", c, atr, dc_high, dc_low, init_sl_atr_mult)
        return {
            "should_enter": True,
            "side": "long",
            "close": c,
            "atr": atr,
            "donchian_high": dc_high,
            "donchian_low": dc_low,
            "init_sl": init_sl,
            "vol_cost_ratio_1h": vol_m["vol_cost_ratio_1h"],
            "bar_dr": float(last_bar_dr) if (last_bar_dr is not None and math.isfinite(float(last_bar_dr))) else None,
            "dir_dr": dir_dr,
            "of_source": last_of_src,
            "orderflow_note": of_note,
            "reason": f"Donchian({dp})上抜けロング (C={c:.2f} > H={dc_high:.2f} / {of_note})",
        }

    if c < dc_low:
        of_ok, dir_dr, of_note = check_directional_orderflow("short", last_bar_dr, min_dir_delta_ratio)
        if not of_ok:
            return {
                "should_enter": False,
                "orderflow_blocked": True,
                "side": "short",
                "close": c,
                "bar_dr": float(last_bar_dr) if last_bar_dr is not None else None,
                "dir_dr": dir_dr,
                "of_source": last_of_src,
                "orderflow_note": of_note,
                "reason": f"約定フローガード見送り (SHORT Donchian({dp})下抜け / {of_note} / src={last_of_src})",
            }
        init_sl = _compute_initial_sl("short", c, atr, dc_high, dc_low, init_sl_atr_mult)
        return {
            "should_enter": True,
            "side": "short",
            "close": c,
            "atr": atr,
            "donchian_high": dc_high,
            "donchian_low": dc_low,
            "init_sl": init_sl,
            "vol_cost_ratio_1h": vol_m["vol_cost_ratio_1h"],
            "bar_dr": float(last_bar_dr) if (last_bar_dr is not None and math.isfinite(float(last_bar_dr))) else None,
            "dir_dr": dir_dr,
            "of_source": last_of_src,
            "orderflow_note": of_note,
            "reason": f"Donchian({dp})下抜けショート (C={c:.2f} < L={dc_low:.2f} / {of_note})",
        }

    return {
        "should_enter": False,
        "reason": f"ブレイク待ち (C={c:.2f}, L={dc_low:.2f}〜H={dc_high:.2f}, ratio={vol_m['vol_cost_ratio_1h']:.2f})",
    }


def evaluate_live_trailing(
    df_closed_1h: pd.DataFrame,
    pos_side: str,
    current_sl: float,
    opt_params: Dict[str, Any],
) -> Dict[str, Any]:
    """Evaluate closed 1h MA trailing exit and advantageous-only SL ratchet."""
    mp = int(opt_params.get("ma_period", 30))
    mt = str(opt_params.get("ma_type", "SMA")).upper()
    if df_closed_1h is None or len(df_closed_1h) < mp:
        return {
            "should_exit": False,
            "new_sl": float(current_sl),
            "sl_updated": False,
            "ma_val": None,
            "reason": "MA計算データ不足",
        }

    close_s = df_closed_1h["close"].astype(float)
    c = float(close_s.iloc[-1])
    ma_val = float(calc_ma(close_s, mp, mt).iloc[-1])
    side_low = str(pos_side).lower()
    sl = float(current_sl)

    if side_low == "long":
        if c <= ma_val:
            return {
                "should_exit": True,
                "exit_price": c,
                "new_sl": sl,
                "sl_updated": False,
                "ma_val": ma_val,
                "reason": f"MAトレーリング決済 (C={c:.2f} <= {mt}{mp}={ma_val:.2f})",
            }
        # 有利方向への切り上げのみ許可（現在価格未満であることも保証）
        if ma_val > sl and ma_val < c:
            return {
                "should_exit": False,
                "new_sl": ma_val,
                "sl_updated": True,
                "ma_val": ma_val,
                "reason": f"SL切り上げ ({sl:.2f} -> {ma_val:.2f} / {mt}{mp})",
            }
        return {
            "should_exit": False,
            "new_sl": sl,
            "sl_updated": False,
            "ma_val": ma_val,
            "reason": f"保有維持 (C={c:.2f}, SL={sl:.2f}, {mt}{mp}={ma_val:.2f})",
        }

    # SHORT
    if c >= ma_val:
        return {
            "should_exit": True,
            "exit_price": c,
            "new_sl": sl,
            "sl_updated": False,
            "ma_val": ma_val,
            "reason": f"MAトレーリング決済 (C={c:.2f} >= {mt}{mp}={ma_val:.2f})",
        }
    # 有利方向への切り下げのみ許可（現在価格より上であることも保証）
    if (sl <= 0.0 or ma_val < sl) and ma_val > c:
        return {
            "should_exit": False,
            "new_sl": ma_val,
            "sl_updated": True,
            "ma_val": ma_val,
            "reason": f"SL切り下げ ({sl:.2f} -> {ma_val:.2f} / {mt}{mp})",
        }
    return {
        "should_exit": False,
        "new_sl": sl,
        "sl_updated": False,
        "ma_val": ma_val,
        "reason": f"保有維持 (C={c:.2f}, SL={sl:.2f}, {mt}{mp}={ma_val:.2f})",
    }
