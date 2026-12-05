# -*- coding: utf-8 -*-
"""Pure SSoT strategy core for Bot #4: LS3 (MOM168 + OF168 / Hyst 4->6 / 12h).

100% identical mathematical definitions to the 6-year (2021-2026) validated backtest:
  - mom_z_168  = ret_168h / (std_72h(ret_1h) * sqrt(168))
  - of_dr_168  = sum_168h(delta_quote) / sum_168h(quote_volume)
  - score      = 0.5 * rank_unit(mom_z_168) + 0.5 * rank_unit(of_dr_168)  in [-1, +1]
  - selection  = Hysteresis Top-K (enter top/bot K=4, retain while inside top/bot 6)
  - weighting  = Inverse 72h volatility weighting per side, clamped >= min_leg_notional
  - dynamic F7 exclusion lock: skip symbols currently held/pending in Bot #1
"""
from __future__ import annotations

import math
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import numpy as np
import pandas as pd

import ls_config as cfg


def compute_symbol_features(
    ohlcv_by_sym: Dict[str, pd.DataFrame],
    mom_hours: int = cfg.MOM_LOOKBACK_HOURS,
    of_hours: int = cfg.OF_LOOKBACK_HOURS,
    vol_hours: int = cfg.VOL_LOOKBACK_HOURS,
    excluded_symbols: Optional[Iterable[str]] = None,
) -> Dict[str, Dict[str, float]]:
    """Compute strictly causal raw features + cross-sectional rank composite scores."""
    excl_set = {str(s).strip().upper() for s in (excluded_symbols or []) if str(s).strip()}
    raw: Dict[str, Dict[str, float]] = {}

    min_bars = max(mom_hours + 1, of_hours, vol_hours + 1)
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

        if not (np.all(np.isfinite(c[-min_bars:])) and c[-1] > 0.0 and c[-1 - mom_hours] > 0.0):
            continue

        # 1h simple returns for 72h realized volatility (matches pandas pct_change().rolling(72).std(ddof=1))
        c_vol = c[-(vol_hours + 1):]
        ret_1h = (c_vol[1:] / c_vol[:-1]) - 1.0
        vol_72 = float(np.std(ret_1h, ddof=1))
        if not (np.isfinite(vol_72) and vol_72 > 1e-9):
            continue

        ret_mom = (float(c[-1]) / float(c[-1 - mom_hours])) - 1.0
        mom_z = ret_mom / (vol_72 * math.sqrt(float(mom_hours)))

        sum_qv = float(np.nansum(qv[-of_hours:]))
        sum_dq = float(np.nansum(dq[-of_hours:]))
        if not (np.isfinite(sum_qv) and sum_qv > 1e-9 and np.isfinite(sum_dq)):
            continue
        of_dr = sum_dq / sum_qv

        last_ts = int(df["ts_utc"].iloc[-1]) if "ts_utc" in df.columns else 0
        raw[su] = {
            "mom_z": float(mom_z),
            "of_dr": float(of_dr),
            "vol_72": float(vol_72),
            "inv_vol": float(1.0 / vol_72),
            "ret_168h_pct": float(ret_mom * 100.0),
            "close": float(c[-1]),
            "last_ts_utc": float(last_ts),
        }

    if len(raw) < 4:
        return {}

    syms = sorted(raw.keys())
    n = len(syms)
    mom_vals = np.array([raw[s]["mom_z"] for s in syms], dtype=np.float64)
    of_vals = np.array([raw[s]["of_dr"] for s in syms], dtype=np.float64)

    def _rank_unit(vals: np.ndarray) -> np.ndarray:
        order = np.argsort(vals, kind="mergesort")
        rk = np.empty(len(vals), dtype=np.float64)
        rk[order] = np.linspace(-1.0, 1.0, len(vals))
        return rk

    rk_mom = _rank_unit(mom_vals)
    rk_of = _rank_unit(of_vals)
    for i, s in enumerate(syms):
        raw[s]["rk_mom"] = float(rk_mom[i])
        raw[s]["rk_of"] = float(rk_of[i])
        raw[s]["score"] = float(0.5 * rk_mom[i] + 0.5 * rk_of[i])

    return raw


def _normalize_side_weights(
    syms: Sequence[str],
    features: Dict[str, Dict[str, float]],
    side_notional: float,
    min_leg_notional: float,
) -> Dict[str, float]:
    """Inverse-vol dollar allocation preserving exact side_notional and >= min_leg_notional floor."""
    k = len(syms)
    if k == 0 or side_notional <= 0.0:
        return {}
    inv_vols = np.array([max(1e-9, float(features[s]["inv_vol"])) for s in syms], dtype=np.float64)
    w = inv_vols / float(inv_vols.sum())
    alloc = w * float(side_notional)

    eff_min = min(float(min_leg_notional), float(side_notional) / float(k))
    # Iterative monotone water-filling floor clamp so sum(alloc) == side_notional and all legs >= eff_min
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


