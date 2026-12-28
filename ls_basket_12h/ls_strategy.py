# -*- coding: utf-8 -*-
"""Pure SSoT strategy core for BingX Bot #4: Next-Gen E7 Asymmetric Equal-Weight Short-Guard
(Long: KER168 + OF720 + FR_CARRY168 / Short: + VKER720 / Equal Weight 1/K / VT25 / Hyst 6->9 / 12h).

100% identical mathematical definitions to the 6-year (2021-2026) real-FR & 12-phase validated backtest:
  - ker_168       = sum_168h(ret_1h) / sum_168h(|ret_1h|)          (7d Kaufman Efficiency Ratio)
  - of_dr_720     = sum_720h(delta_quote) / sum_720h(quote_volume) (30d Orderflow taker-buy imbalance)
  - fr_carry_168  = -sum_168h(funding_rate)                        (7d Funding Rate carry / anti-crowding)
  - vker_720      = sum_720h(qv * ret_1h) / sum_720h(qv * |ret_1h|) (30d Volume-Weighted Efficiency Ratio)
  - score_long    = mean(rk_ker, rk_of, rk_fr)                     (falls back to 2-factor if FR missing)
  - score_short   = mean(rk_ker, rk_of, rk_fr, rk_vker)            (asymmetric short-squeeze guard; 3-factor if FR missing)
  - selection     = Asymmetric Hysteresis Top-K (enter top/bot K=6, retain inside top/bot 9, strictly disjoint)
  - sizing        = Causal 14d VolTarget 25% (0.45x-1.20x) + Equal-Weight (1/K=16.7%, zero single-leg concentration)
  - dynamic F7 exclusion lock: skip symbols currently held/pending in Bot #1
"""
from __future__ import annotations

import math
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import numpy as np
import pandas as pd

import ls_config as cfg


def _rank_unit_array(vals: np.ndarray) -> np.ndarray:
    """Rank finite values to [-1, +1] using average-rank tie handling (matches pandas rank(method='average'))."""
    n = len(vals)
    out = np.full(n, np.nan, dtype=np.float64)
    valid = np.isfinite(vals)
    cnt = int(valid.sum())
    if cnt < 2:
        if cnt == 1:
            out[valid] = 0.0
        return out
    s = pd.Series(vals[valid])
    rk = s.rank(method="average", ascending=True).to_numpy(dtype=np.float64)
    out[valid] = 2.0 * (rk - 1.0) / float(cnt - 1) - 1.0
    return out


