# -*- coding: utf-8 -*-
"""
gold_market_store.py
GOLD 2号機専用 市場データ (15m 確定足 OHLCV + 板気配/FR/OI スナップショット) SQLite WAL ストア
================================================================================================
- 標準ライブラリのみ（pandas / numpy 不使用）で起動・動作し、超軽量コレクターでもゼロ負荷で使える。
- 親1号機とは完全に分離した専用 WAL DB (`gold_1h/Data/gold_market_data.db`) へ無制限蓄積する。
- 15m 確定足は `(symbol, time_ms)` 主キーで冪等 UPSERT し、差分取得のみで API 負荷を最小化する。
- スナップショットは `(symbol, ts_utc)` 主キーで板気配・スプレッド・Mark/Index・FR・OI を記録する。
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Sequence, Tuple


class GoldMarketStore:
    """Persistent SQLite WAL store for GOLD 15m closed candles and market snapshots (zero-pandas)."""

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
                CREATE TABLE IF NOT EXISTS gold_candles_15m (
                    symbol TEXT NOT NULL,
                    time_ms INTEGER NOT NULL,
                    open REAL NOT NULL,
                    high REAL NOT NULL,
                    low REAL NOT NULL,
                    close REAL NOT NULL,
                    volume REAL NOT NULL,
                    updated_at_utc INTEGER NOT NULL,
                    PRIMARY KEY (symbol, time_ms)
                );
                CREATE INDEX IF NOT EXISTS idx_gold_15m_ts ON gold_candles_15m(time_ms);

                CREATE TABLE IF NOT EXISTS gold_market_snapshots (
                    symbol TEXT NOT NULL,
                    ts_utc INTEGER NOT NULL,
                    bid REAL,
                    ask REAL,
                    spread_abs REAL,
                    spread_bps REAL,
                    mark_price REAL,
                    index_price REAL,
                    funding_rate REAL,
                    open_interest REAL,
                    PRIMARY KEY (symbol, ts_utc)
                );
                CREATE INDEX IF NOT EXISTS idx_gold_snap_ts ON gold_market_snapshots(ts_utc);
                """
            )
            conn.commit()
        finally:
            conn.close()

    def upsert_candle_rows(
        self,
        symbol: str,
        rows: Iterable[Tuple[int, float, float, float, float, float]],
    ) -> int:
        """Upsert raw (time_ms, open, high, low, close, volume) tuples without pandas."""
        sym = str(symbol).strip()
        now_utc = int(time.time())
        prepared = []
        for t_ms, o, h, lo, c, v in rows:
            t_i = int(t_ms)
            c_f = float(c)
            if t_i <= 0 or c_f <= 0.0:
                continue
            prepared.append((sym, t_i, float(o), float(h), float(lo), c_f, float(v), now_utc))
        if not prepared:
            return 0
        sql = """
            INSERT INTO gold_candles_15m (
                symbol, time_ms, open, high, low, close, volume, updated_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol, time_ms) DO UPDATE SET
                open = excluded.open,
                high = excluded.high,
                low = excluded.low,
                close = excluded.close,
                volume = excluded.volume,
                updated_at_utc = excluded.updated_at_utc
        """
        conn = self._connect(readonly=False)
        try:
            conn.executemany(sql, prepared)
            conn.commit()
            return len(prepared)
        finally:
            conn.close()

    def upsert_candles_15m(self, symbol: str, df: Any) -> int:
        """Backward-compatible DataFrame wrapper around upsert_candle_rows."""
        if df is None or getattr(df, "empty", True):
            return 0
        rows = [
            (
                int(getattr(row, "time_ms")),
                float(getattr(row, "open")),
                float(getattr(row, "high")),
                float(getattr(row, "low")),
                float(getattr(row, "close")),
                float(getattr(row, "volume")),
            )
            for row in df.itertuples(index=False)
        ]
        return self.upsert_candle_rows(symbol, rows)

    def insert_snapshot(self, symbol: str, snapshot: Dict[str, Any], ts_utc: Optional[int] = None) -> bool:
        """Record a point-in-time market snapshot (bookTicker + premiumIndex + openInterest)."""
        if not isinstance(snapshot, dict) or not snapshot:
            return False
        sym = str(symbol).strip()
        ts_val = int(time.time() if ts_utc is None else ts_utc)

        def _f(key: str) -> Optional[float]:
            val = snapshot.get(key)
            if val is None:
                return None
            try:
                return float(val)
            except (TypeError, ValueError):
                return None

        sql = """
            INSERT OR REPLACE INTO gold_market_snapshots (
                symbol, ts_utc, bid, ask, spread_abs, spread_bps,
                mark_price, index_price, funding_rate, open_interest
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        conn = self._connect(readonly=False)
        try:
            conn.execute(
                sql,
                (
                    sym,
                    ts_val,
                    _f("bid"),
                    _f("ask"),
                    _f("spread_abs"),
                    _f("spread_bps"),
                    _f("mark_price"),
                    _f("index_price"),
                    _f("funding_rate"),
                    _f("open_interest"),
                ),
            )
            conn.commit()
            return True
        finally:
            conn.close()

    def load_recent_candles_15m(self, symbol: str, limit: int = 3840) -> Any:
        """Load the most recent `limit` 15m candles as a pandas DataFrame (lazy import)."""
        import pandas as pd

        sym = str(symbol).strip()
        lim = max(1, int(limit))
        conn = self._connect(readonly=True)
        try:
            rows = conn.execute(
                """
                SELECT time_ms, open, high, low, close, volume
                FROM gold_candles_15m
                WHERE symbol = ?
                ORDER BY time_ms DESC
                LIMIT ?
                """,
                (sym, lim),
            ).fetchall()
        finally:
            conn.close()
        if not rows:
            return pd.DataFrame(columns=["time_ms", "timestamp", "open", "high", "low", "close", "volume"])
        rows.reverse()
        df = pd.DataFrame(rows, columns=["time_ms", "open", "high", "low", "close", "volume"])
        df["time_ms"] = df["time_ms"].astype("int64")
        for col in ("open", "high", "low", "close", "volume"):
            df[col] = df[col].astype(float)
        df["timestamp"] = pd.to_datetime(df["time_ms"], unit="ms", utc=True)
        return df[["time_ms", "timestamp", "open", "high", "low", "close", "volume"]]

    def get_stats(self, symbol: str) -> Dict[str, Any]:
        """Return row counts, latest close, and latest timestamps for heartbeat/monitoring."""
        sym = str(symbol).strip()
        conn = self._connect(readonly=True)
        try:
            c_cnt, c_max = conn.execute(
                "SELECT COUNT(*), COALESCE(MAX(time_ms), 0) FROM gold_candles_15m WHERE symbol = ?",
                (sym,),
            ).fetchone()
            last_close_row = (
                conn.execute(
                    "SELECT close FROM gold_candles_15m WHERE symbol = ? AND time_ms = ?",
                    (sym, int(c_max)),
                ).fetchone()
                if c_max
                else None
            )
            s_cnt, s_max = conn.execute(
                "SELECT COUNT(*), COALESCE(MAX(ts_utc), 0) FROM gold_market_snapshots WHERE symbol = ?",
                (sym,),
            ).fetchone()
        finally:
            conn.close()
        return {
            "candles_15m_rows": int(c_cnt or 0),
            "latest_bar_ms": int(c_max or 0),
            "last_close": float(last_close_row[0]) if last_close_row else None,
            "snapshots_rows": int(s_cnt or 0),
            "latest_snapshot_utc": int(s_max or 0),
        }
