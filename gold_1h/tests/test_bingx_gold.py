# -*- coding: utf-8 -*-
"""Unit tests for bingx_gold_1h strategy, safety locks, and bot lifecycle."""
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

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import gold_config as cfg
from bingx_gold_api import BingXGoldAPI, compute_fixed_notional_qty
from bingx_gold_bot import BingXGoldBot
from discord_notifier import GoldDiscordNotifier
from gold_strategy import (
    backtest_donchian_ma,
    compute_cost_volatility_metrics,
    evaluate_live_entry,
    evaluate_live_trailing,
    run_daily_optimization,
)

JST = timezone(timedelta(hours=9))


def _make_trend_df(n: int = 850, start_px: float = 3500.0) -> pd.DataFrame:
    ts0 = pd.Timestamp("2026-10-01T00:00:00Z")
    times = [ts0 + pd.Timedelta(hours=i) for i in range(n)]
    rng = np.random.default_rng(42)
    closes = [start_px]
    for i in range(1, n):
        drift = 1.2 if (i % 140) < 80 else -1.1
        closes.append(max(2000.0, closes[-1] + drift + float(rng.normal(0.0, 3.0))))
    c = np.array(closes)
    o = np.roll(c, 1)
    o[0] = start_px
    h = np.maximum(o, c) + 4.0
    l = np.minimum(o, c) - 4.0
    return pd.DataFrame({
        "time_ms": [int(t.timestamp() * 1000) for t in times],
        "timestamp": times,
        "open": o,
        "high": h,
        "low": l,
        "close": c,
        "volume": np.full(n, 100.0),
    })