def compute_symbol_features(
    ohlcv_by_sym: Dict[str, pd.DataFrame],
    fr_sum_by_sym: Optional[Dict[str, float]] = None,
    fr_sum_24h_by_sym: Optional[Dict[str, float]] = None,
    ker_hours: int = cfg.KER_LOOKBACK_HOURS,
    of_hours: int = cfg.OF_LOOKBACK_HOURS,
    vol_hours: int = cfg.VOL_LOOKBACK_HOURS,
    vker_hours: int = cfg.VKER_LOOKBACK_HOURS,
    asym_short_vker: bool = cfg.ASYM_SHORT_VKER_ENABLED,
    mom_hours: Optional[int] = None,
    excluded_symbols: Optional[Iterable[str]] = None,
) -> Dict[str, Dict[str, float]]:
    """Compute strictly causal E7 raw features + asymmetric Long/Short cross-sectional rank scores."""
    eff_ker_h = int(mom_hours) if mom_hours is not None else int(ker_hours)
    eff_of_h = int(of_hours)
    eff_vol_h = int(vol_hours)
    eff_vker_h = int(vker_hours)

    excl_set = {str(s).strip().upper() for s in (excluded_symbols or []) if str(s).strip()}
    fr_ext = {str(k).strip().upper(): float(v) for k, v in (fr_sum_by_sym or {}).items() if v is not None and math.isfinite(float(v))}
    fr24_ext = {str(k).strip().upper(): float(v) for k, v in (fr_sum_24h_by_sym or {}).items() if v is not None and math.isfinite(float(v))}
    raw: Dict[str, Dict[str, float]] = {}

    min_bars = max(eff_ker_h + 1, eff_of_h, eff_vol_h + 1, (eff_vker_h + 1) if asym_short_vker else 0)
    for sym, df in sorted((ohlcv_by_sym or {}).items()):
        su = str(sym).strip().upper()
        if su in excl_set or df is None or len(df) < min_bars:
            continue
        c = pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype=np.float64)
        qv = pd.to_numeric(df["quote_volume"], errors="coerce").to_numpy(dtype=np.float64)
        if "delta_quote" in df.columns:
            dq = pd.to_numeric(df["delta_quote"], errors="coerce").to_numpy(dtype=np.float64)
        elif "tb_quote" in df.columns:
            tbq = pd.to_numeric(df["tb_quote"], errors="coerce").to_numpy(dtype=np.float64)
            dq = 2.0 * tbq - qv
        else:
            continue

        if not (np.all(np.isfinite(c[-min_bars:])) and c[-1] > 0.0 and c[-1 - eff_ker_h] > 0.0):
            continue

        # 1h simple returns for 72h realized volatility
        c_vol = c[-(eff_vol_h + 1):]
        ret_vol = (c_vol[1:] / c_vol[:-1]) - 1.0
        vol_72 = float(np.std(ret_vol, ddof=1))
        if not (np.isfinite(vol_72) and vol_72 > 1e-9):
            continue

        # Factor 1: KER_168h = sum(ret_1h) / sum(|ret_1h|)
        c_ker = c[-(eff_ker_h + 1):]
        ret_ker = (c_ker[1:] / c_ker[:-1]) - 1.0
        abs_move = float(np.sum(np.abs(ret_ker)))
        if not (np.isfinite(abs_move) and abs_move > 1e-9):
            continue
        ker_val = float(np.sum(ret_ker)) / abs_move

        ret_168 = (float(c[-1]) / float(c[-1 - eff_ker_h])) - 1.0
        mom_z = ret_168 / (vol_72 * math.sqrt(float(eff_ker_h)))

        # Factor 2: OF_DR_720h (cfg.OF_LOOKBACK_HOURS) = sum(delta_quote) / sum(quote_volume)
        sum_qv = float(np.nansum(qv[-eff_of_h:]))
        sum_dq = float(np.nansum(dq[-eff_of_h:]))
        if not (np.isfinite(sum_qv) and sum_qv > 1e-9 and np.isfinite(sum_dq)):
            continue
        of_dr = sum_dq / sum_qv

        # Factor 4 (Short-Guard): VKER_720h = sum(qv * ret_1h) / sum(qv * |ret_1h|)
        vker_val: float = float("nan")
        if asym_short_vker:
            c_vk = c[-(eff_vker_h + 1):]
            qv_vk = qv[-eff_vker_h:]
            if not (np.all(np.isfinite(c_vk)) and np.all(c_vk[:-1] > 0.0) and np.all(np.isfinite(qv_vk))):
                continue
            ret_vk = (c_vk[1:] / c_vk[:-1]) - 1.0
            qv_pos = np.where(qv_vk > 0.0, qv_vk, 0.0)
            vk_den = float(np.sum(qv_pos * np.abs(ret_vk)))
            if not (np.isfinite(vk_den) and vk_den > 1e-9):
                continue
            vker_val = float(np.sum(qv_pos * ret_vk)) / vk_den

        # Factor 3: FR_CARRY_168h = -sum_168h(funding_rate)
        fr_sum_val: float = float("nan")
        if su in fr_ext:
            fr_sum_val = fr_ext[su]
        elif isinstance(getattr(df, "attrs", None), dict) and "fr_sum_168h" in df.attrs:
            try:
                cand_fr = float(df.attrs["fr_sum_168h"])
                if math.isfinite(cand_fr):
                    fr_sum_val = cand_fr
            except (TypeError, ValueError):
                pass
        elif "funding_rate" in df.columns:
            fr_arr = pd.to_numeric(df["funding_rate"], errors="coerce").to_numpy(dtype=np.float64)[-eff_ker_h:]
            if np.any(np.isfinite(fr_arr)):
                fr_sum_val = float(np.nansum(fr_arr))

        # Trailing 24h return & 24h cumulative Funding Rate (causal inputs for PLAN3_EDGE Squeeze brake)
        ret_24h: float = float("nan")
        if len(c) >= 25 and np.isfinite(c[-25]) and c[-25] > 0.0:
            ret_24h = float((float(c[-1]) / float(c[-25])) - 1.0)

        fr_sum_24h_val: float = float("nan")
        if su in fr24_ext:
            fr_sum_24h_val = fr24_ext[su]
        elif isinstance(getattr(df, "attrs", None), dict) and "fr_sum_24h" in df.attrs:
            try:
                cand_fr24 = float(df.attrs["fr_sum_24h"])
                if math.isfinite(cand_fr24):
                    fr_sum_24h_val = cand_fr24
            except (TypeError, ValueError):
                pass
        elif "funding_rate" in df.columns:
            fr24_arr = pd.to_numeric(df["funding_rate"], errors="coerce").to_numpy(dtype=np.float64)[-24:]
            if np.any(np.isfinite(fr24_arr)):
                fr_sum_24h_val = float(np.nansum(fr24_arr))

        last_ts = int(df["ts_utc"].iloc[-1]) if "ts_utc" in df.columns else 0
        raw[su] = {
            "ker_168": float(ker_val),
            "mom_z": float(mom_z),
            "of_dr": float(of_dr),
            "vker_720": float(vker_val),
            "fr_sum_168": float(fr_sum_val),
            "fr_sum_24h": float(fr_sum_24h_val),
            "fr_carry": float(-fr_sum_val) if math.isfinite(fr_sum_val) else float("nan"),
            "vol_72": float(vol_72),
            "inv_vol": float(1.0 / vol_72),
            "ret_24h": float(ret_24h),
            "ret_168h_pct": float(ret_168 * 100.0),
            "close": float(c[-1]),
            "last_ts_utc": float(last_ts),
        }

    if len(raw) < 4:
        return {}

    syms = sorted(raw.keys())
    ker_vals = np.array([raw[s]["ker_168"] for s in syms], dtype=np.float64)
    of_vals = np.array([raw[s]["of_dr"] for s in syms], dtype=np.float64)
    fr_vals = np.array([raw[s]["fr_carry"] for s in syms], dtype=np.float64)
    vk_vals = np.array([raw[s]["vker_720"] for s in syms], dtype=np.float64)

    rk_ker = _rank_unit_array(ker_vals)
    rk_of = _rank_unit_array(of_vals)
    has_fr_cross = int(np.isfinite(fr_vals).sum()) >= 4
    rk_fr = _rank_unit_array(fr_vals) if has_fr_cross else np.full(len(syms), np.nan, dtype=np.float64)
    has_vk_cross = bool(asym_short_vker) and int(np.isfinite(vk_vals).sum()) >= 4
    rk_vk = _rank_unit_array(vk_vals) if has_vk_cross else np.full(len(syms), np.nan, dtype=np.float64)

    for i, s in enumerate(syms):
        raw[s]["rk_ker"] = float(rk_ker[i])
        raw[s]["rk_of"] = float(rk_of[i])
        raw[s]["rk_vker"] = float(rk_vk[i]) if (has_vk_cross and math.isfinite(float(rk_vk[i]))) else float("nan")
        if has_fr_cross and math.isfinite(float(rk_fr[i])):
            raw[s]["rk_fr"] = float(rk_fr[i])
            sc_long = float((rk_ker[i] + rk_of[i] + rk_fr[i]) / 3.0)
            raw[s]["factor_count"] = 3.0
            if has_vk_cross and math.isfinite(float(rk_vk[i])):
                sc_short = float((rk_ker[i] + rk_of[i] + rk_fr[i] + rk_vk[i]) / 4.0)
                raw[s]["short_factor_count"] = 4.0
            else:
                sc_short = sc_long
                raw[s]["short_factor_count"] = 3.0
        else:
            raw[s]["rk_fr"] = float("nan")
            sc_long = float(0.5 * rk_ker[i] + 0.5 * rk_of[i])
            raw[s]["factor_count"] = 2.0
            if has_vk_cross and math.isfinite(float(rk_vk[i])):
                sc_short = float((rk_ker[i] + rk_of[i] + rk_vk[i]) / 3.0)
                raw[s]["short_factor_count"] = 3.0
            else:
                sc_short = sc_long
                raw[s]["short_factor_count"] = 2.0
        raw[s]["score"] = sc_long
        raw[s]["score_long"] = sc_long
        raw[s]["score_short"] = sc_short

    return raw


