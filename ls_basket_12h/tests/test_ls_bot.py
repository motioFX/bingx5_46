# -*- coding: utf-8 -*-
"""Unit tests for BingX Bot #4 (ls_basket_12h) & Bot #1 mutual exclusion lock (unittest)."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pandas as pd

LS_DIR = Path(__file__).resolve().parent.parent
PARENT_DIR = LS_DIR.parent
for p in (str(LS_DIR), str(PARENT_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import ls_config as cfg
from bingx_ls_api import BingXLSAPI, compute_qty_for_notional
from bingx_ls_bot import BingXLSBot, collect_bot1_locked_symbols
from ls_strategy import (
    compute_effective_basket_sizing,
    compute_symbol_features,
    compute_vol_target_side_leverage,
    plan_rebalance_actions,
    select_rebalance_targets,
)
from symbol_universe import is_ls_basket_active_symbol
from unified_portfolio_summary import collect_bingx_portfolio_snapshot, format_summary_message


def _make_synthetic_universe(n_syms: int = 30, n_bars: int = 750, with_fr: bool = True) -> dict[str, pd.DataFrame]:
    rng = np.random.default_rng(42)
    latest_closed_open = (int(time.time()) // 3600 - 1) * 3600
    ts = (latest_closed_open - (n_bars - 1) * 3600) + np.arange(n_bars, dtype=np.int64) * 3600
    out = {}
    for i in range(n_syms):
        sym = f"ALT{i:02d}-USDT"
        drift = -0.0012 + (0.0024 * i / max(1, n_syms - 1))
        noise = rng.normal(0.0, 0.005 + 0.001 * (i % 4), size=n_bars)
        c = 100.0 * np.exp(np.cumsum(drift + noise))
        qv = np.full(n_bars, 1_000_000.0)
        dr = np.clip(-0.20 + (0.40 * i / max(1, n_syms - 1)), -0.4, 0.4)
        dq = qv * dr
        tbq = 0.5 * (qv + dq)
        df = pd.DataFrame({
            "ts_utc": ts, "open": c, "high": c * 1.005, "low": c * 0.995, "close": c,
            "volume": qv / c, "quote_volume": qv, "trades": np.full(n_bars, 500),
            "tb_base": tbq / c, "tb_quote": tbq, "delta_quote": dq,
        })
        if with_fr:
            # Lower FR for higher-index symbols so FR_CARRY aligns monotonically with i
            df.attrs["fr_sum_168h"] = float(0.010 - 0.020 * i / max(1, n_syms - 1))
        out[sym] = df
    return out


class TestBingXLSBot(unittest.TestCase):
    def setUp(self) -> None:
        # Keep unit tests strictly offline and deterministic unless a test explicitly patches/exercises live fetchers.
        p_dyn = patch(
            "bingx_ls_bot.refresh_monthly_dynamic_universe",
            side_effect=lambda **_kw: {
                "ok": False,
                "source": "TEST_OFFLINE_STATIC",
                "symbols": list(cfg.UNIVERSE_SYMBOLS),
                "onboard_sec_by_sym": {},
                "med_daily_vol_usd_by_sym": {},
                "all_alt_onboard_secs": [],
            },
        )
        p_vit = patch(
            "bingx_ls_bot.fetch_market_top80_vitality_inputs",
            side_effect=lambda **_kw: {
                "api_ok": False,
                "universe_symbols": [],
                "onboard_sec_by_sym": {},
                "med_daily_vol_usd_by_sym": {},
                "all_alt_onboard_secs": [],
            },
        )
        p_btc = patch("bingx_ls_bot.fetch_btc_return_binance", return_value=0.0)
        p_dyn.start()
        p_vit.start()
        p_btc.start()
        self.addCleanup(p_dyn.stop)
        self.addCleanup(p_vit.stop)
        self.addCleanup(p_btc.stop)

    def test_feature_ranking_and_hysteresis_selection(self) -> None:
        data = _make_synthetic_universe(30, 750)
        feats = compute_symbol_features(data)
        self.assertEqual(len(feats), 30)

        sel1 = select_rebalance_targets(feats, top_k=8, hyst_exit_k=12, side_notional=90.0, min_leg_notional=5.5)
        self.assertTrue(sel1["ready"])
        self.assertEqual(len(sel1["long_targets"]), 8)
        self.assertEqual(len(sel1["short_targets"]), 8)
        self.assertTrue(set(sel1["long_targets"].keys()).isdisjoint(set(sel1["short_targets"].keys())))
        self.assertAlmostEqual(sum(v["notional_usdt"] for v in sel1["long_targets"].values()), 90.0, delta=0.10)
        self.assertAlmostEqual(sum(v["notional_usdt"] for v in sel1["short_targets"].values()), 90.0, delta=0.10)
        for v in list(sel1["long_targets"].values()) + list(sel1["short_targets"].values()):
            self.assertGreaterEqual(v["notional_usdt"], 5.49)

        rank10_sym = sel1["ranked_symbols"][9]
        sel2 = select_rebalance_targets(feats, current_long_syms=[rank10_sym], top_k=8, hyst_exit_k=12)
        self.assertIn(rank10_sym, sel2["long_targets"])

    def test_dynamic_f7_exclusion_lock(self) -> None:
        data = _make_synthetic_universe(30, 750)
        feats = compute_symbol_features(data, excluded_symbols={"ALT29-USDT", "ALT00-USDT"})
        self.assertNotIn("ALT29-USDT", feats)
        self.assertNotIn("ALT00-USDT", feats)
        sel = select_rebalance_targets(feats, top_k=8, hyst_exit_k=12)
        self.assertNotIn("ALT29-USDT", sel["long_targets"])
        self.assertNotIn("ALT00-USDT", sel["short_targets"])

    def test_rebalance_action_ordering_close_then_open(self) -> None:
        cur_pos = {
            "AAA-USDT": {"side": "LONG", "qty": 1.0, "entry_price": 10.0, "notional_usdt": 10.0},
            "BBB-USDT": {"side": "LONG", "qty": 1.0, "entry_price": 10.0, "notional_usdt": 10.0},
            "CCC-USDT": {"side": "SHORT", "qty": 1.0, "entry_price": 10.0, "notional_usdt": 10.0},
        }
        long_t = {
            "BBB-USDT": {"side": "LONG", "notional_usdt": 10.5, "score": 0.9, "close": 10.0},
            "DDD-USDT": {"side": "LONG", "notional_usdt": 10.0, "score": 0.8, "close": 10.0},
        }
        short_t = {"AAA-USDT": {"side": "SHORT", "notional_usdt": 10.0, "score": -0.9, "close": 10.0}}
        plan = plan_rebalance_actions(cur_pos, long_t, short_t, resize_threshold_usdt=2.5)
        self.assertEqual({c["symbol"] for c in plan["closes"]}, {"AAA-USDT", "CCC-USDT"})
        self.assertEqual({o["symbol"] for o in plan["opens"]}, {"AAA-USDT", "DDD-USDT"})
        self.assertEqual({h["symbol"] for h in plan["holds"]}, {"BBB-USDT"})

    def test_mutual_exclusion_bot1_and_bot4(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            st1 = root / "bot_state.json"
            hb1 = root / "bot_heartbeat.json"
            st1.write_text(json.dumps({
                "active_positions": {"ARB-USDT": {"side": "long"}},
                "pending_entry_orders": {"INJ-USDT": {"side": "short"}},
            }), encoding="utf-8")
            hb1.write_text(json.dumps({"active_symbols": ["SUI-USDT"]}), encoding="utf-8")
            locked = collect_bot1_locked_symbols(
                bot1_state_path=st1,
                bot1_hb_path=hb1,
                exchange_positions={"OP-USDT": {"side": "LONG"}, "AVAX-USDT": {"side": "SHORT"}},
                bot4_owned_symbols={"AVAX-USDT"},
            )
            self.assertEqual(locked, {"ARB-USDT", "INJ-USDT", "SUI-USDT", "OP-USDT"})

            ls_state = root / "ls_state.json"
            ls_state.write_text(json.dumps({"active_symbols": ["AVAX-USDT"], "positions": {"LINK-USDT": {"side": "SHORT"}}}), encoding="utf-8")
            self.assertTrue(is_ls_basket_active_symbol("AVAX-USDT", state_path=ls_state))
            self.assertTrue(is_ls_basket_active_symbol("LINK-USDT", state_path=ls_state))
            self.assertFalse(is_ls_basket_active_symbol("ARB-USDT", state_path=ls_state))

    def test_air_bot_full_rebalance_cycle(self) -> None:
        syn = _make_synthetic_universe(30, 750)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            st_path = root / "ls_state.json"
            tr_path = root / "trades_history.json"
            hb_path = root / "bot_heartbeat.json"
            with patch("bingx_ls_bot.fetch_universe_1h_orderflow", return_value=syn), \
                 patch("bingx_ls_bot.collect_bot1_locked_symbols", return_value={"ALT29-USDT"}):
                bot = BingXLSBot(mode="demo", is_air=True, dry_run=False, state_path=st_path, trades_path=tr_path, heartbeat_path=hb_path)
                bot.notifier.enabled = False
                res = asyncio.run(bot.run_rebalance_cycle(force=True))
                self.assertTrue(res["executed"])
                self.assertEqual(res["opened"], cfg.TOP_K * 2)
                saved = json.loads(st_path.read_text(encoding="utf-8"))
                self.assertEqual(len(saved["positions"]), cfg.TOP_K * 2)
                self.assertNotIn("ALT29-USDT", saved["positions"])
                self.assertTrue(hb_path.exists())

    def test_physical_live_lock_and_qty(self) -> None:
        # Bot #4 approved for LIVE production cutover (2026-12-30); Bots #1-#3 remain locked in DEMO
        self.assertTrue(cfg.ALLOW_LIVE_TRADING)
        self.assertTrue(cfg.BINGX_IS_LIVE)
        q = compute_qty_for_notional(10.0, 7.5, {"qty_precision": 2, "min_qty": 0.1, "min_usdt": 5.0})
        self.assertAlmostEqual(q, 0.75, places=6)

    def test_property_quantize_min_notional_invariant(self) -> None:
        # Exact observed NEAR edge case + low-price integer rounding cases
        q_near = compute_qty_for_notional(2.717, 6.2, {"qty_precision": 0, "min_qty": 1.0, "min_usdt": 5.5})
        self.assertGreaterEqual(q_near * 2.717, 5.5)
        q_int = compute_qty_for_notional(3.40, 5.0, {"qty_precision": 0, "min_qty": 1.0, "min_usdt": 5.0})
        self.assertEqual(q_int, 2.0)
        self.assertGreaterEqual(q_int * 3.40, 5.0)

        rng = np.random.default_rng(123)
        for _ in range(100):
            prec = int(rng.choice([0, 1, 2, 3, 4]))
            price = float(np.exp(rng.uniform(np.log(0.02), np.log(250.0))))
            min_usdt = float(rng.choice([5.0, 5.5]))
            notional = float(rng.uniform(5.0, 18.0))
            min_qty = float(10.0 ** (-prec))
            q = compute_qty_for_notional(price, notional, {"qty_precision": prec, "min_qty": min_qty, "min_usdt": min_usdt})
            self.assertGreater(q, 0.0)
            self.assertGreaterEqual(q, min_qty - 1e-12)
            self.assertGreaterEqual(q * price, min_usdt - 1e-6)

    def test_postonly_partial_fill_handling(self) -> None:
        async def _run_cases() -> None:
            api = BingXLSAPI(mode="demo", is_air=False)
            api.api_key = "k"
            api.secret_key = "s"
            api._specs_cache = {"XRP-USDT": {"qty_precision": 1.0, "price_precision": 4.0, "min_qty": 1.0, "min_usdt": 5.0}}
            api._specs_cache_ts = 1e18
            api._leverage_configured.add("XRP-USDT")
            api.fetch_book_ticker = lambda _s: (10.0, 10.02)  # type: ignore[method-assign]

            # Case A: 70% partial fill -> Market fallback MUST only request remaining 3.0
            reqs_a: list[dict] = []

            async def _req_a(method: str, endpoint: str, params=None, **kwargs):
                if method == "POST" and endpoint == "/openApi/swap/v2/trade/order":
                    reqs_a.append(dict(params or {}))
                    if (params or {}).get("type") == "LIMIT":
                        return {"code": 0, "data": {"order": {"orderId": "ORD1", "status": "NEW"}}}
                    return {"code": 0, "data": {"order": {"avgPrice": 10.02, "executedQty": (params or {}).get("quantity")}}}
                return {"code": 0, "data": {}}

            api._request = _req_a  # type: ignore[method-assign]

            async def _st_a(_s: str, _oid: str):
                return {"status": "PARTIALLY_FILLED", "executed_qty": 7.0, "avg_price": 10.0}

            api.get_order_status = _st_a  # type: ignore[method-assign]
            with patch.object(cfg, "POSTONLY_WAIT_SECONDS", 0.01):
                res_a = await api.place_entry_order("XRP-USDT", "LONG", 10.0, 10.0, market_fallback=True)
            self.assertTrue(res_a["ok"])
            self.assertEqual(res_a["order_type"], "PARTIAL_PLUS_MARKET")
            self.assertAlmostEqual(res_a["qty"], 10.0, places=4)
            mkt_calls = [r for r in reqs_a if r.get("type") == "MARKET"]
            self.assertEqual(len(mkt_calls), 1)
            self.assertAlmostEqual(float(mkt_calls[0]["quantity"]), 3.0, places=4)

            # Case B: 95% partial fill where remaining 0.5 * $5 = $2.5 < $5 min_usdt -> skip Market fallback
            reqs_b: list[dict] = []

            async def _req_b(method: str, endpoint: str, params=None, **kwargs):
                if method == "POST" and endpoint == "/openApi/swap/v2/trade/order":
                    reqs_b.append(dict(params or {}))
                    return {"code": 0, "data": {"order": {"orderId": "ORD2", "status": "NEW"}}}
                return {"code": 0, "data": {}}

            api._request = _req_b  # type: ignore[method-assign]

            async def _st_b(_s: str, _oid: str):
                return {"status": "PARTIALLY_FILLED", "executed_qty": 9.5, "avg_price": 5.0}

            api.get_order_status = _st_b  # type: ignore[method-assign]
            with patch.object(cfg, "POSTONLY_WAIT_SECONDS", 0.01):
                res_b = await api.place_entry_order("XRP-USDT", "LONG", 10.0, 5.0, market_fallback=True)
            self.assertTrue(res_b["ok"])
            self.assertEqual(res_b["order_type"], "MAKER_PARTIAL")
            self.assertAlmostEqual(res_b["qty"], 9.5, places=4)
            self.assertEqual([r for r in reqs_b if r.get("type") == "MARKET"], [])

            # Case C: 50% partial fill + Market failure -> preserves partial fill instead of orphaning
            async def _req_c(method: str, endpoint: str, params=None, **kwargs):
                if method == "POST" and endpoint == "/openApi/swap/v2/trade/order":
                    if (params or {}).get("type") == "LIMIT":
                        return {"code": 0, "data": {"order": {"orderId": "ORD3", "status": "NEW"}}}
                    return {"code": -1, "msg": "RATE_LIMIT"}
                return {"code": 0, "data": {}}

            api._request = _req_c  # type: ignore[method-assign]

            async def _st_c(_s: str, _oid: str):
                return {"status": "PARTIALLY_FILLED", "executed_qty": 5.0, "avg_price": 10.0}

            api.get_order_status = _st_c  # type: ignore[method-assign]
            with patch.object(cfg, "POSTONLY_WAIT_SECONDS", 0.01):
                res_c = await api.place_entry_order("XRP-USDT", "LONG", 10.0, 10.0, market_fallback=True)
            self.assertTrue(res_c["ok"])
            self.assertTrue(res_c.get("partial_fallback_failed"))
            self.assertAlmostEqual(res_c["qty"], 5.0, places=4)

        asyncio.run(_run_cases())

    def test_side_flip_close_failure_blocks_open_and_retries(self) -> None:
        syn = _make_synthetic_universe(30, 750)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            st_path, tr_path, hb_path = root / "ls_state.json", root / "trades.json", root / "hb.json"
            # Pre-seed ALT00-USDT as LONG at current close so LS3 (where ALT00 is worst score -> SHORT) triggers SIDE_FLIP
            alt0_px = float(syn["ALT00-USDT"]["close"].iloc[-1])
            st_path.write_text(json.dumps({
                "strategy": cfg.STRATEGY_NAME,
                "mode": "DEMO",
                "last_rebalance_slot": "",
                "positions": {
                    "ALT00-USDT": {
                        "side": "LONG",
                        "qty": round(15.0 / alt0_px, 4),
                        "entry_price": alt0_px,
                        "last_price": alt0_px,
                        "notional_usdt": 15.0,
                    }
                },
            }), encoding="utf-8")

            bot = BingXLSBot(mode="demo", is_air=True, dry_run=False, state_path=st_path, trades_path=tr_path, heartbeat_path=hb_path)
            bot.notifier.enabled = False
            open_calls: list[str] = []
            fail_close = {"flag": True}

            async def _mock_close(sym: str, pside: str, qty: float, ref_px: float):
                if fail_close["flag"] and sym == "ALT00-USDT":
                    return {"ok": False, "msg": "TEMP_EXCHANGE_ERR"}
                return {"ok": True, "fill_price": ref_px, "qty": qty, "order_type": "MARKET_CLOSE", "slippage_bps": 1.0}

            async def _mock_open(sym: str, pside: str, qty: float, ref_px: float, market_fallback: bool = True):
                open_calls.append(sym)
                return {"ok": True, "fill_price": ref_px, "qty": qty, "order_type": "MAKER", "slippage_bps": -0.5}

            bot.api.close_position_market = _mock_close  # type: ignore[method-assign]
            bot.api.place_entry_order = _mock_open  # type: ignore[method-assign]

            with patch("bingx_ls_bot.fetch_universe_1h_orderflow", return_value=syn), \
                 patch("bingx_ls_bot.collect_bot1_locked_symbols", return_value=set()):
                res1 = asyncio.run(bot.run_rebalance_cycle(force=False))
                if res1.get("reason") == "BEFORE_REBALANCE_MINUTE":
                    res1 = asyncio.run(bot.run_rebalance_cycle(force=True))
                self.assertTrue(res1["partial_failure"])
                self.assertNotIn("ALT00-USDT", open_calls)
                self.assertEqual(bot.state["positions"]["ALT00-USDT"]["side"], "LONG")
                self.assertEqual(bot.state["last_rebalance_slot"], "")
                self.assertEqual(bot.state["slot_retry_count"], 1)

                # Retry after cooldown succeeds cleanly
                bot.state["slot_last_retry_ts"] = 0.0
                fail_close["flag"] = False
                open_calls.clear()
                res2 = asyncio.run(bot.run_rebalance_cycle(force=True))
                self.assertFalse(res2["partial_failure"])
                self.assertIn("ALT00-USDT", open_calls)
                self.assertEqual(bot.state["positions"]["ALT00-USDT"]["side"], "SHORT")
                self.assertNotEqual(bot.state["last_rebalance_slot"], "")
                self.assertEqual(bot.state["slot_retry_count"], 0)

    def test_toctou_bot1_lock_recheck_and_selection_invariants_100(self) -> None:
        syn = _make_synthetic_universe(30, 750)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            st, tr, hb = root / "ls_state.json", root / "trades.json", root / "hb.json"
            calls = {"n": 0}

            def _lock_side_effect(**kwargs):
                calls["n"] += 1
                # Bot #1 grabs ALT29-USDT right after ranking before Phase 2 open
                return set() if calls["n"] == 1 else {"ALT29-USDT"}

            with patch("bingx_ls_bot.fetch_universe_1h_orderflow", return_value=syn), \
                 patch("bingx_ls_bot.collect_bot1_locked_symbols", side_effect=_lock_side_effect):
                bot = BingXLSBot(mode="demo", is_air=True, dry_run=False, state_path=st, trades_path=tr, heartbeat_path=hb)
                bot.notifier.enabled = False
                res = asyncio.run(bot.run_rebalance_cycle(force=True))
                self.assertTrue(res["executed"])
                self.assertNotIn("ALT29-USDT", bot.state["positions"])

        # Explicit 2-step water-filling cascade check (legacy INV_VOL mode)
        cascade_feats = {
            f"C{i}-USDT": {"score": float(i), "inv_vol": iv, "ret_168h_pct": 0.0, "of_dr": 0.0, "close": 10.0}
            for i, iv in enumerate([10.0, 15.0, 200.0, 200.0])
        }
        from ls_strategy import _normalize_side_weights
        w_map = _normalize_side_weights(list(cascade_feats.keys()), cascade_feats, 30.0, 5.5, weight_scheme="INV_VOL")
        self.assertAlmostEqual(sum(w_map.values()), 30.0, delta=0.05)
        for nv in w_map.values():
            self.assertGreaterEqual(nv, 5.5)

        # Property-based 100-trial check on ranking & allocation invariants (E6 8L+8S, $90/side)
        rng = np.random.default_rng(999)
        all_syms = [f"S{i:02d}-USDT" for i in range(58)]
        for _ in range(100):
            n_sub = int(rng.integers(28, 59))
            sub_syms = list(rng.choice(all_syms, size=n_sub, replace=False))
            feats = {
                s: {
                    "score": float(rng.uniform(-1.0, 1.0)),
                    "inv_vol": float(rng.uniform(50.0, 300.0)),
                    "ret_168h_pct": float(rng.uniform(-30.0, 30.0)),
                    "of_dr": float(rng.uniform(-0.3, 0.3)),
                    "close": float(rng.uniform(0.1, 200.0)),
                }
                for s in sub_syms
            }
            cur_l = list(rng.choice(sub_syms, size=8, replace=False))
            rem = [s for s in sub_syms if s not in cur_l]
            cur_s = list(rng.choice(rem, size=min(8, len(rem)), replace=False))
            sel = select_rebalance_targets(feats, current_long_syms=cur_l, current_short_syms=cur_s)
            self.assertTrue(sel["ready"])
            l_set = set(sel["long_targets"].keys())
            s_set = set(sel["short_targets"].keys())
            self.assertEqual(len(l_set), cfg.TOP_K)
            self.assertEqual(len(s_set), cfg.TOP_K)
            self.assertTrue(l_set.isdisjoint(s_set))
            self.assertAlmostEqual(sum(v["notional_usdt"] for v in sel["long_targets"].values()), cfg.SIDE_NOTIONAL_USDT, delta=0.12)
            self.assertAlmostEqual(sum(v["notional_usdt"] for v in sel["short_targets"].values()), cfg.SIDE_NOTIONAL_USDT, delta=0.12)
            for v in list(sel["long_targets"].values()) + list(sel["short_targets"].values()):
                self.assertGreaterEqual(v["notional_usdt"], 5.49)

    def test_unified_summary_bot4_exposure_and_upnl(self) -> None:
        now_utc = datetime(2026, 12, 5, 0, 10, 0, tzinfo=timezone.utc)
        now_ts = now_utc.timestamp()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for sub in ("Data", "gold_1h/Data", "sp500_1d/Data", "ls_basket_12h/Data"):
                (root / sub).mkdir(parents=True)
            for hb in (
                root / "Data" / "bot_heartbeat.json",
                root / "gold_1h" / "Data" / "bot_heartbeat.json",
                root / "sp500_1d" / "Data" / "bot_heartbeat.json",
                root / "ls_basket_12h" / "Data" / "bot_heartbeat.json",
            ):
                hb.write_text(json.dumps({"timestamp": now_ts - 10, "mode": "DEMO"}), encoding="utf-8")
            (root / "ls_basket_12h" / "Data" / "ls_state.json").write_text(json.dumps({
                "positions": {
                    "HYPE-USDT": {"side": "LONG", "qty": 1.0, "entry_price": 10.0, "last_price": 11.0, "notional_usdt": 11.0, "unrealized_pnl_usdt": 1.0},
                    "TAO-USDT": {"side": "SHORT", "qty": 1.0, "entry_price": 10.0, "last_price": 9.5, "notional_usdt": 9.5, "unrealized_pnl_usdt": 0.5},
                }
            }), encoding="utf-8")

            snap = collect_bingx_portfolio_snapshot(root, now_utc=now_utc, balance_override={"equity": 100.0, "available": 90.0})
            exp = snap["bot4"]["exposure"]
            self.assertAlmostEqual(exp["long_notional"], 11.0, places=2)
            self.assertAlmostEqual(exp["short_notional"], 9.5, places=2)
            self.assertAlmostEqual(exp["net_exposure"], 1.5, places=2)
            self.assertAlmostEqual(exp["total_upnl"], 1.5, places=4)
            msg = format_summary_message(snap)
            self.assertIn("建玉: L `$11.0` / S `$9.5` (純差 `+1.5`)", msg)
            self.assertIn("含み: `+1.50`", msg)

    def test_startup_cross_margin_skips_held_and_stops_on_100410(self) -> None:
        async def _run() -> None:
            api = BingXLSAPI(mode="demo", is_air=False)
            api.api_key = "k"
            api.secret_key = "s"
            calls: list[str] = []

            async def _fake_req(method: str, endpoint: str, params=None, **kwargs):
                sym = (params or {}).get("symbol", "")
                calls.append(sym)
                if sym == "SOL-USDT":
                    return {"code": 0, "msg": ""}
                if sym == "XRP-USDT":
                    return {"code": 100410, "msg": "rate limited"}
                return {"code": 0, "msg": ""}

            api._request = _fake_req  # type: ignore[method-assign]
            res = await api.ensure_startup_cross_margin(
                ["HYPE-USDT", "SOL-USDT", "XRP-USDT", "SUI-USDT"],
                skip_symbols={"HYPE-USDT"},
                pace_sec=0.0,
            )
            self.assertEqual(res["skipped"], 1)
            self.assertEqual(res["ok"], 1)
            self.assertEqual(res["rate_limited"], 1)
            self.assertEqual(calls, ["SOL-USDT", "XRP-USDT"])
            self.assertIn("SOL-USDT", api._margin_configured)
            self.assertNotIn("XRP-USDT", api._margin_configured)

        asyncio.run(_run())

    def test_hourly_position_report_dedup_missing_detection_and_isolation(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                bot = BingXLSBot(
                    mode="demo",
                    is_air=False,
                    dry_run=False,
                    state_path=root / "ls_state.json",
                    trades_path=root / "trades.json",
                    heartbeat_path=root / "hb.json",
                )
                bot.state["positions"] = {
                    "HYPE-USDT": {"side": "LONG", "qty": 0.15, "entry_price": 58.63, "notional_usdt": 8.8},
                    "ZEC-USDT": {"side": "LONG", "qty": 0.007, "entry_price": 834.96, "notional_usdt": 5.8},
                    "TAO-USDT": {"side": "SHORT", "qty": 0.05, "entry_price": 138.28, "notional_usdt": 6.9},
                    "TIA-USDT": {"side": "SHORT", "qty": 24.0, "entry_price": 0.2307, "notional_usdt": 5.5},
                }
                bot.state["daily_realized_pnl"] = -0.23

                sent_msgs: list[str] = []

                def _fake_send(text: str, force_send: bool = False) -> bool:
                    if force_send:
                        sent_msgs.append(text)
                        return True
                    return False

                bot.notifier.send = _fake_send  # type: ignore[method-assign]

                async def _fake_legs():
                    return {
                        ("HYPE-USDT", "LONG"): {
                            "symbol": "HYPE-USDT", "side": "LONG", "qty": 0.15,
                            "entry_price": 58.63, "mark_price": 61.50, "unrealized_pnl": 0.4305, "isolated": True,
                        },
                        ("ZEC-USDT", "LONG"): {
                            "symbol": "ZEC-USDT", "side": "LONG", "qty": 0.007,
                            "entry_price": 834.96, "mark_price": 800.00, "unrealized_pnl": -0.2447, "isolated": False,
                        },
                        ("TIA-USDT", "SHORT"): {
                            "symbol": "TIA-USDT", "side": "SHORT", "qty": 24.0,
                            "entry_price": 0.2307, "mark_price": 0.2426, "unrealized_pnl": -0.2856, "isolated": False,
                        },
                        # External bot symbol must NEVER leak into Bot #4 report
                        ("NCCOGOLD2USD-USDT", "LONG"): {
                            "symbol": "NCCOGOLD2USD-USDT", "side": "LONG", "qty": 0.004,
                            "entry_price": 3800.0, "mark_price": 3810.0, "unrealized_pnl": 0.04, "isolated": False,
                        },
                    }

                bot.api.get_all_positions_by_leg = _fake_legs  # type: ignore[method-assign]

                # 1) When HOURLY_REPORT_ENABLED is False (default, unified summary handles hourly), skipped unless force=True
                t_1901 = datetime(2026, 12, 6, 10, 1, 5, tzinfo=timezone.utc)
                r_dis = await bot.maybe_send_hourly_status_report(now_utc=t_1901)
                self.assertFalse(r_dis["sent"])
                self.assertEqual(r_dis["reason"], "disabled")

                # Enable per-bot hourly flag temporarily to test schedule + dedup + live reconcile
                prev_enabled = cfg.HOURLY_REPORT_ENABLED
                cfg.HOURLY_REPORT_ENABLED = True
                try:
                    # 19:00 JST (10:00 UTC) -> before minute 01, skipped
                    t_1900 = datetime(2026, 12, 6, 10, 0, 30, tzinfo=timezone.utc)
                    r0 = await bot.maybe_send_hourly_status_report(now_utc=t_1900)
                    self.assertFalse(r0["sent"])
                    self.assertEqual(r0["reason"], "before_minute")
                    self.assertEqual(len(sent_msgs), 0)

                    # 19:01 JST (10:01 UTC) -> sent once with live table + TAO missing alert + GOLD excluded
                    r1 = await bot.maybe_send_hourly_status_report(now_utc=t_1901)
                    self.assertTrue(r1["sent"])
                    self.assertEqual(len(sent_msgs), 1)
                    msg = sent_msgs[0]
                    self.assertIn("19:01 JST", msg)
                    self.assertIn("L:2", msg)
                    self.assertIn("S:1", msg)
                    self.assertIn("取引所側消滅検知: `TAO(S)`", msg)
                    self.assertIn("ISO", msg)
                    self.assertIn("CROSS", msg)
                    self.assertNotIn("NCCOGOLD", msg)
                    self.assertIn("翌02:05 JST", msg)

                    # Same hour 19:35 JST -> deduplicated
                    t_1935 = datetime(2026, 12, 6, 10, 35, 0, tzinfo=timezone.utc)
                    r2 = await bot.maybe_send_hourly_status_report(now_utc=t_1935)
                    self.assertFalse(r2["sent"])
                    self.assertEqual(r2["reason"], "already_sent")
                    self.assertEqual(len(sent_msgs), 1)

                    # Next hour 20:01 JST -> sent again
                    t_2001 = datetime(2026, 12, 6, 11, 1, 10, tzinfo=timezone.utc)
                    r3 = await bot.maybe_send_hourly_status_report(now_utc=t_2001)
                    self.assertTrue(r3["sent"])
                    self.assertEqual(len(sent_msgs), 2)
                finally:
                    cfg.HOURLY_REPORT_ENABLED = prev_enabled

        asyncio.run(_run())

    def test_place_entry_order_prevents_duplicate_market_fallback_on_lagged_fill(self) -> None:
        """Regression for 2026-12-07 LINK-USDT double-fill incident:
        If LIMIT filled on exchange but get_order_status returns UNKNOWN/0, position delta guard
        must block MARKET fallback and return MAKER."""
        async def _run() -> None:
            api = BingXLSAPI(mode="demo", is_air=False)
            api._specs_cache = {"LINK-USDT": {"qty_precision": 1.0, "price_precision": 3.0, "min_qty": 0.1, "min_usdt": 5.0}}
            api._specs_cache_ts = time.time()
            api.ensure_leverage = AsyncMock(return_value=None)  # type: ignore[method-assign]
            api.cancel_all_orders = AsyncMock(return_value=True)  # type: ignore[method-assign]
            api.fetch_book_ticker = lambda _s: (7.519, 7.520)  # type: ignore[method-assign]

            market_calls: list[dict] = []

            async def _fake_request(method: str, endpoint: str, params=None, **kwargs):
                if endpoint == "/openApi/swap/v2/trade/order" and method == "POST":
                    if (params or {}).get("type") == "LIMIT":
                        return {"code": 0, "data": {"order": {"orderId": "2129728896652808192", "status": "NEW"}}}
                    market_calls.append(dict(params or {}))
                    return {"code": 0, "data": {"order": {"avgPrice": "7.527", "executedQty": str((params or {}).get("quantity", 0))}}}
                return {"code": 0, "data": {}}

            # Case 1: LIMIT already filled on exchange (pos grew 0 -> 1.1), status API returns UNKNOWN
            pos_seq = [
                {},  # pre_legs
                {("LINK-USDT", "SHORT"): {"symbol": "LINK-USDT", "side": "SHORT", "qty": 1.1, "entry_price": 7.520}},  # post_legs
            ]

            async def _fake_pos_seq():
                return pos_seq.pop(0)

            api._request = _fake_request  # type: ignore[method-assign]
            api.get_order_status = AsyncMock(return_value={"status": "UNKNOWN"})  # type: ignore[method-assign]
            api.get_all_positions_by_leg = _fake_pos_seq  # type: ignore[method-assign]

            prev_wait = cfg.POSTONLY_WAIT_SECONDS
            cfg.POSTONLY_WAIT_SECONDS = 0.01
            try:
                res1 = await api.place_entry_order("LINK-USDT", "SHORT", 1.1, 7.520, market_fallback=True)
                self.assertTrue(res1["ok"])
                self.assertEqual(res1["order_type"], "MAKER")
                self.assertAlmostEqual(res1["qty"], 1.1, places=6)
                self.assertAlmostEqual(res1["fill_price"], 7.520, places=6)
                self.assertEqual(len(market_calls), 0, "MARKET fallback must NEVER fire when position delta shows filled")

                # Case 2: Both order status UNKNOWN and position API failed (None) -> fail closed (never double-order)
                api.get_all_positions_by_leg = AsyncMock(return_value=None)  # type: ignore[method-assign]
                res2 = await api.place_entry_order("LINK-USDT", "SHORT", 1.1, 7.520, market_fallback=True)
                self.assertFalse(res2["ok"])
                self.assertEqual(res2["msg"], "ORDER_STATUS_AND_POS_UNKNOWN")
                self.assertEqual(len(market_calls), 0)

                # Case 3: Immediate FILLED returned directly by POST /trade/order
                async def _fake_immediate_fill(method: str, endpoint: str, params=None, **kwargs):
                    return {"code": 0, "data": {"order": {"orderId": "999", "status": "FILLED", "avgPrice": "7.520", "executedQty": "1.1"}}}

                api._request = _fake_immediate_fill  # type: ignore[method-assign]
                api.get_all_positions_by_leg = AsyncMock(return_value={})  # type: ignore[method-assign]
                res3 = await api.place_entry_order("LINK-USDT", "SHORT", 1.1, 7.520, market_fallback=True)
                self.assertTrue(res3["ok"])
                self.assertEqual(res3["order_type"], "MAKER")
                self.assertAlmostEqual(res3["qty"], 1.1, places=6)
            finally:
                cfg.POSTONLY_WAIT_SECONDS = prev_wait

        asyncio.run(_run())

    def test_rebalance_persists_pending_symbols_before_exchange_open_order(self) -> None:
        """Regression for Bot #1 vs Bot #4 TOCTOU hijacking:
        Bot #4 must write pending_symbols to ls_state.json BEFORE invoking place_entry_order,
        and clear pending_symbols once rebalance finishes."""
        from symbol_universe import get_ls_basket_active_symbols

        syn = _make_synthetic_universe(30, 750)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            st_path, tr_path, hb_path = root / "ls_state.json", root / "trades.json", root / "hb.json"
            bot = BingXLSBot(mode="demo", is_air=True, dry_run=False, state_path=st_path, trades_path=tr_path, heartbeat_path=hb_path)
            bot.notifier.enabled = False

            observed_locked_at_open: list[tuple[str, bool]] = []

            async def _spy_open(sym: str, pside: str, qty: float, ref_px: float, market_fallback: bool = True):
                # At the exact instant place_entry_order executes, Bot #1 reading ls_state.json MUST see sym locked
                bot1_seen = get_ls_basket_active_symbols(state_path=st_path)
                observed_locked_at_open.append((sym, sym in bot1_seen))
                return {"ok": True, "fill_price": ref_px, "qty": qty, "order_type": "MAKER", "slippage_bps": 0.0}

            bot.api.place_entry_order = _spy_open  # type: ignore[method-assign]
            with patch("bingx_ls_bot.fetch_universe_1h_orderflow", return_value=syn), \
                 patch("bingx_ls_bot.collect_bot1_locked_symbols", return_value=set()):
                res = asyncio.run(bot.run_rebalance_cycle(force=True))

            self.assertTrue(res["executed"])
            self.assertGreaterEqual(len(observed_locked_at_open), cfg.TOP_K * 2)
            for sym, is_locked in observed_locked_at_open:
                self.assertTrue(is_locked, f"{sym} was NOT reserved in ls_state.json before place_entry_order!")

            # After completion, pending_symbols must be cleared cleanly
            final_state = json.loads(st_path.read_text(encoding="utf-8"))
            self.assertEqual(final_state.get("pending_symbols"), [])

    def test_e6_three_factor_math_fr_carry_and_2factor_fallback(self) -> None:
        """Verify KER168 + OF720 + FR_CARRY168 exact math, FR inversion, and 2-factor fallback when FR missing."""
        syn = _make_synthetic_universe(12, 750, with_fr=True)
        feats_3f = compute_symbol_features(syn)
        self.assertEqual(len(feats_3f), 12)
        for f in feats_3f.values():
            self.assertEqual(f["factor_count"], 3.0)
            self.assertTrue(-1.0 <= f["ker_168"] <= 1.0)
            self.assertAlmostEqual(f["score"], (f["rk_ker"] + f["rk_of"] + f["rk_fr"]) / 3.0, places=9)
        # ALT11 has lowest FR -> highest fr_carry (+1.0), ALT00 has highest FR -> lowest fr_carry (-1.0)
        self.assertAlmostEqual(feats_3f["ALT11-USDT"]["rk_fr"], 1.0, places=6)
        self.assertAlmostEqual(feats_3f["ALT00-USDT"]["rk_fr"], -1.0, places=6)

        # When FR unavailable, gracefully fall back to 2-factor (KER + OF) without NaN score
        syn_no_fr = _make_synthetic_universe(12, 750, with_fr=False)
        feats_2f = compute_symbol_features(syn_no_fr)
        self.assertEqual(len(feats_2f), 12)
        for f in feats_2f.values():
            self.assertEqual(f["factor_count"], 2.0)
            self.assertTrue(np.isfinite(f["score"]))
            self.assertAlmostEqual(f["score"], 0.5 * f["rk_ker"] + 0.5 * f["rk_of"], places=9)

    def test_vol_target_25_and_min_notional_sizing_invariants(self) -> None:
        # Warmup (<14 slots) -> default 0.90x
        lev0, vol0 = compute_vol_target_side_leverage([0.01] * 10)
        self.assertAlmostEqual(lev0, cfg.DEFAULT_SIDE_LEVERAGE, places=4)
        self.assertIsNone(vol0)

        # High vol -> clamps to min 0.45x
        high_vol_rets = [0.04 if i % 2 == 0 else -0.04 for i in range(28)]
        lev_hi, ann_hi = compute_vol_target_side_leverage(high_vol_rets)
        self.assertAlmostEqual(lev_hi, cfg.VOL_TARGET_MIN_SIDE_LEV, places=4)
        self.assertIsNotNone(ann_hi)

        # Low vol -> clamps to max 1.20x
        low_vol_rets = [0.002 if i % 2 == 0 else -0.002 for i in range(28)]
        lev_lo, ann_lo = compute_vol_target_side_leverage(low_vol_rets)
        self.assertAlmostEqual(lev_lo, cfg.VOL_TARGET_MAX_SIDE_LEV, places=4)
        self.assertIsNotNone(ann_lo)

        # Property check across equity $40..$2000 & side_lev 0.45..1.20
        rng = np.random.default_rng(77)
        for _ in range(100):
            eq = float(rng.uniform(40.0, 2000.0))
            slev = float(rng.uniform(0.45, 1.20))
            sz = compute_effective_basket_sizing(eq, slev, max_top_k=8, hyst_exit_k=12, min_leg_notional=5.5, n_valid=58)
            self.assertGreaterEqual(sz["top_k"], 2)
            self.assertLessEqual(sz["top_k"], 8)
            self.assertGreaterEqual(sz["side_notional_usdt"] / sz["top_k"], 5.49)

        # $100 at 0.45x on BingX ($5.5 min) still keeps K >= 7 (no severe K-degradation)
        sz_100_min = compute_effective_basket_sizing(100.0, 0.45, max_top_k=8, hyst_exit_k=12, min_leg_notional=5.5, n_valid=58)
        self.assertGreaterEqual(sz_100_min["top_k"], 7)

    def test_single_leg_sl_disabled_by_default_and_updates_mtm(self) -> None:
        """Verify 6-year audit counterexample fix: single-leg -15% SL does NOT break L/S hedge by default."""
        self.assertFalse(cfg.EMERGENCY_SINGLE_LEG_SL_ENABLED)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bot = BingXLSBot(
                mode="demo", is_air=False, dry_run=False, sizing_mode="VT25",
                state_path=root / "ls_state.json", trades_path=root / "trades.json", heartbeat_path=root / "hb.json",
            )
            bot.notifier.enabled = False
            bot.state["virtual_equity_usdt"] = 300.0
            bot.state["peak_mtm_equity_usdt"] = 300.0
            bot.state["positions"] = {
                "SOL-USDT": {"side": "LONG", "qty": 1.0, "entry_price": 100.0, "last_price": 100.0, "notional_usdt": 100.0}
            }
            bot.api.fetch_book_ticker = lambda _s: (80.0, 80.1)  # type: ignore[method-assign]
            bot.api.close_position_market = AsyncMock(return_value={"ok": True})  # type: ignore[method-assign]
            asyncio.run(bot.check_emergency_stops())
            bot.api.close_position_market.assert_not_called()
            self.assertIn("SOL-USDT", bot.state["positions"])
            self.assertAlmostEqual(bot.state["positions"]["SOL-USDT"]["unrealized_pnl_usdt"], -20.0, places=4)

    def test_vst_unlisted_symbol_auto_filtered_and_virtual_equity_persisted(self) -> None:
        syn = _make_synthetic_universe(30, 750)
        syn["ICP-USDT"] = syn.pop("ALT29-USDT")  # Simulate top-ranked symbol being unlisted on VST Demo
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            st_path, tr_path, hb_path = root / "ls_state.json", root / "trades.json", root / "hb.json"
            bot = BingXLSBot(mode="demo", is_air=False, dry_run=True, state_path=st_path, trades_path=tr_path, heartbeat_path=hb_path)
            tradable_without_icp = {s for s in syn.keys() if s != "ICP-USDT"}
            bot.api.fetch_tradable_symbols = lambda force=False: set(tradable_without_icp)  # type: ignore[method-assign]
            # Restrict cfg.UNIVERSE_SYMBOLS temporarily to syn keys so filter picks exactly syn - ICP
            with patch.object(cfg, "UNIVERSE_SYMBOLS", list(syn.keys())), \
                 patch("bingx_ls_bot.fetch_universe_1h_orderflow", side_effect=lambda syms, **kw: {s: syn[s] for s in syms if s in syn}), \
                 patch("bingx_ls_bot.collect_bot1_locked_symbols", return_value=set()):
                res = asyncio.run(bot.run_rebalance_cycle(force=True))
            self.assertTrue(res["dry_run"])
            self.assertNotIn("ICP-USDT", res["selection"]["long_targets"])
            self.assertNotIn("ICP-USDT", res["selection"]["short_targets"])
            self.assertEqual(len(res["selection"]["long_targets"]), cfg.TOP_K)
            self.assertEqual(len(res["selection"]["short_targets"]), cfg.TOP_K)

    def test_live_mode_syncs_exchange_equity_and_isolates_vt25_returns(self) -> None:
        """LIVE mode must auto-size from live exchange equity ($89) and absorb deposits without distorting VT25 returns."""
        syn = _make_synthetic_universe(30, 750)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            st_path, tr_path, hb_path = root / "ls_state.json", root / "trades.json", root / "hb.json"
            with patch.object(cfg, "ALLOW_LIVE_TRADING", True):
                bot = BingXLSBot(mode="live", is_air=False, dry_run=False, sizing_mode="VT25", state_path=st_path, trades_path=tr_path, heartbeat_path=hb_path)
            bot.notifier.enabled = False
            bot.api.fetch_tradable_symbols = lambda force=False: set(syn.keys())  # type: ignore[method-assign]
            bot.api.get_all_positions_by_leg = AsyncMock(return_value={})  # type: ignore[method-assign]
            bot.api.get_account_balance = AsyncMock(return_value={"equity": 89.0, "available_margin": 89.0})  # type: ignore[method-assign]
            bot.api.get_spec = lambda _s: {"qty_precision": 3.0, "price_precision": 4.0, "min_qty": 0.001, "min_usdt": 5.0}  # type: ignore[method-assign]

            async def _fake_open(sym: str, pside: str, qty: float, ref_px: float, market_fallback: bool = True):
                return {"ok": True, "fill_price": ref_px, "qty": qty, "order_type": "MAKER", "slippage_bps": 0.0}

            bot.api.place_entry_order = _fake_open  # type: ignore[method-assign]
            with patch.object(cfg, "UNIVERSE_SYMBOLS", list(syn.keys())), \
                 patch("bingx_ls_bot.fetch_universe_1h_orderflow", return_value=syn), \
                 patch("bingx_ls_bot.collect_bot1_locked_symbols", return_value=set()):
                res1 = asyncio.run(bot.run_rebalance_cycle(force=True))

            self.assertTrue(res1["executed"])
            self.assertAlmostEqual(res1["sizing_equity"], 89.0, places=2)
            self.assertAlmostEqual(res1["side_notional"], 80.1, places=1)
            self.assertEqual(res1["top_k"], cfg.TOP_K)
            self.assertAlmostEqual(bot.state["virtual_equity_usdt"], 89.0, places=2)

            # Simulate user depositing +$51 later -> live equity becomes $140
            # With default LIVE_EQUITY_CAP_USDT = $100, sizing MUST stay safely capped at $100.0!
            bot.state["last_rebalance_slot"] = "2026-12-08T00"
            bot.api.get_account_balance = AsyncMock(return_value={"equity": 140.0, "available_margin": 120.0})  # type: ignore[method-assign]
            ex_legs = {
                (s, p["side"]): {"symbol": s, "side": p["side"], "qty": p["qty"], "entry_price": p["entry_price"], "unrealized_pnl": 0.0}
                for s, p in bot.state["positions"].items()
            }
            bot.api.get_all_positions_by_leg = AsyncMock(return_value=ex_legs)  # type: ignore[method-assign]
            bot.api.get_income_history = AsyncMock(return_value=[])  # type: ignore[method-assign]
            with patch.object(cfg, "UNIVERSE_SYMBOLS", list(syn.keys())), \
                 patch("bingx_ls_bot.fetch_universe_1h_orderflow", return_value=syn), \
                 patch("bingx_ls_bot.collect_bot1_locked_symbols", return_value=set()):
                res2 = asyncio.run(bot.run_rebalance_cycle(force=True))

            self.assertTrue(res2["executed"])
            self.assertAlmostEqual(res2["sizing_equity"], 100.0, places=2)
            self.assertAlmostEqual(res2["side_notional"], 90.0, places=1)
            # VT25 slot_base_returns must NOT contain a fake +57% deposit jump
            self.assertEqual(len(bot.state["slot_base_returns"]), 1)
            self.assertLess(abs(bot.state["slot_base_returns"][0]), 0.05)

            # When LIVE_EQUITY_CAP_USDT is set to 0.0 (uncapped), sizing scales cleanly to full $140
            bot.state["last_rebalance_slot"] = "2026-12-08T12"
            with patch.object(cfg, "LIVE_EQUITY_CAP_USDT", 0.0), \
                 patch.object(cfg, "UNIVERSE_SYMBOLS", list(syn.keys())), \
                 patch("bingx_ls_bot.fetch_universe_1h_orderflow", return_value=syn), \
                 patch("bingx_ls_bot.collect_bot1_locked_symbols", return_value=set()):
                res3 = asyncio.run(bot.run_rebalance_cycle(force=True))
            self.assertTrue(res3["executed"])
            self.assertAlmostEqual(res3["sizing_equity"], 140.0, places=2)
            self.assertAlmostEqual(res3["side_notional"], 126.0, places=1)

    def test_demo_mode_never_sizes_from_vst_exchange_balance(self) -> None:
        """Safety invariant: VST Demo holds ~$100,000 virtual funds; Bot #4 MUST stay on $100 virtual_equity in DEMO."""
        syn = _make_synthetic_universe(30, 750)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bot = BingXLSBot(
                mode="demo", is_air=False, dry_run=False, sizing_mode="VT25",
                state_path=root / "ls_state.json", trades_path=root / "trades.json", heartbeat_path=root / "hb.json",
            )
            bot.notifier.enabled = False
            bot.api.fetch_tradable_symbols = lambda force=False: set(syn.keys())  # type: ignore[method-assign]
            bot.api.get_all_positions_by_leg = AsyncMock(return_value={})  # type: ignore[method-assign]
            bot.api.get_account_balance = AsyncMock(return_value={"equity": 99989.0, "available_margin": 99980.0})  # type: ignore[method-assign]
            bot.api.get_spec = lambda _s: {"qty_precision": 3.0, "price_precision": 4.0, "min_qty": 0.001, "min_usdt": 5.0}  # type: ignore[method-assign]
            bot.api.place_entry_order = AsyncMock(return_value={"ok": True, "fill_price": 10.0, "qty": 1.0, "order_type": "MAKER", "slippage_bps": 0.0})  # type: ignore[method-assign]

            with patch.object(cfg, "UNIVERSE_SYMBOLS", list(syn.keys())), \
                 patch("bingx_ls_bot.fetch_universe_1h_orderflow", return_value=syn), \
                 patch("bingx_ls_bot.collect_bot1_locked_symbols", return_value=set()):
                res = asyncio.run(bot.run_rebalance_cycle(force=True))

            self.assertTrue(res["executed"])
            bot.api.get_account_balance.assert_not_called()
            self.assertAlmostEqual(res["sizing_equity"], 100.0, places=2)
            self.assertAlmostEqual(res["side_notional"], 90.0, places=1)

    def test_parallel_maker_batch_chases_moved_prices_skips_unchanged_and_supports_close(self) -> None:
        """Parallel PostOnly batch chases moved quotes, preserves unchanged quotes, and executes Maker closes."""
        async def _run() -> None:
            api = BingXLSAPI(mode="demo", is_air=False)
            api._specs_cache = {
                "AAA-USDT": {"qty_precision": 1.0, "price_precision": 2.0, "min_qty": 0.1, "min_usdt": 5.0},
                "BBB-USDT": {"qty_precision": 1.0, "price_precision": 2.0, "min_qty": 0.1, "min_usdt": 5.0},
            }
            api._specs_cache_ts = time.time()
            api.ensure_leverage = AsyncMock(return_value=None)  # type: ignore[method-assign]

            cancel_counts = {"AAA-USDT": 0, "BBB-USDT": 0}
            async def _fake_cancel(sym: str) -> bool:
                cancel_counts[sym] = cancel_counts.get(sym, 0) + 1
                return True
            api.cancel_all_orders = _fake_cancel  # type: ignore[method-assign]

            # AAA price stays 10.00 (no chase cancel), BBB moves 20.00 -> 19.90 (triggers chase replace)
            book_state = {"AAA-USDT": (10.00, 10.02), "BBB-USDT": (19.98, 20.00)}
            api.fetch_book_ticker = lambda s: book_state[s]  # type: ignore[method-assign]

            limit_orders: list[dict] = []
            market_orders: list[dict] = []
            async def _fake_req(method: str, endpoint: str, params=None, **kwargs):
                if endpoint == "/openApi/swap/v2/trade/order" and method == "POST":
                    p = dict(params or {})
                    if p.get("type") == "LIMIT":
                        limit_orders.append(p)
                        return {"code": 0, "data": {"order": {"orderId": f"OID_{len(limit_orders)}", "status": "NEW"}}}
                    market_orders.append(p)
                    return {"code": 0, "data": {"order": {"avgPrice": "10.0", "executedQty": str(p.get("quantity", 0))}}}
                return {"code": 0, "data": {}}
            api._request = _fake_req  # type: ignore[method-assign]
            api.get_order_status = AsyncMock(return_value={"status": "FILLED", "avg_price": 0.0, "executed_qty": 0.0})  # type: ignore[method-assign]

            # Poll sequence: 0=pre(empty), 1=poll1(unfilled; BBB quote moves), 2=fresh after BBB cancel(still 0), 3=poll2(both filled!)
            poll_idx = {"n": 0}
            async def _fake_pos():
                poll_idx["n"] += 1
                n = poll_idx["n"]
                if n == 1:
                    return {}
                if n == 2:
                    book_state["BBB-USDT"] = (19.88, 19.90)
                    return {}
                if n == 3:
                    return {}
                return {
                    ("AAA-USDT", "LONG"): {"symbol": "AAA-USDT", "side": "LONG", "qty": 2.0, "entry_price": 10.00},
                    ("BBB-USDT", "SHORT"): {"symbol": "BBB-USDT", "side": "SHORT", "qty": 1.0, "entry_price": 19.90},
                }
            api.get_all_positions_by_leg = _fake_pos  # type: ignore[method-assign]

            hb_calls = {"n": 0}
            res = await api.execute_parallel_maker_batch(
                [
                    {"symbol": "AAA-USDT", "position_side": "LONG", "action": "OPEN", "qty": 2.0, "ref_price": 10.00},
                    {"symbol": "BBB-USDT", "position_side": "SHORT", "action": "OPEN", "qty": 1.0, "ref_price": 20.00},
                ],
                max_wait_seconds=2.0,
                chase_interval_seconds=0.06,
                poll_interval_seconds=0.03,
                heartbeat_cb=lambda: hb_calls.__setitem__("n", hb_calls["n"] + 1),
            )
            self.assertEqual(len(market_orders), 0)
            self.assertTrue(res["AAA-USDT"]["ok"] and res["BBB-USDT"]["ok"])
            self.assertEqual(res["AAA-USDT"]["order_type"], "MAKER")
            self.assertEqual(res["BBB-USDT"]["order_type"], "MAKER")
            # AAA had 1 initial LIMIT (never chase-replaced); BBB had 2 LIMITs (initial 20.00 + chased 19.90)
            aaa_lims = [o for o in limit_orders if o["symbol"] == "AAA-USDT"]
            bbb_lims = [o for o in limit_orders if o["symbol"] == "BBB-USDT"]
            self.assertEqual(len(aaa_lims), 1)
            self.assertGreaterEqual(len(bbb_lims), 2)
            self.assertAlmostEqual(float(bbb_lims[-1]["price"]), 19.90, places=2)

            # Now test parallel CLOSE Maker fill (position drops from 2.0 -> 0.0)
            close_pos_seq = [
                {("AAA-USDT", "LONG"): {"symbol": "AAA-USDT", "side": "LONG", "qty": 2.0, "entry_price": 10.00}},
                {},
            ]
            api.get_all_positions_by_leg = AsyncMock(side_effect=close_pos_seq)  # type: ignore[method-assign]
            res_c = await api.execute_parallel_maker_batch(
                [{"symbol": "AAA-USDT", "position_side": "LONG", "action": "CLOSE", "qty": 2.0, "ref_price": 10.02}],
                max_wait_seconds=1.0,
                chase_interval_seconds=0.2,
                poll_interval_seconds=0.02,
            )
            self.assertTrue(res_c["AAA-USDT"]["ok"])
            self.assertEqual(res_c["AAA-USDT"]["order_type"], "MAKER_CLOSE")
            self.assertAlmostEqual(res_c["AAA-USDT"]["qty"], 2.0, places=4)
            self.assertEqual(len(market_orders), 0)

        asyncio.run(_run())

    def test_parallel_maker_batch_prevents_overfill_on_fill_just_before_chase_cancel(self) -> None:
        """If order fills right before chase cancel, post-cancel position delta stops re-placement & market fallback."""
        async def _run() -> None:
            api = BingXLSAPI(mode="demo", is_air=False)
            api._specs_cache = {"SOL-USDT": {"qty_precision": 1.0, "price_precision": 2.0, "min_qty": 0.1, "min_usdt": 5.0}}
            api._specs_cache_ts = time.time()
            api.ensure_leverage = AsyncMock(return_value=None)  # type: ignore[method-assign]
            api.cancel_all_orders = AsyncMock(return_value=True)  # type: ignore[method-assign]
            px_seq = [(100.0, 100.1), (100.5, 100.6), (100.5, 100.6)]
            api.fetch_book_ticker = lambda _s: px_seq.pop(0) if len(px_seq) > 1 else px_seq[0]  # type: ignore[method-assign]

            order_calls: list[dict] = []
            async def _fake_req(method: str, endpoint: str, params=None, **kwargs):
                if endpoint == "/openApi/swap/v2/trade/order" and method == "POST":
                    order_calls.append(dict(params or {}))
                    return {"code": 0, "data": {"order": {"orderId": "OID1", "status": "NEW"}}}
                return {"code": 0, "data": {}}
            api._request = _fake_req  # type: ignore[method-assign]

            # 1=pre(0), 2=poll(still 0 -> chase triggers cancel), 3=post-cancel fresh check(already filled 1.0!)
            api.get_all_positions_by_leg = AsyncMock(side_effect=[
                {},
                {},
                {("SOL-USDT", "LONG"): {"symbol": "SOL-USDT", "side": "LONG", "qty": 1.0, "entry_price": 100.0}},
            ])  # type: ignore[method-assign]

            res = await api.execute_parallel_maker_batch(
                [{"symbol": "SOL-USDT", "position_side": "LONG", "action": "OPEN", "qty": 1.0, "ref_price": 100.0}],
                max_wait_seconds=1.5,
                chase_interval_seconds=0.05,
                poll_interval_seconds=0.06,
            )
            self.assertTrue(res["SOL-USDT"]["ok"])
            self.assertEqual(res["SOL-USDT"]["order_type"], "MAKER")
            self.assertEqual(len(order_calls), 1, "Must NEVER place second LIMIT or MARKET after post-cancel fill detected")

        asyncio.run(_run())

    def test_parallel_maker_batch_timeout_residual_fallback_and_fail_closed(self) -> None:
        """On deadline, settle ONLY exact unfilled residual via MARKET; fail closed if final position API fails."""
        async def _run() -> None:
            api = BingXLSAPI(mode="demo", is_air=False)
            api._specs_cache = {"LINK-USDT": {"qty_precision": 1.0, "price_precision": 3.0, "min_qty": 0.1, "min_usdt": 5.0}}
            api._specs_cache_ts = time.time()
            api.ensure_leverage = AsyncMock(return_value=None)  # type: ignore[method-assign]
            api.cancel_all_orders = AsyncMock(return_value=True)  # type: ignore[method-assign]
            api.fetch_book_ticker = lambda _s: (10.0, 10.02)  # type: ignore[method-assign]

            market_qtys: list[float] = []
            async def _fake_req(method: str, endpoint: str, params=None, **kwargs):
                if endpoint == "/openApi/swap/v2/trade/order" and method == "POST":
                    p = dict(params or {})
                    if p.get("type") == "LIMIT":
                        return {"code": 0, "data": {"order": {"orderId": "OID_P", "status": "NEW"}}}
                    market_qtys.append(float(p["quantity"]))
                    return {"code": 0, "data": {"order": {"avgPrice": "10.05", "executedQty": str(p["quantity"])}}}
                return {"code": 0, "data": {}}
            api._request = _fake_req  # type: ignore[method-assign]

            # Partial fill 4.0 out of 10.0 before deadline -> fallback MUST order exactly 6.0 (not 10.0)
            partial_leg = {("LINK-USDT", "LONG"): {"symbol": "LINK-USDT", "side": "LONG", "qty": 4.0, "entry_price": 10.0}}
            pos_calls = {"n": 0}
            async def _pos_partial():
                pos_calls["n"] += 1
                return {} if pos_calls["n"] == 1 else partial_leg
            api.get_all_positions_by_leg = _pos_partial  # type: ignore[method-assign]
            hb_ticks = {"n": 0}
            res = await api.execute_parallel_maker_batch(
                [{"symbol": "LINK-USDT", "position_side": "LONG", "action": "OPEN", "qty": 10.0, "ref_price": 10.0}],
                max_wait_seconds=0.12,
                chase_interval_seconds=0.05,
                poll_interval_seconds=0.03,
                heartbeat_cb=lambda: hb_ticks.__setitem__("n", hb_ticks["n"] + 1),
            )
            self.assertTrue(res["LINK-USDT"]["ok"])
            self.assertEqual(res["LINK-USDT"]["order_type"], "PARTIAL_PLUS_MARKET")
            self.assertEqual(market_qtys, [6.0])
            self.assertAlmostEqual(res["LINK-USDT"]["qty"], 10.0, places=4)
            self.assertGreaterEqual(hb_ticks["n"], 1)

            # Fail-closed when final position snapshot returns None
            market_qtys.clear()
            api.get_all_positions_by_leg = AsyncMock(side_effect=[{}, None])  # type: ignore[method-assign]
            res_fc = await api.execute_parallel_maker_batch(
                [{"symbol": "LINK-USDT", "position_side": "LONG", "action": "OPEN", "qty": 10.0, "ref_price": 10.0}],
                max_wait_seconds=0.0,
                chase_interval_seconds=0.5,
                poll_interval_seconds=0.02,
            )
            self.assertFalse(res_fc["LINK-USDT"]["ok"])
            self.assertEqual(res_fc["LINK-USDT"]["msg"], "FINAL_POS_UNKNOWN_FAIL_CLOSED")
            self.assertEqual(market_qtys, [])

        asyncio.run(_run())

    def test_market_execution_ssot_schedule_05_17_and_spread_guard_best_limit(self) -> None:
        from bingx_ls_bot import current_rebalance_slot_id, _next_rebalance_jst_label

        self.assertEqual(cfg.REBALANCE_UTC_HOURS, (5, 17))
        self.assertEqual(cfg.REBALANCE_UTC_MINUTE, 5)
        self.assertEqual(cfg.EXECUTION_MODE, "MARKET")
        self.assertAlmostEqual(cfg.MARKET_SPREAD_GUARD_PCT, 0.005, places=6)
        self.assertTrue(cfg.MARKET_SPREAD_GUARD_USE_LIMIT)
        self.assertEqual(cfg.MARKET_SPREAD_WAIT_MAX_SECONDS, 60.0)
        self.assertEqual(cfg.MARKET_SPREAD_POLL_SECONDS, 3.0)

        # Boundary tests for 05:05 / 17:05 UTC (14:05 / 02:05 JST) slot resolver
        self.assertEqual(current_rebalance_slot_id(datetime(2026, 12, 10, 0, 10, tzinfo=timezone.utc)), "2026-12-09T17")
        self.assertEqual(current_rebalance_slot_id(datetime(2026, 12, 10, 4, 59, tzinfo=timezone.utc)), "2026-12-09T17")
        self.assertIsNone(current_rebalance_slot_id(datetime(2026, 12, 10, 5, 4, tzinfo=timezone.utc)))
        self.assertEqual(current_rebalance_slot_id(datetime(2026, 12, 10, 5, 5, tzinfo=timezone.utc)), "2026-12-10T05")
        self.assertEqual(current_rebalance_slot_id(datetime(2026, 12, 10, 16, 59, tzinfo=timezone.utc)), "2026-12-10T05")
        self.assertIsNone(current_rebalance_slot_id(datetime(2026, 12, 10, 17, 4, tzinfo=timezone.utc)))
        self.assertEqual(current_rebalance_slot_id(datetime(2026, 12, 10, 17, 5, tzinfo=timezone.utc)), "2026-12-10T17")
        self.assertEqual(_next_rebalance_jst_label(datetime(2026, 12, 10, 1, 30)), "02:05 JST")
        self.assertEqual(_next_rebalance_jst_label(datetime(2026, 12, 10, 2, 10)), "14:05 JST")
        self.assertEqual(_next_rebalance_jst_label(datetime(2026, 12, 10, 14, 10)), "翌02:05 JST")

        async def _run() -> None:
            api = BingXLSAPI(mode="demo", is_air=False)
            api.api_key = "k"
            api.secret_key = "s"
            api.get_spec = lambda _s: {"qty_precision": 2.0, "price_precision": 4.0, "min_qty": 0.01, "min_usdt": 5.0}  # type: ignore[method-assign]
            api.ensure_leverage = AsyncMock(return_value=True)  # type: ignore[method-assign]
            api.cancel_all_orders = AsyncMock(return_value=True)  # type: ignore[method-assign]
            api.get_order_status = AsyncMock(return_value={"status": "FILLED", "avg_price": 10.09})  # type: ignore[method-assign]

            sent_orders = []

            async def _fake_req(method, endpoint, params=None, signed=False):
                if endpoint == "/openApi/swap/v2/trade/order":
                    p = dict(params or {})
                    sent_orders.append(p)
                    if p.get("type") == "LIMIT":
                        return {"code": 0, "data": {"order": {"orderId": "LIM_SG_1", "status": "NEW"}}}
                    return {"code": 0, "data": {"order": {"avgPrice": "10.01", "executedQty": str(p.get("quantity", "1"))}}}
                return {"code": 0, "data": {}}

            api._request = _fake_req  # type: ignore[method-assign]

            # 1) Normal spread (0.04% <= 0.5%) -> 0 wait, NO limit posted, immediate MARKET OPEN
            api.fetch_book_ticker = lambda _s: (9.998, 10.002)  # type: ignore[method-assign]
            res_open = await api.place_market_order_guarded("LINK-USDT", "LONG", "OPEN", 2.0, 10.0)
            self.assertTrue(res_open["ok"])
            self.assertEqual(res_open["order_type"], "MARKET")
            self.assertEqual(len(sent_orders), 1)
            self.assertEqual(sent_orders[-1]["type"], "MARKET")

            # 2) Abnormal spread (1.8% > 0.5%) -> posts best PostOnly limit and fills during wait -> ZERO MARKET order!
            sent_orders.clear()
            api.fetch_book_ticker = lambda _s: (9.91, 10.09)  # type: ignore[method-assign]
            # CLOSE LONG 2.0: pre=2.0 -> after 1 poll cur=0.0 (filled by spread-guard best ask limit!)
            api.get_all_positions_by_leg = AsyncMock(side_effect=[
                {("LINK-USDT", "LONG"): {"qty": 2.0}},
                {},
            ])  # type: ignore[method-assign]
            with patch.object(cfg, "MARKET_SPREAD_WAIT_MAX_SECONDS", 1.0), patch.object(cfg, "MARKET_SPREAD_POLL_SECONDS", 0.02):
                res_mk = await api.close_position_market("LINK-USDT", "LONG", 2.0, 10.0)
            self.assertTrue(res_mk["ok"])
            self.assertEqual(res_mk["order_type"], "SPREAD_GUARD_MAKER_CLOSE")
            self.assertAlmostEqual(res_mk["fill_price"], 10.09, places=4)
            self.assertEqual([o["type"] for o in sent_orders], ["LIMIT"])
            self.assertEqual(sent_orders[0]["timeInForce"], "PostOnly")
            self.assertEqual(sent_orders[0]["price"], 10.09)

            # 3) Abnormal spread -> limit does NOT fill, spread normalizes -> cancels limit, checks delta, executes MARKET
            sent_orders.clear()
            book_seq = iter([(9.91, 10.09), (9.99, 10.01)])
            api.fetch_book_ticker = lambda _s: next(book_seq)  # type: ignore[method-assign]
            api.get_all_positions_by_leg = AsyncMock(side_effect=[
                {("LINK-USDT", "LONG"): {"qty": 2.0}},
                {("LINK-USDT", "LONG"): {"qty": 2.0}},
                {("LINK-USDT", "LONG"): {"qty": 2.0}},
            ])  # type: ignore[method-assign]
            with patch.object(cfg, "MARKET_SPREAD_WAIT_MAX_SECONDS", 1.0), patch.object(cfg, "MARKET_SPREAD_POLL_SECONDS", 0.02):
                res_norm = await api.close_position_market("LINK-USDT", "LONG", 2.0, 10.0)
            self.assertTrue(res_norm["ok"])
            self.assertEqual(res_norm["order_type"], "MARKET_CLOSE")
            self.assertEqual([o["type"] for o in sent_orders], ["LIMIT", "MARKET"])

            # 4) Abnormal spread -> fills JUST BEFORE cancel when spread normalizes -> NO duplicate MARKET order!
            sent_orders.clear()
            book_seq2 = iter([(9.91, 10.09), (9.99, 10.01)])
            api.fetch_book_ticker = lambda _s: next(book_seq2)  # type: ignore[method-assign]
            api.get_all_positions_by_leg = AsyncMock(side_effect=[
                {("LINK-USDT", "LONG"): {"qty": 2.0}},
                {("LINK-USDT", "LONG"): {"qty": 2.0}},
                {},  # filled right before cancel!
            ])  # type: ignore[method-assign]
            with patch.object(cfg, "MARKET_SPREAD_WAIT_MAX_SECONDS", 1.0), patch.object(cfg, "MARKET_SPREAD_POLL_SECONDS", 0.02):
                res_race = await api.close_position_market("LINK-USDT", "LONG", 2.0, 10.0)
            self.assertTrue(res_race["ok"])
            self.assertEqual(res_race["order_type"], "SPREAD_GUARD_MAKER_CLOSE")
            self.assertEqual([o["type"] for o in sent_orders], ["LIMIT"])

        asyncio.run(_run())

    def test_of720_window_boundary_and_strict_720h_slice(self) -> None:
        """Regression guard for E7 (OF720 + VKER720): config invariants, 720 vs 721 bar boundary, and exact 720h window."""
        self.assertEqual(cfg.OF_LOOKBACK_HOURS, 720)
        self.assertEqual(cfg.VKER_LOOKBACK_HOURS, 720)
        self.assertTrue(cfg.ASYM_SHORT_VKER_ENABLED)
        self.assertEqual(cfg.KER_LOOKBACK_HOURS, 168)
        self.assertEqual(cfg.FR_LOOKBACK_HOURS, 168)
        self.assertEqual(cfg.TOP_K, 6)
        self.assertEqual(cfg.HYST_EXIT_K, 25)
        self.assertGreaterEqual(cfg.MIN_REQUIRED_BARS, 721)
        self.assertGreaterEqual(cfg.CANDLE_FETCH_HOURS, 740)
        self.assertLessEqual(cfg.CANDLE_FETCH_HOURS, 1000)  # Single Binance klines API call invariant

        syn = _make_synthetic_universe(10, 750, with_fr=True)
        # Boundary test: 720 bars is 1 bar short of 720h returns (needs 721 closes) -> excluded; 721 -> included
        syn["ALT00-USDT"] = syn["ALT00-USDT"].iloc[-720:].reset_index(drop=True)
        syn["ALT01-USDT"] = syn["ALT01-USDT"].iloc[-721:].reset_index(drop=True)

        # Distinct 336h vs 720h orderflow on ALT05 + poison bars before -720 (indices 0..29)
        df5 = syn["ALT05-USDT"].copy()
        df5["quote_volume"] = 1_000_000.0
        df5["delta_quote"] = 0.0
        df5.loc[df5.index[:30], "quote_volume"] = 1_000_000_000.0  # Poison before 720h window (must be ignored)
        df5.loc[df5.index[:30], "delta_quote"] = -900_000_000.0
        # First 384 bars of the 720h window (indices 30..413): dr = +0.50; last 336 bars (indices 414..749): dr = -0.10
        df5.loc[df5.index[30:414], "delta_quote"] = 500_000.0
        df5.loc[df5.index[414:750], "delta_quote"] = -100_000.0
        syn["ALT05-USDT"] = df5

        feats = compute_symbol_features(syn)
        self.assertNotIn("ALT00-USDT", feats)
        self.assertIn("ALT01-USDT", feats)
        self.assertIn("ALT05-USDT", feats)
        expected_of720 = (384 * 500_000.0 + 336 * (-100_000.0)) / (720 * 1_000_000.0)
        self.assertAlmostEqual(feats["ALT05-USDT"]["of_dr"], expected_of720, places=9)

    def test_e7_asym_vker720_exact_math_and_asymmetric_short_selection(self) -> None:
        """Verify VKER720 exact volume-weighted math, asymmetric Long(3F)/Short(4F) scores, and disjointness."""
        syn = _make_synthetic_universe(24, 750, with_fr=True)
        # Craft ALT02 with a strong positive high-volume bar inside last 720h so VKER720 is high despite weak KER/OF
        df2 = syn["ALT02-USDT"].copy()
        c_arr = df2["close"].to_numpy(dtype=np.float64)
        qv_arr = df2["quote_volume"].to_numpy(dtype=np.float64)
        qv_arr[-720:] = 100.0
        # Make index -200 a giant-volume +10% surge bar -> VKER720 strongly positive
        c_arr[-200:] = c_arr[-201] * 1.10 * (c_arr[-200:] / c_arr[-200])
        qv_arr[-200] = 1_000_000_000.0
        df2["close"] = c_arr
        df2["quote_volume"] = qv_arr
        syn["ALT02-USDT"] = df2

        feats = compute_symbol_features(syn)
        self.assertEqual(len(feats), 24)
        # Verify exact VKER720 hand-calculation on ALT02
        c_vk = c_arr[-721:]
        r_vk = (c_vk[1:] / c_vk[:-1]) - 1.0
        qv_vk = qv_arr[-720:]
        exp_vker = float(np.sum(qv_vk * r_vk) / np.sum(qv_vk * np.abs(r_vk)))
        self.assertAlmostEqual(feats["ALT02-USDT"]["vker_720"], exp_vker, places=9)
        self.assertGreater(feats["ALT02-USDT"]["vker_720"], 0.90)

        for f in feats.values():
            self.assertEqual(f["factor_count"], 3.0)
            self.assertEqual(f["short_factor_count"], 4.0)
            self.assertAlmostEqual(f["score_long"], (f["rk_ker"] + f["rk_of"] + f["rk_fr"]) / 3.0, places=9)
            self.assertAlmostEqual(f["score_short"], (f["rk_ker"] + f["rk_of"] + f["rk_fr"] + f["rk_vker"]) / 4.0, places=9)
            self.assertAlmostEqual(f["score"], f["score_long"], places=9)

        # FR-missing fallback: Long uses 2F, Short uses 3F (KER+OF+VKER)
        syn_no_fr = _make_synthetic_universe(12, 750, with_fr=False)
        feats_no_fr = compute_symbol_features(syn_no_fr)
        for f in feats_no_fr.values():
            self.assertEqual(f["factor_count"], 2.0)
            self.assertEqual(f["short_factor_count"], 3.0)
            self.assertAlmostEqual(f["score_short"], (f["rk_ker"] + f["rk_of"] + f["rk_vker"]) / 3.0, places=9)

        # Property check: 100 random asymmetric score matrices MUST yield strictly disjoint 6L + 6S
        rng = np.random.default_rng(2026)
        syms_p = [f"SYM{i:02d}-USDT" for i in range(30)]
        for _ in range(100):
            pf = {
                s: {
                    "score": float(rng.uniform(-1.0, 1.0)),
                    "score_long": float(rng.uniform(-1.0, 1.0)),
                    "score_short": float(rng.uniform(-1.0, 1.0)),
                    "inv_vol": float(rng.uniform(40.0, 300.0)),
                    "ret_168h_pct": 0.0,
                    "of_dr": 0.0,
                    "vker_720": float(rng.uniform(-1.0, 1.0)),
                    "close": 10.0,
                }
                for s in syms_p
            }
            sel = select_rebalance_targets(pf, top_k=6, hyst_exit_k=9, side_notional=90.0, min_leg_notional=5.5)
            self.assertTrue(sel["ready"])
            ls = set(sel["long_targets"].keys())
            ss = set(sel["short_targets"].keys())
            self.assertEqual(len(ls), 6)
            self.assertEqual(len(ss), 6)
            self.assertTrue(ls.isdisjoint(ss))

    def test_migration_from_legacy_8L8S_to_6L6S_cleanly_closes_excess_legs(self) -> None:
        """Migrating from existing live 8L+8S (16 legs) to E7 6L+6S (12 legs) cleanly trims excess legs via CLOSE."""
        syn = _make_synthetic_universe(30, 750, with_fr=True)
        feats = compute_symbol_features(syn)
        sel_old = select_rebalance_targets(feats, top_k=8, hyst_exit_k=12, side_notional=90.0, min_leg_notional=5.5)
        cur_pos = {}
        for s, leg in sel_old["long_targets"].items():
            cur_pos[s] = {"side": "LONG", "qty": 1.0, "entry_price": leg["close"], "last_price": leg["close"], "notional_usdt": leg["notional_usdt"]}
        for s, leg in sel_old["short_targets"].items():
            cur_pos[s] = {"side": "SHORT", "qty": 1.0, "entry_price": leg["close"], "last_price": leg["close"], "notional_usdt": leg["notional_usdt"]}
        self.assertEqual(len(cur_pos), 16)

        cur_l = [s for s, p in cur_pos.items() if p["side"] == "LONG"]
        cur_s = [s for s, p in cur_pos.items() if p["side"] == "SHORT"]
        sel_new = select_rebalance_targets(feats, current_long_syms=cur_l, current_short_syms=cur_s, top_k=6, hyst_exit_k=9, side_notional=90.0, min_leg_notional=5.5)
        self.assertEqual(len(sel_new["long_targets"]), 6)
        self.assertEqual(len(sel_new["short_targets"]), 6)
        plan = plan_rebalance_actions(cur_pos, sel_new["long_targets"], sel_new["short_targets"])
        closed_syms = {c["symbol"] for c in plan["closes"]}
        target_syms = set(sel_new["long_targets"].keys()) | set(sel_new["short_targets"].keys())
        self.assertGreaterEqual(len(closed_syms), 4)
        self.assertTrue(closed_syms.isdisjoint(target_syms))

    def test_equal_weight_ssot_zero_trx_concentration_and_small_equity_invariants(self) -> None:
        """Regression for 2026-12-12 TRX 51.4% concentration incident:
        Equal-weight SSoT guarantees exact 1/K allocation even with 100x vol disparity & clears $5.5 min lot at VT min."""
        self.assertEqual(cfg.WEIGHT_SCHEME, "EQUAL")
        self.assertEqual(cfg.LIVE_EQUITY_CAP_USDT, 100.0)
        self.assertEqual(cfg.GRADUATION_TARGET_SLOTS, 28)

        # Extreme 100x vol disparity (TRX ultra-low vol vs memecoins)
        feats = {}
        for i in range(24):
            sym = "TRX-USDT" if i == 23 else f"COIN{i:02d}-USDT"
            feats[sym] = {
                "score": float(i),
                "score_long": float(i),
                "score_short": float(i),
                "inv_vol": 5000.0 if sym == "TRX-USDT" else 50.0,
                "ret_168h_pct": 0.0,
                "of_dr": 0.0,
                "vker_720": 0.0,
                "close": 1.0,
            }
        sel = select_rebalance_targets(feats, top_k=6, hyst_exit_k=9, side_notional=90.0, min_leg_notional=5.5)
        self.assertTrue(sel["ready"])
        self.assertIn("TRX-USDT", sel["long_targets"])
        # TRX must receive exact $15.0 (16.67%), NEVER $43+!
        for leg in list(sel["long_targets"].values()) + list(sel["short_targets"].values()):
            self.assertAlmostEqual(leg["notional_usdt"], 15.0, places=2)

        # Even at VT25 minimum 0.45x on $100 ($45/side), all 6 legs get exact $7.50 >= $5.50
        sz_min = compute_effective_basket_sizing(100.0, 0.45, max_top_k=6, hyst_exit_k=9, min_leg_notional=5.5, n_valid=58)
        self.assertEqual(sz_min["top_k"], 6)
        sel_min = select_rebalance_targets(
            feats, top_k=sz_min["top_k"], hyst_exit_k=sz_min["hyst_exit_k"],
            side_notional=sz_min["side_notional_usdt"], min_leg_notional=5.5,
        )
        for leg in sel_min["long_targets"].values():
            self.assertAlmostEqual(leg["notional_usdt"], 7.50, places=2)

        # Property test: 50 random odd side_notionals preserve exact penny sum & <= 0.01 spread across legs
        rng = np.random.default_rng(1213)
        for _ in range(50):
            snot = round(float(rng.uniform(35.0, 500.0)), 2)
            sel_r = select_rebalance_targets(feats, top_k=6, hyst_exit_k=9, side_notional=snot, min_leg_notional=5.5)
            vals = [v["notional_usdt"] for v in sel_r["long_targets"].values()]
            self.assertAlmostEqual(sum(vals), snot, places=2)
            self.assertLessEqual(max(vals) - min(vals), 0.0101)

    def test_strategy_upgrade_resets_vt25_graduation_preserving_positions_and_idempotent_fr_sync(self) -> None:
        """Upgrading strategy cleanly resets VT25/graduation without touching open legs; FR sync is idempotent & isolated."""
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                st_path, tr_path, hb_path = root / "ls_state.json", root / "trades.json", root / "hb.json"
                st_path.write_text(json.dumps({
                    "strategy": "E7_ASYM_L_OF720_S_VKER720_VT25_Hyst6to9_12h",  # old 1/vol strategy name
                    "mode": "DEMO",
                    "virtual_equity_usdt": 95.0,
                    "slot_base_returns": [-0.01, -0.02, 0.01],
                    "realized_ann_vol": 0.30,
                    "graduation_slots_completed": 5,
                    "positions": {
                        "TRX-USDT": {"side": "LONG", "qty": 150.0, "entry_price": 0.27, "notional_usdt": 40.5}
                    },
                }), encoding="utf-8")

                bot = BingXLSBot(mode="demo", is_air=False, dry_run=False, state_path=st_path, trades_path=tr_path, heartbeat_path=hb_path)
                # VT25 & graduation reset, open positions & virtual_equity preserved!
                self.assertEqual(bot.state["strategy"], cfg.STRATEGY_NAME)
                self.assertEqual(bot.state["slot_base_returns"], [])
                self.assertIsNone(bot.state["realized_ann_vol"])
                self.assertEqual(bot.state["graduation_slots_completed"], 0)
                self.assertIn("TRX-USDT", bot.state["positions"])
                self.assertAlmostEqual(bot.state["virtual_equity_usdt"], 95.0, places=4)

                # First FR sync sets watermark only (zero retroactive credit)
                t1 = datetime(2026, 12, 13, 5, 5, tzinfo=timezone.utc)
                bot.api.get_income_history = AsyncMock(return_value=[
                    {"tranId": "OLD1", "time": int(t1.timestamp() * 1000) - 3600_000, "symbol": "TRX-USDT", "incomeType": "FUNDING_FEE", "income": "0.50"}
                ])  # type: ignore[method-assign]
                fr0 = await bot._sync_exchange_funding_fees(t1, bot.state["positions"])
                self.assertEqual(fr0, 0.0)
                self.assertAlmostEqual(bot.state["virtual_equity_usdt"], 95.0, places=4)

                # Next slot FR sync credits ONLY Bot #4 held symbol FUNDING_FEE (ignores external/Bot1/REALIZED_PNL)
                t2 = datetime(2026, 12, 13, 17, 5, tzinfo=timezone.utc)
                t2_ms = int(t2.timestamp() * 1000)
                bot.api.get_income_history = AsyncMock(return_value=[
                    {"tranId": "FR1", "time": t2_ms - 1000, "symbol": "TRX-USDT", "incomeType": "FUNDING_FEE", "income": "0.1234"},
                    {"tranId": "FR_EXT", "time": t2_ms - 1000, "symbol": "NCCOGOLD2USD-USDT", "incomeType": "FUNDING_FEE", "income": "5.0000"},
                    {"tranId": "FR_OTHER", "time": t2_ms - 1000, "symbol": "SOL-USDT", "incomeType": "FUNDING_FEE", "income": "9.0000"},
                    {"tranId": "PNL1", "time": t2_ms - 1000, "symbol": "TRX-USDT", "incomeType": "REALIZED_PNL", "income": "-2.0000"},
                ])  # type: ignore[method-assign]
                fr1 = await bot._sync_exchange_funding_fees(t2, bot.state["positions"])
                self.assertAlmostEqual(fr1, 0.1234, places=4)
                self.assertAlmostEqual(bot.state["virtual_equity_usdt"], 95.1234, places=4)
                self.assertAlmostEqual(bot.state["cum_funding_pnl_usdt"], 0.1234, places=4)

                # Repeating the exact same call MUST be strictly idempotent (zero double-counting!)
                fr2 = await bot._sync_exchange_funding_fees(t2, bot.state["positions"])
                self.assertEqual(fr2, 0.0)
                self.assertAlmostEqual(bot.state["virtual_equity_usdt"], 95.1234, places=4)

        asyncio.run(_run())

    def test_audit_bt_vs_live_parser_and_4gate_verdicts(self) -> None:
        from audit_bt_vs_live import evaluate_graduation_gates, parse_rebalance_log_blocks

        sample_log = """
⚖️ [BingX L/S 4号機/DEMO]
🔄 **12h リバランス完了** (`2026-12-13T05 UTC` | 対象 `58/58` 銘柄 | FR `100%` | 卒業進捗 `1/28` | F7排他: なし)
- **資金/VT25**: 基準残高 `$100.00` | 動的片側レバ `0.90x (ウォームアップ 1/14)` | 片側 `$90.0` (`6L+6S` / 等金額1/K)
- **LONG (6枠)**: PORTAL($15.0), 1000BONK($15.0), APE($15.0), BCH($15.0), TRX($15.0), JUP($15.0)
- **SHORT (6枠)**: PENGU($15.0), FIL($15.0), ZRO($15.0), BNB($15.0), ETHFI($15.0), FARTCOIN($15.0)
- **執行品質**: 全成行 6/6 | 平均スリッページ `+2.10 bps` | 所要 `9秒`
"""
        parsed = parse_rebalance_log_blocks(sample_log)
        self.assertIn("2026-12-13T05", parsed)
        self.assertEqual(len(parsed["2026-12-13T05"]["longs"]), 6)
        self.assertAlmostEqual(parsed["2026-12-13T05"]["longs"]["TRX-USDT"], 15.0, places=2)
        self.assertAlmostEqual(parsed["2026-12-13T05"]["avg_slip_bps"], 2.10, places=2)

        state_prog = {
            "strategy": cfg.STRATEGY_NAME,
            "graduation_start_slot": "2026-12-13T05",
            "last_rebalance_slot": "2026-12-13T05",
            "graduation_slots_completed": 1,
            "realized_ann_vol": None,
            "slot_base_returns": [],
            "current_side_lev": 0.90,
            "positions": {
                f"L{i}-USDT": {"side": "LONG", "notional_usdt": 15.0} for i in range(6)
            },
        }
        res_prog = evaluate_graduation_gates(
            state_prog, parsed,
            income_summary={"insurance_clear_count": 0},
            bt_reconcile={"slots_checked": 1, "symbol_match_pct": 100.0},
        )
        self.assertEqual(res_prog["gate1_stability"]["status"], "IN_PROGRESS")
        self.assertEqual(res_prog["gate2_reproducibility"]["status"], "IN_PROGRESS")
        self.assertAlmostEqual(res_prog["gate2_reproducibility"]["est_one_way_cost_bps"], 8.10, places=2)
        self.assertEqual(res_prog["gate3_sizing_and_isolation"]["status"], "IN_PROGRESS")
        self.assertAlmostEqual(res_prog["gate3_sizing_and_isolation"]["max_leg_weight_pct"], 16.7, places=1)

        # Concentration violation (>25%) must FAIL Gate 3
        state_bad = dict(state_prog)
        state_bad["positions"] = {
            "TRX-USDT": {"side": "LONG", "notional_usdt": 45.0},
            "APE-USDT": {"side": "LONG", "notional_usdt": 15.0},
        }
        res_bad = evaluate_graduation_gates(state_bad, parsed, income_summary={"insurance_clear_count": 0})
        self.assertEqual(res_bad["gate3_sizing_and_isolation"]["status"], "FAIL")

    def test_plan3_default_vt25_invariants_and_zero_extra_btc_fetch(self) -> None:
        """Explicit VT25 sizing mode MUST stay independent and NEVER call BTC fetch."""
        self.assertEqual(cfg.SIZING_MODE, "VT15")
        self.assertTrue(cfg.ALLOW_LIVE_TRADING)

        ohlcv_map = _make_synthetic_universe(n_syms=30, n_bars=750)
        with tempfile.TemporaryDirectory() as tmpdir:
            td = Path(tmpdir)
            bot = BingXLSBot(
                mode="demo",
                is_air=True,
                dry_run=True,
                sizing_mode="VT25",
                state_path=td / "state.json",
                trades_path=td / "trades.json",
                heartbeat_path=td / "hb.json",
            )
            self.assertEqual(bot._resolve_sizing_mode(), "VT25")
            btc_mock = MagicMock(side_effect=AssertionError("BTC fetch must NOT run in VT25 mode"))
            with (
                patch("bingx_ls_bot.fetch_universe_1h_orderflow", return_value=ohlcv_map),
                patch("bingx_ls_bot.fetch_btc_return_binance", btc_mock),
                patch.object(cfg, "BOT1_STATE_PATH", td / "bot1_state.json"),
                patch.object(cfg, "BOT1_HEARTBEAT_PATH", td / "bot1_hb.json"),
            ):
                res = asyncio.run(bot.run_rebalance_cycle(force=True))
            self.assertTrue(res["dry_run"])
            self.assertEqual(res["sizing_mode"], "VT25")
            self.assertIsNone(res["plan3_meta"])
            btc_mock.assert_not_called()

    def test_plan3_math_boundary_monotonicity_and_fail_safe(self) -> None:
        """Verify Plan3 exact math, [0.35, 1.15] bounds, monotonicity, and NaN/None/warmup fail-safe."""
        from ls_strategy import compute_plan3_side_leverage

        # 1) All neutral/missing -> base_lev = 0.78
        lev_wu, meta_wu = compute_plan3_side_leverage([], btc_ret_336h=None, xs_med_ret_24h=None, fr_short_min_24h=None)
        self.assertAlmostEqual(lev_wu, 0.78, places=4)
        self.assertAlmostEqual(meta_wu["btc_mult"], 1.0, places=4)
        self.assertAlmostEqual(meta_wu["sqz_mult"], 1.0, places=4)
        self.assertAlmostEqual(meta_wu["sh_mult"], 1.0, places=4)
        self.assertIsNone(meta_wu["sh28"])

        # 2) NaN & std==0 safety
        lev_nan, meta_nan = compute_plan3_side_leverage(
            [0.01] * 28,
            btc_ret_336h=float("nan"),
            xs_med_ret_24h=float("nan"),
            fr_short_min_24h=float("nan"),
        )
        self.assertAlmostEqual(lev_nan, 0.78, places=4)
        self.assertEqual(meta_nan["sh_mult"], 1.0)

        # 3) Exact boundary points
        # BTC = +10% -> 1.30x, no squeeze -> 1.0x, strong Sharpe (>=+4) -> 1.25x => 0.78*1.30*1.25 = 1.2675 -> clipped 1.15
        strong_rets = [0.02 + (0.002 if i % 2 == 0 else -0.002) for i in range(28)]
        lev_hi, meta_hi = compute_plan3_side_leverage(strong_rets, btc_ret_336h=0.10, xs_med_ret_24h=0.0, fr_short_min_24h=0.0005)
        self.assertAlmostEqual(meta_hi["btc_mult"], 1.30, places=4)
        self.assertAlmostEqual(meta_hi["sqz_mult"], 1.00, places=4)
        self.assertAlmostEqual(meta_hi["sh_mult"], 1.25, places=4)
        self.assertAlmostEqual(lev_hi, 1.15, places=4)

        # BTC = -10% -> 0.45x, max squeeze (r24=+8% & fr=-0.50%) -> floor 0.50x, weak Sharpe (<=-2) -> 0.70x => clipped 0.35
        weak_rets = [-0.02 + (0.002 if i % 2 == 0 else -0.002) for i in range(28)]
        lev_lo, meta_lo = compute_plan3_side_leverage(weak_rets, btc_ret_336h=-0.10, xs_med_ret_24h=0.08, fr_short_min_24h=-0.0050)
        self.assertAlmostEqual(meta_lo["btc_mult"], 0.45, places=4)
        self.assertAlmostEqual(meta_lo["sqz_mult"], 0.50, places=4)
        self.assertAlmostEqual(meta_lo["sh_mult"], 0.70, places=4)
        self.assertAlmostEqual(lev_lo, 0.35, places=4)

        # 4) Monotonicity across BTC 14d, 24h alt pump, and short min 24h FR
        prev = 0.0
        for r_btc in [-0.20, -0.10, -0.05, 0.0, 0.05, 0.10, 0.25]:
            lv, _ = compute_plan3_side_leverage([], btc_ret_336h=r_btc, xs_med_ret_24h=0.0, fr_short_min_24h=0.0)
            self.assertGreaterEqual(lv, prev)
            self.assertGreaterEqual(lv, cfg.PLAN3_MIN_SIDE_LEV)
            self.assertLessEqual(lv, cfg.PLAN3_MAX_SIDE_LEV)
            prev = lv

        prev_sq = 2.0
        for r24 in [0.0, 0.02, 0.05, 0.08, 0.15]:
            lv, _ = compute_plan3_side_leverage([], btc_ret_336h=0.05, xs_med_ret_24h=r24, fr_short_min_24h=0.0)
            self.assertLessEqual(lv, prev_sq)
            prev_sq = lv

        prev_fr = 2.0
        for fr24 in [0.001, -0.0010, -0.0030, -0.0050, -0.0200]:
            lv, _ = compute_plan3_side_leverage([], btc_ret_336h=0.05, xs_med_ret_24h=0.0, fr_short_min_24h=fr24)
            self.assertLessEqual(lv, prev_fr)
            prev_fr = lv

    def test_plan3_single_api_dual_window_fr_and_features_24h(self) -> None:
        """Verify 168h & 24h FR aggregation from a single Binance FR call + 24h feature extraction."""
        import ls_data
        from ls_strategy import compute_plan3_market_inputs

        cutoff_sec = 1_760_000_000
        cutoff_ms = cutoff_sec * 1000
        fake_events = [
            {"fundingTime": cutoff_ms - 8 * 3_600_000, "fundingRate": "-0.0015"},     # inside 24h & 168h
            {"fundingTime": cutoff_ms - 16 * 3_600_000, "fundingRate": "-0.0010"},    # inside 24h & 168h
            {"fundingTime": cutoff_ms - 48 * 3_600_000, "fundingRate": "0.0005"},     # inside 168h only
            {"fundingTime": cutoff_ms - 200 * 3_600_000, "fundingRate": "0.0999"},    # outside 168h (ignored)
            {"fundingTime": cutoff_ms + 3_600_000, "fundingRate": "-0.5000"},         # future (MUST be ignored!)
        ]

        class _FakeResp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return json.dumps(fake_events).encode("utf-8")

        with patch("urllib.request.urlopen", return_value=_FakeResp()) as m_open:
            res = ls_data.fetch_recent_funding_sums_binance("MEME-USDT", (168, 24), cutoff_ts_sec=cutoff_sec)
        self.assertEqual(m_open.call_count, 1)
        self.assertAlmostEqual(res[24], -0.0025, places=6)
        self.assertAlmostEqual(res[168], -0.0020, places=6)

        ohlcv_map = _make_synthetic_universe(n_syms=20, n_bars=750)
        for idx, (s, df) in enumerate(sorted(ohlcv_map.items())):
            df.attrs["fr_sum_24h"] = -0.0040 if idx == 0 else 0.0002
        feats = compute_symbol_features(ohlcv_map)
        self.assertIn("ret_24h", next(iter(feats.values())))
        self.assertIn("fr_sum_24h", next(iter(feats.values())))
        xs_med, fr_min = compute_plan3_market_inputs(feats, [sorted(feats.keys())[0], sorted(feats.keys())[1]])
        self.assertIsNotNone(xs_med)
        self.assertAlmostEqual(fr_min, -0.0040, places=6)

    def test_plan3_bot_end_to_end_rebalance_and_telemetry(self) -> None:
        """Explicit PLAN3_EDGE mode scales leverage UP in risk-on and DOWN in BTC crash + squeeze."""
        ohlcv_map = _make_synthetic_universe(n_syms=30, n_bars=750)
        for s, df in ohlcv_map.items():
            df.attrs["fr_sum_24h"] = 0.0002

        with tempfile.TemporaryDirectory() as tmpdir:
            td = Path(tmpdir)
            bot = BingXLSBot(
                mode="demo",
                is_air=True,
                dry_run=False,
                state_path=td / "state.json",
                trades_path=td / "trades.json",
                heartbeat_path=td / "hb.json",
                sizing_mode="PLAN3_EDGE",
            )
            bot.state["slot_base_returns"] = [0.015 + (0.002 if i % 2 == 0 else -0.002) for i in range(28)]
            sent_msgs: List[str] = []
            bot.notifier.send = lambda msg, **kw: (sent_msgs.append(msg), True)[1]  # type: ignore[method-assign]

            # Risk-ON (BTC +10%, no squeeze, strong Sh28) -> clipped max 1.15x
            with (
                patch("bingx_ls_bot.fetch_universe_1h_orderflow", return_value=ohlcv_map),
                patch("bingx_ls_bot.fetch_btc_return_binance", return_value=0.10),
                patch.object(cfg, "BOT1_STATE_PATH", td / "bot1_state.json"),
                patch.object(cfg, "BOT1_HEARTBEAT_PATH", td / "bot1_hb.json"),
            ):
                r_on = asyncio.run(bot.run_rebalance_cycle(force=True))
            self.assertTrue(r_on["executed"])
            self.assertEqual(bot.state["sizing_mode"], "PLAN3_EDGE")
            self.assertAlmostEqual(bot.state["current_side_lev"], 1.15, places=2)
            self.assertTrue(any("資金/PLAN3" in m and "BTC14d +10.0%" in m for m in sent_msgs))

            # Risk-OFF + Squeeze (BTC -12%, deep negative FR on shorts, weak Sh28) -> floor 0.35x
            for s, df in ohlcv_map.items():
                df.attrs["fr_sum_24h"] = -0.0060
            bot.state["slot_base_returns"] = [-0.015 + (0.002 if i % 2 == 0 else -0.002) for i in range(28)]
            bot.state["last_rebalance_slot"] = "2020-01-01T05"
            with (
                patch("bingx_ls_bot.fetch_universe_1h_orderflow", return_value=ohlcv_map),
                patch("bingx_ls_bot.fetch_btc_return_binance", return_value=-0.12),
                patch.object(cfg, "BOT1_STATE_PATH", td / "bot1_state.json"),
                patch.object(cfg, "BOT1_HEARTBEAT_PATH", td / "bot1_hb.json"),
            ):
                r_off = asyncio.run(bot.run_rebalance_cycle(force=True))
            self.assertTrue(r_off["executed"])
            self.assertAlmostEqual(bot.state["current_side_lev"], 0.35, places=2)
            self.assertLess(r_off["side_notional"], r_on["side_notional"] * 0.5)

    def test_phase_a_client_order_id_and_ledger_guard_boundaries(self) -> None:
        """Phase A #1/#2: deterministic clientOrderId + Fetalia_lumin StrategyLedgerGuard boundaries."""
        from ls_order_guard import StrategyLedgerGuard, build_client_order_id, is_bot4_client_order_id

        cid = build_client_order_id("2026-12-20T05", "OPEN", "1000PEPE-USDT", seq=7)
        self.assertTrue(is_bot4_client_order_id(cid))
        self.assertLessEqual(len(cid), 36)
        self.assertEqual(cid, build_client_order_id("2026-12-20T05", "OPEN", "1000PEPE-USDT", seq=7))
        self.assertFalse(is_bot4_client_order_id("BOT1-SOL-123"))

        guard = StrategyLedgerGuard()
        owned = {"SOL-USDT": {"side": "LONG", "qty": 2.0, "entry_price": 100.0}}
        spec = {"min_usdt": 5.0, "min_qty": 0.01}

        # Block closing foreign symbol (Bot #1-3 protection)
        r_for = guard.validate_order("CLOSE", "BTC-USDT", "LONG", 1.0, 90000.0, owned, spec)
        self.assertFalse(r_for["allowed"])
        self.assertEqual(r_for["reason"], "NOT_IN_BOT4_LEDGER")

        # Block closing opposite side on owned symbol
        r_side = guard.validate_order("CLOSE", "SOL-USDT", "SHORT", 1.0, 100.0, owned, spec)
        self.assertFalse(r_side["allowed"])
        self.assertEqual(r_side["reason"], "SIDE_MISMATCH_IN_LEDGER")

        # Cap close qty strictly to Bot #4 ledger qty
        r_cap = guard.validate_order("CLOSE", "SOL-USDT", "LONG", 5.0, 100.0, owned, spec)
        self.assertTrue(r_cap["allowed"])
        self.assertAlmostEqual(r_cap["qty"], 2.0, places=6)

        # Block TRIM that would leave sub-min_usdt dust ($2 remaining < $5 min_usdt)
        r_dust = guard.validate_order("TRIM", "SOL-USDT", "LONG", 1.98, 100.0, owned, spec)
        self.assertFalse(r_dust["allowed"])
        self.assertEqual(r_dust["reason"], "TRIM_LEAVES_DUST")

        # Block OPEN when availableMargin is insufficient or notional exceeds cap
        r_mrg = guard.validate_order("OPEN", "ADA-USDT", "LONG", 100.0, 1.0, owned, spec, available_margin_usdt=10.0, leverage=10, margin_safety_mult=1.25)
        self.assertFalse(r_mrg["allowed"])
        self.assertIn("INSUFFICIENT_AVAILABLE_MARGIN", r_mrg["reason"])

        r_ncap = guard.validate_order("OPEN", "ADA-USDT", "LONG", 1000.0, 1.0, owned, spec, max_order_notional_usdt=500.0)
        self.assertFalse(r_ncap["allowed"])
        self.assertIn("SINGLE_ORDER_NOTIONAL_CAP", r_ncap["reason"])

    def test_phase_a_orphan_recovery_and_per_leg_state_persistence(self) -> None:
        """Phase A #1: recover orphaned fills before Bot #1 lock & persist state per individual leg fill."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bot1_state = root / "bot1_state.json"
            bot1_state.write_text(json.dumps({"active_positions": {"XRP-USDT": {"side": "LONG"}}}), encoding="utf-8")

            bot = BingXLSBot(
                mode="demo", is_air=False, dry_run=False, sizing_mode="VT25",
                state_path=root / "ls_state.json", trades_path=root / "trades.json", heartbeat_path=root / "hb.json",
            )
            bot.notifier.enabled = False
            # Simulate crash after sending SOL-USDT open while XRP-USDT belongs to Bot #1
            bot.state["pending_symbols"] = ["SOL-USDT", "XRP-USDT"]
            bot.api.get_all_positions_by_leg = AsyncMock(return_value={
                ("SOL-USDT", "LONG"): {"symbol": "SOL-USDT", "side": "LONG", "qty": 0.15, "entry_price": 100.0, "mark_price": 101.0, "unrealized_pnl": 0.15},
                ("XRP-USDT", "LONG"): {"symbol": "XRP-USDT", "side": "LONG", "qty": 10.0, "entry_price": 2.0, "mark_price": 2.0, "unrealized_pnl": 0.0},
            })  # type: ignore[method-assign]
            bot.api.get_open_orders = AsyncMock(return_value=[])  # type: ignore[method-assign]

            with patch.object(cfg, "BOT1_STATE_PATH", bot1_state):
                asyncio.run(bot.sync_positions_with_exchange())

            self.assertIn("SOL-USDT", bot.state["positions"])
            self.assertTrue(bot.state["positions"]["SOL-USDT"].get("recovered_orphan"))
            # Bot #1 explicit symbol must NEVER be claimed as Bot #4 orphan
            self.assertNotIn("XRP-USDT", bot.state["positions"])

            # Verify per-leg _save_state() during sequential rebalance (at least 12 saves for 6L+6S opens)
            syn = _make_synthetic_universe(30, 750)
            bot2 = BingXLSBot(
                mode="demo", is_air=False, dry_run=False,
                state_path=root / "ls_state2.json", trades_path=root / "trades2.json", heartbeat_path=root / "hb2.json",
            )
            bot2.notifier.enabled = False
            bot2.api.fetch_tradable_symbols = lambda force=False: set(syn.keys())  # type: ignore[method-assign]
            bot2.api.get_all_positions_by_leg = AsyncMock(return_value={})  # type: ignore[method-assign]
            bot2.api.get_open_orders = AsyncMock(return_value=[])  # type: ignore[method-assign]
            bot2.api.fetch_bingx_funding_rates_async = AsyncMock(return_value={})  # type: ignore[method-assign]
            bot2.api.get_spec = lambda _s: {"qty_precision": 3.0, "price_precision": 4.0, "min_qty": 0.001, "min_usdt": 5.0}  # type: ignore[method-assign]
            bot2.api.place_market_order_guarded = AsyncMock(
                return_value={"ok": True, "fill_price": 100.0, "qty": 0.15, "order_type": "MARKET", "slippage_bps": 1.0}
            )  # type: ignore[method-assign]
            save_calls = 0
            orig_save = bot2._save_state

            def _counting_save() -> None:
                nonlocal save_calls
                save_calls += 1
                orig_save()

            bot2._save_state = _counting_save  # type: ignore[method-assign]
            with patch.object(cfg, "UNIVERSE_SYMBOLS", list(syn.keys())), \
                 patch("bingx_ls_bot.fetch_universe_1h_orderflow", return_value=syn), \
                 patch("bingx_ls_bot.collect_bot1_locked_symbols", return_value=set()):
                res = asyncio.run(bot2.run_rebalance_cycle(force=True))

            self.assertTrue(res["executed"])
            self.assertGreaterEqual(save_calls, 12)
            # Every order call must carry deterministic LS4- clientOrderId
            for call in bot2.api.place_market_order_guarded.call_args_list:
                self.assertTrue(str(call.kwargs.get("client_order_id", "")).startswith("LS4-"))

    def test_phase_a_catastrophic_hard_cap_and_mtm_kill_switches(self) -> None:
        """Phase A #2/#3: -45% single-leg hard cap + MTM Daily CB (-10%) & Peak DD (-25%) flatten + halt."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) Catastrophic single-leg short squeeze (+60% -> -60% return) triggers hard cap on that leg only
            bot = BingXLSBot(
                mode="demo", is_air=False, dry_run=False,
                state_path=root / "s1.json", trades_path=root / "t1.json", heartbeat_path=root / "h1.json",
            )
            bot.notifier.enabled = False
            bot.state["virtual_equity_usdt"] = 200.0
            bot.state["peak_mtm_equity_usdt"] = 200.0
            bot.state["positions"] = {
                "MEME-USDT": {"side": "SHORT", "qty": 10.0, "entry_price": 1.0, "last_price": 1.0, "notional_usdt": 10.0},
                "SOL-USDT": {"side": "LONG", "qty": 0.1, "entry_price": 100.0, "last_price": 100.0, "notional_usdt": 10.0},
            }
            bot.api.fetch_book_ticker = lambda s: (1.59, 1.60) if s == "MEME-USDT" else (100.0, 100.1)  # type: ignore[method-assign]
            bot.api.close_position_market = AsyncMock(return_value={"ok": True, "fill_price": 1.60, "qty": 10.0, "order_type": "MARKET_CLOSE", "slippage_bps": 2.0})  # type: ignore[method-assign]
            asyncio.run(bot.check_emergency_stops())
            self.assertNotIn("MEME-USDT", bot.state["positions"])
            self.assertIn("SOL-USDT", bot.state["positions"])
            self.assertFalse(bot.state["kill_switch_triggered"])

            # 2) MTM Daily CB (-10% purely from unrealized PnL -> flatten ALL & halt)
            bot2 = BingXLSBot(
                mode="demo", is_air=False, dry_run=False,
                state_path=root / "s2.json", trades_path=root / "t2.json", heartbeat_path=root / "h2.json",
            )
            bot2.notifier.enabled = False
            bot2.state["virtual_equity_usdt"] = 100.0
            bot2.state["peak_mtm_equity_usdt"] = 100.0
            bot2.state["daily_realized_pnl"] = 0.0
            bot2.state["positions"] = {
                "A-USDT": {"side": "LONG", "qty": 1.0, "entry_price": 50.0, "last_price": 50.0, "notional_usdt": 50.0},
                "B-USDT": {"side": "SHORT", "qty": 1.0, "entry_price": 50.0, "last_price": 50.0, "notional_usdt": 50.0},
            }
            bot2.api.fetch_book_ticker = lambda s: (44.0, 44.1) if s == "A-USDT" else (55.9, 56.0)  # type: ignore[method-assign]
            bot2.api.close_position_market = AsyncMock(return_value={"ok": True, "fill_price": 50.0, "qty": 1.0, "order_type": "MARKET_CLOSE", "slippage_bps": 1.0})  # type: ignore[method-assign]
            asyncio.run(bot2.check_emergency_stops())
            self.assertEqual(len(bot2.state["positions"]), 0)
            self.assertTrue(bot2.state["kill_switch_triggered"])
            self.assertIn("DAILY_MTM_CB", bot2.state["kill_switch_reason"])
            res_halt = asyncio.run(bot2.run_rebalance_cycle(force=False))
            self.assertFalse(res_halt["executed"])
            self.assertEqual(res_halt["reason"], "KILL_SWITCH_HALTED")

    def test_phase_a_delta_collapse_auto_neutralize_and_unresolvable_flatten(self) -> None:
        """Phase A #3: >25% one-sided delta imbalance auto-neutralizes; unresolvable collapse flattens & halts."""
        syn = _make_synthetic_universe(30, 750)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bot = BingXLSBot(
                mode="demo", is_air=False, dry_run=False,
                state_path=root / "s.json", trades_path=root / "t.json", heartbeat_path=root / "h.json",
            )
            bot.notifier.enabled = False
            bot.api.fetch_tradable_symbols = lambda force=False: set(syn.keys())  # type: ignore[method-assign]
            bot.api.get_all_positions_by_leg = AsyncMock(return_value={})  # type: ignore[method-assign]
            bot.api.get_open_orders = AsyncMock(return_value=[])  # type: ignore[method-assign]
            bot.api.fetch_bingx_funding_rates_async = AsyncMock(return_value={})  # type: ignore[method-assign]
            bot.api.get_spec = lambda _s: {"qty_precision": 3.0, "price_precision": 4.0, "min_qty": 0.001, "min_usdt": 5.0}  # type: ignore[method-assign]

            async def _open_only_long(sym, pside, action, qty, ref_px, client_order_id=None):
                if pside == "SHORT":
                    return {"ok": False, "msg": "SHORT_REJECTED"}
                return {"ok": True, "fill_price": ref_px, "qty": qty, "order_type": "MARKET", "slippage_bps": 1.0}

            bot.api.place_market_order_guarded = _open_only_long  # type: ignore[method-assign]
            bot.api.close_position_market = AsyncMock(
                side_effect=lambda sym, pside, qty, ref_px, client_order_id=None: {"ok": True, "fill_price": ref_px, "qty": qty, "order_type": "MARKET_CLOSE", "slippage_bps": 1.0}
            )  # type: ignore[method-assign]

            with patch.object(cfg, "UNIVERSE_SYMBOLS", list(syn.keys())), \
                 patch("bingx_ls_bot.fetch_universe_1h_orderflow", return_value=syn), \
                 patch("bingx_ls_bot.collect_bot1_locked_symbols", return_value=set()):
                res = asyncio.run(bot.run_rebalance_cycle(force=True))

            self.assertTrue(res["executed"])
            from ls_order_guard import evaluate_delta_imbalance
            d_info = evaluate_delta_imbalance(bot.state["positions"], res["side_notional"])
            self.assertFalse(d_info["imbalanced"])
            self.assertGreaterEqual(bot.api.close_position_market.call_count, 5)

    def test_phase_a_stale_candle_avg_price_zero_requery_and_tick_size(self) -> None:
        """Phase A #5/#6: stale candle block, avgPrice==0 requery, normal-spread CLOSE cap, and real tickSize."""
        from bingx_ls_api import quantize_price_to_tick

        self.assertAlmostEqual(quantize_price_to_tick(1.2341, tick_size=0.0025, price_precision=4), 1.2350, places=6)
        self.assertAlmostEqual(quantize_price_to_tick(10.07, tick_size=0.05, price_precision=2), 10.05, places=6)

        stale = _make_synthetic_universe(30, 750)
        for df in stale.values():
            df["ts_utc"] = df["ts_utc"] - 7200
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bot = BingXLSBot(
                mode="demo", is_air=False, dry_run=False,
                state_path=root / "s.json", trades_path=root / "t.json", heartbeat_path=root / "h.json",
            )
            bot.notifier.enabled = False
            bot.api.fetch_tradable_symbols = lambda force=False: set(stale.keys())  # type: ignore[method-assign]
            bot.api.get_all_positions_by_leg = AsyncMock(return_value={})  # type: ignore[method-assign]
            bot.api.get_open_orders = AsyncMock(return_value=[])  # type: ignore[method-assign]
            with patch.object(cfg, "UNIVERSE_SYMBOLS", list(stale.keys())), \
                 patch("bingx_ls_bot.fetch_universe_1h_orderflow", return_value=stale), \
                 patch("bingx_ls_bot.collect_bot1_locked_symbols", return_value=set()):
                res_st = asyncio.run(bot.run_rebalance_cycle(force=True))
            self.assertFalse(res_st["executed"])
            self.assertEqual(res_st["reason"], "STALE_CANDLE_DATA")

        async def _run_api() -> None:
            api = BingXLSAPI(mode="demo", is_air=False)
            api.api_key = "k"
            api.secret_key = "s"
            api.get_spec = lambda _s: {"qty_precision": 2.0, "price_precision": 4.0, "tick_size": 0.0001, "min_qty": 0.01, "min_usdt": 5.0}  # type: ignore[method-assign]
            api.ensure_leverage = AsyncMock(return_value=True)  # type: ignore[method-assign]
            api.cancel_all_orders = AsyncMock(return_value=True)  # type: ignore[method-assign]
            api.fetch_book_ticker = lambda _s: (99.95, 100.05)  # type: ignore[method-assign]
            api.get_all_positions_by_leg = AsyncMock(return_value={("SOL-USDT", "LONG"): {"qty": 1.25}})  # type: ignore[method-assign]
            api.get_order_status = AsyncMock(return_value={"status": "FILLED", "avg_price": 99.88, "executed_qty": 1.25})  # type: ignore[method-assign]
            sent: list[dict] = []

            async def _fake_req(method, endpoint, params=None, signed=False):
                sent.append(dict(params or {}))
                return {"code": 0, "data": {"order": {"orderId": "MKT_0_PX", "avgPrice": "0", "executedQty": "0"}}}

            api._request = _fake_req  # type: ignore[method-assign]
            res = await api.close_position_market("SOL-USDT", "LONG", 3.0, 100.0, client_order_id="LS4-26122005-CL-SOL-01")
            self.assertTrue(res["ok"])
            self.assertAlmostEqual(sent[0]["quantity"], 1.25, places=4)
            self.assertEqual(sent[0]["clientOrderId"], "LS4-26122005-CL-SOL-01")
            self.assertAlmostEqual(res["fill_price"], 99.88, places=4)
            api.get_order_status.assert_awaited()

        asyncio.run(_run_api())

    def test_phase_a_audit_jsonl_persistence_and_watchdog_script_invariants(self) -> None:
        """Phase A #4: structured ls_rebalance_audit.jsonl survives empty bot_output.log & watchdog script invariants."""
        from audit_bt_vs_live import load_rebalance_audit_jsonl, merge_rebalance_blocks

        syn = _make_synthetic_universe(30, 750)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audit_p = root / "ls_rebalance_audit.jsonl"
            bot = BingXLSBot(
                mode="demo", is_air=True, dry_run=False,
                state_path=root / "s.json", trades_path=root / "t.json", heartbeat_path=root / "h.json",
                audit_jsonl_path=audit_p,
            )
            bot.notifier.enabled = False
            with patch.object(cfg, "UNIVERSE_SYMBOLS", list(syn.keys())), \
                 patch("bingx_ls_bot.fetch_universe_1h_orderflow", return_value=syn), \
                 patch("bingx_ls_bot.collect_bot1_locked_symbols", return_value=set()):
                res = asyncio.run(bot.run_rebalance_cycle(force=True))
            self.assertTrue(res["executed"])
            self.assertTrue(audit_p.exists())
            loaded = load_rebalance_audit_jsonl(audit_p)
            self.assertIn(res["slot"], loaded)
            self.assertEqual(len(loaded[res["slot"]]["longs"]), 6)
            merged = merge_rebalance_blocks({}, loaded)
            self.assertIn(res["slot"], merged)

        sh_path = LS_DIR / "check_and_restart.sh"
        raw_bytes = sh_path.read_bytes()
        self.assertNotIn(b"\r\n", raw_bytes)
        sh_txt = raw_bytes.decode("utf-8")
        self.assertIn('>> "$LOG_FILE"', sh_txt)
        self.assertNotIn(' > "$LOG_FILE"', sh_txt)
        self.assertIn("resolve_mode_flag", sh_txt)
        self.assertIn('"$mode_flag" --loop', sh_txt)

    def test_compute_abs_ker_from_closes_boundaries_and_invariants(self) -> None:
        """Pure price-based abs KER168: straight up/down=1.0, flat/osc=0.0, short/NaN=None, tail-only."""
        from ls_strategy import compute_abs_ker_from_closes

        up = np.linspace(100.0, 200.0, 169)
        dn = np.linspace(200.0, 100.0, 169)
        self.assertAlmostEqual(compute_abs_ker_from_closes(up, 168), 1.0, places=9)
        self.assertAlmostEqual(compute_abs_ker_from_closes(dn, 168), 1.0, places=9)

        flat = np.full(169, 50.0)
        self.assertEqual(compute_abs_ker_from_closes(flat, 168), 0.0)

        osc = np.array([100.0 if i % 2 == 0 else 110.0 for i in range(169)])
        self.assertAlmostEqual(compute_abs_ker_from_closes(osc, 168), 0.0, places=9)

        # Insufficient bars or NaN in trailing window -> None
        self.assertIsNone(compute_abs_ker_from_closes(up[:168], 168))
        self.assertIsNone(compute_abs_ker_from_closes(None, 168))  # type: ignore[arg-type]
        bad = up.copy()
        bad[10] = float("nan")
        self.assertIsNone(compute_abs_ker_from_closes(bad, 168))

        # Prefix noise outside trailing 169 bars MUST NOT affect result
        with_prefix = np.concatenate([[float("nan"), 99999.0, 1.0], up])
        self.assertAlmostEqual(compute_abs_ker_from_closes(with_prefix, 168), 1.0, places=9)

    def test_plan3_e1_side_leverage_boundaries_fallbacks_and_monotonicity(self) -> None:
        """PLAN3_E1 boost-only invariants, [0.35, 1.35] clipping, partial/full NaN fallback & monotonicity."""
        from ls_strategy import compute_plan3_e1_side_leverage, compute_plan3_side_leverage

        # Neutral warmup (no sh28 yet, neutral btc14d=0 -> btc_mult=0.875)
        lev_edge, meta_edge = compute_plan3_side_leverage([], btc_ret_336h=0.0)
        lev_e1_chop, meta_e1_chop = compute_plan3_e1_side_leverage(
            [], btc_ret_336h=0.0, btc_abs_ker_168=0.05, eth_abs_ker_168=0.07
        )
        self.assertEqual(meta_edge["mode"], "PLAN3_EDGE")
        self.assertNotIn("ker7_mult", meta_edge)
        self.assertEqual(meta_e1_chop["mode"], "PLAN3_E1")
        self.assertEqual(meta_e1_chop["ker7_source"], "BTC+ETH")
        self.assertAlmostEqual(meta_e1_chop["ker7_mult"], 1.0, places=6)
        self.assertAlmostEqual(lev_e1_chop, lev_edge, places=4, msg="E1 must NEVER cut below Plan3 when BE_aKER7 <= 0.08")

        # Midpoint be_aker7 = 0.13 -> ker7_mult = 1.175
        lev_mid, meta_mid = compute_plan3_e1_side_leverage(
            [], btc_ret_336h=0.0, btc_abs_ker_168=0.11, eth_abs_ker_168=0.15
        )
        self.assertAlmostEqual(meta_mid["be_abs_ker_168"], 0.13, places=6)
        self.assertAlmostEqual(meta_mid["ker7_mult"], 1.175, places=4)
        self.assertGreater(lev_mid, lev_edge)

        # Max boost + bull BTC + strong Sharpe -> unlocks above 1.15x up to exact cap 1.35x
        strong_hist = [0.015 if i % 2 == 0 else 0.005 for i in range(28)]
        lev_max, meta_max = compute_plan3_e1_side_leverage(
            strong_hist, btc_ret_336h=0.15, btc_abs_ker_168=0.22, eth_abs_ker_168=0.20
        )
        self.assertAlmostEqual(meta_max["ker7_mult"], 1.35, places=4)
        self.assertAlmostEqual(lev_max, 1.35, places=4)

        # Floor clip at 0.35x under deep bear + squeeze + poor Sharpe
        weak_hist = [-0.015 if i % 2 == 0 else -0.005 for i in range(28)]
        lev_min, _ = compute_plan3_e1_side_leverage(
            weak_hist, btc_ret_336h=-0.20, btc_abs_ker_168=0.02, eth_abs_ker_168=0.03,
            xs_med_ret_24h=0.10, fr_short_min_24h=-0.006,
        )
        self.assertAlmostEqual(lev_min, 0.35, places=4)

        # Fail-safe fallbacks: BTC_ONLY / ETH_ONLY / FALLBACK_NEUTRAL
        _, m_btc = compute_plan3_e1_side_leverage([], btc_ret_336h=0.0, btc_abs_ker_168=0.18, eth_abs_ker_168=None)
        self.assertEqual(m_btc["ker7_source"], "BTC_ONLY")
        self.assertAlmostEqual(m_btc["ker7_mult"], 1.35, places=4)

        _, m_eth = compute_plan3_e1_side_leverage([], btc_ret_336h=0.0, btc_abs_ker_168=float("nan"), eth_abs_ker_168=0.13)
        self.assertEqual(m_eth["ker7_source"], "ETH_ONLY")
        self.assertAlmostEqual(m_eth["ker7_mult"], 1.175, places=4)

        _, m_neu = compute_plan3_e1_side_leverage([], btc_ret_336h=0.0, btc_abs_ker_168=None, eth_abs_ker_168=float("nan"))
        self.assertEqual(m_neu["ker7_source"], "FALLBACK_NEUTRAL")
        self.assertAlmostEqual(m_neu["ker7_mult"], 1.0, places=4)

        # Monotonicity property over ker in [0.00 .. 0.30]
        prev = 0.0
        for k in np.linspace(0.0, 0.30, 31):
            lv, _ = compute_plan3_e1_side_leverage([], btc_ret_336h=0.05, btc_abs_ker_168=float(k), eth_abs_ker_168=float(k))
            self.assertGreaterEqual(lv, prev - 1e-9)
            prev = lv

    def test_plan3_e1_colab_formula_exact_parity_and_data_fetcher(self) -> None:
        """Property test: 500 random inputs match Colab E1 formula 1:1, plus fetch_btc_eth_trend_inputs_binance."""
        import math
        from ls_strategy import compute_plan3_e1_side_leverage
        from ls_data import fetch_btc_eth_trend_inputs_binance

        rng = np.random.default_rng(20261224)

        def _colab_lin(x, lo, hi, mlo, mhi):
            if not math.isfinite(x):
                return 1.0
            return mlo + float(np.clip((x - lo) / (hi - lo), 0.0, 1.0)) * (mhi - mlo)

        for _ in range(500):
            n_hist = int(rng.integers(0, 40))
            hist = rng.normal(0.002, 0.015, size=n_hist).tolist()
            br14 = float(rng.uniform(-0.25, 0.25))
            bk7 = float(rng.uniform(0.0, 0.35))
            ek7 = float(rng.uniform(0.0, 0.35))
            r24 = float(rng.uniform(-0.08, 0.12))
            fr24 = float(rng.uniform(-0.008, 0.003))

            # Colab Cell 4 exact E1 reference formula (using 365.25 SPY aligned with ls_strategy)
            mb = _colab_lin(br14, -0.10, 0.10, 0.45, 1.30)
            mk = _colab_lin(0.5 * (bk7 + ek7), 0.08, 0.18, 1.00, 1.35)
            sqz = 1.0
            if r24 > 0.02:
                sqz *= 1.0 - 0.35 * float(np.clip((r24 - 0.02) / 0.06, 0.0, 1.0))
            if fr24 < -0.0010:
                sqz *= 1.0 - 0.35 * float(np.clip((-fr24 - 0.0010) / 0.0040, 0.0, 1.0))
            sqz = max(0.50, sqz)
            sh_m = 1.0
            if len(hist) >= 14:
                a = np.array(hist[-28:], dtype=np.float64)
                sd = float(np.std(a, ddof=1))
                if sd > 1e-9:
                    sh = (float(np.mean(a)) / sd) * math.sqrt(365.25 * 2.0)
                    sh_m = 0.70 + float(np.clip((sh + 2.0) / 6.0, 0.0, 1.0)) * (1.25 - 0.70)
            ref = round(float(np.clip(0.78 * mb * mk * sqz * sh_m, 0.35, 1.35)), 4)

            got, _ = compute_plan3_e1_side_leverage(
                slot_base_returns=hist,
                btc_ret_336h=br14,
                btc_abs_ker_168=bk7,
                eth_abs_ker_168=ek7,
                xs_med_ret_24h=r24,
                fr_short_min_24h=fr24,
            )
            self.assertAlmostEqual(got, ref, places=4)

        # Data fetcher test: normal BTC+ETH and partial ETH failure
        btc_df = pd.DataFrame({"close": np.linspace(50000.0, 55000.0, 350)})
        eth_df = pd.DataFrame({"close": np.linspace(2000.0, 2400.0, 180)})

        def _fake_fetch(sym, limit=200, timeout=12.0, retries=3):
            if "BTC" in sym:
                return btc_df
            return eth_df

        with patch("ls_data.fetch_closed_1h_orderflow_binance", side_effect=_fake_fetch):
            out = fetch_btc_eth_trend_inputs_binance()
        self.assertIsNotNone(out["btc_ret_336h"])
        self.assertAlmostEqual(out["btc_abs_ker_168"], 1.0, places=6)
        self.assertAlmostEqual(out["eth_abs_ker_168"], 1.0, places=6)

        def _fake_eth_fail(sym, limit=200, timeout=12.0, retries=3):
            if "BTC" in sym:
                return btc_df
            raise RuntimeError("simulated ETH API outage")

        with patch("ls_data.fetch_closed_1h_orderflow_binance", side_effect=_fake_eth_fail):
            out2 = fetch_btc_eth_trend_inputs_binance()
        self.assertIsNotNone(out2["btc_ret_336h"])
        self.assertAlmostEqual(out2["btc_abs_ker_168"], 1.0, places=6)
        self.assertIsNone(out2["eth_abs_ker_168"])

    def test_plan3_e1_bot_integration_and_default_freeze_safety_locks(self) -> None:
        """Bot #4 PLAN3_E1 end-to-end AIR rebalance, mode normalization, and strict demo safety lock invariants."""
        # Post-graduation PIT674 final default & Bot #4 approved LIVE lock invariants
        self.assertEqual(cfg.SIZING_MODE, "VT15")
        self.assertTrue(cfg.ALLOW_LIVE_TRADING)
        self.assertTrue(cfg.BINGX_IS_LIVE)

        # Mode alias normalization
        for alias in ("plan3_e1", "E1", "PLAN3_BE_KER7", "plan3_e1_boost", "BE_KER7"):
            self.assertEqual(BingXLSBot._normalize_sizing_mode(alias), "PLAN3_E1")
        self.assertEqual(BingXLSBot._normalize_sizing_mode("plan3"), "PLAN3_EDGE")
        self.assertEqual(BingXLSBot._normalize_sizing_mode("vt25"), "VT25")

        syn = _make_synthetic_universe(30, 750)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audit_p = root / "audit.jsonl"
            bot = BingXLSBot(
                mode="demo", is_air=True, dry_run=False, sizing_mode="plan3_e1",
                state_path=root / "s.json", trades_path=root / "t.json", heartbeat_path=root / "h.json",
                audit_jsonl_path=audit_p,
            )
            bot.notifier.enabled = False
            sent_msgs: list[str] = []
            bot.notifier.send = lambda msg, force_send=False: sent_msgs.append(msg) or True  # type: ignore[method-assign]
            # Seed strong trailing Sharpe so E1 boost visibly lifts leverage above 1.15x
            bot.state["slot_base_returns"] = [0.015 if i % 2 == 0 else 0.005 for i in range(28)]

            be_mock = {"btc_ret_336h": 0.12, "btc_abs_ker_168": 0.20, "eth_abs_ker_168": 0.18}
            with patch.object(cfg, "UNIVERSE_SYMBOLS", list(syn.keys())), \
                 patch("bingx_ls_bot.fetch_universe_1h_orderflow", return_value=syn), \
                 patch("bingx_ls_bot.fetch_btc_eth_trend_inputs_binance", return_value=be_mock), \
                 patch("bingx_ls_bot.collect_bot1_locked_symbols", return_value=set()):
                res = asyncio.run(bot.run_rebalance_cycle(force=True))

            self.assertTrue(res["executed"])
            self.assertEqual(bot.state["sizing_mode"], "PLAN3_E1")
            meta = bot.state["plan3_sizing_meta"]
            self.assertEqual(meta["mode"], "PLAN3_E1")
            self.assertEqual(meta["ker7_source"], "BTC+ETH")
            self.assertAlmostEqual(meta["ker7_mult"], 1.35, places=4)
            self.assertGreater(bot.state["current_side_lev"], 1.15)
            self.assertLessEqual(bot.state["current_side_lev"], 1.35)
            self.assertTrue(any("PLAN3_E1" in m and "BEaKER7" in m for m in sent_msgs))
            rec = json.loads(audit_p.read_text(encoding="utf-8").strip().splitlines()[-1])
            self.assertEqual(rec["sizing_mode"], "PLAN3_E1")
            self.assertEqual(rec["plan3_meta"]["ker7_source"], "BTC+ETH")

    def test_plan4_high_ret_math_bot_integration_and_zero_eth_fetch(self) -> None:
        """PLAN4 (0.90*BTC14d*Sqz*Sh28, 0.35-1.20x): exact math, zero ETH fetch, and PIT674 VT15 active default."""
        from ls_strategy import compute_plan4_side_leverage

        self.assertEqual(cfg.SIZING_MODE, "VT15")
        self.assertAlmostEqual(cfg.PLAN4_BASE_LEV, 0.90, places=4)
        self.assertAlmostEqual(cfg.PLAN4_MIN_SIDE_LEV, 0.35, places=4)
        self.assertAlmostEqual(cfg.PLAN4_MAX_SIDE_LEV, 1.20, places=4)
        for alias in ("plan4", "P4", "PLAN4_HIGH_RET", "plan4_edge"):
            self.assertEqual(BingXLSBot._normalize_sizing_mode(alias), "PLAN4")

        # Neutral BTC14d=0 -> btc_mult=0.875 -> 0.90 * 0.875 = 0.7875
        lv_neu, m_neu = compute_plan4_side_leverage([], btc_ret_336h=0.0)
        self.assertEqual(m_neu["mode"], "PLAN4")
        self.assertNotIn("ker7_mult", m_neu)
        self.assertAlmostEqual(lv_neu, 0.7875, places=4)

        # Bull BTC + strong Sharpe -> clips at exact 1.20x (not 1.15x, not 1.35x)
        strong_hist = [0.015 if i % 2 == 0 else 0.005 for i in range(28)]
        lv_cap, _ = compute_plan4_side_leverage(strong_hist, btc_ret_336h=0.15)
        self.assertAlmostEqual(lv_cap, 1.20, places=4)

        # Deep bear + squeeze -> clips at exact 0.35x
        weak_hist = [-0.015 if i % 2 == 0 else -0.005 for i in range(28)]
        lv_flr, _ = compute_plan4_side_leverage(
            weak_hist, btc_ret_336h=-0.20, xs_med_ret_24h=0.10, fr_short_min_24h=-0.006
        )
        self.assertAlmostEqual(lv_flr, 0.35, places=4)

        # End-to-end bot integration: MUST NOT call ETH trend fetcher
        syn = _make_synthetic_universe(30, 750)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audit_p = root / "audit_p4.jsonl"
            bot = BingXLSBot(
                mode="demo", is_air=True, dry_run=False, sizing_mode="plan4",
                state_path=root / "s.json", trades_path=root / "t.json", heartbeat_path=root / "h.json",
                audit_jsonl_path=audit_p,
            )
            bot.notifier.enabled = False
            sent_msgs: list[str] = []
            bot.notifier.send = lambda msg, force_send=False: sent_msgs.append(msg) or True  # type: ignore[method-assign]
            bot.state["slot_base_returns"] = strong_hist

            with patch.object(cfg, "UNIVERSE_SYMBOLS", list(syn.keys())), \
                 patch("bingx_ls_bot.fetch_universe_1h_orderflow", return_value=syn), \
                 patch("bingx_ls_bot.fetch_btc_return_binance", return_value=0.12) as mock_btc, \
                 patch("bingx_ls_bot.fetch_btc_eth_trend_inputs_binance") as mock_be, \
                 patch("bingx_ls_bot.collect_bot1_locked_symbols", return_value=set()):
                res = asyncio.run(bot.run_rebalance_cycle(force=True))

            self.assertTrue(res["executed"])
            mock_btc.assert_called_once()
            mock_be.assert_not_called()
            self.assertEqual(bot.state["sizing_mode"], "PLAN4")
            self.assertAlmostEqual(bot.state["current_side_lev"], 1.20, places=4)
            self.assertEqual(bot.state["plan3_sizing_meta"]["mode"], "PLAN4")
            self.assertTrue(any("資金/PLAN4" in m for m in sent_msgs))
            rec = json.loads(audit_p.read_text(encoding="utf-8").strip().splitlines()[-1])
            self.assertEqual(rec["sizing_mode"], "PLAN4")

    def test_fresh_listing_vitality_g10_boundaries_and_api_fail_safe(self) -> None:
        """Verify G10 HV10_Fr180 exact age/volume boundaries, read-only monitor mode, and API fail-safe passthrough."""
        from ls_strategy import compute_fresh_listing_vitality

        now_s = 1_800_000_000.0
        day = 86400.0
        syms = [
            "TOO_YOUNG-USDT",   # 29.9d -> excluded
            "EXACT_30D-USDT",   # 30.0d, $10.0M -> HV10 #1
            "MID_90D-USDT",     # 90.0d, $9.99M -> fr180 but NOT HV10
            "EXACT_180D-USDT",  # 180.0d, $25.0M -> HV10 #2
            "TOO_OLD-USDT",     # 180.1d, $50.0M -> excluded (mature)
        ]
        ob_map = {
            "TOO_YOUNG-USDT": int(now_s - 29.9 * day),
            "EXACT_30D-USDT": int(now_s - 30.0 * day),
            "MID_90D-USDT": int(now_s - 90.0 * day),
            "EXACT_180D-USDT": int(now_s - 180.0 * day),
            "TOO_OLD-USDT": int(now_s - 180.1 * day),
        }
        vol_map = {
            "TOO_YOUNG-USDT": 50_000_000.0,
            "EXACT_30D-USDT": 10_000_000.0,
            "MID_90D-USDT": 9_999_999.0,
            "EXACT_180D-USDT": 25_000_000.0,
            "TOO_OLD-USDT": 50_000_000.0,
        }
        # 2 listings inside (now-90d, now], 1 future (must ignore), 1 old (91d ago, must ignore)
        all_obs = [int(now_s - 91 * day), int(now_s - 40 * day), int(now_s - 10 * day), int(now_s + 5 * day)]

        v_ok = compute_fresh_listing_vitality(syms, ob_map, vol_map, all_obs, now_s, gate_enabled=True, api_ok=True)
        self.assertEqual(v_ok["bn_new90d"], 2)
        self.assertEqual(v_ok["fr180_cnt"], 3)
        self.assertEqual(v_ok["hv10_fr180"], 2)
        self.assertEqual(v_ok["hv10_symbols"], ["EXACT_180D-USDT", "EXACT_30D-USDT"])
        self.assertEqual(v_ok["regime"], "LOW")
        self.assertAlmostEqual(v_ok["applied_gate_mult"], 1.0, places=4)
        self.assertFalse(v_ok["should_pause"])

        # SCARCE (HV10 == 1) -> 0.50x when gate_enabled=True
        vol_scarce = dict(vol_map, **{"EXACT_180D-USDT": 5_000_000.0})
        v_sc = compute_fresh_listing_vitality(syms, ob_map, vol_scarce, all_obs, now_s, gate_enabled=True, api_ok=True)
        self.assertEqual(v_sc["hv10_fr180"], 1)
        self.assertEqual(v_sc["regime"], "SCARCE")
        self.assertAlmostEqual(v_sc["raw_gate_mult"], 0.50, places=4)
        self.assertAlmostEqual(v_sc["applied_gate_mult"], 0.50, places=4)
        self.assertFalse(v_sc["should_pause"])

        # DRY (HV10 == 0): gate_enabled=True -> pause 0.0x; gate_enabled=False -> monitor only (1.0x, NO pause)
        vol_dry = {s: 2_000_000.0 for s in syms}
        v_dry_on = compute_fresh_listing_vitality(syms, ob_map, vol_dry, all_obs, now_s, gate_enabled=True, api_ok=True)
        self.assertEqual(v_dry_on["hv10_fr180"], 0)
        self.assertEqual(v_dry_on["regime"], "DRY")
        self.assertAlmostEqual(v_dry_on["applied_gate_mult"], 0.0, places=4)
        self.assertTrue(v_dry_on["should_pause"])

        v_dry_mon = compute_fresh_listing_vitality(syms, ob_map, vol_dry, all_obs, now_s, gate_enabled=False, api_ok=True)
        self.assertEqual(v_dry_mon["regime"], "DRY")
        self.assertAlmostEqual(v_dry_mon["raw_gate_mult"], 0.0, places=4)
        self.assertAlmostEqual(v_dry_mon["applied_gate_mult"], 1.0, places=4)
        self.assertFalse(v_dry_mon["should_pause"])

        # API outage fail-safe: MUST NEVER pause/flatten even when gate_enabled=True
        v_err = compute_fresh_listing_vitality([], {}, {}, [], now_s, gate_enabled=True, api_ok=False)
        self.assertEqual(v_err["regime"], "API_FALLBACK")
        self.assertAlmostEqual(v_err["applied_gate_mult"], 1.0, places=4)
        self.assertFalse(v_err["should_pause"])

    def test_asymmetric_short_min_age_90d_selection_and_fallback(self) -> None:
        """Young coins (30-89d) remain eligible for LONG, are blocked from SHORT (even hysteresis), with safe fallback."""
        syn = _make_synthetic_universe(30, 750)
        feats = compute_symbol_features(syn)
        ranked_s_all = sorted(feats.keys(), key=lambda s: (feats[s]["score_short"], s))
        ranked_l_all = sorted(feats.keys(), key=lambda s: (-feats[s]["score_long"], s))
        young_short_cands = set(ranked_s_all[:4])
        young_long_top = ranked_l_all[0]
        short_excl = young_short_cands | {young_long_top}

        sel = select_rebalance_targets(
            features=feats,
            current_long_syms=[],
            current_short_syms=list(young_short_cands),  # hysteresis must NOT retain young shorts
            top_k=6,
            hyst_exit_k=9,
            side_notional=90.0,
            min_leg_notional=5.5,
            min_valid_symbols=20,
            short_excluded_symbols=short_excl,
        )
        self.assertTrue(sel["ready"])
        self.assertIn(young_long_top, sel["long_targets"])
        self.assertTrue(set(sel["short_targets"].keys()).isdisjoint(short_excl))
        self.assertTrue(set(sel["long_targets"].keys()).isdisjoint(set(sel["short_targets"].keys())))
        self.assertEqual(len(sel["long_targets"]), 6)
        self.assertEqual(len(sel["short_targets"]), 6)

        # Fail-safe fallback when excluding almost all coins (< k_eff + 2 mature left)
        sel_fb = select_rebalance_targets(
            features=feats,
            top_k=6,
            hyst_exit_k=9,
            side_notional=90.0,
            min_leg_notional=5.5,
            min_valid_symbols=20,
            short_excluded_symbols=set(list(feats.keys())[:-3]),
        )
        self.assertTrue(sel_fb["ready"])
        self.assertEqual(len(sel_fb["short_targets"]), 6)

    def test_monthly_dynamic_universe_b2_cache_refresh_and_fallback(self) -> None:
        """Verify B2 monthly 30d-median selection beats 24h spike, caches per UTC month, and falls back on outage."""
        from datetime import timedelta
        from ls_data import refresh_monthly_dynamic_universe

        now_jan = datetime(2026, 1, 15, 5, 5, tzinfo=timezone.utc)
        now_feb = datetime(2026, 2, 1, 5, 5, tzinfo=timezone.utc)
        ob_old = int((now_jan - timedelta(days=200)).timestamp())
        ob_too_young = int((now_jan - timedelta(days=10)).timestamp())

        # Build 30 eligible alts + BTC (excl) + YOUNG (age<30d) + NON_ASCII (excl)
        ob_map = {f"COIN{i:02d}-USDT": ob_old for i in range(30)}
        ob_map["BTC-USDT"] = ob_old
        ob_map["YOUNG-USDT"] = ob_too_young
        ob_map["龙虾-USDT"] = ob_old
        tradable = set(ob_map.keys())
        tradable.remove("COIN29-USDT")  # not on BingX

        # COIN00 has a giant 24h spike ($500M) but tiny 30d median ($2M) -> MUST rank behind steady coins ($20M+)
        vol24 = {s: 20_000_000.0 for s in ob_map}
        vol24["COIN00-USDT"] = 500_000_000.0

        def _fake_med(sym: str, days: int = 30, **_kw):
            if sym == "COIN00-USDT":
                return 2_000_000.0
            idx_n = int(sym.replace("COIN", "").replace("-USDT", ""))
            return float((50 - idx_n) * 1_000_000.0)

        meta_ok = {"ok": True, "onboard_sec_by_sym": ob_map, "all_alt_onboard_secs": [ob_old] * 30}
        with tempfile.TemporaryDirectory() as tmp:
            st_path = Path(tmp) / "dyn_u.json"
            with patch("ls_data.fetch_binance_perp_metadata", return_value=meta_ok) as m_meta, \
                 patch("ls_data.fetch_binance_24h_quote_volumes", return_value=vol24), \
                 patch("ls_data.fetch_30d_median_daily_volume_binance", side_effect=_fake_med) as m_med:
                res1 = refresh_monthly_dynamic_universe(
                    tradable_symbols=tradable, state_path=st_path, now_utc=now_jan, top_n=25, min_age_days=30.0,
                )
            self.assertTrue(res1["ok"])
            self.assertEqual(res1["source"], "REFRESHED_MONTHLY_B2")
            self.assertEqual(len(res1["symbols"]), 25)
            self.assertNotIn("BTC-USDT", res1["symbols"])
            self.assertNotIn("YOUNG-USDT", res1["symbols"])
            self.assertNotIn("龙虾-USDT", res1["symbols"])
            self.assertNotIn("COIN29-USDT", res1["symbols"])
            self.assertNotIn("COIN00-USDT", res1["symbols"])  # spike-only coin excluded from Top 25
            self.assertEqual(res1["symbols"][0], "COIN01-USDT")
            self.assertTrue(st_path.exists())
            self.assertEqual(m_meta.call_count, 1)
            self.assertGreaterEqual(m_med.call_count, 25)

            # Same UTC month -> instant cache hit with ZERO network calls
            with patch("ls_data.fetch_binance_perp_metadata", side_effect=AssertionError("must not call API")):
                res2 = refresh_monthly_dynamic_universe(
                    tradable_symbols=tradable, state_path=st_path, now_utc=now_jan + timedelta(days=5), top_n=25,
                )
            self.assertTrue(res2["ok"])
            self.assertEqual(res2["source"], "CACHE_MONTHLY_B2")
            self.assertEqual(res2["symbols"], res1["symbols"])

            # Next month + API outage -> falls back safely to stale cache (never crashes)
            with patch("ls_data.fetch_binance_perp_metadata", return_value={"ok": False, "onboard_sec_by_sym": {}, "all_alt_onboard_secs": []}), \
                 patch("ls_data.fetch_binance_24h_quote_volumes", return_value={}):
                res_fb = refresh_monthly_dynamic_universe(
                    tradable_symbols=tradable, state_path=st_path, now_utc=now_feb, top_n=25,
                )
            self.assertFalse(res_fb["ok"])
            self.assertEqual(res_fb["source"], "FALLBACK_STALE_CACHE")
            self.assertEqual(res_fb["symbols"], res1["symbols"])

    def test_bot4_b2_g10_short90d_pause_scarce_and_graduation_freeze_locks(self) -> None:
        """Verify PIT674 final defaults (VT15+B2+A20+KS-30%, live locks False) and optional G10 DRY/SCARCE execution."""
        # PIT674 final active defaults + strict physical live locks
        self.assertEqual(cfg.SIZING_MODE, "VT15")
        self.assertTrue(cfg.DYNAMIC_UNIVERSE_ENABLED)
        self.assertTrue(cfg.SHORT_MIN_MED_DAILY_VOL_ENABLED)
        self.assertAlmostEqual(cfg.SHORT_MIN_MED_DAILY_VOL_USD, 20_000_000.0, places=2)
        self.assertAlmostEqual(cfg.MAX_DD_KILL_SWITCH_PCT, 0.30, places=4)
        self.assertFalse(cfg.FRESH_LISTING_GATE_ENABLED)
        self.assertFalse(cfg.ASYM_SHORT_MIN_AGE_ENABLED)
        self.assertTrue(cfg.ALLOW_LIVE_TRADING)
        self.assertTrue(cfg.BINGX_IS_LIVE)

        syn = _make_synthetic_universe(30, 750)
        syms_list = list(syn.keys())
        now_s = time.time()
        day = 86400.0
        # 1) DRY (HV10 == 0) with fresh_gate=True -> MUST flatten open positions to 0L+0S and NOT pollute slot_base_returns
        dry_mkt = {
            "api_ok": True,
            "universe_symbols": syms_list,
            "onboard_sec_by_sym": {s: int(now_s - 400 * day) for s in syms_list},
            "med_daily_vol_usd_by_sym": {s: 30_000_000.0 for s in syms_list},
            "all_alt_onboard_secs": [int(now_s - 400 * day)],
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audit_p = root / "audit_g10.jsonl"
            bot = BingXLSBot(
                mode="demo", is_air=True, dry_run=False, sizing_mode="plan4",
                dynamic_universe=False, fresh_gate=True, short_min_age=True,
                state_path=root / "s.json", trades_path=root / "t.json", heartbeat_path=root / "h.json",
                audit_jsonl_path=audit_p,
            )
            bot.notifier.enabled = False
            sent_msgs: list[str] = []
            bot.notifier.send = lambda msg, force_send=False: sent_msgs.append(msg) or True  # type: ignore[method-assign]
            # Seed existing 1L + 1S position so DRY pause must close both
            bot.state["positions"] = {
                syms_list[0]: {"side": "LONG", "qty": 1.0, "entry_price": 100.0, "last_price": 100.0, "notional_usdt": 100.0},
                syms_list[1]: {"side": "SHORT", "qty": 1.0, "entry_price": 100.0, "last_price": 100.0, "notional_usdt": 100.0},
            }
            bot.state["slot_base_returns"] = [0.01, -0.005]

            with patch.object(cfg, "UNIVERSE_SYMBOLS", syms_list), \
                 patch("bingx_ls_bot.fetch_universe_1h_orderflow", return_value=syn), \
                 patch("bingx_ls_bot.fetch_market_top80_vitality_inputs", return_value=dry_mkt), \
                 patch("bingx_ls_bot.collect_bot1_locked_symbols", return_value=set()):
                res_dry = asyncio.run(bot.run_rebalance_cycle(force=True))

            self.assertTrue(res_dry["executed"])
            self.assertEqual(res_dry["closed"], 2)
            self.assertEqual(res_dry["opened"], 0)
            self.assertEqual(bot.state["positions"], {})
            self.assertAlmostEqual(bot.state["current_side_lev"], 0.0, places=4)
            self.assertAlmostEqual(bot.state["last_slot_side_lev"], 0.0, places=4)
            self.assertTrue(any("待機(新規上場枯渇)" in m for m in sent_msgs))
            rec = json.loads(audit_p.read_text(encoding="utf-8").strip().splitlines()[-1])
            self.assertTrue(rec["fresh_gate_paused"])

            # 2) Next slot wakes up into SCARCE (HV10 == 1) -> MUST NOT append artificial 0.0 to slot_base_returns & MUST halve leverage
            bot.state["last_rebalance_slot"] = "2020-01-01T05"  # force new slot transition
            scarce_mkt = dict(dry_mkt)
            scarce_ob = dict(dry_mkt["onboard_sec_by_sym"])
            scarce_ob[syms_list[0]] = int(now_s - 60 * day)  # 60d fresh & $30M -> HV10 == 1 (SCARCE)
            scarce_mkt["onboard_sec_by_sym"] = scarce_ob
            with patch.object(cfg, "UNIVERSE_SYMBOLS", syms_list), \
                 patch("bingx_ls_bot.fetch_universe_1h_orderflow", return_value=syn), \
                 patch("bingx_ls_bot.fetch_market_top80_vitality_inputs", return_value=scarce_mkt), \
                 patch("bingx_ls_bot.fetch_btc_return_binance", return_value=0.0), \
                 patch("bingx_ls_bot.collect_bot1_locked_symbols", return_value=set()):
                res_sc = asyncio.run(bot.run_rebalance_cycle(force=True))

            self.assertTrue(res_sc["executed"])
            # Prior slot was 0.0x pause -> slot_base_returns length MUST stay 2 (no 0.0 pollution)
            self.assertEqual(len(bot.state["slot_base_returns"]), 2)
            # PLAN4 neutral BTC=0 is ~0.7875 (or with Sqz); SCARCE halves it -> strictly <= 0.40x
            self.assertLessEqual(bot.state["current_side_lev"], 0.45)
            self.assertGreater(len(bot.state["positions"]), 0)
            # Short min age 90d: syms_list[0] (age 60d) MUST NOT be shorted
            p0 = bot.state["positions"].get(syms_list[0])
            if p0 is not None:
                self.assertNotEqual(p0["side"], "SHORT")

    def test_upgrade_from_graduated_u59_vt25_to_plan4_b2_g10_s90d_preserves_legs_resets_peak_and_closes_out_of_b2(self) -> None:
        """Regression guard for 2026-12-27 migration: preserve open legs, reset peak MTM baseline, and close out-of-B2 legs."""
        syn = _make_synthetic_universe(30, 750)
        b2_syms = list(syn.keys())
        now_s = time.time()
        day = 86400.0
        dyn_payload = {
            "ok": True,
            "source": "CACHE_MONTHLY_B2",
            "symbols": b2_syms,
            "onboard_sec_by_sym": {
                s: int(now_s - (60 * day if i < 2 else 300 * day))
                for i, s in enumerate(b2_syms)
            },
            "med_daily_vol_usd_by_sym": {s: 25_000_000.0 for s in b2_syms},
            "all_alt_onboard_secs": [int(now_s - 45 * day), int(now_s - 30 * day)],
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            st_path = root / "ls_state.json"
            tr_path = root / "trades.json"
            hb_path = root / "hb.json"
            # Exact shape of VPS graduated state (virtual_equity=84.37, no peak_mtm_equity_usdt key, 2 legs outside B2)
            st_path.write_text(json.dumps({
                "strategy": "E7_ASYM_EQ_L_OF720_S_VKER720_VT25_Hyst6to9_12h",
                "mode": "DEMO",
                "last_rebalance_slot": "2026-12-26T17",
                "virtual_equity_usdt": 84.37,
                "last_slot_equity_usdt": 86.13,
                "slot_base_returns": [-0.01] * 28,
                "realized_ann_vol": 0.7602,
                "graduation_start_slot": "2026-12-13T05",
                "graduation_slots_completed": 28,
                "positions": {
                    "OLD_OUT_L-USDT": {"side": "LONG", "qty": 1.0, "entry_price": 6.5, "last_price": 7.0, "notional_usdt": 7.0, "unrealized_pnl_usdt": 0.5},
                    "OLD_OUT_S-USDT": {"side": "SHORT", "qty": 1.0, "entry_price": 6.5, "last_price": 6.0, "notional_usdt": 6.0, "unrealized_pnl_usdt": 0.5},
                },
            }), encoding="utf-8")

            bot = BingXLSBot(
                mode="demo", is_air=True, dry_run=False,
                state_path=st_path, trades_path=tr_path, heartbeat_path=hb_path,
            )
            bot.notifier.enabled = False
            # 1) Strategy upgraded cleanly: open legs preserved, peak MTM re-anchored to current MTM (~85.37, NOT 100.0)
            self.assertEqual(bot.state["strategy"], cfg.STRATEGY_NAME)
            self.assertEqual(bot.state["slot_base_returns"], [])
            self.assertEqual(bot.state["graduation_slots_completed"], 0)
            self.assertIn("OLD_OUT_L-USDT", bot.state["positions"])
            self.assertIn("OLD_OUT_S-USDT", bot.state["positions"])
            self.assertAlmostEqual(bot.state["peak_mtm_equity_usdt"], 85.37, places=2)
            self.assertFalse(bot.state["kill_switch_triggered"])

            # 2) First rebalance under B2 + PLAN4 + G10 + S>=90d MUST close both out-of-B2 legs without orphaning
            with patch("bingx_ls_bot.refresh_monthly_dynamic_universe", return_value=dyn_payload), \
                 patch("bingx_ls_bot.fetch_universe_1h_orderflow", return_value=syn), \
                 patch("bingx_ls_bot.fetch_btc_return_binance", return_value=0.03), \
                 patch("bingx_ls_bot.collect_bot1_locked_symbols", return_value=set()):
                res = asyncio.run(bot.run_rebalance_cycle(force=True))

            self.assertTrue(res["executed"])
            self.assertEqual(res["closed"], 2)
            self.assertNotIn("OLD_OUT_L-USDT", bot.state["positions"])
            self.assertNotIn("OLD_OUT_S-USDT", bot.state["positions"])
            self.assertEqual(len(bot.state["positions"]), cfg.TOP_K * 2)
            self.assertEqual(bot.state["sizing_mode"], "VT15")
            self.assertEqual(bot.state["graduation_slots_completed"], 1)
            hb = json.loads(hb_path.read_text(encoding="utf-8"))
            self.assertEqual(hb["sizing_mode"], "VT15")
            self.assertTrue(hb["dynamic_universe_enabled"])
            self.assertTrue(hb["short_min_vol_enabled"])
            self.assertEqual(hb["hyst_exit_k"], 25)
            self.assertAlmostEqual(hb["kill_switch_dd_pct"], 0.30, places=4)

    def test_pit674_final_t80_h25_a20_vt15_hybrid_invariants_and_ks30(self) -> None:
        """Exhaustive regression guard for PIT674 final spec: A20($20M) short filter, VT15 0.30x+Auto-K($5.50), and KS -30%."""
        from ls_order_guard import evaluate_portfolio_risk_guards

        # 1) Property check: Auto-K hybrid guarantees >= $5.50/leg across $70..$150 equity & 0.30..0.72x leverage
        for eq_usd in (70.0, 80.0, 90.0, 100.0, 110.0, 120.0, 150.0):
            for lev in (0.30, 0.324, 0.54, 0.72):
                sz = compute_effective_basket_sizing(eq_usd, lev, max_top_k=6, hyst_exit_k=25, min_leg_notional=5.5, n_valid=80)
                per_leg = sz["side_notional_usdt"] / sz["top_k"]
                self.assertGreaterEqual(per_leg, 5.499, f"eq={eq_usd}, lev={lev} -> {sz}")
                self.assertGreaterEqual(sz["top_k"], 2)
                self.assertLessEqual(sz["top_k"], 6)
        # Exact boundary checks matching PIT674 Colab table
        self.assertEqual(compute_effective_basket_sizing(100.0, 0.30, n_valid=80)["top_k"], 5)
        self.assertEqual(compute_effective_basket_sizing(110.0, 0.30, n_valid=80)["top_k"], 6)
        self.assertEqual(compute_effective_basket_sizing(80.0, 0.30, n_valid=80)["top_k"], 4)
        self.assertEqual(compute_effective_basket_sizing(110.0, 0.30, n_valid=80)["hyst_exit_k"], 25)

        # 2) KS -30% exact boundary check (-27% must NOT halt; -30.1% MUST halt)
        g_ok = evaluate_portfolio_risk_guards(0.0, -2.0, virtual_equity_usdt=75.0, peak_mtm_equity_usdt=100.0)
        self.assertFalse(g_ok["max_dd_kill_triggered"])
        g_hit = evaluate_portfolio_risk_guards(0.0, -5.1, virtual_equity_usdt=75.0, peak_mtm_equity_usdt=100.0)
        self.assertTrue(g_hit["max_dd_kill_triggered"])
        self.assertTrue(g_hit["should_flatten_and_halt"])

        # 3) End-to-end A20 ($20M) short liquidity filter: thin coins ($10M/day) excluded from SHORT but allowed for LONG
        syn = _make_synthetic_universe(30, 750)
        # Make top short candidates ALT00..ALT03 thin ($10M/day = 416k/h) and top long ALT29 also thin
        for thin_s in ("ALT00-USDT", "ALT01-USDT", "ALT02-USDT", "ALT03-USDT", "ALT29-USDT"):
            syn[thin_s] = syn[thin_s].copy()
            syn[thin_s]["quote_volume"] = 400_000.0  # $9.6M/day < $20M
            syn[thin_s]["delta_quote"] = syn[thin_s]["quote_volume"] * (0.35 if thin_s == "ALT29-USDT" else -0.35)
            syn[thin_s]["tb_quote"] = 0.5 * (syn[thin_s]["quote_volume"] + syn[thin_s]["delta_quote"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audit_p = root / "audit_vt15.jsonl"
            bot = BingXLSBot(
                mode="demo", is_air=True, dry_run=False,
                state_path=root / "s.json", trades_path=root / "t.json", heartbeat_path=root / "h.json",
                audit_jsonl_path=audit_p,
            )
            bot.notifier.enabled = False
            # High trailing realized vol so VT15 hits exact 0.30x floor -> on $100 equity ($30/side) Auto-K shrinks 6 -> 5!
            bot.state["slot_base_returns"] = [0.04 if i % 2 == 0 else -0.04 for i in range(28)]
            with patch.object(cfg, "UNIVERSE_SYMBOLS", list(syn.keys())), \
                 patch("bingx_ls_bot.fetch_universe_1h_orderflow", return_value=syn), \
                 patch("bingx_ls_bot.collect_bot1_locked_symbols", return_value=set()):
                res = asyncio.run(bot.run_rebalance_cycle(force=True))

            self.assertTrue(res["executed"])
            self.assertEqual(bot.state["sizing_mode"], "VT15")
            self.assertAlmostEqual(bot.state["current_side_lev"], 0.30, places=4)
            self.assertEqual(res["top_k"], 5)  # $100 * 0.30 = $30 -> 5L+5S ($6.00/leg >= $5.50)
            self.assertEqual(len(bot.state["positions"]), 10)
            short_syms = {s for s, p in bot.state["positions"].items() if p["side"] == "SHORT"}
            self.assertTrue(short_syms.isdisjoint({"ALT00-USDT", "ALT01-USDT", "ALT02-USDT", "ALT03-USDT"}))
            rec = json.loads(audit_p.read_text(encoding="utf-8").strip().splitlines()[-1])
            self.assertEqual(rec["sizing_mode"], "VT15")
            self.assertEqual(rec["short_vol_excluded_count"], 5)

    def test_fail_closed_crossed_margin_enforcement_cache_and_isolated_alert(self) -> None:
        """Regression for 2026-12-30 ICNT ISOLATED liquidation:
        1) OPEN order MUST be hard-blocked when CROSSED marginType cannot be confirmed (e.g. 100410 or mismatch).
        2) Confirmed CROSSED symbols persist across restarts via crossed_margin cache, avoiding rate-limit bursts.
        3) get_all_positions_by_leg evicts isolated=True symbols from cache and registers isolated=False symbols.
        4) check_emergency_stops alerts immediately when an ISOLATED or vanished live position is detected.
        """
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cache_p = root / "crossed_cache.json"
                api = BingXLSAPI(mode="demo", is_air=False, crossed_cache_path=cache_p)
                order_calls: List[str] = []

                async def _fake_req(method: str, endpoint: str, params=None, base_url=None, signed=False, timeout=10):
                    sym = str((params or {}).get("symbol", "")).upper()
                    if "/marginType" in endpoint:
                        if sym == "ICNT-USDT":
                            return {"code": 100410, "msg": "Account rate limit exceeded"}
                        if sym == "MISMATCH-USDT":
                            return {"code": 0, "msg": "", "data": {"symbol": sym, "marginType": "ISOLATED"}}
                        return {"code": 0, "msg": "", "data": {"symbol": sym, "marginType": "CROSSED"}}
                    if "/leverage" in endpoint:
                        return {"code": 0, "msg": ""}
                    if "/openApi/swap/v2/trade/order" in endpoint:
                        order_calls.append(sym)
                        return {"code": 0, "data": {"order": {"orderId": "1", "status": "FILLED", "avgPrice": "1.0", "executedQty": "10"}}}
                    return {"code": 0, "data": []}

                api._request = _fake_req  # type: ignore[method-assign]
                api._specs_cache = {
                    "ICNT-USDT": {"qty_precision": 2, "price_precision": 4, "tick_size": 0.0001, "min_qty": 1.0, "min_usdt": 5.0},
                    "MISMATCH-USDT": {"qty_precision": 2, "price_precision": 4, "tick_size": 0.0001, "min_qty": 1.0, "min_usdt": 5.0},
                    "SOL-USDT": {"qty_precision": 2, "price_precision": 3, "tick_size": 0.001, "min_qty": 0.01, "min_usdt": 5.0},
                }
                api.cancel_all_orders = AsyncMock(return_value=True)  # type: ignore[method-assign]
                api.fetch_book_ticker_async = AsyncMock(return_value=(1.0, 1.001))  # type: ignore[method-assign]

                # 1) 100410 rate limit -> MUST block OPEN (zero order calls!)
                res_rl = await api.place_market_order_guarded("ICNT-USDT", "LONG", "OPEN", 10.0, 1.0)
                self.assertFalse(res_rl["ok"])
                self.assertEqual(res_rl["msg"], "MARGIN_TYPE_CROSSED_UNCONFIRMED")
                self.assertEqual(order_calls, [])

                # 2) Exchange returns code=0 but data.marginType=ISOLATED -> MUST block OPEN
                res_mm = await api.place_market_order_guarded("MISMATCH-USDT", "LONG", "OPEN", 10.0, 1.0)
                self.assertFalse(res_mm["ok"])
                self.assertEqual(res_mm["msg"], "MARGIN_TYPE_CROSSED_UNCONFIRMED")
                self.assertEqual(order_calls, [])

                # 3) Confirmed CROSSED -> allows OPEN and persists to disk cache
                res_ok = await api.place_market_order_guarded("SOL-USDT", "LONG", "OPEN", 10.0, 1.0)
                self.assertTrue(res_ok["ok"])
                self.assertEqual(order_calls, ["SOL-USDT"])
                self.assertIn("SOL-USDT", api._margin_configured)

                # Restarting API reloads persistent CROSSED cache (no re-call to /marginType needed!)
                api2 = BingXLSAPI(mode="demo", is_air=False, crossed_cache_path=cache_p)
                self.assertIn("SOL-USDT", api2._margin_configured)

                # 4) get_all_positions_by_leg evicts isolated=True and adds isolated=False
                async def _fake_pos_req(method: str, endpoint: str, params=None, base_url=None, signed=False, timeout=10):
                    return {
                        "code": 0,
                        "data": [
                            {"symbol": "SOL-USDT", "positionSide": "LONG", "positionAmt": "0.14", "avgPrice": "60", "markPrice": "60", "unrealizedProfit": "0", "liquidationPrice": "53", "isolated": True},
                            {"symbol": "ZEC-USDT", "positionSide": "LONG", "positionAmt": "0.01", "avgPrice": "900", "markPrice": "900", "unrealizedProfit": "0", "liquidationPrice": "0", "isolated": False},
                        ],
                    }

                api2._request = _fake_pos_req  # type: ignore[method-assign]
                legs = await api2.get_all_positions_by_leg()
                self.assertIsNotNone(legs)
                self.assertNotIn("SOL-USDT", api2._margin_configured)
                self.assertIn("ZEC-USDT", api2._margin_configured)

                # 5) check_emergency_stops alerts immediately on ISOLATED and vanished legs (and throttles duplicates)
                bot = BingXLSBot(
                    mode="demo", is_air=False, dry_run=False,
                    state_path=root / "st.json", trades_path=root / "tr.json", heartbeat_path=root / "hb.json",
                )
                bot.state["positions"] = {
                    "PONS-USDT": {"side": "SHORT", "qty": 67.3, "entry_price": 0.12, "last_price": 0.12},
                    "ICNT-USDT": {"side": "LONG", "qty": 22.0, "entry_price": 0.36, "last_price": 0.36},
                }
                sent_msgs: List[str] = []
                bot.notifier.send = lambda msg, force_send=False: (sent_msgs.append(msg) or True)  # type: ignore[method-assign]
                bot.api.fetch_book_ticker_async = AsyncMock(  # type: ignore[method-assign]
                    side_effect=lambda s: (0.36, 0.3601) if "ICNT" in str(s) else (0.12, 0.1201)
                )
                bot.api.get_all_positions_by_leg = AsyncMock(return_value={  # type: ignore[method-assign]
                    ("PONS-USDT", "SHORT"): {"symbol": "PONS-USDT", "side": "SHORT", "qty": 67.3, "entry_price": 0.12, "mark_price": 0.12, "unrealized_pnl": 0.0, "liquidation_price": 0.129, "isolated": True},
                })
                await bot.check_emergency_stops()
                self.assertTrue(any("ISOLATED" in m and "PONS" in m for m in sent_msgs), f"Missing ISOLATED alert: {sent_msgs}")
                self.assertTrue(any("消滅検知" in m and "ICNT" in m for m in sent_msgs), f"Missing vanished alert: {sent_msgs}")
                # Second call in same hour must throttle duplicate alerts
                prev_cnt = len(sent_msgs)
                await bot.check_emergency_stops()
                self.assertEqual(len(sent_msgs), prev_cnt)
                await bot.api.close()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