def select_rebalance_targets(
    features: Dict[str, Dict[str, float]],
    current_long_syms: Optional[Iterable[str]] = None,
    current_short_syms: Optional[Iterable[str]] = None,
    top_k: int = cfg.TOP_K,
    hyst_exit_k: int = cfg.HYST_EXIT_K,
    side_notional: float = cfg.SIDE_NOTIONAL_USDT,
    min_leg_notional: float = cfg.MIN_LEG_NOTIONAL_USDT,
    min_valid_symbols: int = cfg.MIN_VALID_SYMBOLS,
) -> Dict[str, Any]:
    """Select target Long/Short basket using Hysteresis 4->6 and inverse-vol weighting."""
    n_valid = len(features)
    if n_valid < max(int(min_valid_symbols), 6):
        return {
            "ready": False,
            "reason": f"INSUFFICIENT_VALID_SYMBOLS({n_valid}<{max(int(min_valid_symbols), 6)})",
            "long_targets": {},
            "short_targets": {},
            "ranked_symbols": [],
        }

    # Ascending order: index 0 = worst (short), index -1 = best (long); tie-break deterministically by symbol
    ranked_asc = sorted(features.keys(), key=lambda s: (float(features[s]["score"]), s))
    k_eff = max(1, min(int(top_k), n_valid // 3))
    exit_k = max(k_eff + 1, min(int(hyst_exit_k), n_valid // 2))

    top_keep: Set[str] = set(ranked_asc[-exit_k:])
    bot_keep: Set[str] = set(ranked_asc[:exit_k])

    cur_l = [str(s).strip().upper() for s in (current_long_syms or []) if str(s).strip().upper() in features]
    cur_s = [str(s).strip().upper() for s in (current_short_syms or []) if str(s).strip().upper() in features]

    # Retain still-qualifying positions sorted by best score first
    kept_l = sorted([s for s in dict.fromkeys(cur_l) if s in top_keep and s not in bot_keep], key=lambda s: (-float(features[s]["score"]), s))
    kept_s = sorted([s for s in dict.fromkeys(cur_s) if s in bot_keep and s not in top_keep], key=lambda s: (float(features[s]["score"]), s))

    # Fill remaining long slots from highest score
    for s in reversed(ranked_asc):
        if len(kept_l) >= k_eff:
            break
        if s not in kept_l and s not in kept_s:
            kept_l.append(s)

    # Fill remaining short slots from lowest score
    for s in ranked_asc:
        if len(kept_s) >= k_eff:
            break
        if s not in kept_s and s not in kept_l:
            kept_s.append(s)

    final_long = kept_l[:k_eff]
    final_short = kept_s[:k_eff]

    long_alloc = _normalize_side_weights(final_long, features, side_notional, min_leg_notional)
    short_alloc = _normalize_side_weights(final_short, features, side_notional, min_leg_notional)

    long_targets = {
        s: {
            "side": "LONG",
            "notional_usdt": long_alloc[s],
            "score": round(float(features[s]["score"]), 4),
            "ret_168h_pct": round(float(features[s]["ret_168h_pct"]), 2),
            "of_dr": round(float(features[s]["of_dr"]), 4),
            "close": float(features[s]["close"]),
        }
        for s in final_long
    }
    short_targets = {
        s: {
            "side": "SHORT",
            "notional_usdt": short_alloc[s],
            "score": round(float(features[s]["score"]), 4),
            "ret_168h_pct": round(float(features[s]["ret_168h_pct"]), 2),
            "of_dr": round(float(features[s]["of_dr"]), 4),
            "close": float(features[s]["close"]),
        }
        for s in final_short
    }

    return {
        "ready": True,
        "reason": "OK",
        "k_eff": k_eff,
        "exit_k": exit_k,
        "valid_symbols": n_valid,
        "long_targets": long_targets,
        "short_targets": short_targets,
        "ranked_symbols": list(reversed(ranked_asc)),  # best -> worst
    }


def plan_rebalance_actions(
    current_positions: Dict[str, Dict[str, Any]],
    long_targets: Dict[str, Dict[str, Any]],
    short_targets: Dict[str, Dict[str, Any]],
    resize_threshold_usdt: float = cfg.RESIZE_DIFF_THRESHOLD_USDT,
) -> Dict[str, List[Dict[str, Any]]]:
    """Generate strictly ordered rebalance plan: close removed/flipped legs first, then open/resize."""
    all_targets: Dict[str, Dict[str, Any]] = {}
    all_targets.update(long_targets)
    all_targets.update(short_targets)

    closes: List[Dict[str, Any]] = []
    opens: List[Dict[str, Any]] = []
    resizes: List[Dict[str, Any]] = []
    holds: List[Dict[str, Any]] = []

    # Phase 1: Inspect existing positions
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
            diff = float(tgt["notional_usdt"]) - cur_notional
            if abs(diff) >= float(resize_threshold_usdt):
                resizes.append({
                    "symbol": su,
                    **tgt,
                    "current_notional": round(cur_notional, 2),
                    "delta_notional": round(diff, 2),
                    "reason": "WEIGHT_REBALANCE",
                })
            else:
                holds.append({"symbol": su, **tgt, "current_notional": round(cur_notional, 2)})

    # Phase 2: Brand-new entries
    existing_set = {str(s).strip().upper() for s in (current_positions or {}).keys()}
    for sym, tgt in sorted(all_targets.items()):
        if sym not in existing_set:
            opens.append({"symbol": sym, **tgt, "reason": "NEW_ENTRY"})

    return {"closes": closes, "opens": opens, "resizes": resizes, "holds": holds}
