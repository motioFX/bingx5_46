# -*- coding: utf-8 -*-
"""Unit tests for lightweight zero-pandas gold_data_collector.py."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import gold_config as cfg
from gold_data_collector import BAR_15M_MS, GoldDataCollector, GoldPublicFetcher
from gold_market_store import GoldMarketStore
from gold_orderflow_store import GoldOrderflowStore

JST = timezone(timedelta(hours=9))


class TestGoldDataCollector(unittest.TestCase):
    def test_zero_pandas_numpy_and_no_trade_endpoint_in_collector(self) -> None:
        # Clean subprocess import must NEVER pull in pandas, numpy, requests, or trading API
        code = (
            f"import sys; sys.path.insert(0, {str(ROOT)!r}); "
            "import gold_data_collector; "
            "forbidden = [m for m in ('pandas', 'numpy', 'requests', 'bingx_gold_api', 'gold_strategy') if m in sys.modules]; "
            "assert not forbidden, f'Forbidden heavy/trade modules loaded: {forbidden}'; "
            "print('OK_ZERO_PANDAS')"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stdout={proc.stdout} stderr={proc.stderr}")
        self.assertIn("OK_ZERO_PANDAS", proc.stdout)

        src = (ROOT / "gold_data_collector.py").read_text(encoding="utf-8")
        self.assertNotIn("/openApi/swap/v2/trade/", src)

    def test_fetcher_excludes_unclosed_bar_and_deduplicates(self) -> None:
        now_ms = 1_796_508_000_000  # exact 15m boundary
        closed_ms = now_ms - BAR_15M_MS
        unclosed_ms = now_ms

        fetcher = GoldPublicFetcher(symbol=cfg.SYMBOL)

        async def _fake_get_json(session, path, params, timeout_sec=10.0):
            return {
                "code": 0,
                "data": [
                    {"time": unclosed_ms, "open": "3800", "high": "3805", "low": "3795", "close": "3802", "volume": "50"},
                    {"time": closed_ms, "open": "3790", "high": "3800", "low": "3788", "close": "3799", "volume": "100"},
                    {"time": closed_ms, "open": "3790", "high": "3800", "low": "3788", "close": "3799", "volume": "100"},
                ],
            }

        fetcher._get_json = _fake_get_json  # type: ignore[method-assign]
        rows = asyncio.run(fetcher.fetch_closed_15m_rows(None, bars=10, now_ms=now_ms))  # type: ignore[arg-type]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], closed_ms)
        self.assertAlmostEqual(rows[0][4], 3799.0)

    def test_backfill_skip_duplicate_incremental_and_heartbeat(self) -> None:
        t_now = datetime(2026, 12, 6, 7, 15, 10, tzinfo=JST)
        now_ms = int(t_now.timestamp() * 1000)
        latest_closed_ms = ((now_ms // BAR_15M_MS) - 1) * BAR_15M_MS

        base_rows = [
            (latest_closed_ms - (249 - i) * BAR_15M_MS, 3780.0 + i * 0.05, 3781.0 + i * 0.05, 3779.0 + i * 0.05, 3780.5 + i * 0.05, 100.0)
            for i in range(250)
        ]

        class _FakeFetcher:
            def __init__(self) -> None:
                self.kline_calls: list[int] = []
                self.snap_calls: int = 0
                self.rows = list(base_rows)

            async def fetch_closed_15m_rows(self, session, bars=64, now_ms=None):
                self.kline_calls.append(int(bars))
                return self.rows[-int(bars):]

            async def fetch_market_snapshot(self, session):
                self.snap_calls += 1
                return {
                    "bid": 3796.40,
                    "ask": 3796.50,
                    "spread_abs": 0.10,
                    "spread_bps": 0.2634,
                    "mark_price": 3796.45,
                    "index_price": 3796.44,
                    "funding_rate": -0.00005,
                    "open_interest": 2320098.55,
                }

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            mstore = GoldMarketStore(tdir / "gold_market_data.db")
            ofstore = GoldOrderflowStore(tdir / "gold_orderflow.db")
            fetcher = _FakeFetcher()
            collector = GoldDataCollector(
                symbol=cfg.SYMBOL,
                market_store=mstore,
                orderflow_store=ofstore,
                fetcher=fetcher,  # type: ignore[arg-type]
                heartbeat_file=tdir / "bot_heartbeat.json",
                skip_backfill=True,
            )

            # 1) First run: backfill requested
            r1 = asyncio.run(collector.collect_15m_once(None, now_jst=t_now))  # type: ignore[arg-type]
            self.assertEqual(r1["status"], "collected")
            self.assertTrue(r1["backfill"])
            self.assertEqual(fetcher.kline_calls, [cfg.CANDLE_FETCH_BARS_15M])
            self.assertEqual(r1["candles_15m_rows"], 250)
            self.assertEqual(r1["snapshots_rows"], 1)

            # 2) Same 15m bar: skipped with 0 REST requests
            r2 = asyncio.run(collector.collect_15m_once(None, now_jst=t_now + timedelta(minutes=2)))  # type: ignore[arg-type]
            self.assertEqual(r2["status"], "already_collected")
            self.assertEqual(len(fetcher.kline_calls), 1)

            # 3) Next 15m bar: lightweight incremental fetch (64 bars)
            next_bar_ms = latest_closed_ms + BAR_15M_MS
            fetcher.rows.append((next_bar_ms, 3796.0, 3798.0, 3795.0, 3797.25, 120.0))
            r3 = asyncio.run(collector.collect_15m_once(None, now_jst=t_now + timedelta(minutes=15)))  # type: ignore[arg-type]
            self.assertEqual(r3["status"], "collected")
            self.assertFalse(r3["backfill"])
            self.assertEqual(fetcher.kline_calls[-1], cfg.DATA_ONLY_INCREMENTAL_BARS)
            self.assertEqual(r3["candles_15m_rows"], 251)
            self.assertEqual(r3["snapshots_rows"], 2)

            # 4) Heartbeat format matches unified_portfolio_summary
            hb = collector.write_heartbeat(now_jst=t_now + timedelta(minutes=15), ws_connected=True)
            disk_hb = json.loads((tdir / "bot_heartbeat.json").read_text(encoding="utf-8"))
            self.assertEqual(hb, disk_hb)
            self.assertEqual(disk_hb["mode"], "DATA_ONLY")
            self.assertTrue(disk_hb["data_only"])
            self.assertEqual(disk_hb["collector"], "gold_data_collector")
            self.assertEqual(disk_hb["candles_15m_rows"], 251)
            self.assertEqual(disk_hb["snapshots_rows"], 2)
            self.assertAlmostEqual(disk_hb["last_close"], 3797.25, places=2)

    def test_fetcher_get_json_retries_bingx_100410_rate_limit(self) -> None:
        import gold_data_collector as gdc

        fetcher = GoldPublicFetcher(symbol=cfg.SYMBOL)

        class _FakeResp:
            def __init__(self, status: int, payload: dict) -> None:
                self.status = status
                self._payload = payload

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def json(self, content_type=None):
                return self._payload

        seq = [
            _FakeResp(200, {"code": 100410, "msg": "请稍后重试"}),
            _FakeResp(429, {"code": 100410, "msg": "rate limit"}),
            _FakeResp(200, {"code": 0, "data": [{"time": 12345}]}),
        ]
        calls = 0

        class _FakeSess:
            def get(self, url, params=None, timeout=None):
                nonlocal calls
                calls += 1
                return seq.pop(0)

        orig_sleep = gdc.asyncio.sleep

        async def _fast_sleep(_s: float) -> None:
            return None

        gdc.asyncio.sleep = _fast_sleep  # type: ignore[assignment]
        try:
            res = asyncio.run(
                fetcher._get_json(
                    _FakeSess(),  # type: ignore[arg-type]
                    "/openApi/swap/v3/quote/klines",
                    {"symbol": cfg.SYMBOL},
                    require_non_empty_data=True,
                )
            )
        finally:
            gdc.asyncio.sleep = orig_sleep

        self.assertEqual(calls, 3)
        self.assertIsNotNone(res)
        self.assertEqual(res.get("code"), 0)  # type: ignore[union-attr]


if __name__ == "__main__":
    unittest.main()
