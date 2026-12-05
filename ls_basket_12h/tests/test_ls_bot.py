# -*- coding: utf-8 -*-
"""Unit tests for BingX Bot #4 (ls_basket_12h) & Bot #1 mutual exclusion lock (unittest)."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

LS_DIR = Path(__file__).resolve().parent.parent
PARENT_DIR = LS_DIR.parent
for p in (str(LS_DIR), str(PARENT_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import ls_config as cfg
from bingx_ls_api import compute_qty_for_notional
from bingx_ls_bot import BingXLSBot, collect_bot1_locked_symbols
from ls_strategy import (
    compute_symbol_features,
    plan_rebalance_actions,
    select_rebalance_targets,
)
from symbol_universe import is_ls_basket_active_symbol


def _make_synthetic_universe(n_syms: int = 16, n_bars: int = 200) -> dict[str, pd.DataFrame]:
    rng = np.random.default_rng(42)
    ts = 1_700_000_000 + np.arange(n_bars, dtype=np.int64) * 3600
    out = {}
    for i in range(n_syms):
        sym = f"ALT{i:02d}-USDT"
        drift = -0.0008 + 0.00012 * i
        noise = rng.normal(0.0, 0.01 + 0.001 * (i % 4), size=n_bars)
        c = 100.0 * np.exp(np.cumsum(drift + noise))
        qv = np.full(n_bars, 1_000_000.0)
        dr = np.clip(-0.15 + 0.02 * i, -0.4, 0.4)
        dq = qv * dr
        tbq = 0.5 * (qv + dq)
        out[sym] = pd.DataFrame({
            "ts_utc": ts, "open": c, "high": c * 1.005, "low": c * 0.995, "close": c,
            "volume": qv / c, "quote_volume": qv, "trades": np.full(n_bars, 500),
            "tb_base": tbq / c, "tb_quote": tbq, "delta_quote": dq,
        })
    return out


class TestBingXLSBot(unittest.TestCase):
    def test_feature_ranking_and_hysteresis_selection(self) -> None:
        data = _make_synthetic_universe(16, 200)
        feats = compute_symbol_features(data)
        self.assertEqual(len(feats), 16)

        sel1 = select_rebalance_targets(feats, top_k=4, hyst_exit_k=6, side_notional=30.0, min_leg_notional=5.5)
        self.assertTrue(sel1["ready"])
        self.assertEqual(len(sel1["long_targets"]), 4)
        self.assertEqual(len(sel1["short_targets"]), 4)
        self.assertTrue(set(sel1["long_targets"].keys()).isdisjoint(set(sel1["short_targets"].keys())))
        self.assertAlmostEqual(sum(v["notional_usdt"] for v in sel1["long_targets"].values()), 30.0, delta=0.05)
        self.assertAlmostEqual(sum(v["notional_usdt"] for v in sel1["short_targets"].values()), 30.0, delta=0.05)
        for v in list(sel1["long_targets"].values()) + list(sel1["short_targets"].values()):
            self.assertGreaterEqual(v["notional_usdt"], 5.49)

        rank5_sym = sel1["ranked_symbols"][4]
        sel2 = select_rebalance_targets(feats, current_long_syms=[rank5_sym], top_k=4, hyst_exit_k=6)
        self.assertIn(rank5_sym, sel2["long_targets"])

    def test_dynamic_f7_exclusion_lock(self) -> None:
        data = _make_synthetic_universe(16, 200)
        feats = compute_symbol_features(data, excluded_symbols={"ALT15-USDT", "ALT00-USDT"})
        self.assertNotIn("ALT15-USDT", feats)
        self.assertNotIn("ALT00-USDT", feats)
        sel = select_rebalance_targets(feats, top_k=4, hyst_exit_k=6)
        self.assertNotIn("ALT15-USDT", sel["long_targets"])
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
        syn = _make_synthetic_universe(16, 200)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            st_path = root / "ls_state.json"
            tr_path = root / "trades_history.json"
            hb_path = root / "bot_heartbeat.json"
            with patch("bingx_ls_bot.fetch_universe_1h_orderflow", return_value=syn), \
                 patch("bingx_ls_bot.collect_bot1_locked_symbols", return_value={"ALT15-USDT"}):
                bot = BingXLSBot(mode="demo", is_air=True, dry_run=False, state_path=st_path, trades_path=tr_path, heartbeat_path=hb_path)
                bot.notifier.enabled = False
                res = asyncio.run(bot.run_rebalance_cycle(force=True))
                self.assertTrue(res["executed"])
                self.assertEqual(res["opened"], 8)
                saved = json.loads(st_path.read_text(encoding="utf-8"))
                self.assertEqual(len(saved["positions"]), 8)
                self.assertNotIn("ALT15-USDT", saved["positions"])
                self.assertTrue(hb_path.exists())

    def test_physical_live_lock_and_qty(self) -> None:
        self.assertFalse(cfg.ALLOW_LIVE_TRADING)
        self.assertFalse(cfg.BINGX_IS_LIVE)
        q = compute_qty_for_notional(10.0, 7.5, {"qty_precision": 2, "min_qty": 0.1, "min_usdt": 5.0})
        self.assertAlmostEqual(q, 0.75, places=6)


if __name__ == "__main__":
    unittest.main()
