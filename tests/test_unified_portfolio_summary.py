# -*- coding: utf-8 -*-
"""Unit tests for BingX unified_portfolio_summary.py (3-bot combined read-only report)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from unified_portfolio_summary import collect_bingx_portfolio_snapshot, format_summary_message


class TestBingXUnifiedSummary(unittest.TestCase):
    def test_combined_3bot_metrics_and_stale_alert(self) -> None:
        now_utc = datetime(2026, 12, 4, 0, 10, 0, tzinfo=timezone.utc)
        now_ts = now_utc.timestamp()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Data").mkdir(parents=True)
            (root / "gold_1h" / "Data").mkdir(parents=True)
            (root / "sp500_1d" / "Data").mkdir(parents=True)

            # Bot #1 alive, 1 active pos
            (root / "Data" / "bot_heartbeat.json").write_text(
                json.dumps({"timestamp": now_ts - 20, "active_positions_count": 1, "pending_entry_count": 0, "active_symbols": ["HYPE-USDT"]}),
                encoding="utf-8",
            )
            # Bot #1 history: 1 ENTRY (ignored) + 1 CLOSE (+0.50 within 7d) + 1 old CLOSE (-0.20 within 30d)
            (root / "Data" / "real_trades_history.json").write_text(
                json.dumps([
                    {"timestamp": (now_utc - timedelta(days=2)).isoformat(), "action": "ENTRY", "pnl": 0.0},
                    {"timestamp": (now_utc - timedelta(days=2)).isoformat(), "action": "CLOSE", "pnl": 0.50},
                    {"timestamp": (now_utc - timedelta(days=15)).isoformat(), "action": "CLOSE", "pnl": -0.20},
                ]),
                encoding="utf-8",
            )
            # Bot #2 GOLD alive, 1 active pos, 1 win (+0.30)
            (root / "gold_1h" / "Data" / "bot_heartbeat.json").write_text(
                json.dumps({"timestamp": now_ts - 15, "mode": "DEMO"}),
                encoding="utf-8",
            )
            (root / "gold_1h" / "Data" / "state_gold.json").write_text(
                json.dumps({"position": {"side": "long", "entry_price": 3700.0}}),
                encoding="utf-8",
            )
            (root / "gold_1h" / "Data" / "trades_history.json").write_text(
                json.dumps([{"closed_at_jst": "2026-12-03 10:00:00", "est_net_pnl_usdt": 0.30}]),
                encoding="utf-8",
            )
            # Bot #3 SP500 stale (20 min old), loss_streak=1, 1 loss (-0.15)
            (root / "sp500_1d" / "Data" / "bot_heartbeat.json").write_text(
                json.dumps({"timestamp": now_ts - 1200, "mode": "DEMO", "loss_streak": 1}),
                encoding="utf-8",
            )
            (root / "sp500_1d" / "Data" / "state_sp500.json").write_text(json.dumps({"position": None}), encoding="utf-8")
            (root / "sp500_1d" / "Data" / "trades_history.json").write_text(
                json.dumps([{"closed_at_jst": "2026-12-02 09:00:00", "est_net_pnl_usdt": -0.15}]),
                encoding="utf-8",
            )

            snap = collect_bingx_portfolio_snapshot(root, now_utc=now_utc, balance_override={"equity": 70.5, "available": 67.5})
            self.assertEqual(snap["total_slots_used"], 2)
            self.assertEqual(snap["alerts"], ["3号機(SP500)"])
            self.assertEqual(snap["combined_7d"]["count"], 3)
            self.assertAlmostEqual(snap["combined_7d"]["net_pnl"], 0.65, places=4)
            self.assertAlmostEqual(snap["combined_30d"]["net_pnl"], 0.45, places=4)

            msg = format_summary_message(snap, weekly=False)
            self.assertIn("稼働異常検知", msg)
            self.assertIn("2 / 2 枠", msg)
            self.assertIn("+0.65 USDT", msg)

    def test_bot2_data_only_display_and_zero_slot(self) -> None:
        now_utc = datetime(2026, 12, 6, 0, 10, 0, tzinfo=timezone.utc)
        now_ts = now_utc.timestamp()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Data").mkdir(parents=True)
            (root / "gold_1h" / "Data").mkdir(parents=True)
            (root / "sp500_1d" / "Data").mkdir(parents=True)

            (root / "Data" / "bot_heartbeat.json").write_text(
                json.dumps({"timestamp": now_ts - 10, "active_positions_count": 0, "pending_entry_count": 0}),
                encoding="utf-8",
            )
            (root / "Data" / "real_trades_history.json").write_text("[]", encoding="utf-8")
            (root / "gold_1h" / "Data" / "bot_heartbeat.json").write_text(
                json.dumps({
                    "timestamp": now_ts - 10,
                    "mode": "DATA_ONLY",
                    "data_only": True,
                    "candles_15m_rows": 3840,
                    "orderflow_rows": 1005,
                }),
                encoding="utf-8",
            )
            # Even if stale state_gold had a position field, DATA_ONLY consumes 0 shared slots
            (root / "gold_1h" / "Data" / "state_gold.json").write_text(
                json.dumps({"position": {"side": "long", "entry_price": 3700.0}}),
                encoding="utf-8",
            )
            (root / "gold_1h" / "Data" / "trades_history.json").write_text("[]", encoding="utf-8")
            (root / "sp500_1d" / "Data" / "bot_heartbeat.json").write_text(
                json.dumps({"timestamp": now_ts - 10, "mode": "DEMO", "loss_streak": 0}),
                encoding="utf-8",
            )
            (root / "sp500_1d" / "Data" / "state_sp500.json").write_text(json.dumps({"position": None}), encoding="utf-8")
            (root / "sp500_1d" / "Data" / "trades_history.json").write_text("[]", encoding="utf-8")

            snap = collect_bingx_portfolio_snapshot(root, now_utc=now_utc, balance_override={"equity": 99991.9, "available": 99986.7})
            self.assertEqual(snap["total_slots_used"], 0)
            self.assertEqual(snap["alerts"], [])
            self.assertEqual(snap["account_mode"], "DEMO")
            self.assertTrue(snap["bot2"]["data_only"])
            msg = format_summary_message(snap, weekly=False)
            self.assertIn("GOLD/DATA_ONLY", msg)
            self.assertIn("データ収集専用 (15m:3840本 / OF:1005h)", msg)

    def test_hourly_4bot_with_live_reconcile_missing_and_orderflow_health(self) -> None:
        import os

        now_utc = datetime(2026, 12, 6, 10, 2, 0, tzinfo=timezone.utc)
        now_ts = now_utc.timestamp()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Data" / "lake").mkdir(parents=True)
            (root / "gold_1h" / "Data").mkdir(parents=True)
            (root / "sp500_1d" / "Data").mkdir(parents=True)
            (root / "ls_basket_12h" / "Data").mkdir(parents=True)

            # Orderflow DB fresh (30s old)
            of_db = root / "Data" / "lake" / "orderflow_lake.db"
            of_db.write_bytes(b"sqlite")
            os.utime(of_db, (now_ts - 30, now_ts - 30))

            (root / "Data" / "bot_heartbeat.json").write_text(
                json.dumps({"timestamp": now_ts - 10, "active_positions_count": 0, "pending_entry_count": 0}),
                encoding="utf-8",
            )
            (root / "Data" / "market_state.json").write_text(
                json.dumps({"overall_regime": "SELL", "regime_strength": {"score_pct": "-88.4%"}}),
                encoding="utf-8",
            )
            (root / "Data" / "real_trades_history.json").write_text("[]", encoding="utf-8")

            (root / "gold_1h" / "Data" / "bot_heartbeat.json").write_text(
                json.dumps({"timestamp": now_ts - 15, "mode": "DEMO", "trend_dir": "long", "last_close": 3796.13, "atr_1d": 100.93}),
                encoding="utf-8",
            )
            (root / "gold_1h" / "Data" / "state_gold.json").write_text(json.dumps({"position": None}), encoding="utf-8")
            (root / "gold_1h" / "Data" / "trades_history.json").write_text("[]", encoding="utf-8")

            (root / "sp500_1d" / "Data" / "bot_heartbeat.json").write_text(
                json.dumps({"timestamp": now_ts - 20, "mode": "DEMO", "loss_streak": 0, "close": 7250.3, "ema100": 7504.1, "rsi2": 14.2}),
                encoding="utf-8",
            )
            (root / "sp500_1d" / "Data" / "state_sp500.json").write_text(json.dumps({"position": None}), encoding="utf-8")
            (root / "sp500_1d" / "Data" / "trades_history.json").write_text("[]", encoding="utf-8")

            (root / "ls_basket_12h" / "Data" / "bot_heartbeat.json").write_text(
                json.dumps({"timestamp": now_ts - 25, "mode": "DEMO"}),
                encoding="utf-8",
            )
            (root / "ls_basket_12h" / "Data" / "ls_state.json").write_text(
                json.dumps({
                    "positions": {
                        "HYPE-USDT": {"side": "LONG", "qty": 0.15, "entry_price": 58.63, "notional_usdt": 8.8},
                        "TAO-USDT": {"side": "SHORT", "qty": 0.05, "entry_price": 138.28, "notional_usdt": 6.9},
                        "TIA-USDT": {"side": "SHORT", "qty": 24.0, "entry_price": 0.2307, "notional_usdt": 5.5},
                    }
                }),
                encoding="utf-8",
            )
            (root / "ls_basket_12h" / "Data" / "trades_history.json").write_text("[]", encoding="utf-8")

            # Live exchange has HYPE & TIA only (TAO disappeared / liquidated) + GOLD noise
            live_pos = {
                ("HYPE-USDT", "LONG"): {
                    "symbol": "HYPE-USDT", "side": "LONG", "qty": 0.15,
                    "entry_price": 58.63, "mark_price": 61.50, "unrealized_pnl": 0.4305, "isolated": True,
                },
                ("TIA-USDT", "SHORT"): {
                    "symbol": "TIA-USDT", "side": "SHORT", "qty": 24.0,
                    "entry_price": 0.2307, "mark_price": 0.2426, "unrealized_pnl": -0.2856, "isolated": False,
                },
                ("NCCOGOLD2USD-USDT", "LONG"): {
                    "symbol": "NCCOGOLD2USD-USDT", "side": "LONG", "qty": 0.004,
                    "entry_price": 3800.0, "mark_price": 3810.0, "unrealized_pnl": 0.04, "isolated": False,
                },
            }

            snap = collect_bingx_portfolio_snapshot(
                root,
                now_utc=now_utc,
                balance_override={"equity": 99991.37, "available": 99985.83},
                positions_override=live_pos,
            )
            self.assertEqual(snap["alerts"], [])
            self.assertTrue(snap["orderflow_collector"]["ok"])
            self.assertEqual(snap["bot4"]["missing_legs"], ["TAO(S)"])
            self.assertEqual(len(snap["bot4"]["rows"]), 2)

            msg = format_summary_message(snap, hourly=True)
            self.assertLess(len(msg), 1950)
            self.assertIn("毎時 全4ボット統合ステータス", msg)
            self.assertIn("地合い:SELL(-88.4%)", msg)
            self.assertIn("傾向:long | 終値:$3796.13 | ATR1d:$100.9", msg)
            self.assertIn("終値:$7250.3 | EMA100:$7504.1 | RSI2:14.2", msg)
            self.assertIn("取引所側消滅検知: `TAO(S)`", msg)
            self.assertIn("4号機銘柄", msg)
            self.assertIn("CROSS", msg)
            self.assertIn("ISO", msg)
            self.assertNotIn("NCCOGOLD", msg)
            self.assertIn("Orderflow コレクター", msg)

            # Stale orderflow DB (20 min old) triggers alert
            os.utime(of_db, (now_ts - 1200, now_ts - 1200))
            snap_stale = collect_bingx_portfolio_snapshot(
                root,
                now_utc=now_utc,
                balance_override={"equity": 99991.37, "available": 99985.83},
                positions_override=live_pos,
            )
            self.assertIn("Orderflowコレクター", snap_stale["alerts"])


if __name__ == "__main__":
    unittest.main()
