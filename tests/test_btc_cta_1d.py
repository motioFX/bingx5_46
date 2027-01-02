# -*- coding: utf-8 -*-
"""Anti-regression & boundary unit tests for BingX Bot #5 (btc_cta_1d: BTC_1D_CONVEXITY_V1)."""
from __future__ import annotations

import datetime
import math
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BOT_DIR = ROOT / "btc_cta_1d"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(BOT_DIR) not in sys.path:
    sys.path.insert(0, str(BOT_DIR))

import symbol_universe as su
import btc_config as cfg
import btc_strategy as strat
from bingx_btc_api import BingXBTCCTAAPI


def _make_1h_series(n_days: int, trend: float = 100.0, start_px: float = 50_000.0):
    t0 = int(datetime.datetime(2026, 1, 1, 1, 0, tzinfo=datetime.timezone.utc).timestamp() * 1000)
    bars = []
    px = start_px
    for i in range(n_days * 24):
        px = max(1000.0, px + trend / 24.0 + math.sin(i * 0.25) * 40.0)
        bars.append(
            {
                "t": t0 + i * 3_600_000,
                "o": px - 10.0,
                "h": px + 80.0,
                "l": px - 80.0,
                "c": px,
                "v": 100.0,
            }
        )
    return bars


class TestBingXBTCCTA1D(unittest.TestCase):
    def test_physical_double_safety_lock_blocks_live(self):
        self.assertFalse(cfg.ALLOW_LIVE_TRADING)
        self.assertFalse(cfg.BINGX_IS_LIVE)
        with tempfile.TemporaryDirectory() as td:
            api = BingXBTCCTAAPI(mode="live", is_air=False, data_dir=Path(td))
            self.assertEqual(api.mode, "demo")
            self.assertEqual(api.base_url, cfg.BINGX_DEMO_REST_URL)
            self.assertEqual(api.public_url, cfg.BINGX_PUBLIC_REST_URL)

    def test_symbol_universe_non_interference(self):
        # Bot #1 must ignore BTC-USDT, while Bot #2/#3 2-slot shared EXTERNAL_BOT_SYMBOLS stays untouched
        self.assertTrue(su.is_external_bot_symbol("BTC-USDT"))
        self.assertNotIn("BTC-USDT", su.EXTERNAL_BOT_SYMBOLS)
        self.assertIn("BTC-USDT", su.INDEPENDENT_BOT_SYMBOLS)

    def test_daily_aggregation_gap_safety_and_signals(self):
        bars_up = _make_1h_series(70, trend=+350.0, start_px=50_000.0)
        self.assertTrue(strat.has_contiguous_1h_bars(bars_up, min_bars=1320))
        dbars = strat.aggregate_1h_to_daily_bars(bars_up, eval_hour_utc=1)
        self.assertGreaterEqual(len(dbars), 65)

        # Inject a 1h gap -> gap day must be discarded, continuity check must fail
        bars_gap = list(bars_up)
        del bars_gap[-10]
        self.assertFalse(strat.has_contiguous_1h_bars(bars_gap, min_bars=1320))

        # Strong uptrend -> LONG signal
        sig_l = strat.evaluate_daily_convexity_signal(dbars, price_precision=1)
        self.assertIsNotNone(sig_l)
        self.assertEqual(sig_l.side, "LONG")
        self.assertGreaterEqual(sig_l.sl_pct, cfg.INIT_SL_MIN_PCT)
        self.assertLessEqual(sig_l.sl_pct, cfg.INIT_SL_MAX_PCT)

        # Strong downtrend -> SHORT signal
        bars_dn = _make_1h_series(70, trend=-350.0, start_px=90_000.0)
        dbars_dn = strat.aggregate_1h_to_daily_bars(bars_dn, eval_hour_utc=1)
        sig_s = strat.evaluate_daily_convexity_signal(dbars_dn, price_precision=1)
        self.assertIsNotNone(sig_s)
        self.assertEqual(sig_s.side, "SHORT")

    def test_truncation_no_lookahead_invariant(self):
        bars = _make_1h_series(90, trend=+200.0, start_px=55_000.0)
        dbars = strat.aggregate_1h_to_daily_bars(bars, eval_hour_utc=1)

        def run_seq(slice_bars):
            out = []
            for i in range(len(slice_bars)):
                s = strat.evaluate_daily_convexity_signal(slice_bars[: i + 1])
                out.append(None if s is None else (s.side, round(s.ema50, 8), round(s.atr14, 8)))
            return out

        full = run_seq(dbars)
        for cut in (60, 75, len(dbars) - 1):
            trunc = run_seq(dbars[:cut])
            self.assertEqual(full[:cut], trunc, f"Lookahead violation at cutoff={cut}")

    def test_monotonic_be_lock_and_trailing_sl(self):
        pos = {"side": "LONG", "entry_px": 100_000.0, "entry_atr": 2_000.0, "soft_sl": 97_000.0, "peak_px": 100_000.0}
        # Rally +1.6 ATR -> triggers BE lock (+0.20% = 100,200)
        sl1, moved1 = strat.update_daily_trailing_sl(pos, {"h": 103_200.0, "l": 100_500.0, "c": 102_800.0}, 2_000.0, price_precision=1)
        self.assertTrue(moved1)
        self.assertGreaterEqual(sl1, 100_200.0)
        # Pullback bar -> SL must NEVER loosen
        sl2, moved2 = strat.update_daily_trailing_sl(pos, {"h": 101_000.0, "l": 100_300.0, "c": 100_400.0}, 2_500.0, price_precision=1)
        self.assertFalse(moved2)
        self.assertEqual(sl2, sl1)

    def test_dd_brake_and_fail_closed_crossed_margin_gate(self):
        self.assertAlmostEqual(strat.compute_dd_brake_mult(100.0, 100.0), 1.0)
        self.assertAlmostEqual(strat.compute_dd_brake_mult(92.0, 100.0), 1.0)
        self.assertAlmostEqual(strat.compute_dd_brake_mult(75.0, 100.0), 0.25)
        self.assertLess(strat.compute_dd_brake_mult(83.5, 100.0), 1.0)
        self.assertGreater(strat.compute_dd_brake_mult(83.5, 100.0), 0.25)

        # Fail-Closed INC-003 check: BingX 100410 rate limit on marginType MUST block entry
        with tempfile.TemporaryDirectory() as td:
            api = BingXBTCCTAAPI(mode="demo", is_air=False, data_dir=Path(td))
            api.api_key = "dummy"
            api.secret_key = "dummy"
            api._private_request = lambda method, ep, params=None, **kw: {"code": 100410, "msg": "rate limit"}
            ok, reason, px = api.place_market_entry("LONG", 0.001, "B5-TEST")
            self.assertFalse(ok)
            self.assertIn("MARGIN_TYPE_CROSSED_UNCONFIRMED", reason)
            self.assertEqual(px, 0.0)


if __name__ == "__main__":
    unittest.main()
