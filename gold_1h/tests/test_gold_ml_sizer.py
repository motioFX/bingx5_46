# -*- coding: utf-8 -*-
"""Comprehensive unit, parity, anti-leak, and fail-safe tests for gold_ml_sizer.py."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

GOLD_DIR = Path(__file__).resolve().parent.parent
if str(GOLD_DIR) not in sys.path:
    sys.path.insert(0, str(GOLD_DIR))

import gold_config as cfg
from bingx_gold_api import compute_fixed_notional_qty
from bingx_gold_bot import BingXGoldBot
from discord_notifier import GoldDiscordNotifier
from gold_ml_sizer import (
    COMPACT6_FEATURE_NAMES,
    _sigmoid,
    compute_ml_sized_notional,
    extract_compact6_features,
    fit_l2_logreg_numpy,
    load_purged_training_samples,
)
from gold_strategy import evaluate_orb15m_entry

JST = timezone(timedelta(hours=9))


def _make_sample_15m_df(end_jst: datetime, trend: str = "up", last_close: float = 3708.0) -> pd.DataFrame:
    """Create 2200 closed 15m bars (~23 days) with valid EMA5d/EMA20d, daily ATR, and Tokyo range."""
    n = 2200
    times = [end_jst - timedelta(minutes=15 * (n - 1 - i)) for i in range(n)]
    ts_ms = [int(t.timestamp() * 1000) for t in times]

    base = np.linspace(3500.0, 3690.0, n) if trend == "up" else np.linspace(3900.0, 3610.0, n)
    osc = 6.0 * np.sin(np.linspace(0, 60.0, n))
    close = base + osc
    high = close + 8.0
    low = close - 8.0
    opn = close - 1.5

    # Shape the final trading day Tokyo range (09:00-15:00 JST) & breakout bar
    cur_shifted = end_jst - timedelta(hours=7)
    for i, t in enumerate(times):
        sh = t - timedelta(hours=7)
        if (sh.year, sh.month, sh.day) == (cur_shifted.year, cur_shifted.month, cur_shifted.day):
            if 9 <= t.hour < 15:
                opn[i] = 3690.0
                high[i] = 3700.0
                low[i] = 3680.0
                close[i] = 3697.0 if trend == "up" else 3683.0
            elif t == end_jst:
                opn[i] = 3699.0 if trend == "up" else 3681.0
                close[i] = last_close
                high[i] = max(opn[i], close[i]) + 2.0
                low[i] = min(opn[i], close[i]) - 2.0

    return pd.DataFrame({
        "time_ms": ts_ms,
        "open": opn,
        "high": high,
        "low": low,
        "close": close,
        "volume": np.full(n, 100.0),
    })


class TestGoldMLSizer(unittest.TestCase):
    def test_numpy_l2_logreg_exact_parity_with_sklearn(self):
        """Verify pure-numpy Newton-Raphson L2 LogReg matches sklearn LogisticRegression(C=0.20) to <1e-4."""
        X, y, _ = load_purged_training_samples(
            current_placed_ts=10**15,
            prior_file=cfg.ML_PRIOR_TRADES_FILE,
        )
        self.assertGreaterEqual(len(y), 200)

        q_lo = np.percentile(X, 2.0, axis=0)
        q_hi = np.percentile(X, 98.0, axis=0)
        Xc = np.clip(X, q_lo, q_hi)
        med = np.median(Xc, axis=0)
        q25, q75 = np.percentile(Xc, [25.0, 75.0], axis=0)
        iqr = np.where((q75 - q25) > 1e-12, q75 - q25, 1.0)
        Xs = (Xc - med) / iqr

        w_np, b_np = fit_l2_logreg_numpy(Xs, y, c_reg=0.20)
        p_np = _sigmoid(Xs @ w_np + b_np)

        try:
            from sklearn.linear_model import LogisticRegression
            from sklearn.preprocessing import RobustScaler
        except ImportError:
            self.skipTest("sklearn not installed in this environment")

        sc = RobustScaler()
        Xs_sk = sc.fit_transform(Xc)
        clf = LogisticRegression(C=0.20, max_iter=1000, tol=1e-10)
        clf.fit(Xs_sk, y)
        p_sk = clf.predict_proba(Xs_sk)[:, 1]

        max_prob_diff = float(np.max(np.abs(p_np - p_sk)))
        max_coef_diff = float(np.max(np.abs(w_np - clf.coef_[0])))
        self.assertLess(max_prob_diff, 1e-4, f"Prob mismatch: {max_prob_diff}")
        self.assertLess(max_coef_diff, 1e-3, f"Coef mismatch: {max_coef_diff}")

    def test_purged_loader_blocks_future_or_open_trades_and_deduplicates(self):
        """Strict purging invariant: exit_ts >= current_placed_ts MUST NEVER enter training set."""
        now_ms = 2_000_000_000_000
        live_records = [
            # Completed strictly BEFORE now_ms -> MUST be included
            {
                "placed_bar_ms": now_ms - 10_000_000,
                "closed_ts_ms": now_ms - 1_000,
                "risk_pct": 0.015,
                "win": 1,
                "ml_features": {k: 0.5 for k in COMPACT6_FEATURE_NAMES},
            },
            # Duplicate placed_bar_ms -> MUST be ignored
            {
                "placed_bar_ms": now_ms - 10_000_000,
                "closed_ts_ms": now_ms - 500,
                "risk_pct": 0.015,
                "win": 0,
                "ml_features": {k: 0.9 for k in COMPACT6_FEATURE_NAMES},
            },
            # Exited AT exact now_ms -> MUST be excluded (strict <)
            {
                "placed_bar_ms": now_ms - 5_000_000,
                "closed_ts_ms": now_ms,
                "risk_pct": 0.015,
                "win": 0,
                "ml_features": {k: 0.2 for k in COMPACT6_FEATURE_NAMES},
            },
            # Future exit -> MUST be excluded
            {
                "placed_bar_ms": now_ms - 2_000_000,
                "closed_ts_ms": now_ms + 900_000,
                "risk_pct": 0.015,
                "win": 1,
                "ml_features": {k: 0.3 for k in COMPACT6_FEATURE_NAMES},
            },
            # Legacy record without ml_features -> safely skipped
            {
                "closed_at_jst": "2026-12-22 19:18:47",
                "est_net_pnl_usdt": -0.41,
            },
        ]
        X, y, rp = load_purged_training_samples(
            current_placed_ts=now_ms,
            prior_file=None,
            live_history=live_records,
        )
        self.assertEqual(len(y), 1)
        self.assertEqual(int(y[0]), 1)
        self.assertAlmostEqual(float(rp[0]), 0.015, places=6)

    def test_hard_clip_bounds_and_bingx_min_qty_safety(self):
        """Extreme risk/features must remain within [$5.00 .. $27.00] and clear BingX min qty 0.0006."""
        end_jst = datetime(2027, 1, 4, 16, 0, 0, tzinfo=JST)
        df = _make_sample_15m_df(end_jst, trend="up", last_close=3708.0)
        sig = evaluate_orb15m_entry(df)
        self.assertTrue(sig["should_place_limit"])

        spec = {"qty_precision": 4.0, "price_precision": 2.0, "min_qty": 0.0006}
        for extreme_risk in (sig["limit_price"] * 0.001, sig["limit_price"] * 0.015, sig["limit_price"] * 0.15):
            sig_mod = dict(sig)
            sig_mod["risk"] = extreme_risk
            res = compute_ml_sized_notional(df, sig_mod, base_notional_usdt=15.0)
            self.assertTrue(res["applied"])
            self.assertGreaterEqual(res["final_mult"], cfg.ML_FINAL_MULT_MIN - 1e-6)
            self.assertLessEqual(res["final_mult"], cfg.ML_FINAL_MULT_MAX + 1e-6)
            self.assertGreaterEqual(res["target_notional_usdt"], 4.99)
            self.assertLessEqual(res["target_notional_usdt"], 27.01)
            qty = compute_fixed_notional_qty(sig["limit_price"], res["target_notional_usdt"], spec)
            self.assertGreaterEqual(qty, 0.0006)

    def test_fail_safe_fallbacks_return_exact_1x_base_notional(self):
        """Disabled, missing prior, insufficient samples, or invalid input must safely fall back to 1.0x."""
        end_jst = datetime(2027, 1, 4, 16, 0, 0, tzinfo=JST)
        df = _make_sample_15m_df(end_jst, trend="up", last_close=3708.0)
        sig = evaluate_orb15m_entry(df)

        r_dis = compute_ml_sized_notional(df, sig, enabled=False)
        self.assertFalse(r_dis["applied"])
        self.assertEqual(r_dis["final_mult"], 1.0)
        self.assertEqual(r_dis["target_notional_usdt"], 15.0)

        r_missing = compute_ml_sized_notional(df, sig, prior_file=Path("/nonexistent/prior.json"), live_history=[])
        self.assertFalse(r_missing["applied"])
        self.assertEqual(r_missing["final_mult"], 1.0)
        self.assertIn("INSUFFICIENT_TRAIN", r_missing["fallback_reason"])

        r_bad = compute_ml_sized_notional(pd.DataFrame(), sig)
        self.assertFalse(r_bad["applied"])
        self.assertEqual(r_bad["target_notional_usdt"], 15.0)

    def test_bot_end_to_end_ml_sizing_and_legacy_position_compatibility(self):
        """End-to-end bot lifecycle persists ml_sizing -> trades_history, and legacy positions close cleanly."""
        end_jst = datetime(2027, 1, 4, 16, 0, 0, tzinfo=JST)
        df = _make_sample_15m_df(end_jst, trend="up", last_close=3708.0)

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)

            class _FakeAPI:
                is_air = False
                mode = "demo"

                def __init__(self):
                    self.live_pos = None
                    self.placed_qty = 0.0

                def fetch_contract_spec(self):
                    return {"qty_precision": 4.0, "price_precision": 2.0, "min_qty": 0.0006, "maker_fee": 0.0002, "taker_fee": 0.0005}

                def fetch_book_ticker(self):
                    return 3707.5, 3708.0, 0.5

                def fetch_closed_15m_klines(self, bars=3840):
                    return df.tail(bars).reset_index(drop=True)

                async def get_position(self):
                    return self.live_pos

                async def count_other_account_positions(self, ls_state_file=None):
                    return 0

                async def set_leverage(self, leverage=10):
                    return True

                async def cancel_all_orders(self):
                    return True

                async def place_maker_limit_entry(self, side, qty, limit_price):
                    self.placed_qty = qty
                    return True, "ORD_ML_1", limit_price

                async def place_stop_market(self, side, qty, stop_price, prev_order_id=None):
                    return "ORD_SL_1"

                async def place_take_profit_market(self, side, qty, tp_price, prev_order_id=None):
                    return "ORD_TP_1"

            api = _FakeAPI()
            bot = BingXGoldBot(
                api=api,
                notifier=GoldDiscordNotifier(enabled=False),
                state_file=tdir / "state.json",
                history_file=tdir / "hist.json",
                heartbeat_file=tdir / "hb.json",
                parent_heartbeat_file=tdir / "parent_hb.json",
                data_only=False,
            )

            # 1) Place limit order with ML sizing
            r1 = asyncio.run(bot.process_15m_cycle(now_jst=end_jst + timedelta(minutes=15, seconds=10)))
            self.assertEqual(r1["status"], "limit_placed")
            self.assertTrue(r1["ml_sizing"]["applied"])
            self.assertGreaterEqual(r1["target_notional_usdt"], 5.0)
            self.assertLessEqual(r1["target_notional_usdt"], 27.0)
            self.assertEqual(bot.state["pending_order"]["target_notional_usdt"], r1["target_notional_usdt"])

            # 2) Simulate fill -> position inherits ml_sizing
            api.live_pos = {"symbol": cfg.SYMBOL, "side": "long", "qty": api.placed_qty, "avg_price": 3700.0}
            r2 = asyncio.run(bot.poll_live_status(now_jst=end_jst + timedelta(minutes=20)))
            self.assertEqual(r2["status"], "entered")
            self.assertIsNotNone(bot.state["position"]["ml_sizing"])

            # 3) Simulate TP hit -> trade recorded with ml_features for future purged retraining
            api.live_pos = None
            r3 = asyncio.run(bot.poll_live_status(now_jst=end_jst + timedelta(hours=3)))
            self.assertEqual(r3["status"], "exchange_closed")
            self.assertEqual(len(bot.trades_history), 1)
            rec = bot.trades_history[0]
            self.assertIsInstance(rec.get("ml_features"), dict)
            self.assertEqual(set(rec["ml_features"].keys()), set(COMPACT6_FEATURE_NAMES))
            self.assertIn("win", rec)
            self.assertGreater(rec["closed_ts_ms"], 0)

            # 4) Legacy position without ml_sizing closes cleanly (backwards compatibility with live VPS state)
            bot.state["position"] = {
                "side": "short",
                "qty": 0.0042,
                "entry_price": 3600.70,
                "sl_price": 3676.54,
                "tp_price": 3449.02,
                "risk": 75.84,
            }
            r4 = asyncio.run(bot.poll_live_status(now_jst=end_jst + timedelta(hours=4)))
            self.assertEqual(r4["status"], "exchange_closed")
            self.assertIsNone(bot.state["position"])


if __name__ == "__main__":
    unittest.main()
