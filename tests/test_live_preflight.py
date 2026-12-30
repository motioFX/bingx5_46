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
    ALL_TARGET_SYMBOLS,
    DEMO_STATE_REL_PATHS,
    archive_demo_state_files,
    format_preflight_report,
    inspect_bot_locks,
    parse_dual_side_flag,
    simulate_equity_capacity,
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

        # Verify Bots #1-#3 (including Bot #1 2api mirror) remain strictly locked in DEMO, while ONLY Bot #4 is LIVE!
        locks = inspect_bot_locks(ROOT_DIR)
        self.assertEqual(len(locks), 4)
        for row in locks:
            self.assertFalse(row["lock_mismatch"], f"{row['bot']} dual-file lock mismatch")
            if "4号機" in row["bot"]:
                self.assertTrue(row["allow_live_trading"], "Bot #4 approved for LIVE")
                self.assertTrue(row["bingx_is_live"], "Bot #4 approved for LIVE")
            else:
                self.assertFalse(row["allow_live_trading"], f"{row['bot']} must stay physically locked")
                self.assertFalse(row["bingx_is_live"], f"{row['bot']} must stay demo by default")
        self.assertFalse(locks[0]["extra_allow_live_trading"], "bingx5_46_2api.py must stay physically locked")

    def test_preflight_covers_61_symbols_full_demo_cleanup_and_89_capacity_sim(self) -> None:
        # 59 Bot #4 alts + GOLD + SP500 = 61 symbols
        self.assertEqual(len(ALL_TARGET_SYMBOLS), 61)
        self.assertIn("NCCOGOLD2USD-USDT", ALL_TARGET_SYMBOLS)
        self.assertIn("NCSISP5002USD-USDT", ALL_TARGET_SYMBOLS)
        self.assertIn("1000BONK-USDT", ALL_TARGET_SYMBOLS)

        # Critical Bot #1 demo state/CB files must be archived on cutover
        for must_archive in (
            "Data/scale_in_state.json",
            "Data/daily_trade_state.json",
            "Data/active_positions_meta.json",
            "ls_basket_12h/Data/ls_state.json",
        ):
            self.assertIn(must_archive, DEMO_STATE_REL_PATHS)

        # $89 capacity simulation
        cap89 = simulate_equity_capacity(89.0)
        self.assertTrue(cap89["operational_ok"])
        self.assertFalse(cap89["recommended_ok"])
        self.assertAlmostEqual(cap89["daily_cb_bot4_usdt"], 8.9, places=2)
        self.assertAlmostEqual(cap89["scenarios"]["vt_init_0.90x"]["side_notional_usdt"], 80.1, places=1)
        self.assertEqual(cap89["scenarios"]["vt_init_0.90x"]["top_k"], 6)
        self.assertEqual(cap89["scenarios"]["vt_min_0.45x"]["top_k"], 6)

        # Dual-file mismatch detection on Bot #1
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bingx5_46_1futures_limit.py").write_text("ALLOW_LIVE_TRADING = True\nBINGX_IS_LIVE = True\n", encoding="utf-8")
            (root / "bingx5_46_2api.py").write_text("ALLOW_LIVE_TRADING = False\n", encoding="utf-8")
            (root / "check_and_restart.sh").write_text("python3 bot.py --live\n", encoding="utf-8")
            rows = inspect_bot_locks(root)
            self.assertTrue(rows[0]["lock_mismatch"])
            rep = format_preflight_report({
                "mode": "LIVE", "balance_ok": True, "balance_msg": "", "equity_usdt": 89.0, "available_usdt": 89.0,
                "equity_operational": True, "equity_sufficient": False, "dual_ok": True, "is_hedge_mode": True,
                "dual_msg": "OK", "active_positions": [], "open_orders_count": 0, "total_target_symbols": 61,
                "missing_symbols": [], "above_5_5_min_symbols": ["AAVE-USDT($8.84)"], "locks": rows,
                "capacity_sim": cap89, "demo_state_files_count": 5,
            })
            self.assertIn("[MISMATCH!]", rep)
            self.assertIn("Capacity Sim ($89.00 USDT", rep)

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

    def test_bot2_and_bot3_individual_cli_live_demo_override(self) -> None:
        import importlib

        for sub_dir, cfg_mod_name, api_mod_name, cls_name in (
            ("gold_1h", "gold_config", "bingx_gold_api", "BingXGoldAPI"),
            ("sp500_1d", "sp500_config", "bingx_sp500_api", "BingXSP500API"),
        ):
            sub_path = str(ROOT_DIR / sub_dir)
            if sub_path not in sys.path:
                sys.path.insert(0, sub_path)
            saved_cl = sys.modules.pop("config_loader", None)
            sys.modules.pop(api_mod_name, None)
            try:
                cfg_m = importlib.import_module(cfg_mod_name)
                api_m = importlib.import_module(api_mod_name)
            finally:
                if saved_cl is not None:
                    sys.modules["config_loader"] = saved_cl
            api_cls = getattr(api_m, cls_name)

            # 1) ALLOW_LIVE_TRADING=False physically blocks --live
            with patch.object(sys, "argv", ["bot.py", "--live", "--loop"]), \
                 patch.object(cfg_m, "ALLOW_LIVE_TRADING", False):
                inst = api_cls(is_air=False)
                self.assertEqual(inst.mode, "demo")

            # 2) ALLOW_LIVE_TRADING=True + --live activates LIVE independently
            with patch.object(sys, "argv", ["bot.py", "--live", "--loop"]), \
                 patch.object(cfg_m, "ALLOW_LIVE_TRADING", True), \
                 patch.object(cfg_m, "BINGX_IS_LIVE", False):
                inst = api_cls(is_air=False)
                self.assertEqual(inst.mode, "live")

            # 3) ALLOW_LIVE_TRADING=True + BINGX_IS_LIVE=True + --demo forces DEMO
            with patch.object(sys, "argv", ["bot.py", "--demo", "--loop"]), \
                 patch.object(cfg_m, "ALLOW_LIVE_TRADING", True), \
                 patch.object(cfg_m, "BINGX_IS_LIVE", True):
                inst = api_cls(is_air=False)
                self.assertEqual(inst.mode, "demo")

    def test_bot4_only_demo_archive_and_vt15_capacity_sim(self) -> None:
        """Bot #4 isolated cutover must archive ONLY Bot #4 demo files (preserving Bots #1-#3) and project VT15/KS-30%."""
        cap100 = simulate_equity_capacity(100.0)
        self.assertAlmostEqual(cap100["ks30_bot4_usdt"], 30.0, places=2)
        self.assertEqual(cap100["scenarios"]["vt15_init_0.54x"]["top_k"], 6)
        self.assertEqual(cap100["scenarios"]["vt15_min_0.30x"]["top_k"], 5)
        self.assertAlmostEqual(cap100["scenarios"]["vt15_min_0.30x"]["per_leg_usdt"], 6.0, places=2)

        cap110 = simulate_equity_capacity(110.0)
        self.assertEqual(cap110["scenarios"]["vt15_min_0.30x"]["top_k"], 6)
        self.assertAlmostEqual(cap110["scenarios"]["vt15_min_0.30x"]["per_leg_usdt"], 5.5, places=2)

        locks = inspect_bot_locks(ROOT_DIR)
        self.assertEqual(locks[3]["restart_flag"], "AUTO(config)")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel in ("Data/bot_state.json", "gold_1h/Data/state_gold.json", "ls_basket_12h/Data/ls_state.json", "ls_basket_12h/Data/ls_rebalance_audit.jsonl"):
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text('{"ok": true}', encoding="utf-8")

            done = archive_demo_state_files(root, confirm=True, bot4_only=True)
            self.assertTrue(done["bot4_only"])
            self.assertEqual(len(done["moved"]), 2)
            # Bots #1 and #2 demo files MUST remain untouched!
            self.assertTrue((root / "Data/bot_state.json").exists())
            self.assertTrue((root / "gold_1h/Data/state_gold.json").exists())
            self.assertFalse((root / "ls_basket_12h/Data/ls_state.json").exists())
            self.assertFalse((root / "ls_basket_12h/Data/ls_rebalance_audit.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
