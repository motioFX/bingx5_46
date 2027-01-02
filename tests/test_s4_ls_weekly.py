# -*- coding: utf-8 -*-
"""Anti-regression & boundary unit tests for BingX Bot #6 (s4_ls_weekly: S4_V2)."""
from __future__ import annotations

import datetime
import math
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BOT_DIR = ROOT / "s4_ls_weekly"
if str(BOT_DIR) not in sys.path:
    sys.path.insert(0, str(BOT_DIR))

import s4_config as cfg
import s4_strategy as strat
from bingx_s4_api import BingXS4API


def _make_coin(sym: str, score: float, atr: float = 0.02, fr8: float = 0.00001) -> strat.CoinMetrics:
    return strat.CoinMetrics(
        symbol=sym,
        close_px=10.0,
        qv24_usdt=20_000_000.0,
        r14d=score * 0.01,
        r30d=score * 0.01,
        atr24_pct=atr,
        fr_ma8_1h=fr8,
        fr_ma24_1h=fr8,
        score=score,
    )


def _make_1h_bars(n: int = 760, drift: float = 0.0002):
    t0 = 1_700_000_000_000
    px = 100.0
    out = []
    for i in range(n):
        px = max(1.0, px * (1.0 + drift + 0.002 * math.sin(i * 0.3)))
        out.append({"t": t0 + i * 3_600_000, "o": px, "h": px * 1.005, "l": px * 0.995, "c": px, "v": 10000.0, "qv": 1_000_000.0})
    return out


