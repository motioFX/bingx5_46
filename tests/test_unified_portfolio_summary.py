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


if __name__ == "__main__":
    unittest.main()
