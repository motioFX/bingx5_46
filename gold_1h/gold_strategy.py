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


# =====================================================================
# 新戦略 SSoT: GOLD_ORB15M_RETEST_TP2R (案3)
# 15m 東京レンジ ORB (09:00-15:00 -> 15:00-24:00 JST) × リテスト Maker × 固定 TP 2.0R
# =====================================================================

BAR_15M_MS: int = 15 * 60 * 1000
BAR_1D_MS: int = 24 * 60 * 60 * 1000
JST_OFFSET_MS: int = 9 * 60 * 60 * 1000


def calc_wilder_atr_np(
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    period: int = 14,
) -> np.ndarray:
    """Wilder ATR(period) を numpy 配列で厳密算出する."""
    n = len(close)
    if n == 0:
        return np.array([], dtype=np.float64)
    tr = np.empty(n, dtype=np.float64)
    tr[0] = high[0] - low[0]
    if n > 1:
        pc = close[:-1]
        tr[1:] = np.maximum(
            high[1:] - low[1:],
            np.maximum(np.abs(high[1:] - pc), np.abs(low[1:] - pc)),
        )
    atr = np.full(n, np.nan, dtype=np.float64)
    if n >= period:
        alpha = 1.0 / float(period)
        val = float(np.mean(tr[:period]))
        atr[period - 1] = val
        for i in range(period, n):
            val = val * (1.0 - alpha) + float(tr[i]) * alpha
            atr[i] = val
    return atr


def calc_ema_np(arr: np.ndarray, span: int) -> np.ndarray:
    """15m 終値に対する因果 EMA(span) を算出する."""
    n = len(arr)
    if n == 0:
        return np.array([], dtype=np.float64)
    alpha = 2.0 / (float(span) + 1.0)
    out = np.empty(n, dtype=np.float64)
    out[0] = float(arr[0])
    for i in range(1, n):
        out[i] = alpha * float(arr[i]) + (1.0 - alpha) * out[i - 1]
    if span > 1:
        out[: min(span - 1, n)] = np.nan
    return out