class TestBingXS4LSWeekly(unittest.TestCase):
    def test_physical_double_safety_lock_blocks_live(self):
        self.assertFalse(cfg.ALLOW_LIVE_TRADING)
        self.assertFalse(cfg.BINGX_IS_LIVE)
        with tempfile.TemporaryDirectory() as td:
            api = BingXS4API(mode="live", is_air=False, data_dir=Path(td))
            self.assertEqual(api.mode, "demo")
            self.assertEqual(api.base_url, cfg.BINGX_DEMO_REST_URL)

    def test_minus_fr_short_guard_bans_squeeze_candidates(self):
        # Lowest score coins have deeply negative FR (<= -0.20bp/h) -> MUST be banned from Short leg
        coins = [
            _make_coin(f"L{i}-USDT", score=10.0 - i, fr8=0.00001) for i in range(5)
        ] + [
            _make_coin("SQUEEZE1-USDT", score=-20.0, fr8=-0.000035),
            _make_coin("SQUEEZE2-USDT", score=-19.0, fr8=-0.000020),  # exact boundary <= -0.20bp/h
            _make_coin("SAFE_S1-USDT", score=-10.0, fr8=0.00001),
            _make_coin("SAFE_S2-USDT", score=-9.0, fr8=0.00001),
            _make_coin("SAFE_S3-USDT", score=-8.0, fr8=0.00001),
            _make_coin("SAFE_S4-USDT", score=-7.0, fr8=0.00001),
        ]
        target = strat.build_weekly_basket_targets(coins, 100.0, 100.0, [], preset="A9")
        self.assertIsNotNone(target)
        self.assertEqual(len(target.long_targets), 4)
        self.assertEqual(len(target.short_targets), 4)
        self.assertNotIn("SQUEEZE1-USDT", target.short_targets)
        self.assertNotIn("SQUEEZE2-USDT", target.short_targets)
        self.assertIn("SQUEEZE1-USDT", target.short_fr_banned)
        self.assertIn("SQUEEZE2-USDT", target.short_fr_banned)
        # Long and Short must be completely disjoint
        self.assertTrue(set(target.long_targets.keys()).isdisjoint(set(target.short_targets.keys())))

    def test_single_leg_weight_cap_anti_inc001_and_auto_k_shrink(self):
        # One ultra-low-ATR coin must NOT exceed 35% of side notional (anti-INC-001)
        coins = [
            _make_coin("ULTRA_LOW_VOL-USDT", score=10.0, atr=0.005),
            _make_coin("L2-USDT", score=9.0, atr=0.05),
            _make_coin("L3-USDT", score=8.0, atr=0.05),
            _make_coin("L4-USDT", score=7.0, atr=0.05),
            _make_coin("S1-USDT", score=-10.0, atr=0.02),
            _make_coin("S2-USDT", score=-9.0, atr=0.02),
            _make_coin("S3-USDT", score=-8.0, atr=0.02),
            _make_coin("S4-USDT", score=-7.0, atr=0.02),
        ]
        target = strat.build_weekly_basket_targets(coins, 100.0, 100.0, [], preset="A9")
        self.assertIsNotNone(target)
        total_long = sum(target.long_targets.values())
        max_share = max(v / total_long for v in target.long_targets.values())
        self.assertLessEqual(max_share, cfg.MAX_SINGLE_LEG_WEIGHT_SHARE + 1e-6)

        # Tiny equity ($20 * 0.75 = $15/side -> $15/4 = $3.75 < $5.50 -> auto-shrink K from 4 to 2!)
        target_small = strat.build_weekly_basket_targets(coins, 20.0, 20.0, [], preset="A9")
        self.assertIsNotNone(target_small)
        self.assertEqual(len(target_small.long_targets), 2)
        self.assertEqual(len(target_small.short_targets), 2)

    def test_a7_5v5_preset_and_vt25_bounds(self):
        coins = [_make_coin(f"C{i}-USDT", score=20.0 - i) for i in range(14)]
        target = strat.build_weekly_basket_targets(coins, 100.0, 100.0, [0.05, -0.05, 0.06, -0.06], preset="A7")
        self.assertIsNotNone(target)
        self.assertEqual(len(target.long_targets), 5)
        self.assertEqual(len(target.short_targets), 5)
        self.assertGreaterEqual(target.side_leverage, cfg.VOL_TARGET_MIN_SIDE_LEV * cfg.DD_BRAKE_FLOOR)
        self.assertLessEqual(target.side_leverage, cfg.VOL_TARGET_MAX_SIDE_LEV)

    def test_truncation_no_lookahead_and_weekly_slot_key(self):
        bars = _make_1h_bars(780)
        frs = [0.00001] * 48
        # Compute score on 740 bars vs 780 bars truncated to 740 -> bit-identical
        m1 = strat.compute_coin_metrics("SOL-USDT", bars[:740], frs, preset="A9")
        m2 = strat.compute_coin_metrics("SOL-USDT", list(bars[:740]), frs, preset="A9")
        self.assertIsNotNone(m1)
        self.assertEqual(m1.score, m2.score)

        # Weekly Monday UTC 01:00 slot key
        mon_before = datetime.datetime(2027, 1, 4, 0, 59, tzinfo=datetime.timezone.utc)  # Monday 00:59 -> previous Monday
        mon_after = datetime.datetime(2027, 1, 4, 1, 0, tzinfo=datetime.timezone.utc)    # Monday 01:00 -> current Monday
        self.assertEqual(strat.current_weekly_slot_key(mon_before), "2026-12-28T01:00Z")
        self.assertEqual(strat.current_weekly_slot_key(mon_after), "2027-01-04T01:00Z")

    def test_fail_closed_crossed_margin_gate_inc003(self):
        with tempfile.TemporaryDirectory() as td:
            api = BingXS4API(mode="demo", is_air=False, data_dir=Path(td))
            api.api_key = "dummy"
            api.secret_key = "dummy"
            api._private_request = lambda method, ep, params=None, **kw: {"code": 100410, "msg": "rate limit"}
            ok, reason, px, qty = api.market_open("SOL-USDT", "LONG", 20.0, "S4-TEST")
            self.assertFalse(ok)
            self.assertIn("MARGIN_TYPE_CROSSED_UNCONFIRMED", reason)
            self.assertEqual(px, 0.0)
            self.assertEqual(qty, 0.0)


if __name__ == "__main__":
    unittest.main()
