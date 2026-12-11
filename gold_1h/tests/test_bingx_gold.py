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

import bingx_gold_api
import gold_config as cfg
from bingx_gold_api import BingXGoldAPI, compute_fixed_notional_qty, resolve_data_only_mode
from bingx_gold_bot import BingXGoldBot, TeeLogger
from discord_notifier import GoldDiscordNotifier
from gold_market_store import GoldMarketStore
from gold_orderflow_store import GoldOrderflowStore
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
                data_only=False,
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

    def test_data_only_mode_blocks_all_trades_and_persists_market_data(self):
        # 1) CLI / default resolver (default is VST Demo trading; --data-only enables collection-only)
        self.assertFalse(cfg.DATA_ONLY_MODE)
        self.assertFalse(resolve_data_only_mode(["bingx_gold_bot.py"]))
        self.assertTrue(resolve_data_only_mode(["bingx_gold_bot.py", "--data-only"]))
        self.assertFalse(resolve_data_only_mode(["bingx_gold_bot.py", "--trade"]))

        api_blocked = BingXGoldAPI(mode="demo", is_air=False, data_only=True)
        res_blk = asyncio.run(api_blocked._request("POST", "/openApi/swap/v2/trade/order", {"symbol": cfg.SYMBOL}, signed=True))
        self.assertEqual(res_blk.get("msg"), "BLOCKED_DATA_ONLY_MODE")

        # 2) Bot-layer breakout signal MUST NOT trigger any trade/account call; persists candles & snapshots
        t_thu_16 = datetime(2026, 12, 3, 16, 0, tzinfo=JST)
        # Closed bar open time = 15:45 JST when now_jst = 16:00 JST
        df = _make_15m_series(t_thu_16 - timedelta(minutes=15), trend="up", tokyo_hi=3700.0, tokyo_lo=3680.0, last_close=3708.0)

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            mstore = GoldMarketStore(tdir / "gold_market_data.db")
            ofstore = GoldOrderflowStore(tdir / "gold_orderflow.db")

            class _SpyDataAPI:
                is_air = False
                mode = "demo"
                data_only = True

                def __init__(self):
                    self.fetch_calls = []
                    self.snapshot_calls = 0
                    self.trade_calls = 0

                def fetch_closed_15m_klines(self, bars=3840):
                    self.fetch_calls.append(bars)
                    return df.tail(bars).reset_index(drop=True)

                def fetch_market_snapshot(self):
                    self.snapshot_calls += 1
                    return {
                        "bid": 3707.5,
                        "ask": 3708.0,
                        "spread_abs": 0.5,
                        "spread_bps": 1.3485,
                        "mark_price": 3707.8,
                        "index_price": 3707.7,
                        "funding_rate": -0.00005,
                        "open_interest": 2320098.55,
                    }

                async def get_position(self):
                    self.trade_calls += 1
                    raise AssertionError("get_position must not be called in data_only mode")

                async def set_leverage(self, leverage=10):
                    self.trade_calls += 1
                    raise AssertionError("set_leverage must not be called in data_only mode")

                async def place_maker_limit_entry(self, side, qty, limit_price):
                    self.trade_calls += 1
                    raise AssertionError("place_maker_limit_entry must not be called in data_only mode")

                async def cancel_all_orders(self):
                    self.trade_calls += 1
                    raise AssertionError("cancel_all_orders must not be called in data_only mode")

            spy = _SpyDataAPI()
            bot = BingXGoldBot(
                api=spy,
                notifier=GoldDiscordNotifier(enabled=False),
                state_file=tdir / "state.json",
                history_file=tdir / "hist.json",
                heartbeat_file=tdir / "hb.json",
                parent_heartbeat_file=tdir / "parent_hb.json",
                data_only=True,
                market_store=mstore,
                orderflow_store=ofstore,
            )

            # First cycle: initial backfill (3840) + snapshot + zero trade calls
            r1 = asyncio.run(bot.process_15m_cycle(now_jst=t_thu_16))
            self.assertEqual(r1["status"], "collected")
            self.assertTrue(r1["backfill"])
            self.assertEqual(spy.fetch_calls, [cfg.CANDLE_FETCH_BARS_15M])
            self.assertEqual(spy.snapshot_calls, 1)
            self.assertEqual(spy.trade_calls, 0)
            self.assertEqual(r1["candles_15m_rows"], len(df))
            self.assertEqual(r1["snapshots_rows"], 1)
            self.assertIsNone(bot.state["position"])
            self.assertIsNone(bot.state["pending_order"])

            # Same 15m bar re-check: MUST NOT hit REST again (eliminates no_data spam)
            r2 = asyncio.run(bot.process_15m_cycle(now_jst=t_thu_16 + timedelta(minutes=2)))
            self.assertEqual(r2["status"], "already_collected")
            self.assertEqual(len(spy.fetch_calls), 1)

            # Next 15m bar: uses lightweight incremental fetch (64 bars, 1 REST page)
            r3 = asyncio.run(bot.process_15m_cycle(now_jst=t_thu_16 + timedelta(minutes=15)))
            self.assertEqual(r3["status"], "collected")
            self.assertFalse(r3["backfill"])
            self.assertEqual(spy.fetch_calls[-1], cfg.DATA_ONLY_INCREMENTAL_BARS)
            self.assertEqual(spy.trade_calls, 0)

            # poll_live_status is skipped safely
            rp = asyncio.run(bot.poll_live_status(now_jst=t_thu_16 + timedelta(minutes=16)))
            self.assertEqual(rp["status"], "data_only_skip")

            # Heartbeat reflects DATA_ONLY and DB stats
            bot.write_heartbeat(t_thu_16 + timedelta(minutes=16), ws_connected=True)
            hb = json.loads((tdir / "hb.json").read_text(encoding="utf-8"))
            self.assertEqual(hb["mode"], "DATA_ONLY")
            self.assertTrue(hb["data_only"])
            self.assertFalse(hb["has_position"])
            self.assertFalse(hb["has_pending_order"])
            self.assertEqual(hb["candles_15m_rows"], len(df))
            self.assertEqual(hb["snapshots_rows"], 2)

    def test_demo_trade_uses_incremental_db_cache_and_skips_redundant_fetches(self):
        # Saturday 16:00 JST -> flat_skip (weekend), verifies DB incremental fetch & zero redundant REST calls
        t_sat_16 = datetime(2026, 12, 5, 16, 0, tzinfo=JST)
        df = _make_15m_series(t_sat_16 - timedelta(minutes=15), trend="up", tokyo_hi=3700.0, tokyo_lo=3680.0, last_close=3708.0)

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            mstore = GoldMarketStore(tdir / "gold_market_data.db")
            mstore.upsert_candles_15m(cfg.SYMBOL, df)

            class _CacheAPI:
                is_air = False
                mode = "demo"

                def __init__(self):
                    self.kline_calls = []

                def fetch_contract_spec(self):
                    return {"qty_precision": 4.0, "price_precision": 2.0, "min_qty": 0.0006, "maker_fee": 0.0002, "taker_fee": 0.0005}

                def fetch_book_ticker(self):
                    return 3707.5, 3708.0, 0.5

                def fetch_closed_15m_klines(self, bars=3840):
                    self.kline_calls.append(bars)
                    return df.tail(bars).reset_index(drop=True)

                def fetch_market_snapshot(self):
                    return {"bid": 3707.5, "ask": 3708.0, "spread_abs": 0.5, "spread_bps": 1.35}

                async def get_position(self):
                    return None

            capi = _CacheAPI()
            bot = BingXGoldBot(
                api=capi,
                notifier=GoldDiscordNotifier(enabled=False),
                state_file=tdir / "state.json",
                history_file=tdir / "hist.json",
                heartbeat_file=tdir / "hb.json",
                parent_heartbeat_file=tdir / "parent_hb.json",
                data_only=False,
                market_store=mstore,
            )

            # 1) DB already seeded -> uses lightweight incremental fetch (64 bars)
            r1 = asyncio.run(bot.process_15m_cycle(now_jst=t_sat_16))
            self.assertEqual(r1["status"], "flat_skip")
            self.assertEqual(capi.kline_calls, [cfg.DATA_ONLY_INCREMENTAL_BARS])

            # 2) Same 15m bar re-check -> skips REST completely
            r2 = asyncio.run(bot.process_15m_cycle(now_jst=t_sat_16 + timedelta(minutes=2)))
            self.assertEqual(r2["status"], "already_evaluated")
            self.assertEqual(len(capi.kline_calls), 1)

    def test_count_other_positions_excludes_bot4_and_allows_independent_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            ls_state = tdir / "ls_state.json"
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

            api = BingXGoldAPI(mode="demo", is_air=False, data_only=False)
            api.api_key = "test_key"
            api.secret_key = "test_secret"

            exchange_positions = [
                # Bot #4 positions overlapping Bot #1 universe + alias + pending
                {"symbol": "TIA-USDT", "positionAmt": "-48.4"},
                {"symbol": "LINK-USDT", "positionAmt": "-1.8"},
                {"symbol": "1000PEPE-USDT", "positionAmt": "1000"},
                {"symbol": "ARB-USDT", "positionAmt": "100"},
                # Bot #4 exclusive altcoins outside Bot #1 universe
                {"symbol": "BNB-USDT", "positionAmt": "-0.03"},
                {"symbol": "PARTI-USDT", "positionAmt": "758.9"},
                {"symbol": "ZRO-USDT", "positionAmt": "-10.8"},
                # Self symbol & zero-size position
                {"symbol": cfg.SYMBOL, "positionAmt": "0.004"},
                {"symbol": "SUI-USDT", "positionAmt": "0"},
            ]

            async def _mock_request(method, endpoint, params=None, signed=False):
                return {"code": 0, "data": list(exchange_positions)}

            api._request = _mock_request  # type: ignore[method-assign]

            # 1) Only Bot #4 + self on exchange -> 0 directional other slots!
            cnt_only_bot4 = asyncio.run(api.count_other_account_positions(ls_state_file=ls_state))
            self.assertEqual(cnt_only_bot4, 0)

            # 2) Add Bot #1 (HYPE) + Bot #3 (SP500) -> counts strictly 2 directional slots
            exchange_positions.append({"symbol": "HYPE-USDT", "positionAmt": "0.5"})
            exchange_positions.append({"symbol": "NCSISP5002USD-USDT", "positionAmt": "0.002"})
            cnt_with_dir = asyncio.run(api.count_other_account_positions(ls_state_file=ls_state))
            self.assertEqual(cnt_with_dir, 2)

            # 3) Missing/corrupt ls_state.json -> Bot #4 exclusive symbols (BNB/PARTI/ZRO) still excluded via whitelist
            missing_ls = tdir / "missing_ls_state.json"
            exchange_positions[:] = [
                {"symbol": "BNB-USDT", "positionAmt": "-0.03"},
                {"symbol": "PARTI-USDT", "positionAmt": "758.9"},
                {"symbol": "ZRO-USDT", "positionAmt": "-10.8"},
            ]
            cnt_missing = asyncio.run(api.count_other_account_positions(ls_state_file=missing_ls))
            self.assertEqual(cnt_missing, 0)

            # 4) End-to-end bot entry succeeds while Bot #4 holds overlapping & non-overlapping symbols
            t_thu_16 = datetime(2026, 12, 3, 16, 0, tzinfo=JST)
            df = _make_15m_series(t_thu_16, trend="up", tokyo_hi=3700.0, tokyo_lo=3680.0, last_close=3708.0)
            exchange_positions[:] = [
                {"symbol": "TIA-USDT", "positionAmt": "-48.4"},
                {"symbol": "LINK-USDT", "positionAmt": "-1.8"},
                {"symbol": "BNB-USDT", "positionAmt": "-0.03"},
                {"symbol": "PARTI-USDT", "positionAmt": "758.9"},
            ]
            placed_limits = []

            api.fetch_contract_spec = lambda: {"qty_precision": 4.0, "price_precision": 2.0, "min_qty": 0.0006, "maker_fee": 0.0002, "taker_fee": 0.0005}  # type: ignore[method-assign]
            api.fetch_book_ticker = lambda: (3707.5, 3708.0, 0.5)  # type: ignore[method-assign]
            api.fetch_closed_15m_klines = lambda bars=3840: df  # type: ignore[method-assign]

            async def _no_pos():
                return None

            async def _ok_lev(leverage=10):
                return True

            async def _place_lim(side, qty, limit_price):
                placed_limits.append((side, qty, limit_price))
                return True, "ORD_GOLD_1", limit_price

            api.get_position = _no_pos  # type: ignore[method-assign]
            api.set_leverage = _ok_lev  # type: ignore[method-assign]
            api.place_maker_limit_entry = _place_lim  # type: ignore[method-assign]

            parent_hb = tdir / "parent_hb.json"
            parent_hb.write_text(
                json.dumps({"timestamp": time.time(), "active_positions_count": 0, "pending_entry_count": 0}),
                encoding="utf-8",
            )
            bot = BingXGoldBot(
                api=api,
                notifier=GoldDiscordNotifier(enabled=False),
                state_file=tdir / "state_gold.json",
                history_file=tdir / "hist.json",
                heartbeat_file=tdir / "hb.json",
                parent_heartbeat_file=parent_hb,
                sp500_state_file=tdir / "sp500_state.json",
                ls_state_file=ls_state,
                data_only=False,
            )
            res = asyncio.run(bot.process_15m_cycle(now_jst=t_thu_16, force=True))
            self.assertEqual(res["status"], "limit_placed")
            self.assertEqual(len(placed_limits), 1)

    def test_public_klines_retries_on_100410_109500_http429_and_empty_data(self):
        api = BingXGoldAPI(mode="demo", is_air=False, data_only=False)
        now_ms = int(time.time() * 1000)
        closed_ms = ((now_ms // BAR_15M_MS) - 1) * BAR_15M_MS
        valid_rows = [
            {
                "time": closed_ms - (2 - i) * BAR_15M_MS,
                "open": "3700.0",
                "high": "3710.0",
                "low": "3695.0",
                "close": "3705.0",
                "volume": "100.0",
            }
            for i in range(3)
        ]

        class _FakeResp:
            def __init__(self, status_code, payload):
                self.status_code = status_code
                self._payload = payload

            def json(self):
                return self._payload

        responses = [
            _FakeResp(200, {"code": 100410, "msg": "请稍后重试"}),
            _FakeResp(429, {"code": 100410, "msg": "too many requests"}),
            _FakeResp(200, {"code": 0, "data": []}),
            _FakeResp(200, {"code": 0, "data": valid_rows}),
        ]
        calls = []

        class _FakeSession:
            def get(self, url, params=None, timeout=None):
                calls.append((url, params))
                return responses.pop(0)

        api._http = _FakeSession()  # type: ignore[assignment]
        orig_sleep = bingx_gold_api.time.sleep
        bingx_gold_api.time.sleep = lambda _s: None
        try:
            df = api.fetch_closed_15m_klines(bars=10)
        finally:
            bingx_gold_api.time.sleep = orig_sleep

        self.assertEqual(len(calls), 4)
        self.assertEqual(len(df), 3)
        self.assertEqual(int(df["time_ms"].iloc[-1]), closed_ms)

    def test_private_request_retries_busy_109500_and_never_retries_post_order_timeout(self):
        api = BingXGoldAPI(mode="demo", is_air=False, data_only=False)
        api.api_key = "k"
        api.secret_key = "s"

        class _MockRespCtx:
            def __init__(self, status, payload=None, exc=None):
                self.status = status
                self._payload = payload
                self._exc = exc

            async def __aenter__(self):
                if self._exc is not None:
                    raise self._exc
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def json(self, content_type=None):
                return self._payload

        orig_client_session = bingx_gold_api.aiohttp.ClientSession
        orig_sleep = bingx_gold_api.asyncio.sleep

        async def _fast_sleep(_s):
            return None

        # Case 1: GET /positions hits 109500 twice then succeeds
        seq_get = [
            _MockRespCtx(200, {"code": 109500, "msg": "The current system is busy, please try again later", "data": {}}),
            _MockRespCtx(200, {"code": 100410, "msg": "请稍后重试"}),
            _MockRespCtx(200, {"code": 0, "data": []}),
        ]
        get_calls = []

        class _SessGet:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def request(self, method, url, headers=None, timeout=None):
                get_calls.append((method, url))
                return seq_get.pop(0)

        bingx_gold_api.aiohttp.ClientSession = _SessGet  # type: ignore[assignment]
        bingx_gold_api.asyncio.sleep = _fast_sleep  # type: ignore[assignment]
        try:
            pos = asyncio.run(api.get_position())
        finally:
            bingx_gold_api.aiohttp.ClientSession = orig_client_session
            bingx_gold_api.asyncio.sleep = orig_sleep

        self.assertIsNone(pos)
        self.assertEqual(len(get_calls), 3)

        # Case 2: POST /trade/order timeout MUST NOT retry (prevents duplicate order)
        post_calls = []

        class _SessPostTimeout:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def request(self, method, url, headers=None, timeout=None):
                post_calls.append((method, url))
                return _MockRespCtx(200, exc=TimeoutError("network timeout after send"))

        bingx_gold_api.aiohttp.ClientSession = _SessPostTimeout  # type: ignore[assignment]
        bingx_gold_api.asyncio.sleep = _fast_sleep  # type: ignore[assignment]
        try:
            res_post = asyncio.run(api._request("POST", "/openApi/swap/v2/trade/order", {"symbol": cfg.SYMBOL}, signed=True))
        finally:
            bingx_gold_api.aiohttp.ClientSession = orig_client_session
            bingx_gold_api.asyncio.sleep = orig_sleep

        self.assertEqual(res_post.get("code"), -1)
        self.assertEqual(len(post_calls), 1)

    def test_pending_order_does_not_spam_klines_and_still_protects_during_no_data(self):
        t_bar_close = datetime(2026, 12, 3, 16, 15, 10, tzinfo=JST)
        # Closed bar open time = 16:00 JST when now_jst = 16:15:10 JST
        df = _make_15m_series(t_bar_close - timedelta(minutes=15), trend="up", tokyo_hi=3700.0, tokyo_lo=3680.0, last_close=3708.0)

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            mstore = GoldMarketStore(tdir / "gold_market_data.db")
            mstore.upsert_candles_15m(cfg.SYMBOL, df)

            class _PendingAPI:
                is_air = False
                mode = "demo"

                def __init__(self):
                    self.kline_calls = 0
                    self.snapshot_calls = 0
                    self.return_empty_klines = False
                    self.live_pos = None
                    self.placed_stops = []
                    self.placed_tps = []

                def fetch_contract_spec(self):
                    return {"qty_precision": 4.0, "price_precision": 2.0, "min_qty": 0.0006, "maker_fee": 0.0002, "taker_fee": 0.0005}

                def fetch_book_ticker(self):
                    return 3707.5, 3708.0, 0.5

                def fetch_closed_15m_klines(self, bars=3840):
                    self.kline_calls += 1
                    if self.return_empty_klines:
                        return pd.DataFrame()
                    return df.tail(bars).reset_index(drop=True)

                def fetch_market_snapshot(self):
                    self.snapshot_calls += 1
                    return {"bid": 3707.5, "ask": 3708.0, "spread_abs": 0.5, "spread_bps": 1.35}

                async def get_position(self):
                    return self.live_pos

                async def count_other_account_positions(self, ls_state_file=None):
                    return 0

                async def set_leverage(self, leverage=10):
                    return True

                async def cancel_all_orders(self):
                    return True

                async def place_maker_limit_entry(self, side, qty, limit_price):
                    return True, "ORD_PEND_1", limit_price

                async def place_stop_market(self, side, qty, stop_price, prev_order_id=None):
                    self.placed_stops.append(stop_price)
                    return "ORD_SL_P1"

                async def place_take_profit_market(self, side, qty, tp_price, prev_order_id=None):
                    self.placed_tps.append(tp_price)
                    return "ORD_TP_P1"

            papi = _PendingAPI()
            bot = BingXGoldBot(
                api=papi,
                notifier=GoldDiscordNotifier(enabled=False),
                state_file=tdir / "state.json",
                history_file=tdir / "hist.json",
                heartbeat_file=tdir / "hb.json",
                parent_heartbeat_file=tdir / "parent_hb.json",
                data_only=False,
                market_store=mstore,
            )

            # 1) Bar 16:00 closes at 16:15:10 -> fetches klines ONCE and places pending limit
            r1 = asyncio.run(bot.process_15m_cycle(now_jst=t_bar_close))
            self.assertEqual(r1["status"], "limit_placed")
            self.assertEqual(papi.kline_calls, 1)
            self.assertEqual(papi.snapshot_calls, 1)

            # 2) Subsequent 15s ticks within same 15m window (16:15:25 .. 16:18:45) MUST NOT refetch klines/snapshots
            for sec_offset in (15, 30, 60, 120, 180):
                r_dup = asyncio.run(bot.process_15m_cycle(now_jst=t_bar_close + timedelta(seconds=sec_offset)))
                self.assertEqual(r_dup["status"], "active_ok")
            self.assertEqual(papi.kline_calls, 1)
            self.assertEqual(papi.snapshot_calls, 1)

            # 3) Next 15m boundary (16:30:10) has klines outage (no_data), BUT exchange filled pending limit!
            #    process_15m_cycle MUST STILL run live fill protection & attach SL/TP!
            papi.return_empty_klines = True
            papi.live_pos = {"symbol": cfg.SYMBOL, "side": "long", "qty": 0.0041, "avg_price": 3700.0}
            r_outage_fill = asyncio.run(bot.process_15m_cycle(now_jst=t_bar_close + timedelta(minutes=15)))
            self.assertEqual(r_outage_fill["status"], "entered")
            self.assertIsNone(bot.state["pending_order"])
            self.assertIsNotNone(bot.state["position"])
            self.assertEqual(len(papi.placed_stops), 1)
            self.assertEqual(len(papi.placed_tps), 1)

    def test_tee_logger_avoids_duplicate_write_when_stdout_points_to_same_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "bot_output.log"
            with log_path.open("w", encoding="utf-8") as redirect_fp:
                tee = TeeLogger(log_path, redirect_fp)
                self.assertTrue(tee._skip_log_file_write)
                tee.write("line-one\n")
                tee.write("line-two\n")
                tee.flush()
            content = log_path.read_text(encoding="utf-8")
            self.assertEqual(content, "line-one\nline-two\n")
            daily_logs = list((Path(tmp) / "logs").glob("bot_*.log"))
            self.assertEqual(len(daily_logs), 1)
            self.assertEqual(daily_logs[0].read_text(encoding="utf-8"), "line-one\nline-two\n")


if __name__ == "__main__":
    unittest.main()