class TestBingXGold1h(unittest.TestCase):
    def test_safety_lock_and_fixed_notional_qty(self):
        self.assertFalse(cfg.ALLOW_LIVE_TRADING)
        self.assertFalse(cfg.BINGX_IS_LIVE)
        api = BingXGoldAPI(mode="live", is_air=False)
        self.assertEqual(api.mode, "demo")
        self.assertTrue(api._is_live_trade_blocked("https://open-api.bingx.com", "/openApi/swap/v2/trade/order"))
        self.assertFalse(api._is_live_trade_blocked("https://open-api-vst.bingx.com", "/openApi/swap/v2/trade/order"))

        spec = {"qty_precision": 4.0, "min_qty": 0.0006}
        qty = compute_fixed_notional_qty(3665.0, 15.0, spec)
        self.assertEqual(qty, 0.0041)

    def test_entry_filters_spike_and_spread(self):
        df = _make_trend_df(200)
        # Normal upward breakout on last bar
        df.loc[df.index[-25:-1], "high"] = 3600.0
        df.loc[df.index[-25:-1], "low"] = 3580.0
        df.loc[df.index[-1], ["open", "high", "low", "close"]] = [3595.0, 3610.0, 3592.0, 3608.0]
        opt = {"donchian_period": 20, "ma_period": 30, "ma_type": "SMA", "standby": False}

        ok_sig = evaluate_live_entry(df, opt, spread_abs=0.05, entry_fee_rate=0.0005, exit_fee_rate=0.0005, slippage_rate=0.0001)
        self.assertTrue(ok_sig["should_enter"])
        self.assertEqual(ok_sig["side"], "long")

        # Wide spread filter
        bad_spr = evaluate_live_entry(df, opt, spread_abs=5.0, entry_fee_rate=0.0005, exit_fee_rate=0.0005, slippage_rate=0.0001)
        self.assertFalse(bad_spr["should_enter"])
        self.assertIn("スプレッド", bad_spr["reason"])

        # Spike candle filter (>= 2.5 * ATR)
        df_spike = df.copy()
        df_spike.loc[df_spike.index[-1], "high"] = 3900.0
        df_spike.loc[df_spike.index[-1], "low"] = 3400.0
        bad_spk = evaluate_live_entry(df_spike, opt, spread_abs=0.05, entry_fee_rate=0.0005, exit_fee_rate=0.0005, slippage_rate=0.0001)
        self.assertFalse(bad_spk["should_enter"])
        self.assertIn("スパイク", bad_spk["reason"])

    def test_trailing_ratchet_advantageous_only_and_exit(self):
        df = _make_trend_df(60)
        df["close"] = np.linspace(3500.0, 3600.0, 60)
        opt = {"ma_period": 20, "ma_type": "SMA"}
        # Current SL is well below SMA (~3585), so should ratchet UP
        up = evaluate_live_trailing(df, "long", 3520.0, opt)
        self.assertFalse(up["should_exit"])
        self.assertTrue(up["sl_updated"])
        self.assertGreater(up["new_sl"], 3520.0)

        # If current SL is already higher than SMA, must NOT lower SL
        hold = evaluate_live_trailing(df, "long", 3598.0, opt)
        self.assertFalse(hold["should_exit"])
        self.assertFalse(hold["sl_updated"])
        self.assertEqual(hold["new_sl"], 3598.0)

        # Close crosses below SMA -> exit signal
        df_exit = df.copy()
        df_exit.loc[df_exit.index[-1], "close"] = 3540.0
        ex = evaluate_live_trailing(df_exit, "long", 3530.0, opt)
        self.assertTrue(ex["should_exit"])

    def test_optimization_and_standby_on_low_vol_cost_ratio(self):
        df = _make_trend_df(850)
        opt = run_daily_optimization(df, spread_abs=0.02, entry_fee_rate=0.0005, exit_fee_rate=0.0005, slippage_rate=0.0001)
        self.assertEqual(opt["total_combos"], 60)
        self.assertIn("vol_cost_ratio_1h", opt["vol_metrics"])
        self.assertIn("vol_cost_ratio_1d", opt["vol_metrics"])

        # Huge spread forces standby even if parameters exist
        opt_standby = run_daily_optimization(df, spread_abs=100.0, entry_fee_rate=0.0005, exit_fee_rate=0.0005, slippage_rate=0.0001)
        self.assertTrue(opt_standby["standby"])

    def test_holding_position_defers_daily_optimization(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            df = _make_trend_df(850)

            class _FakeAPI(BingXGoldAPI):
                def __init__(self):
                    super().__init__(mode="demo", is_air=True)

                def fetch_contract_spec(self, force=False):
                    return {"qty_precision": 4.0, "price_precision": 2.0, "min_qty": 0.0006, "taker_fee": 0.0005}

                def fetch_book_ticker(self):
                    return 3600.0, 3600.05, 0.05

                def fetch_closed_1h_klines(self, limit=1000):
                    return df

            bot = BingXGoldBot(
                api=_FakeAPI(),
                notifier=GoldDiscordNotifier(enabled=False),
                state_file=tdir / "state.json",
                opt_file=tdir / "opt.json",
                history_file=tdir / "hist.json",
                heartbeat_file=tdir / "hb.json",
            )
            # Pre-seed an open long position & yesterday's optimization date
            bot.opt_params = {"donchian_period": 20, "ma_period": 30, "ma_type": "SMA", "standby": False}
            bot.state["last_opt_date_jst"] = "2026-11-28"
            bot.state["position"] = {
                "side": "long",
                "qty": 0.0041,
                "entry_price": 3500.0,
                "sl_price": 3480.0,
                "stop_order_id": "AIR_STOP",
            }
            now_00 = datetime(2026, 11, 29, 0, 5, tzinfo=JST)
            asyncio.run(bot.process_hourly_cycle(now_jst=now_00, force=True))
            self.assertTrue(bot.state["pending_optimization"])
            self.assertEqual(bot.state["last_opt_date_jst"], "2026-11-28")

    def test_shared_account_slot_cap_blocks_entry_when_parent_uses_two_slots(self):
        import asyncio
        import json
        import time
        from datetime import datetime
        from bingx_gold_bot import BingXGoldBot, JST
        from discord_notifier import GoldDiscordNotifier

        df = _make_trend_df(150)
        # Ensure strong clean upward breakout on the last closed bar without triggering spike filter
        df.loc[df.index[-1], "close"] = float(df["high"].iloc[-21:-1].max()) + 3.0
        df.loc[df.index[-1], "high"] = float(df.loc[df.index[-1], "close"]) + 0.5
        df.loc[df.index[-1], "low"] = float(df.loc[df.index[-1], "close"]) - 4.0

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            parent_hb = tdir / "parent_hb.json"
            parent_hb.write_text(
                json.dumps(
                    {
                        "timestamp": time.time(),
                        "active_positions_count": 1,
                        "pending_entry_count": 1,
                    }
                ),
                encoding="utf-8",
            )

            class _FakeAPI:
                is_air = True

                def fetch_contract_spec(self):
                    return {"qty_precision": 4.0, "price_precision": 2.0, "min_qty": 0.0006, "taker_fee": 0.0005}

                def fetch_book_ticker(self):
                    c = float(df["close"].iloc[-1])
                    return c, c + 0.05, 0.05

                def fetch_closed_1h_klines(self, limit=1000):
                    return df

            bot = BingXGoldBot(
                api=_FakeAPI(),
                notifier=GoldDiscordNotifier(enabled=False),
                state_file=tdir / "state.json",
                opt_file=tdir / "opt.json",
                history_file=tdir / "hist.json",
                heartbeat_file=tdir / "hb.json",
                parent_heartbeat_file=parent_hb,
            )
            now_05 = datetime(2026, 11, 30, 14, 5, tzinfo=JST)
            bot.opt_params = {"donchian_period": 20, "ma_period": 30, "ma_type": "SMA", "standby": False}
            bot.state["last_opt_date_jst"] = now_05.strftime("%Y-%m-%d")

            # 1号機が 保有1 + 待機1 = 2枠 使用中 -> 2号機新規エントリー見送り
            res_blocked = asyncio.run(bot.process_hourly_cycle(now_jst=now_05, force=True))
            self.assertEqual(res_blocked["status"], "shared_slot_full")
            self.assertEqual(res_blocked["other_slots"], 2)
            self.assertIsNone(bot.state["position"])

            # 1号機が 1枠のみ使用中 -> 2号機新規エントリー許可
            parent_hb.write_text(
                json.dumps(
                    {
                        "timestamp": time.time(),
                        "active_positions_count": 1,
                        "pending_entry_count": 0,
                    }
                ),
                encoding="utf-8",
            )
            res_entered = asyncio.run(bot.process_hourly_cycle(now_jst=now_05, force=True))
            self.assertEqual(res_entered["status"], "entered")
            self.assertIsNotNone(bot.state["position"])


if __name__ == "__main__":
    unittest.main()
