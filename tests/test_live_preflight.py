# -*- coding: utf-8 -*-
"""Unit tests for BingX live/demo auto-switching summary & live_preflight_check.py."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from live_preflight_check import (
    archive_demo_state_files,
    inspect_bot_locks,
    parse_dual_side_flag,
)
from unified_portfolio_summary import (
    _load_bingx_credentials,
    collect_bingx_portfolio_snapshot,
    detect_bingx_account_mode,
    fetch_bingx_balance,
    format_summary_message,
)


class TestLivePreflightAndSummaryMode(unittest.TestCase):
    def test_detect_mode_and_credential_routing(self) -> None:
        self.assertEqual(detect_bingx_account_mode(None, [{"mode": "DEMO"}]), "demo")
        self.assertEqual(detect_bingx_account_mode(None, [{"mode": "DEMO"}, {"mode": "LIVE"}]), "live")
        self.assertEqual(detect_bingx_account_mode("demo", [{"mode": "LIVE"}]), "demo")
        self.assertEqual(detect_bingx_account_mode("live", [{"mode": "DEMO"}]), "live")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bingx_credentials.json").write_text(json.dumps({
                "apis": {
                    "bingx": {"api_key": "LIVE_KEY", "secret_key": "LIVE_SEC"},
                    "bingx_demo": {"api_key": "DEMO_KEY", "secret_key": "DEMO_SEC"},
                },
                "webhooks": {"summary_bingx": "https://discord.example/hook"},
            }), encoding="utf-8")
            k_d, s_d, _ = _load_bingx_credentials(root, mode="demo")
            k_l, s_l, _ = _load_bingx_credentials(root, mode="live")
            self.assertEqual((k_d, s_d), ("DEMO_KEY", "DEMO_SEC"))
            self.assertEqual((k_l, s_l), ("LIVE_KEY", "LIVE_SEC"))

    def test_fetch_balance_endpoint_selection(self) -> None:
        captured: list[str] = []

        class _FakeResp:
            def json(self):
                return {"code": 0, "data": {"balance": {"equity": "150.25", "availableMargin": "140.0"}}}

        def _fake_get(url: str, headers=None, timeout=10):
            captured.append(url)
            return _FakeResp()

        with patch("unified_portfolio_summary.requests.get", side_effect=_fake_get):
            b_demo = fetch_bingx_balance("k", "s", mode="demo")
            b_live = fetch_bingx_balance("k", "s", mode="live")
        self.assertEqual(b_demo["equity"], 150.25)
        self.assertEqual(b_live["equity"], 150.25)
        self.assertIn("open-api-vst.bingx.com", captured[0])
        self.assertIn("open-api.bingx.com", captured[1])
        self.assertNotIn("open-api-vst.bingx.com", captured[1])

    def test_summary_formats_live_tag_automatically(self) -> None:
        now_utc = datetime(2026, 12, 5, 0, 10, 0, tzinfo=timezone.utc)
        now_ts = now_utc.timestamp()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for sub in ("Data", "gold_1h/Data", "sp500_1d/Data", "ls_basket_12h/Data"):
                (root / sub).mkdir(parents=True)
            (root / "Data" / "bot_heartbeat.json").write_text(json.dumps({"timestamp": now_ts - 5, "mode": "LIVE"}), encoding="utf-8")
            (root / "gold_1h" / "Data" / "bot_heartbeat.json").write_text(json.dumps({"timestamp": now_ts - 5, "mode": "LIVE"}), encoding="utf-8")
            (root / "sp500_1d" / "Data" / "bot_heartbeat.json").write_text(json.dumps({"timestamp": now_ts - 5, "mode": "LIVE"}), encoding="utf-8")
            (root / "ls_basket_12h" / "Data" / "bot_heartbeat.json").write_text(json.dumps({"timestamp": now_ts - 5, "mode": "LIVE"}), encoding="utf-8")
            snap = collect_bingx_portfolio_snapshot(root, now_utc=now_utc, balance_override={"equity": 150.0, "available": 140.0})
            self.assertEqual(snap["account_mode"], "LIVE")
            msg = format_summary_message(snap)
            self.assertIn("口座(LIVE)", msg)

    def test_parse_dual_side_and_inspect_locks(self) -> None:
        self.assertEqual(parse_dual_side_flag({"code": 0, "data": {"dualSidePosition": True}}), (True, True, "OK"))
        self.assertEqual(parse_dual_side_flag({"code": 0, "data": {"dualSidePosition": "true"}}), (True, True, "OK"))
        self.assertEqual(parse_dual_side_flag({"code": 0, "data": {"dualSidePosition": "false"}}), (True, False, "OK"))
        self.assertEqual(parse_dual_side_flag({"code": -1, "msg": "AUTH_ERR"})[0], False)

        # Verify all 4 real bot configs still have physical locks intact!
        locks = inspect_bot_locks(ROOT_DIR)
        self.assertEqual(len(locks), 4)
        for row in locks:
            self.assertFalse(row["allow_live_trading"], f"{row['bot']} must stay physically locked")
            self.assertFalse(row["bingx_is_live"], f"{row['bot']} must stay demo by default")

    def test_archive_demo_state_dry_run_and_confirm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel in ("Data/bot_state.json", "ls_basket_12h/Data/ls_state.json", "gold_1h/Data/state_gold.json"):
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text('{"demo": true}', encoding="utf-8")

            dry = archive_demo_state_files(root, confirm=False)
            self.assertTrue(dry["dry_run"])
            self.assertEqual(len(dry["found"]), 3)
            self.assertEqual(dry["moved"], [])
            self.assertTrue((root / "ls_basket_12h/Data/ls_state.json").exists())

            done = archive_demo_state_files(root, confirm=True)
            self.assertFalse(done["dry_run"])
            self.assertEqual(len(done["moved"]), 3)
            self.assertFalse((root / "ls_basket_12h/Data/ls_state.json").exists())
            arch = Path(done["archive_dir"])
            self.assertTrue((arch / "ls_basket_12h/Data/ls_state.json").exists())


if __name__ == "__main__":
    unittest.main()