def compute_vol_target_side_leverage(
    slot_base_returns: Sequence[float],
    target_ann_vol: float = cfg.VOL_TARGET_ANNUAL,
    rebal_hours: int = 12,
    min_slots: int = cfg.VOL_TARGET_MIN_SLOTS,
    lookback_slots: int = cfg.VOL_TARGET_LOOKBACK_SLOTS,
    default_lev: float = cfg.DEFAULT_SIDE_LEVERAGE,
    min_lev: float = cfg.VOL_TARGET_MIN_SIDE_LEV,
    max_lev: float = cfg.VOL_TARGET_MAX_SIDE_LEV,
    enabled: bool = cfg.VOL_TARGET_ENABLED,
) -> Tuple[float, Optional[float]]:
    """Compute strictly causal side leverage from trailing realized 12h slot base returns.

    Returns (side_leverage, realized_ann_vol_or_None).
    """
    if not enabled:
        return float(default_lev), None
    clean = [float(x) for x in (slot_base_returns or []) if x is not None and math.isfinite(float(x))]
    if len(clean) < max(2, int(min_slots)):
        return float(default_lev), None
    window = np.array(clean[-int(lookback_slots):], dtype=np.float64)
    sd = float(np.std(window, ddof=1))
    slots_per_year = 365.25 * (24.0 / max(1.0, float(rebal_hours)))
    ann_vol = sd * math.sqrt(slots_per_year)
    if not (math.isfinite(ann_vol) and ann_vol > 1e-6):
        return float(default_lev), None
    raw_lev = float(target_ann_vol) / ann_vol
    clipped = float(np.clip(raw_lev, float(min_lev), float(max_lev)))
    return round(clipped, 4), round(ann_vol, 4)


def compute_abs_ker_from_closes(
    closes: Sequence[float],
    lookback_hours: int = cfg.PLAN3_E1_KER_LOOKBACK_HOURS,
) -> Optional[float]:
    """Compute strictly causal price-based abs Kaufman Efficiency Ratio over trailing `lookback_hours`.

    Matches Colab `_ker_1d(arr, w)` 1:1:
      net = close[t] - close[t - w]
      path = sum_{i=1..w} |close[t - w + i] - close[t - w + i - 1]|
      abs_ker = |net| / path  (0.0 if path <= 1e-12; None if insufficient or non-finite data)
    """
    w = max(1, int(lookback_hours))
    if closes is None:
        return None
    try:
        arr = np.asarray(closes, dtype=np.float64)
    except (TypeError, ValueError):
        return None
    if arr.ndim != 1 or len(arr) < w + 1:
        return None
    win = arr[-(w + 1):]
    if not np.all(np.isfinite(win)):
        return None
    net = float(win[-1] - win[0])
    path = float(np.sum(np.abs(np.diff(win))))
    if not math.isfinite(path) or path <= 1e-12:
        return 0.0
    return float(abs(net) / path)


def compute_plan3_market_inputs(
    features: Dict[str, Dict[str, float]],
    short_syms: Sequence[str],
) -> Tuple[Optional[float], Optional[float]]:
    """Extract strictly causal cross-sectional 24h median return and short-basket min 24h FR."""
    r24_vals = [
        float(f["ret_24h"])
        for f in (features or {}).values()
        if f.get("ret_24h") is not None and math.isfinite(float(f["ret_24h"]))
    ]
    xs_med_ret_24h: Optional[float] = float(np.median(r24_vals)) if r24_vals else None

    fr_s_vals = []
    for sym in (short_syms or []):
        f = (features or {}).get(str(sym).strip().upper())
        if not f:
            continue
        v = f.get("fr_sum_24h")
        if v is not None and math.isfinite(float(v)):
            fr_s_vals.append(float(v))
    fr_short_min_24h: Optional[float] = float(min(fr_s_vals)) if fr_s_vals else None
    return xs_med_ret_24h, fr_short_min_24h


