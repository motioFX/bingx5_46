# -*- coding: utf-8 -*-
"""
gold_orderflow_store.py
GOLD 2号機専用 市場約定フロー (1h バケット) SQLite WAL ストア ＆ 因果特徴量結合モジュール

特徴:
- 親1号機とは完全に分離した専用 WAL DB (`gold_1h/Data/gold_orderflow.db`) を使用。
- 銘柄ティッカーの大文字小文字（例: Hyperliquid `xyz:GOLD` / BingX `NCCOGOLD2USD-USDT`）を厳格保持。
- 過去 1000h の未収録確定 1h バケットは Binance 先物 `XAUUSDT` (`fapi/v1/klines`) を優先補完し、
  米国 IP 等で HTTP 451 / 403 となる環境では自動的に Binance 公開マーケットデータ `PAXGUSDT`
  (`data-api.binance.vision/api/v3/klines`) へフォールバックする。
- 既存の WS 実測バケット (`bingx_ws` / `hyperliquid_ws`) は `INSERT OR IGNORE` により絶対に上書きしない。
"""
from __future__ import annotations

import json
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

LARGE_TRADE_USD_THRESHOLD: float = 10_000.0
BINANCE_FAPI_KLINES_URL: str = "https://fapi.binance.com/fapi/v1/klines"
BINANCE_VISION_KLINES_URL: str = "https://data-api.binance.vision/api/v3/klines"


