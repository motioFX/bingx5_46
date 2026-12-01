# -*- coding: utf-8 -*-
"""
orderflow_store.py
市場約定フロー (Orderflow) 独立 SQLite WAL ストア ＆ 因果特徴量算出モジュール
(PROJECT_RULES.md §2.3.2 / §4.1.3 準拠)

設計方針:
- pandas / numpy 非依存（標準ライブラリのみ）により、独立コレクターのメモリ消費を 30〜40 MiB 帯へ抑制。
- 専用 WAL DB (`Data/lake/orderflow_lake.db`) でメインデータレイク (`bingx_lake.db`) とのロック競合を完全回避。
- 5分バケット (`orderflow_5m`) を単一正本とし、F7 オーダーフロー4指標
  (`cvd_2h`, `absorption_long`, `trades_ratio`, `btc_bar_dr`) を厳密因果 (`ts_utc + 300 <= sig_bar_close_ts`) で算出。
- 起動時ウォームアップは Binance 先物公開 REST (`fapi/v1/klines`) で未収録バケットのみ補完し、
  `bingx_ws` 実測バケットを絶対に上書きしない。`trades_ratio` は取引所間件数差による歪みを防ぐため
  同一ソース充足率 >= 90% の場合のみ評価し、混在遷移中は None（安全透過）とする。
"""
from __future__ import annotations

import json
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from symbol_universe import BENCHMARK_SYMBOL, LAKE_UNIVERSE_SYMBOLS, normalize_symbol

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_ORDERFLOW_DB_PATH = BASE_DIR / "Data" / "lake" / "orderflow_lake.db"
LARGE_TRADE_USD_THRESHOLD: float = 10_000.0
BINANCE_FAPI_KLINES_URL: str = "https://fapi.binance.com/fapi/v1/klines"


def _to_binance_symbol(norm_sym: str) -> str:
    return normalize_symbol(norm_sym).replace("-", "")


