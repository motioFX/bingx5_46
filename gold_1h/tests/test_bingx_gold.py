# -*- coding: utf-8 -*-
"""Unit tests for bingx_gold_1h (GOLD_ORB15M_RETEST_TP2R strategy, safety locks, and bot lifecycle)."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import gold_config as cfg
from bingx_gold_api import BingXGoldAPI, compute_fixed_notional_qty
from bingx_gold_bot import BingXGoldBot
from discord_notifier import GoldDiscordNotifier
from gold_strategy import (
    BAR_15M_MS,
    check_retest_limit_fill,
    compute_orb15m_context,
    ensure_position_tp_price,
    evaluate_orb15m_entry,
    evaluate_orb15m_position_exit,
)

JST = timezone(timedelta(hours=9))


def _make_15m_series(
    end_jst: datetime,
    bars: int = 2400,
    trend: str = "up",
    tokyo_hi: float = 3700.0,
    tokyo_lo: float = 3680.0,
    last_close: float = 3708.0,
) -> pd.DataFrame:
    """Create deterministic 15m closed candles ending at end_jst (bar open time)."""
    end_utc = end_jst.astimezone(timezone.utc)
    start_utc = end_utc - timedelta(minutes=15 * (bars - 1))
    times = [start_utc + timedelta(minutes=15 * i) for i in range(bars)]
    if trend == "up":
        base = np.linspace(3400.0, 3690.0, bars)
    else:
        base = np.linspace(3950.0, 3690.0, bars)

    o = base.copy()
    c = base.copy()
    h = base + 12.0
    l = base - 12.0

    # Set Tokyo range on the final trading day (09:00-15:00 JST)
    end_day_anchor = (end_jst - timedelta(hours=7)).date()
    for i, t_utc in enumerate(times):
        t_jst = t_utc.astimezone(JST)
        d_anchor = (t_jst - timedelta(hours=7)).date()
        if d_anchor == end_day_anchor and 9 <= t_jst.hour < 15:
            mid = 0.5 * (tokyo_hi + tokyo_lo)
            o[i] = mid
            c[i] = mid
            h[i] = tokyo_hi
            l[i] = tokyo_lo

    # Final bar breakout close
    o[-1] = 0.5 * (tokyo_hi + tokyo_lo)
    c[-1] = last_close
    h[-1] = max(o[-1], c[-1]) + 2.0
    l[-1] = min(o[-1], c[-1]) - 2.0

    return pd.DataFrame({
        "time_ms": [int(t.timestamp() * 1000) for t in times],
        "timestamp": times,
        "open": o,
        "high": h,
        "low": l,
        "close": c,
        "volume": np.full(bars, 100.0),
    })


class TestBingXGoldOrb15m(unittest.TestCase):
    def test_safety_lock_and_fixed_notional_qty(self):
        self.assertFalse(cfg.ALLOW_LIVE_TRADING)
        self.assertFalse(cfg.BINGX_IS_LIVE)
        api = BingXGoldAPI(mode="live", is_air=False)
        self.assertEqual(api.mode, "demo")
        self.assertTrue(api._is_live_trade_blocked("https://open-api.bingx.com", "/openApi/swap/v2/trade/order"))
        self.assertFalse(api._is_live_trade_blocked("https://open-api-vst.bingx.com", "/openApi/swap/v2/trade/order"))

        spec = {"qty_precision": 4.0, "min_qty": 0.0006}
        qty = compute_fixed_notional_qty(3700.0, 15.0, spec)
        self.assertEqual(qty, 0.0041)

    def test_orb15m_long_and_short_entry_and_filters(self):
        # 2026-12-03 (Thu) 16:00 JST -> inside 15:00-24:00 entry window
        t_thu_16 = datetime(2026, 12, 3, 16, 0, tzinfo=JST)
        df_up = _make_15m_series(t_thu_16, trend="up", tokyo_hi=3700.0, tokyo_lo=3680.0, last_close=3708.0)
        sig = evaluate_orb15m_entry(df_up)
        self.assertTrue(sig["should_place_limit"])
        self.assertEqual(sig["side"], "long")
        self.assertAlmostEqual(sig["limit_price"], 3700.0, places=4)
        self.assertGreater(sig["risk"], 3700.0 * 0.008 - 1e-6)
        self.assertAlmostEqual(sig["tp_price"], sig["limit_price"] + 2.0 * sig["risk"], places=4)
        self.assertAlmostEqual(sig["sl_price"], sig["limit_price"] - 1.0 * sig["risk"], places=4)

        # Downtrend -> downward breakout triggers short
        df_dn = _make_15m_series(t_thu_16, trend="down", tokyo_hi=3700.0, tokyo_lo=3680.0, last_close=3672.0)
        sig_s = evaluate_orb15m_entry(df_dn)
        self.assertTrue(sig_s["should_place_limit"])
        self.assertEqual(sig_s["side"], "short")
        self.assertAlmostEqual(sig_s["limit_price"], 3680.0, places=4)

        # Same trading day already traded -> blocked
        sig_dup = evaluate_orb15m_entry(df_up, last_traded_day_id=sig["trading_day_id"])
        self.assertFalse(sig_dup["should_place_limit"])
        self.assertIn("既に1回約定済み", sig_dup["reason"])

        # Outside entry window (14:30 JST) -> blocked
        t_thu_1430 = datetime(2026, 12, 3, 14, 30, tzinfo=JST)
        df_early = _make_15m_series(t_thu_1430, trend="up", tokyo_hi=3700.0, tokyo_lo=3680.0, last_close=3710.0)
        self.assertFalse(evaluate_orb15m_entry(df_early)["should_place_limit"])

        # Weekend (Saturday 16:00 JST) -> blocked
        t_sat_16 = datetime(2026, 12, 5, 16, 0, tzinfo=JST)
        df_sat = _make_15m_series(t_sat_16, trend="up", tokyo_hi=3700.0, tokyo_lo=3680.0, last_close=3710.0)
        sig_sat = evaluate_orb15m_entry(df_sat)
        self.assertFalse(sig_sat["should_place_limit"])
        self.assertIn("土日", sig_sat["reason"])

    def test_retest_strict_fill_and_ttl_expiry(self):
        t0 = datetime(2026, 12, 3, 16, 0, tzinfo=JST)
        t0_ms = int(t0.timestamp() * 1000)
        pending = {
            "side": "long",
            "limit_price": 3700.0,
            "sl_price": 3660.0,
            "tp_price": 3780.0,
            "trading_day_id": 20261203,
            "placed_bar_ms": t0_ms,
            "expire_bar_ms": t0_ms + 12 * BAR_15M_MS,
        }
        # Exact touch (3700.0) without 0.02% penetration -> still waiting
        df_touch = pd.DataFrame([
            {"time_ms": t0_ms + BAR_15M_MS, "high": 3715.0, "low": 3700.0, "close": 3710.0},
        ])
        self.assertEqual(check_retest_limit_fill(pending, df_touch, strict_penetration=0.0002)["status"], "waiting")

        # Penetration below 3700 * 0.9998 = 3699.26 -> filled
        df_fill = pd.DataFrame([
            {"time_ms": t0_ms + BAR_15M_MS, "high": 3710.0, "low": 3699.0, "close": 3705.0},
        ])
        ev = check_retest_limit_fill(pending, df_fill, strict_penetration=0.0002)
        self.assertEqual(ev["status"], "filled")
        self.assertEqual(ev["fill_price"], 3700.0)
        self.assertFalse(ev["same_bar_sl_hit"])

        # After 12 bars with no touch -> expired
        df_exp = pd.DataFrame([
            {"time_ms": t0_ms + i * BAR_15M_MS, "high": 3720.0, "low": 3705.0, "close": 3715.0}
            for i in range(1, 13)
        ])
        self.assertEqual(check_retest_limit_fill(pending, df_exp, strict_penetration=0.0002)["status"], "expired")

    def test_conservative_sl_priority_and_legacy_tp_upgrade(self):
        pos = {"side": "long", "entry_price": 3700.0, "sl_price": 3660.0, "entry_bar_ms": 1000}
        upgraded = ensure_position_tp_price(pos, tp_r_mult=2.0)
        self.assertAlmostEqual(upgraded["tp_price"], 3780.0, places=4)

        # Same bar hits both SL (3655 <= 3660) and TP (3790 >= 3780) -> SL MUST win
        df_both = pd.DataFrame([{"time_ms": 2000, "high": 3790.0, "low": 3655.0, "close": 3750.0}])
        ev = evaluate_orb15m_position_exit(upgraded, df_both)
        self.assertTrue(ev["should_exit"])
        self.assertEqual(ev["exit_type"], "SL")

        # Clean TP hit
        df_tp = pd.DataFrame([{"time_ms": 2000, "high": 3785.0, "low": 3695.0, "close": 3780.0}])
        ev_tp = evaluate_orb15m_position_exit(upgraded, df_tp)
        self.assertTrue(ev_tp["should_exit"])
        self.assertEqual(ev_tp["exit_type"], "TP")

    def test_shared_slot_cap_and_live_fill_protection_lifecycle(self):
        t_thu_16 = datetime(2026, 12, 3, 16, 0, tzinfo=JST)
        df = _make_15m_series(t_thu_16, trend="up", tokyo_hi=3700.0, tokyo_lo=3680.0, last_close=3708.0)

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            parent_hb = tdir / "parent_hb.json"
            parent_hb.write_text(
                json.dumps({"timestamp": time.time(), "active_positions_count": 1, "pending_entry_count": 1}),
                encoding="utf-8",
            )

            class _FakeAPI:
                is_air = False
                mode = "demo"

                def __init__(self):
                    self.live_pos = None
                    self.placed_limits = []
                    self.placed_stops = []
                    self.placed_tps = []
                    self.cancel_all_calls = 0

                def fetch_contract_spec(self):
                    return {"qty_precision": 4.0, "price_precision": 2.0, "min_qty": 0.0006, "maker_fee": 0.0002, "taker_fee": 0.0005}

                def fetch_book_ticker(self):
                    return 3707.5, 3708.0, 0.5

                def fetch_closed_15m_klines(self, bars=3840):
                    return df

                async def get_position(self):
                    return self.live_pos

                async def count_other_account_positions(self):
                    return 1

                async def set_leverage(self, leverage=10):
                    return True

                async def cancel_all_orders(self):
                    self.cancel_all_calls += 1
                    return True

                async def place_maker_limit_entry(self, side, qty, limit_price):
                    self.placed_limits.append((side, qty, limit_price))
                    return True, "ORD_LIM_1", limit_price

                async def place_stop_market(self, side, qty, stop_price, prev_order_id=None):
                    self.placed_stops.append((side, qty, stop_price))
                    return "ORD_SL_1"

                async def place_take_profit_market(self, side, qty, tp_price, prev_order_id=None):
                    self.placed_tps.append((side, qty, tp_price))
                    return "ORD_TP_1"

            api = _FakeAPI()
            bot = BingXGoldBot(
                api=api,
                notifier=GoldDiscordNotifier(enabled=False),
                state_file=tdir / "state.json",
                history_file=tdir / "hist.json",
                heartbeat_file=tdir / "hb.json",
                parent_heartbeat_file=parent_hb,
            )

            # 1) Parent uses 2 slots -> blocked
            res_blk = asyncio.run(bot.process_15m_cycle(now_jst=t_thu_16, force=True))
            self.assertEqual(res_blk["status"], "shared_slot_full")
            self.assertIsNone(bot.state["pending_order"])

            # 2) Parent drops to 1 slot -> limit placed
            parent_hb.write_text(
                json.dumps({"timestamp": time.time(), "active_positions_count": 1, "pending_entry_count": 0}),
                encoding="utf-8",
            )
            res_lim = asyncio.run(bot.process_15m_cycle(now_jst=t_thu_16, force=True))
            self.assertEqual(res_lim["status"], "limit_placed")
            self.assertIsNotNone(bot.state["pending_order"])
            self.assertEqual(len(api.placed_limits), 1)

            # 3) Exchange fills limit -> poll_live_status attaches both STOP_MARKET and TAKE_PROFIT_MARKET
            api.live_pos = {"symbol": cfg.SYMBOL, "side": "long", "qty": 0.0041, "avg_price": 3700.0}
            res_fill = asyncio.run(bot.poll_live_status(now_jst=t_thu_16 + timedelta(minutes=5)))
            self.assertEqual(res_fill["status"], "entered")
            self.assertIsNone(bot.state["pending_order"])
            self.assertIsNotNone(bot.state["position"])
            self.assertEqual(len(api.placed_stops), 1)
            self.assertEqual(len(api.placed_tps), 1)

            # 4) Exchange triggers TP -> poll_live_status cancels opposite SL order & records trade
            api.live_pos = None
            api.fetch_book_ticker = lambda: (bot.state["position"]["tp_price"], bot.state["position"]["tp_price"] + 0.5, 0.5)
            prev_cancels = api.cancel_all_calls
            res_cl = asyncio.run(bot.poll_live_status(now_jst=t_thu_16 + timedelta(hours=10)))
            self.assertEqual(res_cl["status"], "exchange_closed")
            self.assertEqual(res_cl["exit_type"], "TP")
            self.assertGreater(api.cancel_all_calls, prev_cancels)
            self.assertIsNone(bot.state["position"])
            self.assertEqual(len(bot.trades_history), 1)


if __name__ == "__main__":
    unittest.main()