def compute_plan3_side_leverage(
    slot_base_returns: Sequence[float],
    btc_ret_336h: Optional[float] = None,
    xs_med_ret_24h: Optional[float] = None,
    fr_short_min_24h: Optional[float] = None,
    rebal_hours: int = 12,
    base_lev: float = cfg.PLAN3_BASE_LEV,
    min_lev: float = cfg.PLAN3_MIN_SIDE_LEV,
    max_lev: float = cfg.PLAN3_MAX_SIDE_LEV,
    btc_ret_low: float = cfg.PLAN3_BTC_RET_LOW,
    btc_ret_high: float = cfg.PLAN3_BTC_RET_HIGH,
    btc_mult_low: float = cfg.PLAN3_BTC_MULT_LOW,
    btc_mult_high: float = cfg.PLAN3_BTC_MULT_HIGH,
    sqz_ret24_low: float = cfg.PLAN3_SQZ_RET24_LOW,
    sqz_ret24_high: float = cfg.PLAN3_SQZ_RET24_HIGH,
    sqz_ret24_cut: float = cfg.PLAN3_SQZ_RET24_CUT,
    sqz_fr24_low: float = cfg.PLAN3_SQZ_FR24_LOW,
    sqz_fr24_high: float = cfg.PLAN3_SQZ_FR24_HIGH,
    sqz_fr24_cut: float = cfg.PLAN3_SQZ_FR24_CUT,
    sqz_floor: float = cfg.PLAN3_SQZ_FLOOR,
    sh_lookback_slots: int = cfg.PLAN3_SH_LOOKBACK_SLOTS,
    sh_min_slots: int = cfg.PLAN3_SH_MIN_SLOTS,
    sh_low: float = cfg.PLAN3_SH_LOW,
    sh_high: float = cfg.PLAN3_SH_HIGH,
    sh_mult_low: float = cfg.PLAN3_SH_MULT_LOW,
    sh_mult_high: float = cfg.PLAN3_SH_MULT_HIGH,
    btc_abs_ker_168: Optional[float] = None,
    eth_abs_ker_168: Optional[float] = None,
    ker7_boost_enabled: bool = False,
    ker7_low: float = cfg.PLAN3_E1_KER_LOW,
    ker7_high: float = cfg.PLAN3_E1_KER_HIGH,
    ker7_mult_low: float = cfg.PLAN3_E1_MULT_LOW,
    ker7_mult_high: float = cfg.PLAN3_E1_MULT_HIGH,
    mode_label: Optional[str] = None,
) -> Tuple[float, Dict[str, Any]]:
    """Compute strictly causal Plan3 (or Plan3 E1 with BTC+ETH 7d abs KER168 boost) dynamic side leverage.

    - ker7_boost_enabled=False (PLAN3_EDGE): 100% identical to Colab Cell 9 (0.78 * BTC14d * Squeeze * Sh28, 0.35-1.15x).
    - ker7_boost_enabled=True  (PLAN3_E1):   100% identical to Colab E1 (0.78 * BTC14d * BE_aKER7_Boost * Squeeze * Sh28, 0.35-1.35x).
    Any missing/NaN causal input safely falls back (BTC+ETH -> valid side -> neutral 1.0).
    """
    # 1) BTC 14d macro regime multiplier
    btc_val: Optional[float] = None
    if btc_ret_336h is not None and math.isfinite(float(btc_ret_336h)):
        btc_val = float(btc_ret_336h)
        span_b = max(1e-9, float(btc_ret_high) - float(btc_ret_low))
        u_b = float(np.clip((btc_val - float(btc_ret_low)) / span_b, 0.0, 1.0))
        btc_mult = float(btc_mult_low) + u_b * (float(btc_mult_high) - float(btc_mult_low))
    else:
        btc_mult = 1.0

    # 2) Short-squeeze & alt-rebound brake (24h alt median jump + short-basket min 24h FR)
    sqz_mult = 1.0
    r24_val: Optional[float] = None
    if xs_med_ret_24h is not None and math.isfinite(float(xs_med_ret_24h)):
        r24_val = float(xs_med_ret_24h)
        if r24_val > float(sqz_ret24_low):
            span_r = max(1e-9, float(sqz_ret24_high) - float(sqz_ret24_low))
            u_r = float(np.clip((r24_val - float(sqz_ret24_low)) / span_r, 0.0, 1.0))
            sqz_mult *= (1.0 - float(sqz_ret24_cut) * u_r)

    fr24_val: Optional[float] = None
    if fr_short_min_24h is not None and math.isfinite(float(fr_short_min_24h)):
        fr24_val = float(fr_short_min_24h)
        if fr24_val < float(sqz_fr24_low):
            span_f = max(1e-9, float(sqz_fr24_low) - float(sqz_fr24_high))
            u_f = float(np.clip((float(sqz_fr24_low) - fr24_val) / span_f, 0.0, 1.0))
            sqz_mult *= (1.0 - float(sqz_fr24_cut) * u_f)
    sqz_mult = max(float(sqz_floor), sqz_mult)

    # 3) Trailing 14d (28 slots) realized strategy Sharpe multiplier
    clean = [float(x) for x in (slot_base_returns or []) if x is not None and math.isfinite(float(x))]
    sh_val: Optional[float] = None
    sh_mult = 1.0
    if len(clean) >= max(2, int(sh_min_slots)):
        win = np.array(clean[-int(sh_lookback_slots):], dtype=np.float64)
        sd = float(np.std(win, ddof=1))
        if math.isfinite(sd) and sd > 1e-9:
            slots_per_year = 365.25 * (24.0 / max(1.0, float(rebal_hours)))
            sh_val = (float(np.mean(win)) / sd) * math.sqrt(slots_per_year)
            span_s = max(1e-9, float(sh_high) - float(sh_low))
            u_s = float(np.clip((sh_val - float(sh_low)) / span_s, 0.0, 1.0))
            sh_mult = float(sh_mult_low) + u_s * (float(sh_mult_high) - float(sh_mult_low))

    # 4) Optional E1 BTC+ETH 7d abs KER168 trend boost multiplier (boost-only: >= 1.00x)
    btc_k_val = float(btc_abs_ker_168) if (btc_abs_ker_168 is not None and math.isfinite(float(btc_abs_ker_168))) else None
    eth_k_val = float(eth_abs_ker_168) if (eth_abs_ker_168 is not None and math.isfinite(float(eth_abs_ker_168))) else None
    be_k_val: Optional[float] = None
    ker7_source = "DISABLED"
    ker7_mult = 1.0
    if ker7_boost_enabled:
        if btc_k_val is not None and eth_k_val is not None:
            be_k_val = 0.5 * (btc_k_val + eth_k_val)
            ker7_source = "BTC+ETH"
        elif btc_k_val is not None:
            be_k_val = btc_k_val
            ker7_source = "BTC_ONLY"
        elif eth_k_val is not None:
            be_k_val = eth_k_val
            ker7_source = "ETH_ONLY"
        else:
            ker7_source = "FALLBACK_NEUTRAL"

        if be_k_val is not None:
            span_k = max(1e-9, float(ker7_high) - float(ker7_low))
            u_k = float(np.clip((be_k_val - float(ker7_low)) / span_k, 0.0, 1.0))
            ker7_mult = float(ker7_mult_low) + u_k * (float(ker7_mult_high) - float(ker7_mult_low))

    raw_lev = float(base_lev) * btc_mult * ker7_mult * sqz_mult * sh_mult
    clipped = float(np.clip(raw_lev, float(min_lev), float(max_lev)))
    meta: Dict[str, Any] = {
        "mode": str(mode_label) if mode_label else ("PLAN3_E1" if ker7_boost_enabled else "PLAN3_EDGE"),
        "base_lev": round(float(base_lev), 4),
        "btc_ret_336h": round(btc_val, 6) if btc_val is not None else None,
        "btc_mult": round(btc_mult, 4),
        "xs_med_ret_24h": round(r24_val, 6) if r24_val is not None else None,
        "fr_short_min_24h": round(fr24_val, 6) if fr24_val is not None else None,
        "sqz_mult": round(sqz_mult, 4),
        "sh28": round(sh_val, 4) if sh_val is not None else None,
        "sh_mult": round(sh_mult, 4),
        "sh_slots": len(clean),
        "raw_lev": round(raw_lev, 4),
        "side_lev": round(clipped, 4),
    }
    if ker7_boost_enabled:
        meta.update({
            "btc_abs_ker_168": round(btc_k_val, 6) if btc_k_val is not None else None,
            "eth_abs_ker_168": round(eth_k_val, 6) if eth_k_val is not None else None,
            "be_abs_ker_168": round(be_k_val, 6) if be_k_val is not None else None,
            "ker7_source": ker7_source,
            "ker7_mult": round(ker7_mult, 4),
        })
    return round(clipped, 4), meta