class GoldOrderflowStore:
    """GOLD 2号機専用 1h 約定フロー SQLite WAL ストア."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self, readonly: bool = False) -> sqlite3.Connection:
        if readonly and self.db_path.exists():
            uri = f"file:{self.db_path.as_posix()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        else:
            conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.execute("PRAGMA busy_timeout=5000;")
        if not readonly:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect(readonly=False)
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS gold_orderflow_1h (
                    symbol TEXT NOT NULL,
                    ts_utc INTEGER NOT NULL,
                    open REAL NOT NULL DEFAULT 0.0,
                    close REAL NOT NULL DEFAULT 0.0,
                    quote_volume REAL NOT NULL DEFAULT 0.0,
                    tb_quote REAL NOT NULL DEFAULT 0.0,
                    delta_quote REAL NOT NULL DEFAULT 0.0,
                    trades INTEGER NOT NULL DEFAULT 0,
                    large_buy_usd REAL NOT NULL DEFAULT 0.0,
                    large_sell_usd REAL NOT NULL DEFAULT 0.0,
                    source TEXT NOT NULL,
                    updated_at_utc INTEGER NOT NULL,
                    PRIMARY KEY (symbol, ts_utc)
                );
                CREATE INDEX IF NOT EXISTS idx_gold_of_1h_ts ON gold_orderflow_1h(ts_utc);
                """
            )
            conn.commit()
        finally:
            conn.close()

    def upsert_buckets(self, rows: Sequence[Tuple[Any, ...]], overwrite_ws: bool = True) -> int:
        """1h バケット行を一括 UPSERT する.

        rows 各要素:
          (symbol, ts_utc, open, close, quote_volume, tb_quote, delta_quote,
           trades, large_buy_usd, large_sell_usd, source, updated_at_utc)
        """
        if not rows:
            return 0
        sql_ws = """
            INSERT INTO gold_orderflow_1h (
                symbol, ts_utc, open, close, quote_volume, tb_quote, delta_quote,
                trades, large_buy_usd, large_sell_usd, source, updated_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol, ts_utc) DO UPDATE SET
                open = CASE WHEN excluded.open > 0 THEN excluded.open ELSE gold_orderflow_1h.open END,
                close = CASE WHEN excluded.close > 0 THEN excluded.close ELSE gold_orderflow_1h.close END,
                quote_volume = excluded.quote_volume,
                tb_quote = excluded.tb_quote,
                delta_quote = excluded.delta_quote,
                trades = excluded.trades,
                large_buy_usd = excluded.large_buy_usd,
                large_sell_usd = excluded.large_sell_usd,
                source = excluded.source,
                updated_at_utc = excluded.updated_at_utc
        """
        sql_backfill = """
            INSERT OR IGNORE INTO gold_orderflow_1h (
                symbol, ts_utc, open, close, quote_volume, tb_quote, delta_quote,
                trades, large_buy_usd, large_sell_usd, source, updated_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        conn = self._connect(readonly=False)
        try:
            cur = conn.executemany(sql_ws if overwrite_ws else sql_backfill, rows)
            conn.commit()
            return int(cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else len(rows))
        finally:
            conn.close()

    def load_bucket_for_resume(self, symbol: str, ts_utc: int, ws_source: str) -> Optional[Dict[str, Any]]:
        """再起動時に進行中 1h バケットの既存 WS 実測集計を復元する."""
        sym = str(symbol).strip()
        if not self.db_path.exists():
            return None
        conn = self._connect(readonly=True)
        try:
            row = conn.execute(
                """
                SELECT open, close, quote_volume, tb_quote, delta_quote,
                       trades, large_buy_usd, large_sell_usd, source
                FROM gold_orderflow_1h
                WHERE symbol = ? AND ts_utc = ? AND source = ?
                """,
                (sym, int(ts_utc), str(ws_source)),
            ).fetchone()
            if not row:
                return None
            return {
                "open": float(row[0]),
                "close": float(row[1]),
                "quote_volume": float(row[2]),
                "tb_quote": float(row[3]),
                "delta_quote": float(row[4]),
                "trades": int(row[5]),
                "large_buy_usd": float(row[6]),
                "large_sell_usd": float(row[7]),
                "source": str(row[8]),
            }
        finally:
            conn.close()

    def prune_older_than(self, retention_days: int = 120) -> int:
        cutoff = int(time.time()) - max(7, int(retention_days)) * 86400
        conn = self._connect(readonly=False)
        try:
            cur = conn.execute("DELETE FROM gold_orderflow_1h WHERE ts_utc < ?", (cutoff,))
            conn.commit()
            return int(cur.rowcount or 0)
        finally:
            conn.close()

    def count_rows(self) -> int:
        if not self.db_path.exists():
            return 0
        conn = self._connect(readonly=True)
        try:
            row = conn.execute("SELECT COUNT(*) FROM gold_orderflow_1h").fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()

    def get_bar_dr_map(self, symbol: str, start_ts_utc: int, end_ts_utc: int) -> Dict[int, Tuple[float, str]]:
        """指定期間の 1h バケットから `ts_utc -> (bar_dr, source)` を返す."""
        if not self.db_path.exists():
            return {}
        sym = str(symbol).strip()
        conn = self._connect(readonly=True)
        try:
            rows = conn.execute(
                """
                SELECT ts_utc, quote_volume, delta_quote, source
                FROM gold_orderflow_1h
                WHERE symbol = ? AND ts_utc >= ? AND ts_utc <= ?
                ORDER BY ts_utc ASC
                """,
                (sym, int(start_ts_utc), int(end_ts_utc)),
            ).fetchall()
            out: Dict[int, Tuple[float, str]] = {}
            for ts_u, qv, dq, src in rows:
                qv_f = float(qv or 0.0)
                if qv_f > 1e-9:
                    out[int(ts_u)] = (float(dq or 0.0) / qv_f, str(src or ""))
            return out
        finally:
            conn.close()

    def attach_orderflow_to_df(self, df_1h: Any, symbol: str) -> Any:
        """確定 1h 足 DataFrame (`time_ms` 列必須) へ厳密同一足マッチングで `bar_dr` / `of_source` 列を付与する."""
        if df_1h is None or getattr(df_1h, "empty", True):
            return df_1h
        work = df_1h.copy()
        if "time_ms" not in work.columns:
            work["bar_dr"] = float("nan")
            work["of_source"] = "none"
            return work

        ts_list = [int(t) // 1000 for t in work["time_ms"].tolist()]
        if not ts_list:
            work["bar_dr"] = float("nan")
            work["of_source"] = "none"
            return work

        try:
            dr_map = self.get_bar_dr_map(symbol, min(ts_list), max(ts_list))
        except Exception:
            dr_map = {}

        bar_drs: List[float] = []
        sources: List[str] = []
        for ts_u in ts_list:
            hit = dr_map.get(ts_u)
            if hit is not None:
                bar_drs.append(float(hit[0]))
                sources.append(str(hit[1]))
            else:
                bar_drs.append(float("nan"))
                sources.append("none")
        work["bar_dr"] = bar_drs
        work["of_source"] = sources
        return work

    def _fetch_binance_1h_rows(
        self,
        store_symbol: str,
        start_ms: int,
        cur_1h_open_ms: int,
        use_vision: bool,
        timeout: float,
    ) -> Tuple[List[Tuple[Any, ...]], Optional[int], str]:
        if use_vision:
            base_url = BINANCE_VISION_KLINES_URL
            api_sym = "PAXGUSDT"
            source_name = "binance_vision_paxg"
        else:
            base_url = BINANCE_FAPI_KLINES_URL
            api_sym = "XAUUSDT"
            source_name = "binance_fapi_xau"

        params = urllib.parse.urlencode(
            {
                "symbol": api_sym,
                "interval": "1h",
                "startTime": str(start_ms),
                "limit": "1000",
            }
        )
        url = f"{base_url}?{params}"
        req = urllib.request.Request(url, headers={"User-Agent": "gold-1h-orderflow/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = int(getattr(resp, "status", 200) or 200)
                if status != 200:
                    return [], status, source_name
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as he:
            return [], int(getattr(he, "code", 0) or 0), source_name
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            return [], None, source_name

        if not isinstance(data, list):
            return [], 200, source_name

        rows: List[Tuple[Any, ...]] = []
        upd_ts = int(time.time())
        sym = str(store_symbol).strip()
        for k in data:
            if not isinstance(k, list) or len(k) < 11:
                continue
            open_ms = int(k[0])
            if open_ms >= cur_1h_open_ms:
                continue
            ts_utc = open_ms // 1000
            o_px = float(k[1])
            c_px = float(k[4])
            qv = float(k[7])
            tr = int(k[8])
            tbq = float(k[10])
            dq = 2.0 * tbq - qv
            rows.append(
                (
                    sym,
                    ts_utc,
                    o_px,
                    c_px,
                    qv,
                    tbq,
                    dq,
                    tr,
                    0.0,
                    0.0,
                    source_name,
                    upd_ts,
                )
            )
        return rows, 200, source_name

    def backfill_1h_history(
        self,
        symbol: str,
        hours: int = 1000,
        timeout: float = 10.0,
    ) -> Tuple[int, str]:
        """過去 `hours` 時間分の確定 1h オーダーフローを未収録バケットのみ補完する.

        `fapi.binance.com` (`XAUUSDT`) を優先試行し、HTTP 451 / 403 または取得不可環境では
        `data-api.binance.vision` (`PAXGUSDT`) へ自動フォールバックする。
        既存 WS 実測バケットは `INSERT OR IGNORE` により一切上書きしない。
        """
        now_sec = int(time.time())
        cur_1h_open_ms = ((now_sec // 3600) * 3600) * 1000
        start_ms = (now_sec - max(24, int(hours)) * 3600) * 1000

        rows, status, src = self._fetch_binance_1h_rows(
            store_symbol=symbol,
            start_ms=start_ms,
            cur_1h_open_ms=cur_1h_open_ms,
            use_vision=False,
            timeout=timeout,
        )
        if not rows and (status in (451, 403, None) or status != 200):
            rows, status, src = self._fetch_binance_1h_rows(
                store_symbol=symbol,
                start_ms=start_ms,
                cur_1h_open_ms=cur_1h_open_ms,
                use_vision=True,
                timeout=timeout,
            )
        if not rows:
            return 0, "none"
        cnt = self.upsert_buckets(rows, overwrite_ws=False)
        return cnt, src

    def count_buckets(self, symbol: str) -> int:
        """指定銘柄の蓄積済み 1h 約定フローバケット行数を返す."""
        if not self.db_path.exists():
            return 0
        sym = str(symbol).strip()
        conn = self._connect(readonly=True)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM gold_orderflow_1h WHERE symbol = ?",
                (sym,),
            ).fetchone()
            return int(row[0] or 0) if row else 0
        finally:
            conn.close()
