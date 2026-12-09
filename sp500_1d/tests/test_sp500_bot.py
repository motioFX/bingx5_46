# -*- coding: utf-8 -*-
"""Unit tests for bingx_sp500_1d (Bot #3: S&P 500 Weekday Daily DipBuy EMA100 RSI2<25 ExitEMA5)."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

SP500_DIR = Path(__file__).resolve().parents[1]
if str(SP500_DIR) not in sys.path:
    sys.path.insert(0, str(SP500_DIR))

import sp500_config as cfg
from bingx_sp500_api import BingXSP500API, compute_fixed_notional_qty
from bingx_sp500_bot import BingXSP500Bot
from discord_notifier import SP500DiscordNotifier
from sp500_strategy import (
    compute_loss_streak,
    compute_sl_levels,
    compute_sp500_dip_context,
    evaluate_entry_signal,
    evaluate_position_exit,
    filter_weekday_daily_bars,
)

JST = timezone(timedelta(hours=9))


def make_synthetic_1d(days: int = 220, dip_last_2: bool = True, bounce_after: bool = False) -> pd.DataFrame:
    """Create 24/7 daily bars (including Sat/Sun flat bars) with an uptrend and optional 2-day pullback."""
    start = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    rows = []
    px = 5000.0
    for d in range(days):
        dt = start + timedelta(days=d)
        ms = int(dt.timestamp() * 1000)
        dow = dt.weekday()
        if dow in (5, 6):
            # Flat weekend bar (must be ignored by weekday filter!)
            rows.append((ms, dt, px, px + 0.5, px - 0.5, px, 10.0))
            continue
        px = px + 8.0
        rows.append((ms, dt, px - 5.0, px + 10.0, px - 12.0, px, 1000.0))

    df = pd.DataFrame(rows, columns=["time_ms", "timestamp", "open", "high", "low", "close", "volume"])
    wd_idx = df[df["timestamp"].dt.dayofweek < 5].index.tolist()
    if dip_last_2:
        # Sharp 2-weekday dip above EMA100 so RSI(2) < 25 and Close < EMA5
        i1, i2 = wd_idx[-2], wd_idx[-1]
        base = float(df.loc[wd_idx[-3], "close"])
        df.loc[i1, ["open", "high", "low", "close"]] = [base, base + 5.0, base - 55.0, base - 45.0]
        df.loc[i2, ["open", "high", "low", "close"]] = [base - 45.0, base - 40.0, base - 105.0, base - 95.0]
    if bounce_after:
        # Add one more weekday bar bouncing cleanly above EMA5
        last_dt = df["timestamp"].iloc[-1]
        nxt_dt = last_dt + timedelta(days=1)
        while nxt_dt.weekday() >= 5:
            nxt_dt += timedelta(days=1)
        prev_c = float(df["close"].iloc[-1])
        bounce_c = prev_c + 120.0
        extra = pd.DataFrame(
            [(int(nxt_dt.timestamp() * 1000), nxt_dt, prev_c, bounce_c + 10.0, prev_c - 5.0, bounce_c, 1200.0)],
            columns=df.columns,
        )
        df = pd.concat([df, extra], ignore_index=True)
    return df


class FakeBingXSP500API:
    def __init__(self, df_1d: pd.DataFrame, is_air: bool = False) -> None:
        self.df_1d = df_1d
        self.is_air = is_air
        self.mode = "demo"
        self.bid = float(df_1d["close"].iloc[-1]) - 0.5
        self.ask = float(df_1d["close"].iloc[-1]) + 0.5
        self.live_pos: Optional[Dict[str, Any]] = None
        self.other_positions_count: int = 0
        self.actions: List[Tuple[str, Any]] = []

    def fetch_contract_spec(self, force: bool = False) -> Dict[str, float]:
        return {
            "qty_precision": 4.0,
            "price_precision": 2.0,
            "min_qty": 0.0004,
            "min_usdt": 2.0,
            "maker_fee": 0.0002,
            "taker_fee": 0.0005,
        }

    def fetch_book_ticker(self) -> Tuple[Optional[float], Optional[float], float]:
        return self.bid, self.ask, max(0.0, self.ask - self.bid)

    def fetch_closed_1d_klines(self, limit: int = 320) -> pd.DataFrame:
        return self.df_1d.copy()

    async def get_position(self) -> Optional[Dict[str, Any]]:
        return self.live_pos

    async def count_other_account_positions(self) -> Optional[int]:
        return self.other_positions_count

    async def set_leverage(self, leverage: int = 10) -> bool:
        self.actions.append(("set_leverage", leverage))
        return True

    async def cancel_all_orders(self) -> bool:
        self.actions.append(("cancel_all_orders", True))
        return True

    async def cancel_order_by_id(self, order_id: Any) -> bool:
        self.actions.append(("cancel_order_by_id", order_id))
        return True

    async def place_maker_limit_entry(self, side: str, qty: float, limit_price: float) -> Tuple[bool, str, float]:
        self.actions.append(("place_maker_limit_entry", (side, qty, limit_price)))
        return True, "ORD_MAKER_1", float(limit_price)

    async def place_stop_market(self, side: str, qty: float, stop_price: float, prev_order_id: Any = None) -> Optional[str]:
        self.actions.append(("place_stop_market", (side, qty, stop_price)))
        return "ORD_SL_1"

    async def close_position_market(self, side: str, qty: float) -> Tuple[bool, str]:
        await self.cancel_all_orders()
        self.actions.append(("close_position_market", (side, qty)))
        self.live_pos = None
        return True, "ORD_CLOSE_1"


class TestBingXSP500Bot(unittest.TestCase):
    def test_safety_lock_and_fixed_qty(self) -> None:
        self.assertFalse(cfg.ALLOW_LIVE_TRADING)
        self.assertFalse(cfg.BINGX_IS_LIVE)
        api = BingXSP500API(mode="live", is_air=False)
        self.assertEqual(api.mode, "demo")
        self.assertTrue(api._is_live_trade_blocked("https://open-api.bingx.com", "/openApi/swap/v2/trade/order"))
        qty = compute_fixed_notional_qty(6000.0, 15.0, {"qty_precision": 4, "min_qty": 0.0004})
        self.assertAlmostEqual(qty, 0.0025, places=6)

    def test_weekday_filter_excludes_sat_sun_and_triggers_dip_signal(self) -> None:
        df = make_synthetic_1d(days=220, dip_last_2=True)
        wd = filter_weekday_daily_bars(df, skip_weekend=True)
        self.assertTrue((wd["timestamp"].dt.dayofweek < 5).all())
        self.assertLess(len(wd), len(df))

        sig = evaluate_entry_signal(df)
        self.assertTrue(sig["should_place_limit"], sig.get("reason"))
        self.assertEqual(sig["side"], "long")
        self.assertGreater(sig["ref_close"], sig["ema100"])
        self.assertLess(sig["rsi2"], 25.0)
        # Same daily bar duplicate block
        sig_dup = evaluate_entry_signal(df, last_traded_bar_ms=sig["bar_ms"])
        self.assertFalse(sig_dup["should_place_limit"])

    def test_loss_streak_and_sl_levels(self) -> None:
        self.assertEqual(compute_loss_streak([]), 0)
        hist = [
            {"est_net_pnl_usdt": 0.15},
            {"est_net_pnl_usdt": -0.25},
            {"est_net_pnl_usdt": -0.30},
        ]
        self.assertEqual(compute_loss_streak(hist), 2)
        hist.append({"est_net_pnl_usdt": 0.12})
        self.assertEqual(compute_loss_streak(hist), 0)

        lvls = compute_sl_levels(6000.0, atr_1d=20.0, sl_atr_mult=1.5, min_risk_pct=0.008)
        # 1.5*20 = 30 < 6000*0.008 = 48 -> min_risk_pct floor applies
        self.assertAlmostEqual(lvls["risk"], 48.0, places=4)
        self.assertAlmostEqual(lvls["sl_price"], 5952.0, places=4)

    def test_shared_2slot_cap_and_full_live_lifecycle_entry_to_ema5_exit(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_p = Path(tmp)
                parent_hb = tmp_p / "parent_hb.json"
                gold_st = tmp_p / "state_gold.json"
                df_entry = make_synthetic_1d(days=220, dip_last_2=True, bounce_after=False)
                api = FakeBingXSP500API(df_entry, is_air=False)
                notifier = SP500DiscordNotifier(enabled=False)
                bot = BingXSP500Bot(
                    api=api,
                    notifier=notifier,
                    state_file=tmp_p / "state_sp500.json",
                    history_file=tmp_p / "trades.json",
                    heartbeat_file=tmp_p / "hb.json",
                    parent_heartbeat_file=parent_hb,
                    gold_state_file=gold_st,
                )

                # 1) Bot #1 (1 slot) + Bot #2 GOLD (1 slot) = 2 slots used -> Bot #3 must skip!
                parent_hb.write_text(json.dumps({"timestamp": time.time(), "active_positions_count": 1, "pending_entry_count": 0}), encoding="utf-8")
                gold_st.write_text(json.dumps({"position": {"side": "long", "qty": 0.004}}), encoding="utf-8")
                api.other_positions_count = 2
                res_full = await bot.process_daily_cycle(force=True)
                self.assertEqual(res_full["status"], "shared_slot_full")
                self.assertIsNone(bot.state["pending_order"])

                # 2) Free 1 slot (total other=1 < 2) -> Bot #3 places Maker limit
                gold_st.write_text(json.dumps({"position": None}), encoding="utf-8")
                api.other_positions_count = 1
                res_place = await bot.process_daily_cycle(force=True)
                self.assertEqual(res_place["status"], "limit_placed")
                self.assertIsNotNone(bot.state["pending_order"])

                # 3) Simulate Maker fill detected via live_pos -> STOP_MARKET placed
                fill_px = float(bot.state["pending_order"]["limit_price"])
                fill_qty = float(bot.state["pending_order"]["qty"])
                api.live_pos = {"symbol": cfg.SYMBOL, "side": "long", "qty": fill_qty, "avg_price": fill_px}
                res_fill = await bot.poll_live_status()
                self.assertEqual(res_fill["status"], "entered")
                self.assertIsNotNone(bot.state["position"])
                self.assertEqual(bot.state["position"]["stop_order_id"], "ORD_SL_1")

                # 4) Next weekday bar bounces above EMA5 -> EMA5 exit cancels orders and closes market
                df_bounce = make_synthetic_1d(days=220, dip_last_2=True, bounce_after=True)
                api.df_1d = df_bounce
                api.bid = float(df_bounce["close"].iloc[-1])
                api.ask = api.bid + 1.0
                res_exit = await bot.process_daily_cycle(force=True)
                self.assertEqual(res_exit["status"], "exited")
                self.assertEqual(res_exit["exit_type"], "EMA5")
                self.assertGreater(res_exit["est_net_pnl"], 0.0)
                self.assertEqual(res_exit["loss_streak"], 0)
                self.assertIsNone(bot.state["position"])

        asyncio.run(_run())

    def test_sl_exchange_close_updates_loss_streak(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_p = Path(tmp)
                df = make_synthetic_1d(days=220, dip_last_2=True)
                api = FakeBingXSP500API(df, is_air=False)
                bot = BingXSP500Bot(
                    api=api,
                    notifier=SP500DiscordNotifier(enabled=False),
                    state_file=tmp_p / "state_sp500.json",
                    history_file=tmp_p / "trades.json",
                    heartbeat_file=tmp_p / "hb.json",
                    parent_heartbeat_file=tmp_p / "p.json",
                    gold_state_file=tmp_p / "g.json",
                )
                bot.state["position"] = {
                    "side": "long",
                    "qty": 0.0025,
                    "entry_price": 6000.0,
                    "sl_price": 5940.0,
                    "stop_order_id": "ORD_SL_1",
                    "entry_bar_ms": int(df["time_ms"].iloc[-1]),
                }
                api.live_pos = None  # Exchange SL fired!
                api.bid = 5935.0
                res = await bot.poll_live_status()
                self.assertEqual(res["status"], "exchange_closed")
                self.assertEqual(res["exit_type"], "SL")
                self.assertEqual(res["loss_streak"], 1)
                self.assertIsNone(bot.state["position"])

        asyncio.run(_run())

    def test_count_other_positions_excludes_bot4_and_allows_independent_entry(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_p = Path(tmp)
                ls_state = tmp_p / "ls_state.json"
                ls_state.write_text(
                    json.dumps(
                        {
                            "active_symbols": ["TIA-USDT", "LINK-USDT", "BNB-USDT", "PARTI-USDT", "ZRO-USDT"],
                            "positions": {
                                "tia-usdt": {"side": "SHORT", "qty": 48.0},
                                "PEPE-USDT": {"side": "LONG", "qty": 1000.0},
                            },
                            "pending_symbols": ["ARB-USDT"],
                            "pending_symbols_updated_at": time.time(),
                        }
                    ),
                    encoding="utf-8",
                )

                api = BingXSP500API(mode="demo", is_air=False)
                api.api_key = "test_key"
                api.secret_key = "test_secret"

                exchange_positions = [
                    {"symbol": "TIA-USDT", "positionAmt": "-48.4"},
                    {"symbol": "LINK-USDT", "positionAmt": "-1.8"},
                    {"symbol": "1000PEPE-USDT", "positionAmt": "1000"},
                    {"symbol": "ARB-USDT", "positionAmt": "100"},
                    {"symbol": "BNB-USDT", "positionAmt": "-0.03"},
                    {"symbol": "PARTI-USDT", "positionAmt": "758.9"},
                    {"symbol": "ZRO-USDT", "positionAmt": "-10.8"},
                    {"symbol": cfg.SYMBOL, "positionAmt": "0.002"},
                    {"symbol": "SUI-USDT", "positionAmt": "0"},
                ]

                async def _mock_request(method, endpoint, params=None, signed=False):
                    return {"code": 0, "data": list(exchange_positions)}

                api._request = _mock_request  # type: ignore[method-assign]

                # 1) Only Bot #4 + self -> 0 directional slots
                cnt_only_bot4 = await api.count_other_account_positions(ls_state_file=ls_state)
                self.assertEqual(cnt_only_bot4, 0)

                # 2) Bot #1 (HYPE) + Bot #2 (GOLD) -> 2 directional slots
                exchange_positions.append({"symbol": "HYPE-USDT", "positionAmt": "0.5"})
                exchange_positions.append({"symbol": "NCCOGOLD2USD-USDT", "positionAmt": "0.004"})
                cnt_with_dir = await api.count_other_account_positions(ls_state_file=ls_state)
                self.assertEqual(cnt_with_dir, 2)

                # 3) Missing ls_state -> Bot #4 exclusive symbols still excluded via directional whitelist
                exchange_positions[:] = [
                    {"symbol": "BNB-USDT", "positionAmt": "-0.03"},
                    {"symbol": "PARTI-USDT", "positionAmt": "758.9"},
                    {"symbol": "ZRO-USDT", "positionAmt": "-10.8"},
                ]
                cnt_missing = await api.count_other_account_positions(ls_state_file=tmp_p / "missing_ls.json")
                self.assertEqual(cnt_missing, 0)

                # 4) End-to-end SP500 bot entry succeeds while Bot #4 holds positions
                df_entry = make_synthetic_1d(days=220, dip_last_2=True, bounce_after=False)
                exchange_positions[:] = [
                    {"symbol": "TIA-USDT", "positionAmt": "-48.4"},
                    {"symbol": "LINK-USDT", "positionAmt": "-1.8"},
                    {"symbol": "BNB-USDT", "positionAmt": "-0.03"},
                    {"symbol": "PARTI-USDT", "positionAmt": "758.9"},
                ]
                placed_limits = []

                api.fetch_contract_spec = lambda: {"qty_precision": 4, "price_precision": 2, "min_qty": 0.0004, "maker_fee": 0.0002, "taker_fee": 0.0005}  # type: ignore[method-assign]
                api.fetch_book_ticker = lambda: (5980.0, 5981.0, 1.0)  # type: ignore[method-assign]
                api.fetch_closed_1d_klines = lambda limit=320: df_entry.copy()  # type: ignore[method-assign]

                async def _no_pos():
                    return None

                async def _ok_lev(leverage=10):
                    return True

                async def _place_lim(side, qty, limit_price):
                    placed_limits.append((side, qty, limit_price))
                    return True, "ORD_SP500_1", float(limit_price)

                api.get_position = _no_pos  # type: ignore[method-assign]
                api.set_leverage = _ok_lev  # type: ignore[method-assign]
                api.place_maker_limit_entry = _place_lim  # type: ignore[method-assign]

                parent_hb = tmp_p / "parent_hb.json"
                parent_hb.write_text(
                    json.dumps({"timestamp": time.time(), "active_positions_count": 0, "pending_entry_count": 0}),
                    encoding="utf-8",
                )
                bot = BingXSP500Bot(
                    api=api,
                    notifier=SP500DiscordNotifier(enabled=False),
                    state_file=tmp_p / "state_sp500.json",
                    history_file=tmp_p / "trades.json",
                    heartbeat_file=tmp_p / "hb.json",
                    parent_heartbeat_file=parent_hb,
                    gold_state_file=tmp_p / "gold_state.json",
                    ls_state_file=ls_state,
                )
                res = await bot.process_daily_cycle(force=True)
                self.assertEqual(res["status"], "limit_placed")
                self.assertEqual(len(placed_limits), 1)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