def compute_jst_calendar_arrays(
    time_ms: np.ndarray,
    anchor_hour_jst: int = 7,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """15m 足開始時刻(UTC ms)から (trading_day_id, hrs_from_anchor, dow_jst) を返す."""
    dt_utc = pd.to_datetime(time_ms, unit="ms", utc=True)
    dt_jst = dt_utc.tz_convert("Asia/Tokyo")
    hour = dt_jst.hour.to_numpy(dtype=np.int32)
    minute = dt_jst.minute.to_numpy(dtype=np.int32)
    dow = dt_jst.dayofweek.to_numpy(dtype=np.int32)  # 0=Mon..6=Sun
    shifted = dt_jst - pd.Timedelta(hours=int(anchor_hour_jst))
    day_id = (
        shifted.year.to_numpy(dtype=np.int64) * 10000
        + shifted.month.to_numpy(dtype=np.int64) * 100
        + shifted.day.to_numpy(dtype=np.int64)
    )
    hrs_from_anchor = (((hour - int(anchor_hour_jst)) % 24) + minute / 60.0).astype(np.float64)
    return day_id, hrs_from_anchor, dow


def compute_daily_atr_causal(
    df_closed_15m: pd.DataFrame,
    daily_atr_period: int = 14,
) -> np.ndarray:
    """確定済み 15m 足から確定日足(1D)をリサンプリングし、因果的な日足 Wilder ATR(14) を各 15m 足へ結合する."""
    n = len(df_closed_15m)
    if n == 0:
        return np.array([], dtype=np.float64)
    ts = df_closed_15m["time_ms"].to_numpy(dtype=np.int64)
    h = df_closed_15m["high"].to_numpy(dtype=np.float64)
    l = df_closed_15m["low"].to_numpy(dtype=np.float64)
    c = df_closed_15m["close"].to_numpy(dtype=np.float64)

    day_ts = (ts // BAR_1D_MS) * BAR_1D_MS
    tmp = pd.DataFrame({"day_ts": day_ts, "high": h, "low": l, "close": c})
    grouped = tmp.groupby("day_ts", as_index=False).agg(
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        cnt=("close", "count"),
    )
    # 96本揃った完全確定日足のみ採用（欠損日があっても >=80本なら実用許容）
    complete = grouped[grouped["cnt"] >= 80].sort_values("day_ts").reset_index(drop=True)
    if len(complete) >= daily_atr_period + 1:
        a1d = calc_wilder_atr_np(
            complete["high"].to_numpy(dtype=np.float64),
            complete["low"].to_numpy(dtype=np.float64),
            complete["close"].to_numpy(dtype=np.float64),
            period=int(daily_atr_period),
        )
        # 日足確定時刻 = day_ts + 86400s / 15m足確定時刻 = ts + 900s で厳密因果マージ
        df_1d = pd.DataFrame({"close_ts": complete["day_ts"].to_numpy(dtype=np.int64) + BAR_1D_MS, "atr_1d": a1d})
        df_cur = pd.DataFrame({"close_ts": ts + BAR_15M_MS})
        merged = pd.merge_asof(df_cur, df_1d, on="close_ts", direction="backward")
        out = merged["atr_1d"].to_numpy(dtype=np.float64)
        if not np.isnan(out[-1]) and out[-1] > 0:
            return out

    # フォールバック（短期テストデータ等で日足本数不足時）
    atr_15 = calc_wilder_atr_np(h, l, c, period=14)
    return atr_15 * math.sqrt(96.0)


def compute_orb15m_risk_and_levels(
    side: str,
    entry_px: float,
    atr_1d: float,
    sl_atr_1d_mult: float = 1.0,
    min_risk_pct: float = 0.008,
    tp_r_mult: float = 2.0,
) -> Dict[str, float]:
    """案3 固定 SL (max(1.0*atr_1d, 0.8%)) および 固定 TP (2.0R) を算出する."""
    px = float(entry_px)
    a1d = float(atr_1d) if (atr_1d is not None and math.isfinite(float(atr_1d)) and float(atr_1d) > 0) else 0.0
    risk = max(a1d * float(sl_atr_1d_mult), px * float(min_risk_pct))
    if str(side).lower() == "long":
        sl_px = px - risk
        tp_px = px + risk * float(tp_r_mult)
    else:
        sl_px = px + risk
        tp_px = px - risk * float(tp_r_mult)
    return {"risk": float(risk), "sl_price": float(sl_px), "tp_price": float(tp_px)}


def ensure_position_tp_price(pos: Dict[str, Any], tp_r_mult: float = 2.0) -> Dict[str, Any]:
    """旧仕様から引き継いだ tp_price 未設定ポジションに対し、SL距離基準で固定 TP 2.0R を補完する."""
    if not pos:
        return pos
    if pos.get("tp_price") is not None and float(pos.get("tp_price") or 0.0) > 0:
        return pos
    epx = float(pos.get("entry_price", 0.0) or 0.0)
    sl = float(pos.get("sl_price", 0.0) or 0.0)
    side = str(pos.get("side", "long")).lower()
    if epx <= 0:
        return pos
    risk = abs(epx - sl) if sl > 0 else (epx * 0.008)
    risk = max(risk, epx * 0.004)
    tp_px = (epx + risk * float(tp_r_mult)) if side == "long" else (epx - risk * float(tp_r_mult))
    updated = dict(pos)
    updated["risk"] = round(risk, 4)
    updated["tp_price"] = round(tp_px, 4)
    return updated


def compute_orb15m_context(
    df_closed_15m: pd.DataFrame,
    anchor_hour_jst: int = 7,
    tokyo_start_hour_jst: int = 9,
    tokyo_end_hour_jst: int = 15,
    ema_fast_days: int = 5,
    ema_slow_days: int = 20,
    daily_atr_period: int = 14,
) -> Dict[str, Any]:
    """最新確定 15m 足における東京レンジ・HTF EMA(5d/20d)・確定日足 ATR(14) コンテキストを返す."""
    if df_closed_15m is None or df_closed_15m.empty:
        return {"valid": False, "reason": "15mデータ空"}

    work = df_closed_15m.sort_values("time_ms").drop_duplicates(subset=["time_ms"]).reset_index(drop=True)
    ts = work["time_ms"].to_numpy(dtype=np.int64)
    h = work["high"].to_numpy(dtype=np.float64)
    l = work["low"].to_numpy(dtype=np.float64)
    c = work["close"].to_numpy(dtype=np.float64)

    day_id, hrs07, dow = compute_jst_calendar_arrays(ts, anchor_hour_jst=anchor_hour_jst)
    cur_day = int(day_id[-1])
    cur_hr = float(hrs07[-1])
    cur_dow = int(dow[-1])

    # 当営業日の東京レンジ (09:00-15:00 JST => hrs07 in [2.0, 8.0))
    tky_s = float((int(tokyo_start_hour_jst) - int(anchor_hour_jst)) % 24)
    tky_e = float((int(tokyo_end_hour_jst) - int(anchor_hour_jst)) % 24)
    tky_mask = (day_id == cur_day) & (hrs07 >= tky_s) & (hrs07 < tky_e)
    tky_bars = int(np.sum(tky_mask))
    tky_hi = float(np.max(h[tky_mask])) if tky_bars > 0 else float("nan")
    tky_lo = float(np.min(l[tky_mask])) if tky_bars > 0 else float("nan")

    fast_span = int(ema_fast_days) * 96
    slow_span = int(ema_slow_days) * 96
    ema_fast_arr = calc_ema_np(c, fast_span)
    ema_slow_arr = calc_ema_np(c, slow_span)
    ema_fast = float(ema_fast_arr[-1]) if len(ema_fast_arr) else float("nan")
    ema_slow = float(ema_slow_arr[-1]) if len(ema_slow_arr) else float("nan")

    if math.isfinite(ema_fast) and math.isfinite(ema_slow):
        trend_dir = "long" if ema_fast > ema_slow else ("short" if ema_fast < ema_slow else "none")
    else:
        trend_dir = "none"

    atr_1d_arr = compute_daily_atr_causal(work, daily_atr_period=daily_atr_period)
    atr_1d = float(atr_1d_arr[-1]) if len(atr_1d_arr) else float("nan")

    return {
        "valid": True,
        "bar_count": len(work),
        "latest_bar_ms": int(ts[-1]),
        "close": float(c[-1]),
        "high": float(h[-1]),
        "low": float(l[-1]),
        "trading_day_id": cur_day,
        "hrs07": cur_hr,
        "dow_jst": cur_dow,
        "is_weekend": cur_dow in (5, 6),
        "tokyo_hi": tky_hi,
        "tokyo_lo": tky_lo,
        "tokyo_bars": tky_bars,
        "ema_fast": ema_fast,
        "ema_slow": ema_slow,
        "trend_dir": trend_dir,
        "atr_1d": atr_1d,
    }


def evaluate_orb15m_entry(
    df_closed_15m: pd.DataFrame,
    last_traded_day_id: int = 0,
    anchor_hour_jst: int = 7,
    tokyo_start_hour_jst: int = 9,
    tokyo_end_hour_jst: int = 15,
    entry_end_hour_jst: int = 24,
    ema_fast_days: int = 5,
    ema_slow_days: int = 20,
    daily_atr_period: int = 14,
    sl_atr_1d_mult: float = 1.0,
    min_risk_pct: float = 0.008,
    tp_r_mult: float = 2.0,
    retest_ttl_bars: int = 12,
    min_tokyo_bars: int = 3,
    skip_weekend: bool = True,
) -> Dict[str, Any]:
    """確定 15m 足に対する案3（東京ORB リテスト Maker × 固定 TP 2.0R）エントリー判定."""
    ctx = compute_orb15m_context(
        df_closed_15m,
        anchor_hour_jst=anchor_hour_jst,
        tokyo_start_hour_jst=tokyo_start_hour_jst,
        tokyo_end_hour_jst=tokyo_end_hour_jst,
        ema_fast_days=ema_fast_days,
        ema_slow_days=ema_slow_days,
        daily_atr_period=daily_atr_period,
    )
    if not ctx.get("valid"):
        return {"should_place_limit": False, "reason": ctx.get("reason", "データ不足"), "context": ctx}

    cur_day = int(ctx["trading_day_id"])
    if skip_weekend and ctx["is_weekend"]:
        return {"should_place_limit": False, "reason": "土日除外 (JST)", "context": ctx}

    if int(last_traded_day_id or 0) == cur_day:
        return {"should_place_limit": False, "reason": f"当営業日({cur_day})は既に1回約定済み", "context": ctx}

    ew_s = float((int(tokyo_end_hour_jst) - int(anchor_hour_jst)) % 24)
    ew_e = float(int(entry_end_hour_jst) - int(anchor_hour_jst))
    if not (ew_s <= float(ctx["hrs07"]) < ew_e):
        return {
            "should_place_limit": False,
            "reason": f"エントリー時間外 (15:00-24:00 JST対象 / hrs07={ctx['hrs07']:.2f})",
            "context": ctx,
        }

    if int(ctx["tokyo_bars"]) < int(min_tokyo_bars) or (not math.isfinite(ctx["tokyo_hi"])) or ctx["tokyo_hi"] <= ctx["tokyo_lo"]:
        return {"should_place_limit": False, "reason": f"東京レンジ未確定 (bars={ctx['tokyo_bars']})", "context": ctx}

    trend_dir = str(ctx["trend_dir"])
    if trend_dir not in ("long", "short"):
        return {
            "should_place_limit": False,
            "reason": f"上位足EMA未収束 (bars={ctx['bar_count']})",
            "context": ctx,
        }

    atr_1d = float(ctx["atr_1d"])
    if (not math.isfinite(atr_1d)) or atr_1d <= 0:
        return {"should_place_limit": False, "reason": "日足ATR算出不可", "context": ctx}

    c = float(ctx["close"])
    tky_hi = float(ctx["tokyo_hi"])
    tky_lo = float(ctx["tokyo_lo"])

    side: Optional[str] = None
    limit_px = 0.0
    if trend_dir == "long" and c > tky_hi:
        side = "long"
        limit_px = tky_hi
    elif trend_dir == "short" and c < tky_lo:
        side = "short"
        limit_px = tky_lo

    if side is None:
        return {
            "should_place_limit": False,
            "reason": f"ブレイク未達 (dir={trend_dir}, C={c:.2f}, TKY=[{tky_lo:.2f}..{tky_hi:.2f}])",
            "context": ctx,
        }

    lvls = compute_orb15m_risk_and_levels(
        side=side,
        entry_px=limit_px,
        atr_1d=atr_1d,
        sl_atr_1d_mult=sl_atr_1d_mult,
        min_risk_pct=min_risk_pct,
        tp_r_mult=tp_r_mult,
    )
    placed_bar_ms = int(ctx["latest_bar_ms"])
    expire_bar_ms = placed_bar_ms + int(retest_ttl_bars) * BAR_15M_MS
    return {
        "should_place_limit": True,
        "side": side,
        "limit_price": limit_px,
        "sl_price": lvls["sl_price"],
        "tp_price": lvls["tp_price"],
        "risk": lvls["risk"],
        "atr_1d": atr_1d,
        "trading_day_id": cur_day,
        "placed_bar_ms": placed_bar_ms,
        "expire_bar_ms": expire_bar_ms,
        "reason": (
            f"東京ORB 15m {side.upper()}ブレイク (C={c:.2f} {'>' if side == 'long' else '<'} "
            f"TKY={limit_px:.2f} | EMA5d={ctx['ema_fast']:.2f} {'>' if side == 'long' else '<'} EMA20d={ctx['ema_slow']:.2f} "
            f"| ATR1d={atr_1d:.2f})"
        ),
        "context": ctx,
    }


def check_retest_limit_fill(
    pending: Dict[str, Any],
    df_closed_15m: pd.DataFrame,
    strict_penetration: float = 0.0002,
    anchor_hour_jst: int = 7,
) -> Dict[str, Any]:
    """待機中リテスト Maker 指値の厳格約定(0.02%貫通)または TTL/日替わり失効を判定する (AIR / 因果検証用)."""
    if not pending or df_closed_15m is None or df_closed_15m.empty:
        return {"status": "waiting"}

    work = df_closed_15m.sort_values("time_ms").drop_duplicates(subset=["time_ms"]).reset_index(drop=True)
    placed_ms = int(pending.get("placed_bar_ms", 0))
    expire_ms = int(pending.get("expire_bar_ms", 0))
    orig_day = int(pending.get("trading_day_id", 0))
    side = str(pending.get("side", "long")).lower()
    limit_px = float(pending.get("limit_price", 0.0))
    sl_px = float(pending.get("sl_price", 0.0))

    sub = work[work["time_ms"] > placed_ms].reset_index(drop=True)
    if sub.empty:
        return {"status": "waiting"}

    sub_days, _, _ = compute_jst_calendar_arrays(sub["time_ms"].to_numpy(dtype=np.int64), anchor_hour_jst=anchor_hour_jst)
    for idx in range(len(sub)):
        b_ms = int(sub["time_ms"].iloc[idx])
        b_day = int(sub_days[idx])
        if orig_day > 0 and b_day != orig_day:
            return {"status": "expired", "reason": f"営業日切替キャンセル ({orig_day} -> {b_day})", "bar_ms": b_ms}
        if expire_ms > 0 and b_ms > expire_ms:
            return {"status": "expired", "reason": "リテスト待機TTL満了 (12本/3h)", "bar_ms": b_ms}

        bh = float(sub["high"].iloc[idx])
        bl = float(sub["low"].iloc[idx])
        if side == "long":
            if bl <= limit_px * (1.0 - float(strict_penetration)):
                return {
                    "status": "filled",
                    "fill_price": limit_px,
                    "fill_bar_ms": b_ms,
                    "same_bar_sl_hit": bool(sl_px > 0 and bl <= sl_px),
                }
        else:
            if bh >= limit_px * (1.0 + float(strict_penetration)):
                return {
                    "status": "filled",
                    "fill_price": limit_px,
                    "fill_bar_ms": b_ms,
                    "same_bar_sl_hit": bool(sl_px > 0 and bh >= sl_px),
                }

    latest_ms = int(sub["time_ms"].iloc[-1])
    if expire_ms > 0 and latest_ms >= expire_ms:
        return {"status": "expired", "reason": "リテスト待機TTL満了 (12本/3h)", "bar_ms": latest_ms}
    return {"status": "waiting"}


def evaluate_orb15m_position_exit(
    pos: Dict[str, Any],
    df_closed_15m: pd.DataFrame,
    live_bid: Optional[float] = None,
    live_ask: Optional[float] = None,
) -> Dict[str, Any]:
    """保有中ポジションの固定 SL / 固定 TP 到達判定（同一足同時接触は必ず SL 優先の保守判定）."""
    if not pos:
        return {"should_exit": False, "reason": "no_position"}
    p = ensure_position_tp_price(pos)
    side = str(p.get("side", "long")).lower()
    sl_px = float(p.get("sl_price", 0.0) or 0.0)
    tp_px = float(p.get("tp_price", 0.0) or 0.0)
    entry_bar_ms = int(p.get("entry_bar_ms", 0) or 0)

    if df_closed_15m is not None and not df_closed_15m.empty:
        sub = df_closed_15m[df_closed_15m["time_ms"] > entry_bar_ms].sort_values("time_ms")
        for _, row in sub.iterrows():
            bh = float(row["high"])
            bl = float(row["low"])
            b_ms = int(row["time_ms"])
            if side == "long":
                if sl_px > 0 and bl <= sl_px:
                    return {"should_exit": True, "exit_type": "SL", "exit_price": sl_px, "bar_ms": b_ms, "reason": f"固定SL到達 (L={bl:.2f} <= SL={sl_px:.2f})"}
                if tp_px > 0 and bh >= tp_px:
                    return {"should_exit": True, "exit_type": "TP", "exit_price": tp_px, "bar_ms": b_ms, "reason": f"固定TP 2.0R到達 (H={bh:.2f} >= TP={tp_px:.2f})"}
            else:
                if sl_px > 0 and bh >= sl_px:
                    return {"should_exit": True, "exit_type": "SL", "exit_price": sl_px, "bar_ms": b_ms, "reason": f"固定SL到達 (H={bh:.2f} >= SL={sl_px:.2f})"}
                if tp_px > 0 and bl <= tp_px:
                    return {"should_exit": True, "exit_type": "TP", "exit_price": tp_px, "bar_ms": b_ms, "reason": f"固定TP 2.0R到達 (L={bl:.2f} <= TP={tp_px:.2f})"}

    # リアルタイム BBO フォールバック判定 (SL 優先)
    if side == "long" and live_bid is not None and live_bid > 0:
        if sl_px > 0 and live_bid <= sl_px:
            return {"should_exit": True, "exit_type": "SL", "exit_price": sl_px, "reason": f"固定SL到達 (Bid={live_bid:.2f} <= SL={sl_px:.2f})"}
        if tp_px > 0 and live_bid >= tp_px:
            return {"should_exit": True, "exit_type": "TP", "exit_price": tp_px, "reason": f"固定TP 2.0R到達 (Bid={live_bid:.2f} >= TP={tp_px:.2f})"}
    elif side == "short" and live_ask is not None and live_ask > 0:
        if sl_px > 0 and live_ask >= sl_px:
            return {"should_exit": True, "exit_type": "SL", "exit_price": sl_px, "reason": f"固定SL到達 (Ask={live_ask:.2f} >= SL={sl_px:.2f})"}
        if tp_px > 0 and live_ask <= tp_px:
            return {"should_exit": True, "exit_type": "TP", "exit_price": tp_px, "reason": f"固定TP 2.0R到達 (Ask={live_ask:.2f} <= TP={tp_px:.2f})"}

    return {"should_exit": False, "reason": f"保有維持 (SL={sl_px:.2f}, TP={tp_px:.2f})"}

