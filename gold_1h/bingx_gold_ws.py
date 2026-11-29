# -*- coding: utf-8 -*-
"""Resilient BingX 1h WebSocket client for NCCOGOLD2USD-USDT."""
from __future__ import annotations

import asyncio
import gzip
import json
import time
from typing import Any, Callable, Dict, Optional, Set

import aiohttp

import gold_config as cfg


class BingXGoldWS:
    """Subscribes to 1h gold kline stream with automatic reconnect and safe pong."""

    def __init__(
        self,
        symbol: str = cfg.SYMBOL,
        ws_url: str = cfg.BINGX_WS_URL,
        on_bar_close: Optional[Callable[[int, Dict[str, Any]], None]] = None,
    ) -> None:
        self.symbol = symbol
        self.ws_url = ws_url
        self.on_bar_close = on_bar_close

        self.latest_price: float = 0.0
        self.last_msg_ts: float = 0.0
        self.last_bar_end_ms: Optional[int] = None
        self.connected: bool = False

        self._running: bool = False
        self._task: Optional[asyncio.Task] = None
        self._bg_tasks: Set[asyncio.Task] = set()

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

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        for t in list(self._bg_tasks):
            t.cancel()
        if self._bg_tasks:
            await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
        self._bg_tasks.clear()
        self.connected = False

    async def _run_loop(self) -> None:
        backoff = 2.0
        sub_req = {
            "id": f"sub_{self.symbol}_1h",
            "reqType": "sub",
            "dataType": f"{self.symbol}@kline_1h",
        }
        while self._running:
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.ws_connect(self.ws_url, heartbeat=15.0, timeout=15) as ws:
                        self.connected = True
                        self.last_msg_ts = time.time()
                        backoff = 2.0
                        await ws.send_json(sub_req)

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
                            if f"{self.symbol}@kline_1h" not in str(data.get("dataType", "")):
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
