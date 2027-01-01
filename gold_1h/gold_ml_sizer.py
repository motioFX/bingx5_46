# -*- coding: utf-8 -*-
"""
Pure-NumPy Causal ML Bet Sizing Engine for BingX GOLD Bot #2 (LR_COMPACT6_RP_V1)
================================================================================
Meta-Labeling lot sizer verified on 6-year PAXGUSDT (2021-2026) and zero-shot
transferred to Binance XAUUSDT & BingX NCCOGOLD2USD-USDT:
  - Uses ONLY 6 dimensionless, price-level-invariant OHLC features computed strictly
    at the breakout/order-placement bar (`placed_bar_ms`).
  - Trains an exact L2 Logistic Regression (C=0.20) in pure NumPy (Newton-Raphson
    with Armijo backtracking; zero scikit-learn runtime dependency on VPS).
  - Applies strict purged expanding window (`exit_ts < current_placed_ts`) over the
    6-year prior trades plus live closed trades in `trades_history.json`.
  - Combines convex ML confidence multiplier with causal ATR Risk Parity multiplier,
    hard-clipped to [0.3334x .. 1.80x] ($5.00 .. $27.00 on $15.0 base).
  - Fail-Safe: any missing data, NaN/Inf, insufficient samples, or exception safely
    falls back to 1.00x ($15.0 base notional).
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd

import gold_config as cfg
from gold_strategy import compute_jst_calendar_arrays

COMPACT6_FEATURE_NAMES: Tuple[str, ...] = (
    "tky_rng_atr",
    "break_margin_atr",
    "dir_ema_spread",
    "ker_1d",
    "prev_day_rng_atr",
    "dir_tokyo_pos",
)


def _sigmoid(z: np.ndarray) -> np.ndarray:
    z_clip = np.clip(z, -35.0, 35.0)
    return 1.0 / (1.0 + np.exp(-z_clip))


def fit_l2_logreg_numpy(
    X: np.ndarray,
    y: np.ndarray,
    c_reg: float = 0.20,
    max_iter: int = 50,
    tol: float = 1e-9,
) -> Tuple[np.ndarray, float]:
    """Exact L2-regularized binary logistic regression matching sklearn LogisticRegression(C=c_reg).

    Minimizes: sum_i log(1 + exp(-y_signed_i * (X_i @ w + b))) + (0.5 / C) * ||w||^2
    where bias b is NOT regularized.
    """
    X_arr = np.asarray(X, dtype=np.float64)
    y_arr = np.asarray(y, dtype=np.float64)
    n, d = X_arr.shape
    lam = 1.0 / max(float(c_reg), 1e-9)

    # Augment X with bias column (last column = 1.0)
    Xa = np.hstack([X_arr, np.ones((n, 1), dtype=np.float64)])
    theta = np.zeros(d + 1, dtype=np.float64)
    # Initialize intercept to log-odds of training prevalence
    p_bar = float(np.clip(np.mean(y_arr), 1e-4, 1.0 - 1e-4))
    theta[d] = math.log(p_bar / (1.0 - p_bar))

    reg_diag = np.full(d + 1, lam, dtype=np.float64)
    reg_diag[d] = 0.0  # unpenalized intercept

    def _loss(th: np.ndarray) -> float:
        z = Xa @ th
        # Stable log(1 + exp(z)) - y * z
        ll = np.sum(np.logaddexp(0.0, z) - y_arr * z)
        return float(ll + 0.5 * lam * float(np.dot(th[:d], th[:d])))

    cur_loss = _loss(theta)
    for _ in range(max_iter):
        z = Xa @ theta
        p = _sigmoid(z)
        grad = Xa.T @ (p - y_arr) + reg_diag * theta
        grad_norm = float(np.linalg.norm(grad, ord=np.inf))
        if grad_norm < tol:
            break

        w_diag = np.maximum(p * (1.0 - p), 1e-9)
        H = (Xa.T * w_diag) @ Xa + np.diag(reg_diag)
        # Tiny jitter for numerical safety on intercept
        H[d, d] += 1e-10
        try:
            step = np.linalg.solve(H, grad)
        except np.linalg.LinAlgError:
            step = np.linalg.lstsq(H, grad, rcond=None)[0]

        # Armijo backtracking line search
        alpha = 1.0
        directional = float(np.dot(grad, step))
        if directional <= 0.0:
            break
        accepted = False
        for _ls in range(20):
            cand = theta - alpha * step
            cand_loss = _loss(cand)
            if cand_loss <= cur_loss - 1e-4 * alpha * directional:
                theta = cand
                cur_loss = cand_loss
                accepted = True
                break
            alpha *= 0.5
        if not accepted:
            break

    return theta[:d].copy(), float(theta[d])


def extract_compact6_features(
    df_closed_15m: pd.DataFrame,
    sig: Dict[str, Any],
    anchor_hour_jst: int = cfg.TRADING_DAY_ANCHOR_HOUR_JST,
    tokyo_start_hour_jst: int = cfg.TOKYO_START_HOUR_JST,
    tokyo_end_hour_jst: int = cfg.TOKYO_END_HOUR_JST,
) -> Optional[Dict[str, float]]:
    """Extract the 6 causal dimensionless OHLC features strictly at the breakout bar."""
    if df_closed_15m is None or df_closed_15m.empty or not sig:
        return None
    ctx = sig.get("context") or {}
    if not ctx.get("valid"):
        return None

    side_str = str(sig.get("side", "")).lower()
    if side_str not in ("long", "short"):
        return None
    side = 1.0 if side_str == "long" else -1.0

    work = df_closed_15m.sort_values("time_ms").drop_duplicates(subset=["time_ms"]).reset_index(drop=True)
    if len(work) < 100:
        return None

    ts = work["time_ms"].to_numpy(dtype=np.int64)
    h = work["high"].to_numpy(dtype=np.float64)
    l = work["low"].to_numpy(dtype=np.float64)
    c = work["close"].to_numpy(dtype=np.float64)

    a1d = float(sig.get("atr_1d") or ctx.get("atr_1d") or 0.0)
    tky_hi = float(ctx.get("tokyo_hi", float("nan")))
    tky_lo = float(ctx.get("tokyo_lo", float("nan")))
    ema5 = float(ctx.get("ema_fast", float("nan")))
    ema20 = float(ctx.get("ema_slow", float("nan")))
    limit_px = float(sig.get("limit_price", 0.0) or 0.0)
    c_last = float(c[-1])

    if not (math.isfinite(a1d) and a1d > 0 and math.isfinite(tky_hi) and math.isfinite(tky_lo) and tky_hi > tky_lo):
        return None
    if not (math.isfinite(ema5) and math.isfinite(ema20) and limit_px > 0):
        return None

    tky_rng = max(tky_hi - tky_lo, 1e-9)
    tky_mid = 0.5 * (tky_hi + tky_lo)

    day_id, hrs07, _ = compute_jst_calendar_arrays(ts, anchor_hour_jst=anchor_hour_jst)
    cur_day = int(day_id[-1])
    tky_s = float((int(tokyo_start_hour_jst) - int(anchor_hour_jst)) % 24)
    tky_e = float((int(tokyo_end_hour_jst) - int(anchor_hour_jst)) % 24)
    tky_mask = (day_id == cur_day) & (hrs07 >= tky_s) & (hrs07 < tky_e)
    if not np.any(tky_mask):
        return None
    tky_last_c = float(c[tky_mask][-1])

    # Previous trading day high-low range (strictly before cur_day)
    prev_mask = day_id < cur_day
    if np.any(prev_mask):
        prev_day_id = int(day_id[prev_mask][-1])
        p_m = day_id == prev_day_id
        prev_day_rng = float(np.max(h[p_m]) - np.min(l[p_m]))
        prev_day_rng_atr = prev_day_rng / a1d
    else:
        prev_day_rng_atr = 1.0

    # 24h (96 x 15m bars) Kaufman Efficiency Ratio
    if len(c) >= 97:
        diffs = np.abs(np.diff(c[-97:]))
        sum_abs = float(np.sum(diffs))
        ker_1d = float(abs(c[-1] - c[-97]) / sum_abs) if sum_abs > 1e-12 else 0.3
    else:
        ker_1d = 0.3

    feats = {
        "tky_rng_atr": float(tky_rng / a1d),
        "break_margin_atr": float(abs(c_last - limit_px) / a1d),
        "dir_ema_spread": float(side * (ema5 - ema20) / a1d),
        "ker_1d": float(ker_1d),
        "prev_day_rng_atr": float(prev_day_rng_atr),
        "dir_tokyo_pos": float(side * ((tky_last_c - tky_mid) / (0.5 * tky_rng))),
    }
    for k, v in feats.items():
        if not math.isfinite(v):
            return None
    return feats


def load_purged_training_samples(
    current_placed_ts: int,
    prior_file: Optional[Path] = cfg.ML_PRIOR_TRADES_FILE,
    live_history: Optional[Iterable[Dict[str, Any]]] = None,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Load strictly completed past trades (exit_ts < current_placed_ts) from prior + live history."""
    rows_x: List[List[float]] = []
    rows_y: List[int] = []
    rows_rp: List[float] = []
    seen_placed: set[int] = set()

    def _ingest_record(rec: Dict[str, Any]) -> None:
        try:
            exit_ts = int(rec.get("exit_ts") or rec.get("closed_ts_ms") or 0)
            placed_ts = int(rec.get("placed_ts") or rec.get("placed_bar_ms") or 0)
            if exit_ts <= 0 or (current_placed_ts > 0 and exit_ts >= current_placed_ts):
                return
            if placed_ts > 0 and placed_ts in seen_placed:
                return

            raw_feats = rec.get("features") if rec.get("features") is not None else rec.get("ml_features")
            if isinstance(raw_feats, dict):
                fvec = [float(raw_feats[k]) for k in COMPACT6_FEATURE_NAMES]
            elif isinstance(raw_feats, (list, tuple)) and len(raw_feats) == len(COMPACT6_FEATURE_NAMES):
                fvec = [float(v) for v in raw_feats]
            else:
                return
            if not all(math.isfinite(v) for v in fvec):
                return

            if "win" in rec and rec["win"] is not None:
                win_val = 1 if int(rec["win"]) > 0 else 0
            elif "est_net_pnl_usdt" in rec and rec["est_net_pnl_usdt"] is not None:
                win_val = 1 if float(rec["est_net_pnl_usdt"]) > 0.0 else 0
            else:
                return

            rp = float(rec.get("risk_pct") or 0.0)
            if rp <= 0.0:
                epx = float(rec.get("entry_price") or 0.0)
                rk = float(rec.get("risk") or 0.0)
                if epx > 0 and rk > 0:
                    rp = rk / epx
            if not (math.isfinite(rp) and rp > 0.0):
                return

            rows_x.append(fvec)
            rows_y.append(win_val)
            rows_rp.append(rp)
            if placed_ts > 0:
                seen_placed.add(placed_ts)
        except Exception:
            return

    if prior_file is not None and Path(prior_file).exists():
        try:
            payload = json.loads(Path(prior_file).read_text(encoding="utf-8"))
            tr_list = payload.get("trades", []) if isinstance(payload, dict) else []
            for rec in tr_list:
                if isinstance(rec, dict):
                    _ingest_record(rec)
        except Exception:
            pass

    if live_history is not None:
        for rec in live_history:
            if isinstance(rec, dict):
                _ingest_record(rec)

    if not rows_x:
        return (
            np.empty((0, len(COMPACT6_FEATURE_NAMES)), dtype=np.float64),
            np.empty((0,), dtype=np.int32),
            np.empty((0,), dtype=np.float64),
        )
    return (
        np.asarray(rows_x, dtype=np.float64),
        np.asarray(rows_y, dtype=np.int32),
        np.asarray(rows_rp, dtype=np.float64),
    )


