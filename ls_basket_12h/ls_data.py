# -*- coding: utf-8 -*-
"""Causal 1h OHLCV + OrderFlow fetcher for Bot #4 (ls_basket_12h).

Fetches strictly closed 1h candles (open_ms + 3600s <= now_ms) from Binance Futures
public REST (`fapi/v1/klines`), giving exact `quote_volume`, `trades`, `tb_base`,
and `tb_quote` for all 21 U21 altcoins in ~2-3 seconds with zero VPS RAM overhead.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, Iterable, List, Optional

import pandas as pd

import ls_config as cfg


def to_binance_symbol(bingx_sym: str) -> str:
    return str(bingx_sym or "").strip().upper().replace("-", "").replace("/", "")


def fetch_closed_1h_orderflow_binance(
    symbol: str,
    limit: int = cfg.CANDLE_FETCH_HOURS,
    timeout: float = 12.0,
    retries: int = 3,
) -> pd.DataFrame:
    """Fetch strictly closed 1h OHLCV + OrderFlow bars for a single symbol."""
    bsym = to_binance_symbol(symbol)
    params = urllib.parse.urlencode({
        "symbol": bsym,
        "interval": "1h",
        "limit": str(max(180, min(int(limit), 1000))),
    })
    url = f"{cfg.BINANCE_FAPI_KLINES_URL}?{params}"

    raw_data = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "bingx5_46-ls4/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status == 200:
                    raw_data = json.loads(resp.read().decode("utf-8"))
                    break
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            if attempt < retries:
                time.sleep(0.5 * attempt)

    if not isinstance(raw_data, list) or not raw_data:
        return pd.DataFrame()

    now_ms = int(time.time() * 1000)
    rows = []
    for k in raw_data:
        if not isinstance(k, list) or len(k) < 11:
            continue
        open_ms = int(k[0])
        # Strictly closed 1h bars only (zero lookahead / no in-progress bar)
        if open_ms + 3_600_000 > now_ms:
            continue
        qv = float(k[7])
        tbq = float(k[10])
        rows.append({
            "ts_utc": open_ms // 1000,
            "open": float(k[1]),
            "high": float(k[2]),
            "low": float(k[3]),
            "close": float(k[4]),
            "volume": float(k[5]),
            "quote_volume": qv,
            "trades": int(k[8]),
            "tb_base": float(k[9]),
            "tb_quote": tbq,
            "delta_quote": 2.0 * tbq - qv,
        })

    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows).sort_values("ts_utc").drop_duplicates("ts_utc", keep="last").reset_index(drop=True)
    return df


def fetch_universe_1h_orderflow(
    symbols: Optional[Iterable[str]] = None,
    limit: int = cfg.CANDLE_FETCH_HOURS,
    pace_sec: float = 0.06,
) -> Dict[str, pd.DataFrame]:
    """Fetch closed 1h OHLCV + OrderFlow for the full U21 altcoin universe."""
    target_syms: List[str] = list(symbols or cfg.UNIVERSE_SYMBOLS)
    out: Dict[str, pd.DataFrame] = {}
    for sym in target_syms:
        df = fetch_closed_1h_orderflow_binance(sym, limit=limit)
        if not df.empty:
            out[str(sym).strip().upper()] = df
        if pace_sec > 0:
            time.sleep(pace_sec)
    return out
