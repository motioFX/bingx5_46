#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bingx_orderflow_collector.py
超軽量・独立常駐 市場約定フロー (`{symbol}@trade`) WebSocket コレクター
(PROJECT_RULES.md §2.3.2 / §7 準拠)

特徴:
- pandas / numpy / matplotlib を一切 import せず、RAM 消費を ~35 MiB に抑制（Oracle VPS 1GB 適合）。
- 全22銘柄 (`LAKE_UNIVERSE_SYMBOLS`) の BingX Perpetual Swap `{symbol}@trade` を購読。
- 生ティックは保存せずメモリ上で 5分バケット (`open, close, quote_volume, tb_quote, delta_quote,
  trades, large_buy_usd, large_sell_usd`) へ集約し、10秒ごとに専用 SQLite WAL DB
  (`Data/lake/orderflow_lake.db`) へバッチ UPSERT。
- 起動時に進行中 5m バケットを DB から復元して欠損を防ぎつつ、別スレッドで Binance 公開 REST
  から過去 36h の未収録バケットを自動ウォームアップ補完する。
"""
from __future__ import annotations

import asyncio
import gzip
import json
import os
import signal
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import pybotters

from orderflow_store import (
    DEFAULT_ORDERFLOW_DB_PATH,
    LARGE_TRADE_USD_THRESHOLD,
    OrderflowStore,
)
from symbol_universe import LAKE_UNIVERSE_SYMBOLS, normalize_symbol

JST = timezone(timedelta(hours=9))
WS_URL = "wss://open-api-swap.bingx.com/swap-market"
FLUSH_INTERVAL_SEC = 10.0
STATS_INTERVAL_SEC = 600.0
SILENCE_RECONNECT_SEC = 60.0
BUCKET_MEM_KEEP_SEC = 900  # 15分より古いバケットはフラッシュ後にメモリ解放
PRUNE_INTERVAL_SEC = 86400.0


def _now_jst_str() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")


def _get_rss_mb() -> float:
    """Linux /proc/self/status 等から RSS (MB) を軽量取得（Windows では 0.0）。"""
    try:
        status_path = Path("/proc/self/status")
        if status_path.exists():
            for line in status_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return float(parts[1]) / 1024.0
    except Exception:
        pass
    return 0.0


class BingXOrderflowCollector:
    """BingX Perpetual Swap `@trade` 軽量 5分バケット集約コレクター."""

    def __init__(
        self,
        symbols: Optional[List[str]] = None,
        db_path: Optional[Path | str] = None,
        skip_backfill: bool = False,
    ):
        self.symbols: List[str] = [normalize_symbol(s) for s in (symbols or LAKE_UNIVERSE_SYMBOLS)]
        self.store = OrderflowStore(db_path=db_path or DEFAULT_ORDERFLOW_DB_PATH)
        self.skip_backfill = bool(skip_backfill)

        # (symbol, ts_5m_utc) -> [open, close, quote_vol, tb_quote, delta_quote, trades, large_buy, large_sell]
        self._buckets: Dict[Tuple[str, int], List[float]] = {}
        self._dirty_keys: Set[Tuple[str, int]] = set()
        self._bg_tasks: Set[asyncio.Task] = set()
        self._running: bool = False
        self._last_any_msg_time: float = time.time()
        self._ws_app: Optional[Any] = None

        # 稼働統計
        self._msg_count: int = 0
        self._trade_count: int = 0
        self._last_stats_ts: float = time.time()
        self._last_prune_ts: float = time.time()

    def _restore_active_buckets(self) -> int:
        """再起動時に現在進行中 5m バケットの既存 `bingx_ws` 集計値を復元する."""
        cur_bucket = (int(time.time()) // 300) * 300
        restored = 0
        for sym in self.symbols:
            try:
                rec = self.store.load_bucket_for_resume(sym, cur_bucket)
                if rec:
                    self._buckets[(sym, cur_bucket)] = [
                        float(rec["open"]),
                        float(rec["close"]),
                        float(rec["quote_volume"]),
                        float(rec["tb_quote"]),
                        float(rec["delta_quote"]),
                        float(rec["trades"]),
                        float(rec["large_buy_usd"]),
                        float(rec["large_sell_usd"]),
                    ]
                    restored += 1
            except Exception:
                pass
        return restored

    def ingest_trade_item(self, sym_hint: str, item: Dict[str, Any]) -> None:
        """1件の BingX `@trade` レコードをメモリ上の 5分バケットへ集約する."""
        sym = normalize_symbol(str(item.get("s") or sym_hint or ""))
        if not sym:
            return
        try:
            px = float(item.get("p") or 0.0)
            qty = float(item.get("q") or 0.0)
            ts_ms = int(item.get("T") or 0)
        except (TypeError, ValueError):
            return
        if px <= 0.0 or qty <= 0.0 or ts_ms <= 0:
            return

        quote_usd = px * qty
        # BingX / Binance 標準仕様: m == True は買い手が Maker (成行売り / Taker Sell)
        # m == False は買い手が Taker (成行買い / Taker Buy)
        is_buyer_maker = bool(item.get("m", False))
        bucket_ts = (ts_ms // 300_000) * 300
        key = (sym, bucket_ts)

        b = self._buckets.get(key)
        if b is None:
            b = [px, px, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
            self._buckets[key] = b

        if b[0] <= 0.0:
            b[0] = px
        b[1] = px
        b[2] += quote_usd
        if not is_buyer_maker:
            b[3] += quote_usd
            b[4] += quote_usd
            if quote_usd >= LARGE_TRADE_USD_THRESHOLD:
                b[6] += quote_usd
        else:
            b[4] -= quote_usd
            if quote_usd >= LARGE_TRADE_USD_THRESHOLD:
                b[7] += quote_usd
        b[5] += 1.0

        self._dirty_keys.add(key)
        self._trade_count += 1

    def flush_dirty_buckets(self) -> int:
        """変更があったバケットを SQLite WAL DB へ一括フラッシュし、古いバケットをメモリ解放する."""
        if not self._dirty_keys:
            return 0
        keys = list(self._dirty_keys)
        self._dirty_keys.clear()
        now_sec = int(time.time())
        rows: List[Tuple[Any, ...]] = []
        for k in keys:
            b = self._buckets.get(k)
            if b is None:
                continue
            sym, ts_5m = k
            rows.append(
                (
                    sym,
                    int(ts_5m),
                    float(b[0]),
                    float(b[1]),
                    float(b[2]),
                    float(b[3]),
                    float(b[4]),
                    int(b[5]),
                    float(b[6]),
                    float(b[7]),
                    "bingx_ws",
                    now_sec,
                )
            )
        written = 0
        if rows:
            try:
                written = self.store.upsert_buckets(rows, overwrite_ws=True)
            except Exception as exc:
                # 書き込み失敗時は次回リトライのため戻す
                self._dirty_keys.update(keys)
                print(f"[{_now_jst_str()}] [OrderflowCollector] DB flush warning: {exc}", flush=True)
                return 0

        # 古いバケットをメモリからパージ（進行中および直近15分のみ保持）
        cutoff = now_sec - BUCKET_MEM_KEEP_SEC
        stale_keys = [k for k in self._buckets.keys() if k[1] < cutoff and k not in self._dirty_keys]
        for sk in stale_keys:
            self._buckets.pop(sk, None)

        return written

    async def _safe_send_str(self, ws: Any, text: str) -> bool:
        if ws is None:
            return False
        try:
            if getattr(ws, "closed", False):
                return False
            await ws.send_str(text)
            return True
        except (asyncio.CancelledError, Exception):
            return False

    async def _flush_loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(FLUSH_INTERVAL_SEC)
                self.flush_dirty_buckets()

                now = time.time()
                if (now - self._last_stats_ts) >= STATS_INTERVAL_SEC:
                    self._last_stats_ts = now
                    rss = _get_rss_mb()
                    db_rows = self.store.count_rows()
                    print(
                        f"[{_now_jst_str()}] [OrderflowCollector] "
                        f"msgs={self._msg_count:,} trades={self._trade_count:,} "
                        f"mem_buckets={len(self._buckets)} db_rows={db_rows:,} "
                        f"rss={rss:.1f}MB",
                        flush=True,
                    )
                    self._msg_count = 0
                    self._trade_count = 0

                if (now - self._last_prune_ts) >= PRUNE_INTERVAL_SEC:
                    self._last_prune_ts = now
                    pruned = await asyncio.to_thread(self.store.prune_older_than, 120)
                    if pruned > 0:
                        print(f"[{_now_jst_str()}] [OrderflowCollector] pruned {pruned:,} old rows (>120d)", flush=True)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                print(f"[{_now_jst_str()}] [OrderflowCollector] flush loop error: {exc}", flush=True)

    async def _warmup_backfill_task(self) -> None:
        if self.skip_backfill:
            return
        try:
            print(
                f"[{_now_jst_str()}] [OrderflowCollector] Binance REST 36h ウォームアップ補完開始 ({len(self.symbols)}銘柄)...",
                flush=True,
            )
            counts = await asyncio.to_thread(self.store.backfill_from_binance_rest, self.symbols, 36)
            total_ins = sum(counts.values())
            ok_syms = sum(1 for v in counts.values() if v > 0)
            print(
                f"[{_now_jst_str()}] [OrderflowCollector] ウォームアップ補完完了: 新規補完={total_ins:,}行 ({ok_syms}/{len(self.symbols)}銘柄更新)",
                flush=True,
            )
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            print(f"[{_now_jst_str()}] [OrderflowCollector] backfill warning: {exc}", flush=True)

    async def _ws_loop(self) -> None:
        sub_list = [
            {"id": f"of_{sym}", "reqType": "sub", "dataType": f"{sym}@trade"}
            for sym in self.symbols
        ]
        while self._running:
            try:
                async with pybotters.Client() as client:
                    def on_message_bytes(msg: bytes, ws: Any) -> None:
                        self._last_any_msg_time = time.time()
                        self._msg_count += 1
                        try:
                            text = gzip.decompress(msg).decode("utf-8")
                            if text.lower() == "ping":
                                if ws is not None and not getattr(ws, "closed", False):
                                    t = asyncio.create_task(self._safe_send_str(ws, "Pong"))
                                    self._bg_tasks.add(t)
                                    t.add_done_callback(self._bg_tasks.discard)
                                return
                            payload = json.loads(text)
                            d_type = str(payload.get("dataType") or "")
                            if "@trade" not in d_type:
                                return
                            sym_hint = d_type.split("@")[0]
                            items = payload.get("data")
                            if isinstance(items, list):
                                for it in items:
                                    if isinstance(it, dict):
                                        self.ingest_trade_item(sym_hint, it)
                            elif isinstance(items, dict):
                                self.ingest_trade_item(sym_hint, items)
                        except Exception:
                            pass

                    self._last_any_msg_time = time.time()
                    print(
                        f"[{_now_jst_str()}] [OrderflowCollector] WS接続開始: {WS_URL} ({len(self.symbols)}銘柄 @trade)",
                        flush=True,
                    )
                    self._ws_app = await client.ws_connect(
                        WS_URL,
                        send_json=sub_list,
                        hdlr_bytes=on_message_bytes,
                        autoping=True,
                        heartbeat=15.0,
                    )

                    while self._running:
                        if (time.time() - self._last_any_msg_time) > SILENCE_RECONNECT_SEC:
                            print(
                                f"[{_now_jst_str()}] [OrderflowCollector] {SILENCE_RECONNECT_SEC:.0f}秒無音検知 -> 再接続",
                                flush=True,
                            )
                            break
                        if hasattr(self._ws_app, "wait"):
                            try:
                                await asyncio.wait_for(self._ws_app.wait(), timeout=1.0)
                                print(f"[{_now_jst_str()}] [OrderflowCollector] WS切断検知 -> 再接続", flush=True)
                                break
                            except asyncio.TimeoutError:
                                pass
                        else:
                            await asyncio.sleep(1.0)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                print(f"[{_now_jst_str()}] [OrderflowCollector] WS例外: {exc}", flush=True)
                if self._running:
                    await asyncio.sleep(3.0)

    async def run(self) -> None:
        self._running = True
        restored = self._restore_active_buckets()
        print(
            f"[{_now_jst_str()}] [OrderflowCollector] 起動 (PID={os.getpid()}, DB={self.store.db_path}, "
            f"symbols={len(self.symbols)}, restored_active={restored})",
            flush=True,
        )

        flush_task = asyncio.create_task(self._flush_loop())
        backfill_task = asyncio.create_task(self._warmup_backfill_task())
        try:
            await self._ws_loop()
        finally:
            self._running = False
            for t in (flush_task, backfill_task, *list(self._bg_tasks)):
                if not t.done():
                    t.cancel()
            await asyncio.gather(flush_task, backfill_task, *list(self._bg_tasks), return_exceptions=True)
            self._bg_tasks.clear()
            written = self.flush_dirty_buckets()
            print(
                f"[{_now_jst_str()}] [OrderflowCollector] 安全終了完了 (最終フラッシュ={written}バケット)",
                flush=True,
            )

    def request_stop(self) -> None:
        self._running = False


async def _async_main() -> None:
    skip_backfill = "--skip-backfill" in sys.argv
    collector = BingXOrderflowCollector(skip_backfill=skip_backfill)
    loop = asyncio.get_running_loop()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, collector.request_stop)
            except NotImplementedError:
                pass

    await collector.run()


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    try:
        asyncio.run(_async_main())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