def compute_ml_sized_notional(
    df_closed_15m: pd.DataFrame,
    sig: Dict[str, Any],
    base_notional_usdt: float = cfg.FIXED_NOTIONAL_USDT,
    live_history: Optional[Iterable[Dict[str, Any]]] = None,
    prior_file: Optional[Path] = cfg.ML_PRIOR_TRADES_FILE,
    enabled: bool = cfg.ML_SIZING_ENABLED,
    c_reg: float = cfg.ML_REG_C,
    lot_min_raw: float = cfg.ML_LOT_MIN_RAW,
    lot_max_raw: float = cfg.ML_LOT_MAX_RAW,
    convex_gamma: float = cfg.ML_CONVEX_GAMMA,
    rp_clip_min: float = cfg.ML_RP_CLIP_MIN,
    rp_clip_max: float = cfg.ML_RP_CLIP_MAX,
    final_mult_min: float = cfg.ML_FINAL_MULT_MIN,
    final_mult_max: float = cfg.ML_FINAL_MULT_MAX,
    min_train_samples: int = cfg.ML_MIN_TRAIN_SAMPLES,
) -> Dict[str, Any]:
    """Compute causal ML + ATR Risk Parity target notional with fail-safe 1.0x fallback."""
    base_notional = float(base_notional_usdt)

    def _fallback(reason: str, feats: Optional[Dict[str, float]] = None, train_n: int = 0) -> Dict[str, Any]:
        return {
            "enabled": bool(enabled),
            "applied": False,
            "model_name": cfg.ML_SIZING_MODEL_NAME,
            "fallback_reason": reason,
            "target_notional_usdt": round(base_notional, 2),
            "base_notional_usdt": round(base_notional, 2),
            "final_mult": 1.0,
            "ml_mult": 1.0,
            "rp_mult": 1.0,
            "pred_prob": None,
            "rank_pct": None,
            "train_n": int(train_n),
            "risk_pct": None,
            "median_risk_pct": None,
            "features": feats,
        }

    if not enabled:
        return _fallback("DISABLED")

    try:
        feats = extract_compact6_features(df_closed_15m, sig)
        if feats is None:
            return _fallback("FEATURE_EXTRACTION_FAILED")

        limit_px = float(sig.get("limit_price", 0.0) or 0.0)
        risk = float(sig.get("risk", 0.0) or 0.0)
        if limit_px <= 0.0 or risk <= 0.0:
            return _fallback("INVALID_RISK_LEVELS", feats=feats)
        cur_risk_pct = risk / limit_px
        placed_ts = int(sig.get("placed_bar_ms", 0) or 0)

        X_tr, y_tr, rp_tr = load_purged_training_samples(
            current_placed_ts=placed_ts,
            prior_file=prior_file,
            live_history=live_history,
        )
        n_tr = int(len(y_tr))
        if n_tr < int(min_train_samples):
            return _fallback(f"INSUFFICIENT_TRAIN({n_tr}<{min_train_samples})", feats=feats, train_n=n_tr)
        if len(np.unique(y_tr)) < 2:
            return _fallback("SINGLE_CLASS_TRAIN", feats=feats, train_n=n_tr)

        # 1) Causal winsorization (P2..P98) + RobustScaler (median / IQR) on train ONLY
        q_lo = np.percentile(X_tr, 2.0, axis=0)
        q_hi = np.percentile(X_tr, 98.0, axis=0)
        X_tr_c = np.clip(X_tr, q_lo, q_hi)

        med = np.median(X_tr_c, axis=0)
        q25 = np.percentile(X_tr_c, 25.0, axis=0)
        q75 = np.percentile(X_tr_c, 75.0, axis=0)
        iqr = np.where((q75 - q25) > 1e-12, q75 - q25, 1.0)

        X_tr_s = (X_tr_c - med) / iqr
        w, b = fit_l2_logreg_numpy(X_tr_s, y_tr, c_reg=c_reg)
        train_probs = _sigmoid(X_tr_s @ w + b)

        x_cur = np.asarray([[feats[k] for k in COMPACT6_FEATURE_NAMES]], dtype=np.float64)
        x_cur_s = (np.clip(x_cur, q_lo, q_hi) - med) / iqr
        pred_prob = float(_sigmoid(x_cur_s @ w + b)[0])
        if not math.isfinite(pred_prob):
            return _fallback("NON_FINITE_PROB", feats=feats, train_n=n_tr)

        rank_pct = float(np.mean(train_probs <= pred_prob))
        theo_mean = float(lot_min_raw) + (float(lot_max_raw) - float(lot_min_raw)) / (float(convex_gamma) + 1.0)
        ml_mult = (float(lot_min_raw) + (float(lot_max_raw) - float(lot_min_raw)) * (rank_pct ** float(convex_gamma))) / max(theo_mean, 1e-9)

        med_rp = float(np.median(rp_tr))
        rp_mult = float(np.clip(med_rp / max(cur_risk_pct, 1e-6), float(rp_clip_min), float(rp_clip_max)))
        final_mult = float(np.clip(ml_mult * rp_mult, float(final_mult_min), float(final_mult_max)))
        target_notional = round(base_notional * final_mult, 2)
        if not (math.isfinite(target_notional) and target_notional > 0.0):
            return _fallback("NON_FINITE_NOTIONAL", feats=feats, train_n=n_tr)

        return {
            "enabled": True,
            "applied": True,
            "model_name": cfg.ML_SIZING_MODEL_NAME,
            "fallback_reason": None,
            "target_notional_usdt": target_notional,
            "base_notional_usdt": round(base_notional, 2),
            "final_mult": round(final_mult, 4),
            "ml_mult": round(ml_mult, 4),
            "rp_mult": round(rp_mult, 4),
            "pred_prob": round(pred_prob, 4),
            "rank_pct": round(rank_pct, 4),
            "train_n": n_tr,
            "risk_pct": round(cur_risk_pct, 6),
            "median_risk_pct": round(med_rp, 6),
            "features": {k: round(float(v), 6) for k, v in feats.items()},
        }
    except Exception as exc:
        return _fallback(f"EXCEPTION:{type(exc).__name__}")
