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

    def test_ls_basket_pending_symbols_lock_and_ttl(self):
        import time as _time
        from symbol_universe import get_ls_basket_active_symbols, is_ls_basket_active_symbol

        with tempfile.TemporaryDirectory() as tmpdir:
            st = Path(tmpdir) / "ls_state.json"
            now = _time.time()
            st.write_text(
                json.dumps({
                    "active_symbols": ["HYPE-USDT"],
                    "positions": {"NEAR-USDT": {"side": "LONG", "qty": 2.0}},
                    "pending_symbols": ["LINK-USDT", "XRP-USDT"],
                    "pending_symbols_updated_at": now,
                }),
                encoding="utf-8",
            )
            active = get_ls_basket_active_symbols(state_path=st, pending_ttl_sec=600.0)
            self.assertEqual(active, {"HYPE-USDT", "NEAR-USDT", "LINK-USDT", "XRP-USDT"})
            self.assertTrue(is_ls_basket_active_symbol("LINK-USDT", state_path=st))

            # Expired pending_symbols must NOT deadlock Bot #1
            st.write_text(
                json.dumps({
                    "active_symbols": ["HYPE-USDT"],
                    "positions": {},
                    "pending_symbols": ["LINK-USDT"],
                    "pending_symbols_updated_at": now - 900.0,
                }),
                encoding="utf-8",
            )
            active_exp = get_ls_basket_active_symbols(state_path=st, pending_ttl_sec=600.0)
            self.assertEqual(active_exp, {"HYPE-USDT"})
            self.assertFalse(is_ls_basket_active_symbol("LINK-USDT", state_path=st))

    def test_real_trade_tracker_excludes_and_purges_bot4_ls_basket_closes(self):
        """Regression for 2026-12-06 OP-USDT double-counting incident:
        Bot #1 income sync must exclude Bot #4 closes (both normal RANK_EXIT and delayed EXTERNAL_CLOSE)
        and purge any previously mis-synced API-external Bot #4 rows while preserving genuine Bot #1 trades."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            trades_file = tmp_path / "real_trades_history.json"
            trades_csv = tmp_path / "trades_history.csv"
            daily_csv = tmp_path / "daily_performance.csv"
            ls_trades_file = tmp_path / "ls_trades_history.json"

            # Actual Bot #4 trades_history records (OP RANK_EXIT + XRP delayed EXTERNAL_CLOSE)
            ls_trades_file.write_text(
                json.dumps([
                    {
                        "symbol": "OP-USDT",
                        "side": "LONG",
                        "qty": 146.0,
                        "entry_price": 0.05984,
                        "exit_price": 0.06546,
                        "gross_pnl_usdt": 0.8205,
                        "est_net_pnl_usdt": 0.813,
                        "reason": "RANK_EXIT",
                        "opened_at_jst": "2026-12-05 10:52:18",
                        "closed_at_jst": "2026-12-06 21:05:01",
                    },
                    {
                        "symbol": "XRP-USDT",
                        "side": "SHORT",
                        "qty": 14.0,
                        "entry_price": 0.7113,
                        "exit_price": 0.769,
                        "gross_pnl_usdt": -0.8078,
                        "est_net_pnl_usdt": -0.8163,
                        "reason": "EXTERNAL_CLOSE",
                        "opened_at_jst": "2026-12-05 10:52:18",
                        "closed_at_jst": "2026-12-07 09:05:07",
                    },
                ], ensure_ascii=False),
                encoding="utf-8",
            )

            # Seed Bot #1 history: 1 genuine Bot #1 close + 1 mis-synced Bot #4 OP-USDT close
            seed_trades = [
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
                {
                    "timestamp": "2026-12-06T12:05:04+00:00",
                    "symbol": "OP-USDT",
                    "side": "LONG",
                    "action": "CLOSE",
                    "price": 0.0,
                    "qty": 0.0,
                    "pnl": 0.8078685,
                    "gross_pnl": 0.82052,
                    "fee": -0.0126515,
                    "tranId": "777001",
                    "note": "取引所API直接取得決済 (Close Long: 手動損切り/外部決済自動同期)",
                },
            ]
            trades_file.write_text(json.dumps(seed_trades, ensure_ascii=False), encoding="utf-8")

            # Incoming BingX income contains:
            # 1) Bot #4 OP-USDT RANK_EXIT (2026-12-06 12:05:04 UTC = 21:05:04 JST) -> MUST SKIP
            # 2) Bot #4 XRP-USDT EXTERNAL_CLOSE occurred 5h before rebalance (2026-12-06 19:00 UTC) -> MUST SKIP
            # 3) Genuine Bot #1 SUI-USDT manual close -> MUST KEEP
            from datetime import datetime, timezone
            op_ms = int(datetime(2026, 12, 6, 12, 5, 4, tzinfo=timezone.utc).timestamp() * 1000)
            xrp_ms = int(datetime(2026, 12, 6, 19, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
            sui_ms = int(datetime(2026, 12, 7, 2, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)

            mock_income = {
                "code": 0,
                "data": [
                    {"symbol": "OP-USDT", "incomeType": "REALIZED_PNL", "income": "0.82052", "time": op_ms, "tranId": "777001", "tradeId": "101", "info": "Close Long"},
                    {"symbol": "XRP-USDT", "incomeType": "REALIZED_PNL", "income": "-0.81", "time": xrp_ms, "tranId": "777002", "tradeId": "102", "info": "Close Short"},
                    {"symbol": "SUI-USDT", "incomeType": "REALIZED_PNL", "income": "0.42", "time": sui_ms, "tranId": "777003", "tradeId": "103", "info": "Close Short"},
                ],
            }
            fake_creds = {"bingx_demo": {"api_key": "test_key", "secret_key": "test_secret"}}

            with (
                patch.object(tracker, "DATA_DIR", tmp_path),
                patch.object(tracker, "TRADES_FILE", trades_file),
                patch.object(tracker, "TRADES_CSV", trades_csv),
                patch.object(tracker, "DAILY_PERF_CSV", daily_csv),
                patch.object(tracker, "LS_BASKET_TRADES_FILE", ls_trades_file),
                patch.object(tracker, "plot_real_trading_performance", return_value=(None, None)),
                patch.object(bingx_api, "apis_bingx", fake_creds),
                patch.object(bingx_api, "is_air", False),
                patch.object(bingx_api, "_async_bingx_request", new=AsyncMock(return_value=mock_income)),
            ):
                changed = asyncio.run(tracker.sync_real_trades_from_bingx_api(mode="demo"))
                self.assertGreaterEqual(changed, 2)  # 1 purged (OP) + 1 added (SUI)
                after = tracker.load_real_trades()
                syms_after = [t["symbol"] for t in after]
                self.assertIn("ENA-USDT", syms_after)
                self.assertIn("SUI-USDT", syms_after)
                self.assertNotIn("OP-USDT", syms_after)
                self.assertNotIn("XRP-USDT", syms_after)

                persisted = json.loads(trades_file.read_text(encoding="utf-8"))
                self.assertEqual([t["symbol"] for t in persisted], ["ENA-USDT", "SUI-USDT"])


if __name__ == "__main__":
    unittest.main()
