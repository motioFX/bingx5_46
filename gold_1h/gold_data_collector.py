#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gold_data_collector.py
超軽量・独立常駐 GOLD (NCCOGOLD2USD-USDT) 市場データ採取・収録コレクター
=========================================================================
特徴:
- pandas / numpy / matplotlib / requests および取引・認証モジュールを一切 import しない。
- RAM 消費を ~15-25 MiB に抑制（従来のフルボット ~90 MiB から約 1/4〜1/5 へ軽量化）。
- 本番公開市場 API (認証不要) のみを参照し、発注・口座変更コード自体を一切含まない。
- 以下 3 系統の市場データを SQLite WAL DB へ無制限に採取・永続収録する:
  1) 15m 確定足 OHLCV -> Data/gold_market_data.db (gold_candles_15m)
  2) 15m 板気配/スプレッド/Mark/Index/FR/OI -> Data/gold_market_data.db (gold_market_snapshots)
  3) リアルタイム 1h 約定フロー (@trade WS + 欠損自動補完) -> Data/gold_orderflow.db (gold_orderflow_1h)
"""
from __future__ import annotations

import asyncio
import json
import random
import signal
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import aiohttp

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import gold_config as cfg
from bingx_gold_ws import BingXGoldWS
from gold_market_store import GoldMarketStore
from gold_orderflow_store import GoldOrderflowStore

JST = timezone(timedelta(hours=9))
BAR_15M_MS = 900_000
HEARTBEAT_INTERVAL_SEC = 30.0
STATS_LOG_INTERVAL_SEC = 600.0
LOOP_SLEEP_SEC = 15.0


def _now_jst_str(now_jst: Optional[datetime] = None) -> str:
    dt = now_jst or datetime.now(JST)
    return dt.strftime("%Y-%m-%d %H:%M:%S JST")


def _get_rss_mb() -> float:
    """Linux /proc/self/status から RSS (MiB) を軽量取得（Windows では 0.0）。"""
    try:
        p = Path("/proc/self/status")
        if p.exists():
            for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return round(float(parts[1]) / 1024.0, 1)
    except Exception:
        pass
    return 0.0


def _save_json_atomic(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


class GoldPublicFetcher:
    """Zero-pandas async public market data fetcher for BingX GOLD."""

    def __init__(
        self,
        symbol: str = cfg.SYMBOL,
        public_url: str = cfg.BINGX_PUBLIC_REST_URL,
    ) -> None:
        self.symbol = symbol
        self.public_url = public_url.rstrip("/")

    async def _get_json(
        self,
        session: aiohttp.ClientSession,
        path: str,
        params: Dict[str, Any],
        timeout_sec: float = 10.0,
        max_retries: int = 4,
        base_backoff: float = 0.45,
        require_non_empty_data: Optional[bool] = None,
    ) -> Optional[Dict[str, Any]]:
        url = f"{self.public_url}{path}"
        attempts = max(1, int(max_retries))
        need_data = path.endswith("/klines") if require_non_empty_data is None else bool(require_non_empty_data)
        transient_codes = {100410, 109500, 100421, 100400, 80001}
        transient_http = {429, 500, 502, 503, 504}
        last_err: Any = None
        for attempt in range(attempts):
            try:
                async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=timeout_sec)) as resp:
                    if resp.status in transient_http:
                        last_err = f"HTTP {resp.status}"
                    elif resp.status != 200:
                        return None
                    else:
                        data = await resp.json(content_type=None)
                        if isinstance(data, dict):
                            code = data.get("code")
                            rows = data.get("data")
                            if code == 0 and (not need_data or bool(rows)):
                                return data
                            try:
                                code_i = int(code)
                            except (TypeError, ValueError):
                                code_i = -1
                            msg = str(data.get("msg") or "").lower()
                            is_transient = (
                                (code_i in transient_codes)
                                or (code == 0 and need_data and not rows)
                                or any(k in msg for k in ("busy", "try again", "too many", "rate limit", "稍后重试"))
                            )
                            if not is_transient:
                                return data
                            last_err = data
                        else:
                            last_err = f"unexpected payload: {type(data).__name__}"
            except Exception as exc:
                last_err = exc
            if attempt + 1 < attempts:
                delay = (base_backoff * (2 ** attempt)) + random.uniform(0.05, 0.25)
                await asyncio.sleep(delay)
        print(f"[GoldCollector REST Warning] {path}: {last_err}")
        return None

    async def fetch_closed_15m_rows(
        self,
        session: aiohttp.ClientSession,
        bars: int = cfg.DATA_ONLY_INCREMENTAL_BARS,
        now_ms: Optional[int] = None,
    ) -> List[Tuple[int, float, float, float, float, float]]:
        """Fetch closed 15m OHLCV tuples (time_ms, open, high, low, close, volume)."""
        target_bars = max(1, int(bars))
        cur_now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
        cur_end = cur_now_ms
        single_page = target_bars <= 950
        req_limit = min(1000, max(target_bars + 4, 10)) if single_page else 1000
        max_pages = 1 if single_page else max(1, (target_bars // 900) + 2)

        dedup: Dict[int, Tuple[int, float, float, float, float, float]] = {}
        for _ in range(max_pages):
            payload = await self._get_json(
                session,
                "/openApi/swap/v3/quote/klines",
                params={
                    "symbol": self.symbol,
                    "interval": "15m",
                    "endTime": int(cur_end),
                    "limit": int(req_limit),
                },
                timeout_sec=12.0,
            )
            rows = payload.get("data", []) if isinstance(payload, dict) else []
            if not rows:
                break
            min_t = cur_end
            for r in rows:
                try:
                    t_ms = int(r["time"])
                    o = float(r["open"])
                    h = float(r["high"])
                    lo = float(r["low"])
                    c = float(r["close"])
                    v = float(r["volume"])
                except (KeyError, TypeError, ValueError):
                    continue
                if t_ms < min_t:
                    min_t = t_ms
                # 確定足のみ収録: open_ms + 900s <= now_ms
                if t_ms + BAR_15M_MS <= cur_now_ms and c > 0.0:
                    dedup[t_ms] = (t_ms, o, h, lo, c, v)
            if single_page or len(rows) < 200 or len(dedup) >= target_bars + 200:
                break
            cur_end = min_t - 1
            await asyncio.sleep(0.1)

        if not dedup:
            return []
        ordered = [dedup[k] for k in sorted(dedup.keys())]
        return ordered[-target_bars:] if len(ordered) > target_bars else ordered

    async def fetch_market_snapshot(self, session: aiohttp.ClientSession) -> Dict[str, Optional[float]]:
        """Fetch bookTicker + premiumIndex + openInterest concurrently."""
        p_sym = {"symbol": self.symbol}
        bt_res, prem_res, oi_res = await asyncio.gather(
            self._get_json(session, "/openApi/swap/v2/quote/bookTicker", p_sym, timeout_sec=6.0),
            self._get_json(session, "/openApi/swap/v2/quote/premiumIndex", p_sym, timeout_sec=6.0),
            self._get_json(session, "/openApi/swap/v2/quote/openInterest", p_sym, timeout_sec=6.0),
        )

        bid: Optional[float] = None
        ask: Optional[float] = None
        if isinstance(bt_res, dict) and bt_res.get("code") == 0:
            t = bt_res.get("data") or {}
            if isinstance(t, dict) and "book_ticker" in t:
                t = t["book_ticker"]
            if isinstance(t, dict):
                try:
                    b_v = float(t.get("bid_price") or t.get("bidPrice") or 0.0)
                    a_v = float(t.get("ask_price") or t.get("askPrice") or 0.0)
                    bid = b_v if b_v > 0 else None
                    ask = a_v if a_v > 0 else None
                except (TypeError, ValueError):
                    pass

        spread_abs = max(0.0, ask - bid) if (bid is not None and ask is not None and ask >= bid) else None
        mid = (0.5 * (bid + ask)) if (bid is not None and ask is not None) else None
        spread_bps = round((spread_abs / mid) * 10_000.0, 4) if (spread_abs is not None and mid and mid > 0) else None

        mark_px: Optional[float] = None
        index_px: Optional[float] = None
        fr: Optional[float] = None
        if isinstance(prem_res, dict) and prem_res.get("code") == 0:
            d = prem_res.get("data") or {}
            if isinstance(d, list) and d:
                d = d[0]
            if isinstance(d, dict):
                try:
                    if d.get("markPrice") is not None:
                        mark_px = float(d["markPrice"])
                    if d.get("indexPrice") is not None:
                        index_px = float(d["indexPrice"])
                    if d.get("lastFundingRate") is not None:
                        fr = float(d["lastFundingRate"])
                except (TypeError, ValueError):
                    pass

        oi_val: Optional[float] = None
        if isinstance(oi_res, dict) and oi_res.get("code") == 0:
            d = oi_res.get("data") or {}
            if isinstance(d, dict) and d.get("openInterest") is not None:
                try:
                    oi_val = float(d["openInterest"])
                except (TypeError, ValueError):
                    pass

        return {
            "bid": bid,
            "ask": ask,
            "spread_abs": spread_abs,
            "spread_bps": spread_bps,
            "mark_price": mark_px,
            "index_price": index_px,
            "funding_rate": fr,
            "open_interest": oi_val,
        }


class GoldDataCollector:
    """Lightweight, zero-pandas GOLD market data recorder (15m OHLCV + snapshots + 1h WS orderflow)."""

    def __init__(
        self,
        symbol: str = cfg.SYMBOL,
        market_store: Optional[GoldMarketStore] = None,
        orderflow_store: Optional[GoldOrderflowStore] = None,
        fetcher: Optional[GoldPublicFetcher] = None,
        heartbeat_file: Path = cfg.HEARTBEAT_FILE,
        skip_backfill: bool = False,
    ) -> None:
        self.symbol = symbol
        self.market_store = market_store or GoldMarketStore(cfg.MARKET_DATA_DB_PATH)
        self.orderflow_store = orderflow_store or GoldOrderflowStore(cfg.ORDERFLOW_DB_PATH)
        self.fetcher = fetcher or GoldPublicFetcher(symbol=symbol)
        self.heartbeat_file = heartbeat_file
        self.skip_backfill = bool(skip_backfill)
        self._bg_tasks: Set[asyncio.Task] = set()
        self._running: bool = False
        self.latest_stats: Dict[str, Any] = {}

    async def collect_15m_once(
        self,
        session: aiohttp.ClientSession,
        now_jst: Optional[datetime] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Collect new closed 15m bars (incremental or backfill) + market snapshot into SQLite WAL."""
        dt = now_jst or datetime.now(JST)
        now_ms = int(dt.timestamp() * 1000)
        expected_closed_open_ms = ((now_ms // BAR_15M_MS) - 1) * BAR_15M_MS

        stats = self.market_store.get_stats(self.symbol)
        last_stored_ms = int(stats.get("latest_bar_ms", 0) or 0)
        stored_rows = int(stats.get("candles_15m_rows", 0) or 0)

        if (not force) and stored_rows >= 200 and last_stored_ms >= expected_closed_open_ms:
            self.latest_stats = stats
            return {
                "status": "already_collected",
                "latest_bar_ms": last_stored_ms,
                "candles_15m_rows": stored_rows,
            }

        inc_bars = max(16, int(getattr(cfg, "DATA_ONLY_INCREMENTAL_BARS", 64)))
        gap_bars = ((expected_closed_open_ms - last_stored_ms) // BAR_15M_MS) if last_stored_ms > 0 else cfg.CANDLE_FETCH_BARS_15M
        need_backfill = (stored_rows < 200) or (gap_bars > (inc_bars - 4))
        fetch_bars = cfg.CANDLE_FETCH_BARS_15M if need_backfill else inc_bars

        rows = await self.fetcher.fetch_closed_15m_rows(session, bars=fetch_bars, now_ms=now_ms)
        if not rows:
            self.latest_stats = stats
            return {"status": "no_data", "bars": 0}

        saved_bars = self.market_store.upsert_candle_rows(self.symbol, rows)
        snap = await self.fetcher.fetch_market_snapshot(session)
        snap_saved = False
        if isinstance(snap, dict) and any(v is not None for v in snap.values()):
            snap_saved = self.market_store.insert_snapshot(self.symbol, snap, ts_utc=int(dt.timestamp()))

        new_stats = self.market_store.get_stats(self.symbol)
        self.latest_stats = new_stats
        return {
            "status": "collected",
            "saved_bars": saved_bars,
            "candles_15m_rows": new_stats["candles_15m_rows"],
            "snapshots_rows": new_stats["snapshots_rows"],
            "snapshot_saved": snap_saved,
            "latest_bar_ms": new_stats["latest_bar_ms"],
            "backfill": need_backfill,
        }

    def write_heartbeat(self, now_jst: Optional[datetime] = None, ws_connected: bool = False) -> Dict[str, Any]:
        dt = now_jst or datetime.now(JST)
        stats = self.latest_stats or self.market_store.get_stats(self.symbol)
        of_rows = 0
        try:
            of_rows = int(self.orderflow_store.count_buckets(self.symbol))
        except Exception:
            of_rows = 0
        latest_bar_ms = int(stats.get("latest_bar_ms", 0) or 0)
        latest_bar_jst = (
            datetime.fromtimestamp(latest_bar_ms / 1000.0, tz=JST).strftime("%Y-%m-%d %H:%M")
            if latest_bar_ms > 0
            else None
        )
        last_close = stats.get("last_close")
        payload = {
            "timestamp": time.time(),
            "datetime_jst": dt.strftime("%Y-%m-%d %H:%M:%S"),
            "strategy": "GOLD_DATA_COLLECTOR",
            "collector": "gold_data_collector",
            "symbol": self.symbol,
            "mode": "DATA_ONLY",
            "data_only": True,
            "ws_connected": bool(ws_connected),
            "has_position": False,
            "has_pending_order": False,
            "standby": True,
            "last_close": round(float(last_close), 2) if last_close is not None else None,
            "candles_15m_rows": int(stats.get("candles_15m_rows", 0) or 0),
            "snapshots_rows": int(stats.get("snapshots_rows", 0) or 0),
            "orderflow_rows": of_rows,
            "latest_bar_jst": latest_bar_jst,
            "rss_mb": _get_rss_mb(),
        }
        _save_json_atomic(self.heartbeat_file, payload)
        return payload

    async def run_forever(self) -> None:
        self._running = True
        print(
            f"[{_now_jst_str()}] [GoldDataCollector] START (zero-pandas) | "
            f"symbol={self.symbol} | market_db={self.market_store.db_path} | of_db={self.orderflow_store.db_path}"
        )

        ws_client = BingXGoldWS(symbol=self.symbol, orderflow_store=self.orderflow_store)
        await ws_client.start()

        if not self.skip_backfill:
            async def _bg_of_backfill() -> None:
                try:
                    cnt, src = await asyncio.to_thread(
                        self.orderflow_store.backfill_1h_history,
                        self.symbol,
                        cfg.ORDERFLOW_BACKFILL_HOURS,
                    )
                    print(f"[{_now_jst_str()}] [GoldDataCollector] OF backfill inserted={cnt} source={src}")
                except Exception as exc:
                    print(f"[{_now_jst_str()}] [GoldDataCollector] OF backfill warning: {exc}")

            t_bf = asyncio.create_task(_bg_of_backfill())
            self._bg_tasks.add(t_bf)
            t_bf.add_done_callback(self._bg_tasks.discard)

        last_hb = 0.0
        last_log = time.time()
        try:
            async with aiohttp.ClientSession() as session:
                init_res = await self.collect_15m_once(session, force=False)
                print(f"[{_now_jst_str()}] [GoldDataCollector] Init 15m: {init_res} | rss={_get_rss_mb():.1f}MB")
                self.write_heartbeat(ws_connected=bool(ws_client.connected))
                last_hb = time.time()

                while self._running:
                    now_jst = datetime.now(JST)
                    mod15 = now_jst.minute % 15
                    if (mod15 == 0 and now_jst.second >= cfg.EVAL_DELAY_SEC) or (1 <= mod15 <= 3):
                        try:
                            res = await self.collect_15m_once(session, now_jst=now_jst, force=False)
                            if res.get("status") not in ("already_collected",):
                                print(f"[{_now_jst_str(now_jst)}] [GoldDataCollector] 15m: {res}")
                        except Exception as exc:
                            print(f"[{_now_jst_str(now_jst)}] [GoldDataCollector] 15m error: {exc}")

                    now_ts = time.time()
                    if now_ts - last_hb >= HEARTBEAT_INTERVAL_SEC:
                        hb = self.write_heartbeat(now_jst=now_jst, ws_connected=bool(ws_client.connected))
                        last_hb = now_ts
                        if now_ts - last_log >= STATS_LOG_INTERVAL_SEC:
                            print(
                                f"[{_now_jst_str(now_jst)}] [GoldDataCollector] "
                                f"15m_rows={hb['candles_15m_rows']} snaps={hb['snapshots_rows']} "
                                f"of_rows={hb['orderflow_rows']} ws_trades={ws_client.trade_count} "
                                f"ws={hb['ws_connected']} rss={hb['rss_mb']:.1f}MB"
                            )
                            last_log = now_ts

                    await asyncio.sleep(LOOP_SLEEP_SEC)
        finally:
            self._running = False
            for t in list(self._bg_tasks):
                t.cancel()
            if self._bg_tasks:
                await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
            self._bg_tasks.clear()
            await ws_client.stop()
            print(f"[{_now_jst_str()}] [GoldDataCollector] Stopped cleanly.")


async def _amain() -> None:
    cfg.DATA_DIR.mkdir(parents=True, exist_ok=True)
    once = "--once" in sys.argv
    force = "--force" in sys.argv
    skip_bf = "--skip-backfill" in sys.argv
    collector = GoldDataCollector(skip_backfill=skip_bf)

    if once:
        async with aiohttp.ClientSession() as session:
            res = await collector.collect_15m_once(session, force=force)
        hb = collector.write_heartbeat(ws_connected=False)
        print(f"[GoldDataCollector Once] {res} | rss={hb['rss_mb']:.1f}MB")
        return

    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, lambda: setattr(collector, "_running", False))
            except NotImplementedError:
                pass
    await collector.run_forever()


if __name__ == "__main__":
    try:
        asyncio.run(_amain())
    except KeyboardInterrupt:
        pass