def compute_plan4_side_leverage(
    slot_base_returns: Sequence[float],
    btc_ret_336h: Optional[float] = None,
    xs_med_ret_24h: Optional[float] = None,
    fr_short_min_24h: Optional[float] = None,
    rebal_hours: int = 12,
    base_lev: float = cfg.PLAN4_BASE_LEV,
    min_lev: float = cfg.PLAN4_MIN_SIDE_LEV,
    max_lev: float = cfg.PLAN4_MAX_SIDE_LEV,
    **kwargs: Any,
) -> Tuple[float, Dict[str, Any]]:
    """Compute strictly causal Plan4 (0.90 * BTC14d * Squeeze * Sh28, 0.35-1.20x, zero ETH dependency) side leverage."""
    return compute_plan3_side_leverage(
        slot_base_returns=slot_base_returns,
        btc_ret_336h=btc_ret_336h,
        xs_med_ret_24h=xs_med_ret_24h,
        fr_short_min_24h=fr_short_min_24h,
        rebal_hours=rebal_hours,
        base_lev=base_lev,
        min_lev=min_lev,
        max_lev=max_lev,
        ker7_boost_enabled=False,
        mode_label="PLAN4",
        **kwargs,
    )


def compute_plan3_e1_side_leverage(
    slot_base_returns: Sequence[float],
    btc_ret_336h: Optional[float] = None,
    btc_abs_ker_168: Optional[float] = None,
    eth_abs_ker_168: Optional[float] = None,
    xs_med_ret_24h: Optional[float] = None,
    fr_short_min_24h: Optional[float] = None,
    rebal_hours: int = 12,
    max_lev: float = cfg.PLAN3_E1_MAX_SIDE_LEV,
    **kwargs: Any,
) -> Tuple[float, Dict[str, Any]]:
    """Compute strictly causal Plan3 E1 (BTC+ETH 7d abs KER168 boost-only, 0.35-1.35x) side leverage."""
    return compute_plan3_side_leverage(
        slot_base_returns=slot_base_returns,
        btc_ret_336h=btc_ret_336h,
        xs_med_ret_24h=xs_med_ret_24h,
        fr_short_min_24h=fr_short_min_24h,
        rebal_hours=rebal_hours,
        max_lev=max_lev,
        btc_abs_ker_168=btc_abs_ker_168,
        eth_abs_ker_168=eth_abs_ker_168,
        ker7_boost_enabled=True,
        **kwargs,
    )


