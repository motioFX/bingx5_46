# -*- coding: utf-8 -*-
"""Resilient BingX 1h WebSocket client for NCCOGOLD2USD-USDT (kline_1h + @trade orderflow)."""
from __future__ import annotations

import asyncio
import gzip
import json
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import aiohttp

import gold_config as cfg
from gold_orderflow_store import GoldOrderflowStore, LARGE_TRADE_USD_THRESHOLD

WS_SOURCE_NAME: str = "bingx_ws"
BUCKET_MEM_KEEP_SEC: int = 7200  # 進行中および直近2時間分のみメモリ保持
PRUNE_INTERVAL_SEC: float = 86400.0


class BingXGoldWS:
    """Subscribes to 1h gold kline + @trade orderflow streams with automatic reconnect and safe pong."""

    def __init__(
        self,
        symbol: str = cfg.SYMBOL,
        ws_url: str = cfg.BINGX_WS_URL,
        on_bar_close: Optional[Callable[[int, Dict[str, Any]], None]] = None,
        orderflow_store: Optional[GoldOrderflowStore] = None,
    ) -> None:
        self.symbol = symbol
        self.ws_url = ws_url
        self.on_bar_close = on_bar_close
        self.orderflow_store = orderflow_store

        self.latest_price: float = 0.0
        self.last_msg_ts: float = 0.0
        self.last_bar_end_ms: Optional[int] = None
        self.connected: bool = False

        # 1h orderflow buckets: ts_1h_utc -> [open, close, qv, tb_q, delta_q, trades, large_buy, large_sell]
        self._of_buckets: Dict[int, List[float]] = {}
        self._of_dirty: Set[int] = set()
        self.trade_count: int = 0
        self._stale_skipped: int = 0
        self._last_prune_ts: float = time.time()

        self._running: bool = False
        self._task: Optional[asyncio.Task] = None
        self._flush_task: Optional[asyncio.Task] = None
        self._bg_tasks: Set[asyncio.Task] = set()

        if self.orderflow_store is not None:
            self._restore_active_bucket()

    def _restore_active_bucket(self) -> None:
        if self.orderflow_store is None:
            return
        cur_bucket = (int(time.time()) // 3600) * 3600
        try:
            rec = self.orderflow_store.load_bucket_for_resume(self.symbol, cur_bucket, ws_source=WS_SOURCE_NAME)
            if rec:
                self._of_buckets[cur_bucket] = [
                    float(rec["open"]),
                    float(rec["close"]),
                    float(rec["quote_volume"]),
                    float(rec["tb_quote"]),
                    float(rec["delta_quote"]),
                    float(rec["trades"]),
                    float(rec["large_buy_usd"]),
                    float(rec["large_sell_usd"]),
                ]
        except Exception:
            pass

    def ingest_trade_item(
        self,
        item: Dict[str, Any],
        *,
        ignore_stale_snapshot: bool = False,
        now_sec: Optional[float] = None,
    ) -> bool:
        """1件の BingX `@trade` レコードを 1h バケットへ集約する."""
        try:
            px = float(item.get("p") or 0.0)
            qty = float(item.get("q") or 0.0)
            ts_ms = int(item.get("T") or 0)
        except (TypeError, ValueError):
            return False
        if px <= 0.0 or qty <= 0.0 or ts_ms <= 0:
            return False

        bucket_ts = (ts_ms // 3_600_000) * 3600
        if ignore_stale_snapshot:
            cur_now = time.time() if now_sec is None else float(now_sec)
            cur_bucket = (int(cur_now) // 3600) * 3600
            if bucket_ts < cur_bucket and ((cur_now * 1000.0) - ts_ms) > 15_000.0:
                self._stale_skipped += 1
                return False

        quote_usd = px * qty
        # BingX 標準仕様: m == False が Taker Buy (成行買い), m == True が Taker Sell (成行売り)
        is_taker_buy = not bool(item.get("m", False))
        b = self._of_buckets.get(bucket_ts)
        if b is None:
            b = [px, px, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
            self._of_buckets[bucket_ts] = b

        if b[0] <= 0.0:
            b[0] = px
        b[1] = px
        b[2] += quote_usd
        if is_taker_buy:
            b[3] += quote_usd
            b[4] += quote_usd
            if quote_usd >= LARGE_TRADE_USD_THRESHOLD:
                b[6] += quote_usd
        else:
            b[4] -= quote_usd
            if quote_usd >= LARGE_TRADE_USD_THRESHOLD:
                b[7] += quote_usd
        b[5] += 1.0

        self._of_dirty.add(bucket_ts)
        self.trade_count += 1
        return True

    def flush_orderflow(self) -> int:
        """変更があった 1h バケットを SQLite WAL DB へバッチ UPSERT し、古いメモリバケットを解放する."""
        if self.orderflow_store is None or not self._of_dirty:
            return 0
        keys = list(self._of_dirty)
        self._of_dirty.clear()
        now_sec = int(time.time())
        rows: List[Tuple[Any, ...]] = []
        for ts_1h in keys:
            b = self._of_buckets.get(ts_1h)
            if b is None:
                continue
            rows.append(
                (
                    self.symbol,
                    int(ts_1h),
                    float(b[0]),
                    float(b[1]),
                    float(b[2]),
                    float(b[3]),
                    float(b[4]),
                    int(b[5]),
                    float(b[6]),
                    float(b[7]),
                    WS_SOURCE_NAME,
                    now_sec,
                )
            )
        written = 0
        if rows:
            try:
                written = self.orderflow_store.upsert_buckets(rows, overwrite_ws=True)
            except Exception:
                self._of_dirty.update(keys)
                return 0

        cutoff = now_sec - BUCKET_MEM_KEEP_SEC
        for sk in [k for k in self._of_buckets.keys() if k < cutoff and k not in self._of_dirty]:
            self._of_buckets.pop(sk, None)
        return written

    def _spawn(self, coro) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            coro.close()
            return
        t = asyncio.create_task(coro)
        self._bg_tasks.add(t)
        t.add_done_callback(self._bg_tasks.discard)

    async def _safe_send_str(self, ws: Optional[aiohttp.ClientWebSocketResponse], msg: str) -> None:
        try:
            if ws is not None and not ws.closed:
                await ws.send_str(msg)
        except Exception:
            pass

    async def _flush_loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(cfg.ORDERFLOW_FLUSH_INTERVAL_SEC)
                self.flush_orderflow()
                if self.orderflow_store is not None and (time.time() - self._last_prune_ts) >= PRUNE_INTERVAL_SEC:
                    self._last_prune_ts = time.time()
                    await asyncio.to_thread(self.orderflow_store.prune_older_than, cfg.ORDERFLOW_RETENTION_DAYS)
            except asyncio.CancelledError:
                break
            except Exception:
                pass

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop())
        if self.orderflow_store is not None:
            self._flush_task = asyncio.create_task(self._flush_loop())

    async def stop(self) -> None:
        self._running = False
        for t in (self._flush_task, self._task):
            if t:
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass
        self._flush_task = None
        self._task = None
        for t in list(self._bg_tasks):
            t.cancel()
        if self._bg_tasks:
            await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
        self._bg_tasks.clear()
        self.flush_orderflow()
        self.connected = False

    async def _run_loop(self) -> None:
        backoff = 2.0
        sub_kline = {
            "id": f"sub_{self.symbol}_1h",
            "reqType": "sub",
            "dataType": f"{self.symbol}@kline_1h",
        }
        sub_trade = {
            "id": f"sub_{self.symbol}_trade",
            "reqType": "sub",
            "dataType": f"{self.symbol}@trade",
        }
        while self._running:
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.ws_connect(self.ws_url, heartbeat=15.0, timeout=15) as ws:
                        self.connected = True
                        self.last_msg_ts = time.time()
                        backoff = 2.0
                        await ws.send_json(sub_kline)
                        if self.orderflow_store is not None:
                            await ws.send_json(sub_trade)

                        while self._running:
                            if (time.time() - self.last_msg_ts) > 60.0:
                                break
                            try:
                                msg = await asyncio.wait_for(ws.receive(), timeout=5.0)
                            except asyncio.TimeoutError:
                                continue
                            if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE):
                                break
                            self.last_msg_ts = time.time()
                            text = ""
                            if msg.type == aiohttp.WSMsgType.BINARY:
                                text = gzip.decompress(msg.data).decode("utf-8", errors="replace")
                            elif msg.type == aiohttp.WSMsgType.TEXT:
                                text = msg.data
                            else:
                                continue

                            if text.lower() == "ping":
                                self._spawn(self._safe_send_str(ws, "Pong"))
                                continue

                            data = json.loads(text)
                            dtype = str(data.get("dataType", ""))
                            if f"{self.symbol}@trade" in dtype:
                                items = data.get("data")
                                if isinstance(items, list):
                                    for it in items:
                                        if isinstance(it, dict):
                                            self.ingest_trade_item(it, ignore_stale_snapshot=True)
                                elif isinstance(items, dict):
                                    self.ingest_trade_item(items, ignore_stale_snapshot=True)
                                continue

                            if f"{self.symbol}@kline_1h" not in dtype:
                                continue
                            k_list = data.get("data")
                            k = k_list[-1] if isinstance(k_list, list) and k_list else (k_list if isinstance(k_list, dict) else None)
                            if not k:
                                continue
                            close_px = float(k.get("c", 0.0) or 0.0)
                            if close_px > 0:
                                self.latest_price = close_px
                            end_ms = int(k.get("T", 0) or 0)
                            if end_ms > 0:
                                if self.last_bar_end_ms is not None and end_ms > self.last_bar_end_ms:
                                    if self.on_bar_close:
                                        try:
                                            self.on_bar_close(end_ms, k)
                                        except Exception:
                                            pass
                                self.last_bar_end_ms = end_ms
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.connected = False
                if self._running:
                    print(f"[BingX WS] Reconnecting in {backoff:.0f}s ({exc})")
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2.0, 60.0)
            finally:
                self.connected = False
