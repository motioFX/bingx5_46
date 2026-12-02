# -*- coding: utf-8 -*-
"""Unit tests for bingx_gold_1h orderflow store, WS ingestion, and dir_dr>=0.05 guard."""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

GOLD_DIR = Path(__file__).resolve().parent.parent
if str(GOLD_DIR) not in sys.path:
    sys.path.insert(0, str(GOLD_DIR))

from bingx_gold_ws import BingXGoldWS, WS_SOURCE_NAME
from gold_orderflow_store import GoldOrderflowStore
from gold_strategy import (
    DEFAULT_MIN_DIR_DELTA_RATIO,
    backtest_donchian_ma,
    check_directional_orderflow,
    evaluate_live_entry,
    run_daily_optimization,
)


def _make_breakout_df(side: str = "long", bar_dr: float | None = 0.20, n: int = 80) -> pd.DataFrame:
    base_ms = 1_750_000_000_000
    base_ms = (base_ms // 3_600_000) * 3_600_000
    rows = []
    for i in range(n):
        t_ms = base_ms + i * 3_600_000
        px = 3000.0 + (2.0 if i % 2 == 0 else -2.0)
        o, h, l, c = px, px + 5.0, px - 5.0, px
        if i == n - 1:
            if side == "long":
                o, h, l, c = 3005.0, 3022.0, 3004.0, 3020.0
            else:
                o, h, l, c = 2995.0, 2996.0, 2978.0, 2980.0
        rows.append(
            {
                "time_ms": t_ms,
                "timestamp": pd.to_datetime(t_ms, unit="ms", utc=True),
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": 100.0,
                "bar_dr": np.nan if (i == n - 1 and bar_dr is None) else (bar_dr if i == n - 1 else 0.10),
                "of_source": "bingx_ws" if bar_dr is not None else "none",
            }
        )
    return pd.DataFrame(rows)


class TestBingXGoldOrderflow(unittest.TestCase):
    def test_ws_ingest_flush_priority_and_stale_skip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = GoldOrderflowStore(Path(td) / "gold_of.db")
            ws = BingXGoldWS(symbol="NCCOGOLD2USD-USDT", orderflow_store=store)
            bucket = (1_750_000_000 // 3600) * 3600

            # m=False -> 成行買い ($18,000 大口), m=True -> 成行売り ($6,000)
            self.assertTrue(ws.ingest_trade_item({"p": "3000", "q": "6.0", "T": (bucket + 10) * 1000, "m": False}))
            self.assertTrue(ws.ingest_trade_item({"p": "3000", "q": "2.0", "T": (bucket + 20) * 1000, "m": True}))
            self.assertEqual(ws.flush_orderflow(), 1)

            rec = store.load_bucket_for_resume("NCCOGOLD2USD-USDT", bucket, WS_SOURCE_NAME)
            self.assertIsNotNone(rec)
            self.assertAlmostEqual(rec["quote_volume"], 24000.0, places=4)
            self.assertAlmostEqual(rec["tb_quote"], 18000.0, places=4)
            self.assertAlmostEqual(rec["delta_quote"], 12000.0, places=4)
            self.assertAlmostEqual(rec["large_buy_usd"], 18000.0, places=4)
            self.assertEqual(rec["trades"], 2)

            # REST 補完 (overwrite_ws=False) は bingx_ws を上書きしてはならない
            store.upsert_buckets(
                [("NCCOGOLD2USD-USDT", bucket, 1.0, 1.0, 999.0, 100.0, -799.0, 99, 0.0, 0.0, "binance_fapi_xau", int(time.time()))],
                overwrite_ws=False,
            )
            rec2 = store.load_bucket_for_resume("NCCOGOLD2USD-USDT", bucket, WS_SOURCE_NAME)
            self.assertAlmostEqual(rec2["quote_volume"], 24000.0, places=4)

            # 確定済み過去バケット (>15s 前) のスナップショットは無視されること
            now_s = float(bucket + 3660)
            self.assertFalse(
                ws.ingest_trade_item(
                    {"p": "3000", "q": "1.0", "T": (bucket + 100) * 1000, "m": False},
                    ignore_stale_snapshot=True,
                    now_sec=now_s,
                )
            )
            self.assertTrue(
                ws.ingest_trade_item(
                    {"p": "3000", "q": "1.0", "T": (bucket + 3655) * 1000, "m": False},
                    ignore_stale_snapshot=True,
                    now_sec=now_s,
                )
            )

    def test_backfill_451_fallback_and_attach_df(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = GoldOrderflowStore(Path(td) / "gold_fb.db")
            calls = []

            def fake_fetch(store_symbol, start_ms, cur_1h_open_ms, use_vision, timeout):
                calls.append(use_vision)
                if not use_vision:
                    return [], 451, "binance_fapi_xau"
                ts_u = (cur_1h_open_ms // 1000) - 3600
                return [(store_symbol, ts_u, 3000.0, 3010.0, 100000.0, 60000.0, 20000.0, 500, 0.0, 0.0, "binance_vision_paxg", int(time.time()))], 200, "binance_vision_paxg"

            with mock.patch.object(store, "_fetch_binance_1h_rows", side_effect=fake_fetch):
                cnt, src = store.backfill_1h_history("NCCOGOLD2USD-USDT", hours=24)

            self.assertEqual(cnt, 1)
            self.assertEqual(src, "binance_vision_paxg")
            self.assertEqual(calls, [False, True])

    def test_directional_orderflow_guard_live_and_backtest(self) -> None:
        self.assertAlmostEqual(DEFAULT_MIN_DIR_DELTA_RATIO, 0.05)

        # フェイルセーフ透過
        ok_nan, _, note_nan = check_directional_orderflow("long", float("nan"), 0.05)
        self.assertTrue(ok_nan)
        self.assertEqual(note_nan, "OF_UNAVAILABLE_PASS")

        opt = {"donchian_period": 20, "ma_period": 30, "ma_type": "SMA", "standby": False}

        # LONG 通過 (+0.12 >= +0.05) / ブロック (+0.02 < +0.05) / NaN安全透過
        r_l_ok = evaluate_live_entry(_make_breakout_df("long", 0.12), opt, 0.2, 0.0005, 0.0005, 0.0001)
        self.assertTrue(r_l_ok["should_enter"])
        self.assertEqual(r_l_ok["side"], "long")

        r_l_blk = evaluate_live_entry(_make_breakout_df("long", 0.02), opt, 0.2, 0.0005, 0.0005, 0.0001)
        self.assertFalse(r_l_blk["should_enter"])
        self.assertTrue(r_l_blk.get("orderflow_blocked"))

        r_l_nan = evaluate_live_entry(_make_breakout_df("long", None), opt, 0.2, 0.0005, 0.0005, 0.0001)
        self.assertTrue(r_l_nan["should_enter"])

        # SHORT 通過 (bar_dr=-0.12 -> dir_dr=+0.12 >= +0.05) / ブロック (bar_dr=+0.03 -> dir_dr=-0.03)
        r_s_ok = evaluate_live_entry(_make_breakout_df("short", -0.12), opt, 0.2, 0.0005, 0.0005, 0.0001)
        self.assertTrue(r_s_ok["should_enter"])
        self.assertEqual(r_s_ok["side"], "short")

        r_s_blk = evaluate_live_entry(_make_breakout_df("short", 0.03), opt, 0.2, 0.0005, 0.0005, 0.0001)
        self.assertFalse(r_s_blk["should_enter"])
        self.assertTrue(r_s_blk.get("orderflow_blocked"))

        # backtest_donchian_ma & run_daily_optimization で bar_dr フィルタが反映されること
        df_bt = _make_breakout_df("long", 0.01, n=120)
        res_opt = run_daily_optimization(df_bt, 0.2, 0.0005, 0.0005, 0.0001, donchian_periods=(15, 20), ma_periods=(20,), ma_types=("SMA",))
        self.assertEqual(res_opt["min_dir_delta_ratio"], 0.05)
        self.assertEqual(res_opt["of_covered_bars"], 120)
        res_bt = backtest_donchian_ma(df_bt, 20, 20, "SMA", 0.2, 0.0005, 0.0005, 0.0001, min_dir_delta_ratio=0.05)
        self.assertEqual(res_bt["trade_count"], 0)


if __name__ == "__main__":
    unittest.main()