def compute_effective_basket_sizing(
    equity_usdt: float,
    side_leverage: float,
    max_top_k: int = cfg.TOP_K,
    hyst_exit_k: int = cfg.HYST_EXIT_K,
    min_leg_notional: float = cfg.MIN_LEG_NOTIONAL_USDT,
    n_valid: int = 58,
    weight_scheme: Optional[str] = None,
) -> Dict[str, Any]:
    """Compute dynamic side notional and safe K/exit_k respecting exchange min_leg_notional invariant.

    - Under EQUAL weight (1/K): exact floor(side_notional / min_leg_notional) so $110 * 0.30x = $33 -> 6L+6S ($5.50/leg)
      and $100 * 0.30x = $30 -> 5L+5S ($6.00/leg) with 1:1 parity against PIT674 Colab hybrid spec.
    - Under legacy INV_VOL: keeps 1.12x buffer so water-filling stays smooth.
    """
    eq = max(0.0, float(equity_usdt))
    lev = max(0.1, float(side_leverage))
    side_notional = eq * lev
    scheme = str(weight_scheme or getattr(cfg, "WEIGHT_SCHEME", "EQUAL")).strip().upper()
    buf_mult = 1.0 if scheme == "EQUAL" else 1.12
    k_afford = int(math.floor((side_notional + 1e-9) / max(1e-6, float(min_leg_notional) * buf_mult)))
    k_eff = max(2, min(int(max_top_k), k_afford, max(2, int(n_valid) // 3)))
    if side_notional < k_eff * float(min_leg_notional):
        side_notional = k_eff * float(min_leg_notional)
    if k_eff == int(max_top_k):
        exit_k = min(int(hyst_exit_k), max(k_eff + 1, int(n_valid) // 2))
    else:
        exit_k = max(k_eff + 1, min(int(round(k_eff * (float(hyst_exit_k) / max(1.0, float(max_top_k))))), max(k_eff + 1, int(n_valid) // 2)))
    return {
        "side_notional_usdt": round(float(side_notional), 2),
        "top_k": int(k_eff),
        "hyst_exit_k": int(exit_k),
        "effective_side_lev": round(side_notional / max(eq, 1e-6), 4),
    }


def _normalize_side_weights(
    syms: Sequence[str],
    features: Dict[str, Dict[str, float]],
    side_notional: float,
    min_leg_notional: float,
    weight_scheme: Optional[str] = None,
) -> Dict[str, float]:
    """Allocate side_notional across selected legs (EQUAL 1/K default; INV_VOL supported for legacy comparison)."""
    k = len(syms)
    if k == 0 or side_notional <= 0.0:
        return {}
    scheme = str(weight_scheme or getattr(cfg, "WEIGHT_SCHEME", "EQUAL")).strip().upper()
    if scheme == "EQUAL":
        per_leg = float(side_notional) / float(k)
        # Distribute exact rounded cents so sum(alloc) == round(side_notional, 2) with zero drift
        base_cents = int(math.floor(round(per_leg * 100.0, 6)))
        total_cents = int(round(float(side_notional) * 100.0))
        rem_cents = max(0, total_cents - base_cents * k)
        out: Dict[str, float] = {}
        for i, s in enumerate(syms):
            c_i = base_cents + (1 if i < rem_cents else 0)
            out[s] = round(c_i / 100.0, 2)
        return out

    inv_vols = np.array([max(1e-9, float(features[s]["inv_vol"])) for s in syms], dtype=np.float64)
    w = inv_vols / float(inv_vols.sum())
    alloc = w * float(side_notional)

    eff_min = min(float(min_leg_notional), float(side_notional) / float(k))
    locked = np.zeros(k, dtype=bool)
    for _ in range(k + 2):
        newly_below = (~locked) & (alloc < eff_min - 1e-9)
        if not np.any(newly_below):
            break
        locked |= newly_below
        alloc[locked] = eff_min
        rem = max(0.0, float(side_notional) - float(locked.sum()) * eff_min)
        free = ~locked
        if np.any(free):
            rem_w = inv_vols[free]
            alloc[free] = rem * (rem_w / float(rem_w.sum()))

    return {s: round(float(alloc[i]), 2) for i, s in enumerate(syms)}


def compute_fresh_listing_vitality(
    universe_symbols: Sequence[str],
    onboard_sec_by_sym: Optional[Dict[str, int]],
    med_daily_vol_usd_by_sym: Optional[Dict[str, float]],
    all_alt_onboard_secs: Optional[Sequence[int]],
    now_ts_sec: float,
    min_age_days: float = cfg.FRESH_LISTING_MIN_AGE_DAYS,
    max_age_days: float = cfg.FRESH_LISTING_MAX_AGE_DAYS,
    min_med_vol_usd: float = cfg.FRESH_LISTING_MIN_MED_DAILY_VOL_USD,
    scarce_mult: float = cfg.FRESH_LISTING_SCARCE_MULT,
    dry_mult: float = cfg.FRESH_LISTING_DRY_MULT,
    gate_enabled: bool = cfg.FRESH_LISTING_GATE_ENABLED,
    api_ok: bool = True,
) -> Dict[str, Any]:
    """Compute strictly causal Fresh-Listing Vitality metrics and G10 prerequisite gate multiplier.

    G10 rule (validated on cutoff-free 180-coin panel across all 12 UTC phases):
      - HV10_Fr180 >= 2 -> 1.00x (ACTIVE)
      - HV10_Fr180 == 1 -> 0.50x (SCARCE: half leverage; historical standalone Sharpe -0.65)
      - HV10_Fr180 == 0 -> 0.00x (DRY: prerequisite unmet -> flatten & standby when gate_enabled=True)

    Safety invariant:
      - When `api_ok=False` (external metadata outage), NEVER falsely flatten positions:
        `applied_gate_mult = 1.0`, `should_pause = False`, `regime = "API_FALLBACK"`.
      - When `gate_enabled=False` (read-only monitoring mode), `applied_gate_mult = 1.0`, `should_pause = False`,
        while `raw_gate_mult` and `regime` remain accurately computed for Discord/log visibility.
    """
    now_s = float(now_ts_sec)
    ob_map = {str(k).strip().upper(): int(v) for k, v in (onboard_sec_by_sym or {}).items() if v is not None and int(v) > 0}
    vol_map = {
        str(k).strip().upper(): float(v)
        for k, v in (med_daily_vol_usd_by_sym or {}).items()
        if v is not None and math.isfinite(float(v)) and float(v) >= 0.0
    }

    # Causal BN_new90d across all Binance USDT-M perpetual alts
    cutoff_90d = now_s - 90.0 * 86400.0
    bn_new90d = 0
    if all_alt_onboard_secs:
        for ts_ob in all_alt_onboard_secs:
            ts_f = float(ts_ob)
            if cutoff_90d <= ts_f <= now_s:
                bn_new90d += 1

    if not api_ok:
        return {
            "api_ok": False,
            "gate_enabled": bool(gate_enabled),
            "universe_count": len(universe_symbols),
            "bn_new90d": bn_new90d,
            "fr180_cnt": 0,
            "hv10_fr180": 0,
            "hv10_symbols": [],
            "fr180_vsh_pct": 0.0,
            "regime": "API_FALLBACK",
            "raw_gate_mult": 1.0,
            "applied_gate_mult": 1.0,
            "should_pause": False,
        }

    fr180_cnt = 0
    hv10_syms: List[str] = []
    tot_vol = 0.0
    fr180_vol = 0.0
    seen: Set[str] = set()
    for raw_s in (universe_symbols or []):
        su = str(raw_s).strip().upper()
        if not su or su in seen:
            continue
        seen.add(su)
        v_usd = vol_map.get(su, 0.0)
        tot_vol += v_usd
        ob_s = ob_map.get(su)
        if ob_s is None:
            continue
        age_days = (now_s - float(ob_s)) / 86400.0
        if float(min_age_days) <= age_days <= float(max_age_days):
            fr180_cnt += 1
            fr180_vol += v_usd
            if v_usd >= float(min_med_vol_usd):
                hv10_syms.append(su)

    hv10_cnt = len(hv10_syms)
    fr180_vsh_pct = (fr180_vol / tot_vol * 100.0) if tot_vol > 1e-6 else 0.0

    if hv10_cnt == 0:
        regime = "DRY"
        raw_mult = float(dry_mult)
    elif hv10_cnt == 1:
        regime = "SCARCE"
        raw_mult = float(scarce_mult)
    elif hv10_cnt <= 3:
        regime = "LOW"
        raw_mult = 1.0
    elif hv10_cnt <= 7:
        regime = "MID"
        raw_mult = 1.0
    else:
        regime = "BOOM"
        raw_mult = 1.0

    raw_mult = float(np.clip(raw_mult, 0.0, 1.0))
    applied_mult = raw_mult if bool(gate_enabled) else 1.0
    should_pause = bool(gate_enabled and applied_mult <= 1e-6)

    return {
        "api_ok": True,
        "gate_enabled": bool(gate_enabled),
        "universe_count": len(seen),
        "bn_new90d": int(bn_new90d),
        "fr180_cnt": int(fr180_cnt),
        "hv10_fr180": int(hv10_cnt),
        "hv10_symbols": sorted(hv10_syms),
        "fr180_vsh_pct": round(float(fr180_vsh_pct), 2),
        "regime": regime,
        "raw_gate_mult": round(raw_mult, 4),
        "applied_gate_mult": round(applied_mult, 4),
        "should_pause": should_pause,
    }


def select_rebalance_targets(
    features: Dict[str, Dict[str, float]],
    current_long_syms: Optional[Iterable[str]] = None,
    current_short_syms: Optional[Iterable[str]] = None,
    top_k: int = cfg.TOP_K,
    hyst_exit_k: int = cfg.HYST_EXIT_K,
    side_notional: float = cfg.SIDE_NOTIONAL_USDT,
    min_leg_notional: float = cfg.MIN_LEG_NOTIONAL_USDT,
    min_valid_symbols: int = cfg.MIN_VALID_SYMBOLS,
    weight_scheme: Optional[str] = None,
    short_excluded_symbols: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Select target Long/Short basket using Asymmetric Hysteresis (6->9) and configured weighting (default EQUAL 1/K)."""
    n_valid = len(features)
    min_req = max(int(min_valid_symbols), 6)
    if n_valid < min_req:
        return {
            "ready": False,
            "reason": f"INSUFFICIENT_VALID_SYMBOLS({n_valid}<{min_req})",
            "long_targets": {},
            "short_targets": {},
            "ranked_symbols": [],
        }

    def _sc_l(s: str) -> float:
        return float(features[s].get("score_long", features[s]["score"]))

    def _sc_s(s: str) -> float:
        return float(features[s].get("score_short", features[s]["score"]))

    ranked_long_desc = sorted(features.keys(), key=lambda s: (-_sc_l(s), s))
    short_excl: Set[str] = {str(s).strip().upper() for s in (short_excluded_symbols or []) if str(s).strip()}
    short_eligible = [s for s in features.keys() if s not in short_excl]
    k_eff = max(1, min(int(top_k), n_valid // 3))
    if len(short_eligible) < k_eff + 2:
        # Fail-safe fallback: never starve short leg if almost all coins are young
        short_eligible = list(features.keys())
        short_excl = set()
    ranked_short_asc = sorted(short_eligible, key=lambda s: (_sc_s(s), s))
    exit_k = max(k_eff + 1, min(int(hyst_exit_k), n_valid // 2))
    exit_k_s = max(k_eff + 1, min(exit_k, len(ranked_short_asc)))

    top_keep: Set[str] = set(ranked_long_desc[:exit_k])
    bot_keep: Set[str] = set(ranked_short_asc[:exit_k_s])

    cur_l = [str(s).strip().upper() for s in (current_long_syms or []) if str(s).strip().upper() in features]
    cur_s = [str(s).strip().upper() for s in (current_short_syms or []) if str(s).strip().upper() in features and str(s).strip().upper() not in short_excl]

    kept_l = sorted([s for s in dict.fromkeys(cur_l) if s in top_keep and s not in bot_keep], key=lambda s: (-_sc_l(s), s))
    kept_s = sorted([s for s in dict.fromkeys(cur_s) if s in bot_keep and s not in top_keep], key=lambda s: (_sc_s(s), s))

    for s in ranked_long_desc:
        if len(kept_l) >= k_eff:
            break
        if s not in kept_l and s not in kept_s:
            kept_l.append(s)

    for s in ranked_short_asc:
        if len(kept_s) >= k_eff:
            break
        if s not in kept_s and s not in kept_l:
            kept_s.append(s)

    final_long = kept_l[:k_eff]
    final_short = kept_s[:k_eff]

    eff_scheme = str(weight_scheme or getattr(cfg, "WEIGHT_SCHEME", "EQUAL")).strip().upper()
    long_alloc = _normalize_side_weights(final_long, features, side_notional, min_leg_notional, weight_scheme=eff_scheme)
    short_alloc = _normalize_side_weights(final_short, features, side_notional, min_leg_notional, weight_scheme=eff_scheme)

    def _build_leg(s: str, side: str, notional: float) -> Dict[str, Any]:
        f = features[s]
        fr_val = f.get("fr_sum_168")
        vk_val = f.get("vker_720")
        leg_score = _sc_l(s) if side == "LONG" else _sc_s(s)
        return {
            "side": side,
            "notional_usdt": notional,
            "score": round(float(leg_score), 4),
            "score_long": round(_sc_l(s), 4),
            "score_short": round(_sc_s(s), 4),
            "ker_168": round(float(f.get("ker_168", 0.0)), 4),
            "ret_168h_pct": round(float(f["ret_168h_pct"]), 2),
            "of_dr": round(float(f["of_dr"]), 4),
            "vker_720": round(float(vk_val), 4) if (vk_val is not None and math.isfinite(float(vk_val))) else None,
            "fr_sum_168_pct": round(float(fr_val) * 100.0, 4) if (fr_val is not None and math.isfinite(float(fr_val))) else None,
            "close": float(f["close"]),
        }

    long_targets = {s: _build_leg(s, "LONG", long_alloc[s]) for s in final_long}
    short_targets = {s: _build_leg(s, "SHORT", short_alloc[s]) for s in final_short}

    return {
        "ready": True,
        "reason": "OK",
        "k_eff": k_eff,
        "exit_k": exit_k,
        "valid_symbols": n_valid,
        "long_targets": long_targets,
        "short_targets": short_targets,
        "ranked_symbols": ranked_long_desc,
        "ranked_short_symbols": ranked_short_asc,
    }


def plan_rebalance_actions(
    current_positions: Dict[str, Dict[str, Any]],
    long_targets: Dict[str, Dict[str, Any]],
    short_targets: Dict[str, Dict[str, Any]],
    resize_threshold_usdt: float = cfg.RESIZE_DIFF_THRESHOLD_USDT,
    resize_threshold_pct: float = cfg.RESIZE_DIFF_PCT,
) -> Dict[str, List[Dict[str, Any]]]:
    """Generate strictly ordered rebalance plan: close removed/flipped legs first, then open/resize."""
    all_targets: Dict[str, Dict[str, Any]] = {}
    all_targets.update(long_targets)
    all_targets.update(short_targets)

    closes: List[Dict[str, Any]] = []
    opens: List[Dict[str, Any]] = []
    resizes: List[Dict[str, Any]] = []
    holds: List[Dict[str, Any]] = []

    for sym, pos in sorted((current_positions or {}).items()):
        su = str(sym).strip().upper()
        cur_side = str(pos.get("side", "")).upper()
        cur_notional = float(pos.get("notional_usdt", 0.0) or 0.0)
        if cur_notional <= 0.0:
            cur_notional = float(pos.get("qty", 0.0) or 0.0) * float(pos.get("last_price") or pos.get("entry_price") or 0.0)

        tgt = all_targets.get(su)
        if tgt is None:
            closes.append({"symbol": su, "side": cur_side, "reason": "RANK_EXIT", "pos": pos})
        elif str(tgt["side"]).upper() != cur_side:
            closes.append({"symbol": su, "side": cur_side, "reason": "SIDE_FLIP", "pos": pos})
            opens.append({"symbol": su, **tgt, "reason": "SIDE_FLIP_OPEN"})
        else:
            tgt_notional = float(tgt["notional_usdt"])
            diff = tgt_notional - cur_notional
            eff_thresh = max(float(resize_threshold_usdt), tgt_notional * max(0.0, float(resize_threshold_pct)))
            if abs(diff) >= eff_thresh:
                resizes.append({
                    "symbol": su,
                    **tgt,
                    "current_notional": round(cur_notional, 2),
                    "delta_notional": round(diff, 2),
                    "reason": "WEIGHT_REBALANCE",
                })
            else:
                holds.append({"symbol": su, **tgt, "current_notional": round(cur_notional, 2)})

    existing_set = {str(s).strip().upper() for s in (current_positions or {}).keys()}
    for sym, tgt in sorted(all_targets.items()):
        if sym not in existing_set:
            opens.append({"symbol": sym, **tgt, "reason": "NEW_ENTRY"})

    return {"closes": closes, "opens": opens, "resizes": resizes, "holds": holds}
