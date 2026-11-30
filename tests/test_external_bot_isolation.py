# -*- coding: utf-8 -*-
"""Unit tests for isolating external bot symbols (e.g. BingX GOLD 2nd bot) from bingx5_46."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bingx5_46_1futures_limit as bot_main
import bingx5_46_2api as bingx_api
import real_trade_tracker as tracker
from symbol_universe import (
    EXTERNAL_BOT_SYMBOLS,
    is_external_bot_symbol,
    is_tradable_symbol,
)


class TestExternalBotIsolation(unittest.TestCase):
    def test_symbol_universe_marks_gold_as_external(self):
        self.assertIn("NCCOGOLD2USD-USDT", EXTERNAL_BOT_SYMBOLS)
        self.assertTrue(is_external_bot_symbol("NCCOGOLD2USD-USDT"))
        self.assertTrue(is_external_bot_symbol("nccogold2usd_usdt"))
        self.assertTrue(is_external_bot_symbol("NCCOGOLD2USD"))
        self.assertFalse(is_external_bot_symbol("HYPE-USDT"))
        self.assertFalse(is_external_bot_symbol("BTC-USDT"))
        self.assertFalse(is_external_bot_symbol(""))
        self.assertFalse(is_tradable_symbol("NCCOGOLD2USD-USDT"))

    def test_fetch_all_position_symbols_and_dict_exclude_external_bot(self):
        mock_response = {
            "code": 0,
            "data": [
                {
                    "symbol": "NCCOGOLD2USD-USDT",
                    "positionAmt": "0.0041",
                    "positionSide": "LONG",
                    "avgPrice": "3670.38",
                    "unrealizedProfit": "0.02",
                },
                {
                    "symbol": "HYPE-USDT",
                    "positionAmt": "0.25",
                    "positionSide": "SHORT",
                    "avgPrice": "65.50",
                    "unrealizedProfit": "0.15",
                },
            ],
        }
        fake_creds = {"bingx_demo": {"api_key": "test_key", "secret_key": "test_secret"}}
        with (
            patch.object(bingx_api, "apis_bingx", fake_creds),
            patch.object(bingx_api, "is_air", False),
            patch.object(bingx_api, "_async_bingx_request", new=AsyncMock(return_value=mock_response)),
        ):
            syms = asyncio.run(bingx_api.fetch_all_position_symbols_bingx(mode="demo"))
            self.assertEqual(syms, ["HYPE-USDT"])

            pos_map = asyncio.run(bingx_api.fetch_all_positions_dict_bingx(mode="demo"))
            self.assertIsNotNone(pos_map)
            assert pos_map is not None
            self.assertEqual(list(pos_map.keys()), ["HYPE-USDT"])
            # 1号機監視から除外しつつ、枠共有用カウントでは1枠として認識される
            self.assertEqual(bingx_api.get_last_external_bot_positions_count(), 1)
            self.assertEqual(bingx_api.count_external_bot_positions_bingx(), 1)

            # Optional opt-out still allows raw inspection if explicitly requested
            raw_syms = asyncio.run(
                bingx_api.fetch_all_position_symbols_bingx(mode="demo", exclude_external_bots=False)
            )
            self.assertCountEqual(raw_syms, ["HYPE-USDT", "NCCOGOLD2USD-USDT"])

    def test_count_external_bot_positions_fallback_to_gold_state_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state_gold.json"
            state_path.write_text(
                json.dumps({"position": {"side": "long", "qty": 0.0041}}),
                encoding="utf-8",
            )
            with patch.object(bingx_api, "is_air", True):
                self.assertEqual(
                    bingx_api.count_external_bot_positions_bingx(gold_state_file=state_path),
                    1,
                )
            state_path.write_text(json.dumps({"position": None}), encoding="utf-8")
            with patch.object(bingx_api, "is_air", True):
                self.assertEqual(
                    bingx_api.count_external_bot_positions_bingx(gold_state_file=state_path),
                    0,
                )

    def test_flatten_all_positions_never_flattens_external_bot_symbol(self):
        with (
            patch.object(
                bingx_api,
                "fetch_all_position_symbols_bingx",
                new=AsyncMock(return_value=["NCCOGOLD2USD-USDT", "HYPE-USDT"]),
            ),
            patch.object(
                bingx_api,
                "flatten_current_position_bingx",
                new=AsyncMock(return_value=True),
            ) as mock_flatten,
        ):
            ok = asyncio.run(bingx_api.flatten_all_positions_bingx(mode="demo", reason="TEST"))
            self.assertTrue(ok)
            mock_flatten.assert_awaited_once()
            self.assertEqual(mock_flatten.await_args.args[0], "HYPE-USDT")

    def test_audit_and_retain_positions_skips_external_bot_symbol(self):
        symbol_apis = {}
        symbol_params_map = {}
        best_params = {"strategy": "h3b_squeeze_1h"}
        with (
            patch.object(
                bingx_api,
                "fetch_all_position_symbols_bingx",
                new=AsyncMock(return_value=["NCCOGOLD2USD-USDT"]),
            ),
            patch.object(bingx_api, "api_bingx_helper") as mock_helper,
        ):
            apis_out, params_out = asyncio.run(
                bot_main.audit_and_retain_positions(
                    selected_symbols=["HYPE-USDT"],
                    symbol_apis=symbol_apis,
                    symbol_params_map=symbol_params_map,
                    best_params=best_params,
                    mode="demo",
                )
            )
            self.assertNotIn("NCCOGOLD2USD-USDT", apis_out)
            self.assertNotIn("NCCOGOLD2USD-USDT", params_out)
            mock_helper.assert_not_called()

    def test_real_trade_tracker_filters_and_purges_external_bot_trades(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            trades_file = tmp_path / "real_trades_history.json"
            trades_csv = tmp_path / "trades_history.csv"
            daily_csv = tmp_path / "daily_performance.csv"

            seed_trades = [
                {
                    "timestamp": "2026-11-29T18:17:45+00:00",
                    "symbol": "NCCOGOLD2USD-USDT",
                    "side": "LONG",
                    "action": "CLOSE",
                    "price": 3677.51,
                    "qty": 0.0041,
                    "pnl": 0.014,
                    "note": "誤混入テスト",
                },
                {
                    "timestamp": "2026-11-24T05:35:31+00:00",
                    "symbol": "ENA-USDT",
                    "side": "SHORT",
                    "action": "CLOSE",
                    "price": 0.10279,
                    "qty": 146.64,
                    "pnl": -0.0809,
                    "note": "実運用決済",
                },
            ]
            trades_file.write_text(json.dumps(seed_trades, ensure_ascii=False), encoding="utf-8")

            mock_income = {
                "code": 0,
                "data": [
                    {
                        "symbol": "NCCOGOLD2USD-USDT",
                        "incomeType": "REALIZED_PNL",
                        "income": "0.030",
                        "time": 1795976265000,
                        "tranId": "999999",
                        "tradeId": "888888",
                        "info": "Close Long",
                    },
                    {
                        "symbol": "NCCOGOLD2USD-USDT",
                        "incomeType": "TRADING_FEE",
                        "income": "-0.015",
                        "time": 1795976265000,
                        "tranId": "999998",
                        "tradeId": "888888",
                        "info": "Fee",
                    },
                ],
            }
            fake_creds = {"bingx_demo": {"api_key": "test_key", "secret_key": "test_secret"}}

            with (
                patch.object(tracker, "DATA_DIR", tmp_path),
                patch.object(tracker, "TRADES_FILE", trades_file),
                patch.object(tracker, "TRADES_CSV", trades_csv),
                patch.object(tracker, "DAILY_PERF_CSV", daily_csv),
                patch.object(tracker, "plot_real_trading_performance", return_value=(None, None)),
                patch.object(bingx_api, "apis_bingx", fake_creds),
                patch.object(bingx_api, "is_air", False),
                patch.object(bingx_api, "_async_bingx_request", new=AsyncMock(return_value=mock_income)),
            ):
                # load_real_trades hides external bot symbols by default
                loaded = tracker.load_real_trades()
                self.assertEqual([t["symbol"] for t in loaded], ["ENA-USDT"])

                # record_real_trade ignores external bot symbols
                res = tracker.record_real_trade("NCCOGOLD2USD-USDT", "LONG", "CLOSE", 3670.0, 0.0041, 0.01)
                self.assertIsNone(res)

                # sync_real_trades_from_bingx_api purges existing external rows and ignores incoming income
                changed = asyncio.run(tracker.sync_real_trades_from_bingx_api(mode="demo"))
                self.assertEqual(changed, 1)

                persisted = json.loads(trades_file.read_text(encoding="utf-8"))
                self.assertEqual([t["symbol"] for t in persisted], ["ENA-USDT"])


if __name__ == "__main__":
    unittest.main()
