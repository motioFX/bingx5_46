# -*- coding: utf-8 -*-
"""F7 C7 市場約定フロー (Orderflow) ストア・コレクター・ガード総合テスト."""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bingx_orderflow_collector import BingXOrderflowCollector
from orderflow_store import OrderflowStore
from strategy_f7_two_pillar import (
    F7_MODE_NAME,
    check_f7_long_orderflow,
    check_f7_short_orderflow,
    evaluate_h3b_squeeze_1h_entry,
    evaluate_val_poc_30m_entry,
)
from tests.test_f7_two_pillar import _make_h3b_1h_fixture, _make_val_poc_30m_fixture


class TestOrderflowF7(unittest.TestCase):
    def test_mode_name_is_of_extended(self) -> None:
        self.assertEqual(F7_MODE_NAME, "F7_30mNoEU_Amp2d_S8bNoExhDisp2d_WF90d_OF")

    def test_collector_ingest_and_store_priority(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "orderflow_test.db"
            col = BingXOrderflowCollector(symbols=["BTC-USDT"], db_path=db_path, skip_backfill=True)
            base_ts = 1_750_000_200  # 300s 境界ではないので切り下げ確認
            bucket = (base_ts // 300) * 300

            # m=False -> 成行買い ($15,000 大口), m=True -> 成行売り ($5,000)
            col.ingest_trade_item("BTC-USDT", {"s": "BTC-USDT", "p": "50000", "q": "0.3", "T": (bucket + 10) * 1000, "m": False})
            col.ingest_trade_item("BTC-USDT", {"s": "BTC-USDT", "p": "50000", "q": "0.1", "T": (bucket + 20) * 1000, "m": True})
            written = col.flush_dirty_buckets()
            self.assertEqual(written, 1)

            rec = col.store.load_bucket_for_resume("BTC-USDT", bucket)
            self.assertIsNotNone(rec)
            self.assertAlmostEqual(rec["quote_volume"], 20000.0, places=4)
            self.assertAlmostEqual(rec["tb_quote"], 15000.0, places=4)
            self.assertAlmostEqual(rec["delta_quote"], 10000.0, places=4)
            self.assertEqual(rec["trades"], 2)
            self.assertAlmostEqual(rec["large_buy_usd"], 15000.0, places=4)
            self.assertAlmostEqual(rec["large_sell_usd"], 0.0, places=4)

            # binance_rest 補完 (overwrite_ws=False) は bingx_ws を上書きしてはならない
            col.store.upsert_buckets(
                [("BTC-USDT", bucket, 1.0, 1.0, 999.0, 100.0, -799.0, 999, 0.0, 0.0, "binance_rest", int(time.time()))],
                overwrite_ws=False,
            )
            rec2 = col.store.load_bucket_for_resume("BTC-USDT", bucket)
            self.assertAlmostEqual(rec2["quote_volume"], 20000.0, places=4)
            self.assertEqual(rec2["source"], "bingx_ws")

    def test_store_causal_metrics_and_source_consistency(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "orderflow_causal.db"
            store = OrderflowStore(db_path=db_path)
            sig_close = 1_750_100_400  # 3600s 境界
            now_s = int(time.time())

            # 21時間分 (252本) の 5m バケットを bingx_ws で投入
            rows = []
            # 過去 20h: 各5mあたり trades=10 (1hあたり120), delta=0
            for k in range(252):
                ts_5m = sig_close - (252 - k) * 300
                in_last_1h = ts_5m >= (sig_close - 3600)
                tr = 25 if in_last_1h else 10  # 直近1hは 300/120 = 2.5x
                qv = 10000.0
                tbq = 4000.0 if in_last_1h else 5000.0  # 直近1hは bar_dr = -0.20
                dq = 2.0 * tbq - qv
                rows.append(("SUI-USDT", ts_5m, 1.0, 0.99, qv, tbq, dq, tr, 0.0, 0.0, "bingx_ws", now_s))
                # BTC は直近1hで穏やかな売り (bar_dr = -0.05)
                if in_last_1h:
                    rows.append(("BTC-USDT", ts_5m, 60000.0, 59900.0, 100000.0, 47500.0, -5000.0, 100, 0.0, 0.0, "bingx_ws", now_s))

            # 未来足 (sig_close 以降) に極端なノイズを入れて因果遮断を確認
            rows.append(("SUI-USDT", sig_close, 1.0, 1.0, 9999999.0, 0.0, -9999999.0, 999999, 0.0, 0.0, "bingx_ws", now_s))
            store.upsert_buckets(rows, overwrite_ws=True)

            m_short = store.compute_f7_orderflow_metrics("SUI-USDT", sig_close, "1h")
            self.assertTrue(m_short["available"])
            self.assertAlmostEqual(m_short["bar_dr"], -0.20, places=4)
            self.assertAlmostEqual(m_short["trades_ratio"], 2.5, places=4)
            self.assertAlmostEqual(m_short["btc_bar_dr"], -0.05, places=4)
            ok_s, _ = check_f7_short_orderflow(m_short)
            self.assertTrue(ok_s)

            # ソース混在遷移（半分 binance_rest 混入）時は trades_ratio が None に安全透過されること
            mix_rows = []
            for k in range(100):
                ts_5m = sig_close - (252 - k) * 300
                mix_rows.append(("SUI-USDT", ts_5m, 1.0, 1.0, 10000.0, 5000.0, 0.0, 500, 0.0, 0.0, "binance_rest", now_s))
            store.upsert_buckets(mix_rows, overwrite_ws=True)
            m_mix = store.compute_f7_orderflow_metrics("SUI-USDT", sig_close, "1h")
            self.assertTrue(m_mix["available"])
            self.assertIsNone(m_mix["trades_ratio"])
            self.assertAlmostEqual(m_mix["btc_bar_dr"], -0.05, places=4)

    def test_f7_long_and_short_orderflow_guards(self) -> None:
        # 1. フェイルセーフ透過
        ok_none, _ = check_f7_long_orderflow(None)
        self.assertTrue(ok_none)
        ok_unav, _ = check_f7_short_orderflow({"available": False})
        self.assertTrue(ok_unav)

        # 2. LONG ガード統合テスト (val_poc_30m)
        df_30m, close_ts = _make_val_poc_30m_fixture(end_ts_jst_hour=10)
        res_pass = evaluate_val_poc_30m_entry(
            df_30m,
            strength_tier="ULTRA_BUY",
            now_utc=close_ts,
            orderflow_metrics={"available": True, "cvd_2h": -0.06, "absorption_long": 0.02, "source": "bingx_ws"},
        )
        self.assertTrue(res_pass["should_enter"])

        res_knife = evaluate_val_poc_30m_entry(
            df_30m,
            strength_tier="ULTRA_BUY",
            now_utc=close_ts,
            orderflow_metrics={"available": True, "cvd_2h": -0.18, "absorption_long": 0.05, "source": "bingx_ws"},
        )
        self.assertFalse(res_knife["should_enter"])
        self.assertIn("OF_LONG_KNIFE", res_knife["block_reason"])

        res_noabs = evaluate_val_poc_30m_entry(
            df_30m,
            strength_tier="ULTRA_BUY",
            now_utc=close_ts,
            orderflow_metrics={"available": True, "cvd_2h": -0.05, "absorption_long": -0.10, "source": "bingx_ws"},
        )
        self.assertFalse(res_noabs["should_enter"])
        self.assertIn("OF_LONG_NO_ABSORB", res_noabs["block_reason"])

        # 3. SHORT ガード統合テスト (h3b_squeeze_1h)
        df_1h, _ = _make_h3b_1h_fixture()
        res_s_pass = evaluate_h3b_squeeze_1h_entry(
            df_1h,
            overall_regime="SELL",
            orderflow_metrics={"available": True, "trades_ratio": 2.4, "btc_bar_dr": -0.06, "source": "bingx_ws"},
        )
        self.assertTrue(res_s_pass["should_enter"])

        res_s_slow = evaluate_h3b_squeeze_1h_entry(
            df_1h,
            overall_regime="SELL",
            orderflow_metrics={"available": True, "trades_ratio": 1.3, "btc_bar_dr": -0.05, "source": "bingx_ws"},
        )
        self.assertFalse(res_s_slow["should_enter"])
        self.assertIn("OF_SHORT_LOW_TAPESPEED", res_s_slow["block_reason"])

        res_s_btc = evaluate_h3b_squeeze_1h_entry(
            df_1h,
            overall_regime="SELL",
            orderflow_metrics={"available": True, "trades_ratio": 2.5, "btc_bar_dr": -0.18, "source": "bingx_ws"},
        )
        self.assertFalse(res_s_btc["should_enter"])
        self.assertIn("OF_SHORT_BTC_PANIC", res_s_btc["block_reason"])


if __name__ == "__main__":
    unittest.main()