class OrderflowStore:
    """独立 SQLite WAL オーダーフローストア (`Data/lake/orderflow_lake.db`)."""

    def __init__(self, db_path: Optional[Path | str] = None):
        self.db_path = Path(db_path) if db_path is not None else DEFAULT_ORDERFLOW_DB_PATH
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
                CREATE TABLE IF NOT EXISTS orderflow_5m (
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
                    source TEXT NOT NULL DEFAULT 'bingx_ws',
                    updated_at_utc INTEGER NOT NULL,
                    PRIMARY KEY (symbol, ts_utc)
                );
                CREATE INDEX IF NOT EXISTS idx_orderflow_5m_ts ON orderflow_5m(ts_utc);
                """
            )
            conn.commit()
        finally:
            conn.close()

    def upsert_buckets(self, rows: Sequence[Tuple[Any, ...]], overwrite_ws: bool = True) -> int:
        """5分バケット行を一括 UPSERT する。

        rows 各要素:
          (symbol, ts_utc, open, close, quote_volume, tb_quote, delta_quote,
           trades, large_buy_usd, large_sell_usd, source, updated_at_utc)
        overwrite_ws=True  : `bingx_ws` 書き込み用（既存行を上書き更新）
        overwrite_ws=False : `binance_rest` 補完用（既存行がある場合は一切上書きしない）
        """
        if not rows:
            return 0
        sql_ws = """
            INSERT INTO orderflow_5m (
                symbol, ts_utc, open, close, quote_volume, tb_quote, delta_quote,
                trades, large_buy_usd, large_sell_usd, source, updated_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol, ts_utc) DO UPDATE SET
                open = CASE WHEN excluded.open > 0 THEN excluded.open ELSE orderflow_5m.open END,
                close = CASE WHEN excluded.close > 0 THEN excluded.close ELSE orderflow_5m.close END,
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
            INSERT OR IGNORE INTO orderflow_5m (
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

    def load_bucket_for_resume(self, symbol: str, ts_utc: int) -> Optional[Dict[str, Any]]:
        """再起動時に進行中 5m バケットの既存 `bingx_ws` 集計値を復元する."""
        norm_sym = normalize_symbol(symbol)
        conn = self._connect(readonly=True)
        try:
            row = conn.execute(
                """
                SELECT open, close, quote_volume, tb_quote, delta_quote,
                       trades, large_buy_usd, large_sell_usd, source
                FROM orderflow_5m
                WHERE symbol = ? AND ts_utc = ? AND source = 'bingx_ws'
                """,
                (norm_sym, int(ts_utc)),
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
            cur = conn.execute("DELETE FROM orderflow_5m WHERE ts_utc < ?", (cutoff,))
            conn.commit()
            return int(cur.rowcount or 0)
        finally:
            conn.close()

    def count_rows(self) -> int:
        if not self.db_path.exists():
            return 0
        conn = self._connect(readonly=True)
        try:
            row = conn.execute("SELECT COUNT(*) FROM orderflow_5m").fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()

    def _fetch_window_rows(
        self,
        conn: sqlite3.Connection,
        symbol: str,
        start_ts: int,
        end_open_ts: int,
    ) -> List[Tuple[int, float, float, float, float, float, int, float, float, str]]:
        """`start_ts <= ts_utc <= end_open_ts` の 5m バケットを昇順で返す."""
        rows = conn.execute(
            """
            SELECT ts_utc, open, close, quote_volume, tb_quote, delta_quote,
                   trades, large_buy_usd, large_sell_usd, source
            FROM orderflow_5m
            WHERE symbol = ? AND ts_utc >= ? AND ts_utc <= ?
            ORDER BY ts_utc ASC
            """,
            (normalize_symbol(symbol), int(start_ts), int(end_open_ts)),
        ).fetchall()
        return [
            (
                int(r[0]),
                float(r[1]),
                float(r[2]),
                float(r[3]),
                float(r[4]),
                float(r[5]),
                int(r[6]),
                float(r[7]),
                float(r[8]),
                str(r[9]),
            )
            for r in rows
        ]

    def compute_f7_orderflow_metrics(
        self,
        symbol: str,
        sig_bar_close_ts: int,
        timeframe: str,
        btc_symbol: str = BENCHMARK_SYMBOL,
    ) -> Dict[str, Any]:
        """確定足時刻 `sig_bar_close_ts` 時点の厳密因果 F7 オーダーフロー特徴量を算出する.

        timeframe:
          - `"30m"` (Pillar 1 LONG): `bar_dr`, `bar_ret`, `absorption_long`, `cvd_2h`
          - `"1h"`  (Pillar 2 SHORT): `bar_dr`, `trades_ratio`, `btc_bar_dr`
        """
        norm_sym = normalize_symbol(symbol)
        tf_s = str(timeframe or "").strip().lower()
        tf_sec = 1800 if tf_s in ("30m", "30") else 3600
        close_ts = int(sig_bar_close_ts)
        end_open_ts = close_ts - 300

        out: Dict[str, Any] = {
            "available": False,
            "symbol": norm_sym,
            "timeframe": "30m" if tf_sec == 1800 else "1h",
            "sig_bar_close_ts": close_ts,
            "bar_bars": 0,
            "bar_dr": None,
            "bar_ret": None,
            "cvd_2h": None,
            "absorption_long": None,
            "trades_ratio": None,
            "btc_bar_dr": None,
            "large_net_usd": 0.0,
            "source": "none",
        }
        if not self.db_path.exists() or close_ts <= 0:
            return out

        conn = self._connect(readonly=True)
        try:
            bar_start_ts = close_ts - tf_sec
            lookback_sec = 7200 if tf_sec == 1800 else (21 * 3600)
            rows = self._fetch_window_rows(conn, norm_sym, close_ts - lookback_sec, end_open_ts)
            if not rows:
                return out

            bar_rows = [r for r in rows if r[0] >= bar_start_ts]
            min_bar_req = 4 if tf_sec == 1800 else 8
            out["bar_bars"] = len(bar_rows)
            if len(bar_rows) < min_bar_req:
                return out

            bar_qv = sum(r[3] for r in bar_rows)
            bar_dq = sum(r[5] for r in bar_rows)
            if bar_qv <= 1e-9:
                return out

            bar_dr = float(bar_dq / bar_qv)
            # 最初と最後の有効価格から足リターン算出
            first_open = next((r[1] for r in bar_rows if r[1] > 0.0), 0.0)
            last_close = next((r[2] for r in reversed(bar_rows) if r[2] > 0.0), 0.0)
            bar_ret = ((last_close - first_open) / first_open) if (first_open > 0.0 and last_close > 0.0) else 0.0
            ret_norm = max(-3.0, min(3.0, bar_ret / 0.01))
            absorption_long = float(bar_dr - 0.15 * ret_norm)
            large_net = float(sum(r[7] - r[8] for r in bar_rows))

            src_set = {r[9] for r in bar_rows}
            src_label = next(iter(src_set)) if len(src_set) == 1 else "mixed"

            out.update(
                {
                    "available": True,
                    "bar_dr": bar_dr,
                    "bar_ret": float(bar_ret),
                    "absorption_long": absorption_long,
                    "large_net_usd": large_net,
                    "source": src_label,
                }
            )

            # 2h 累積デルタ比率 (`cvd_2h`: 直近 24本のうち 16本以上)
            rows_2h = [r for r in rows if r[0] >= (close_ts - 7200)]
            if len(rows_2h) >= 16:
                qv_2h = sum(r[3] for r in rows_2h)
                dq_2h = sum(r[5] for r in rows_2h)
                if qv_2h > 1e-9:
                    out["cvd_2h"] = float(dq_2h / qv_2h)

            if tf_sec == 3600:
                # 1h テープスピード (`trades_ratio`): 過去20hとの比率は同一ソース充足率 >= 90% 時のみ算出
                cur_tr = float(sum(r[6] for r in bar_rows))
                prev_rows = [r for r in rows if (close_ts - 21 * 3600) <= r[0] < bar_start_ts]
                all_21h = prev_rows + bar_rows
                if all_21h and cur_tr > 0.0:
                    ws_cnt = sum(1 for r in all_21h if r[9] == "bingx_ws")
                    rest_cnt = sum(1 for r in all_21h if r[9] == "binance_rest")
                    same_source_ok = (ws_cnt / len(all_21h) >= 0.90) or (rest_cnt / len(all_21h) >= 0.90)
                    if same_source_ok:
                        # 過去 20h を 1h バケットごとに合計し、8本以上ある有効時間のみ平均
                        hr_trades: Dict[int, Tuple[int, int]] = {}
                        for r in prev_rows:
                            hk = (r[0] // 3600) * 3600
                            c_cnt, t_sum = hr_trades.get(hk, (0, 0))
                            hr_trades[hk] = (c_cnt + 1, t_sum + r[6])
                        valid_hrs = [t_sum for c_cnt, t_sum in hr_trades.values() if c_cnt >= 8]
                        if len(valid_hrs) >= 14:
                            avg_prev = sum(valid_hrs) / float(len(valid_hrs))
                            if avg_prev > 1e-9:
                                out["trades_ratio"] = float(cur_tr / avg_prev)

                # 同時刻 BTC 1h デルタ比率 (`btc_bar_dr`)
                btc_rows = self._fetch_window_rows(conn, btc_symbol, bar_start_ts, end_open_ts)
                if len(btc_rows) >= 8:
                    btc_qv = sum(r[3] for r in btc_rows)
                    btc_dq = sum(r[5] for r in btc_rows)
                    if btc_qv > 1e-9:
                        out["btc_bar_dr"] = float(btc_dq / btc_qv)

            return out
        finally:
            conn.close()

    def backfill_from_binance_rest(
        self,
        symbols: Optional[Iterable[str]] = None,
        hours: int = 36,
        timeout: float = 10.0,
    ) -> Dict[str, int]:
        """Binance 先物公開 REST (`fapi/v1/klines`) から過去 `hours` 時間分の確定 5m オーダーフローを補完.

        既存の `bingx_ws` レコードは `INSERT OR IGNORE` により一切上書きしない。
        """
        target_syms = [normalize_symbol(s) for s in (symbols or LAKE_UNIVERSE_SYMBOLS)]
        now_sec = int(time.time())
        cur_5m_open_ms = ((now_sec // 300) * 300) * 1000
        start_ms = (now_sec - max(4, int(hours)) * 3600) * 1000
        inserted_counts: Dict[str, int] = {}

        for sym in target_syms:
            bsym = _to_binance_symbol(sym)
            params = urllib.parse.urlencode(
                {
                    "symbol": bsym,
                    "interval": "5m",
                    "startTime": str(start_ms),
                    "limit": "1000",
                }
            )
            url = f"{BINANCE_FAPI_KLINES_URL}?{params}"
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "bingx5_46-orderflow/1.0"})
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    if resp.status != 200:
                        inserted_counts[sym] = 0
                        continue
                    data = json.loads(resp.read().decode("utf-8"))
                if not isinstance(data, list):
                    inserted_counts[sym] = 0
                    continue

                rows: List[Tuple[Any, ...]] = []
                upd_ts = int(time.time())
                for k in data:
                    if not isinstance(k, list) or len(k) < 11:
                        continue
                    open_ms = int(k[0])
                    # 未確定の現在進行中足は除外
                    if open_ms >= cur_5m_open_ms:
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
                            "binance_rest",
                            upd_ts,
                        )
                    )
                cnt = self.upsert_buckets(rows, overwrite_ws=False)
                inserted_counts[sym] = cnt
            except (urllib.error.URLError, TimeoutError, ValueError, OSError):
                inserted_counts[sym] = 0
            time.sleep(0.05)

        return inserted_counts
