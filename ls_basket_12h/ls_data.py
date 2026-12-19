# -*- coding: utf-8 -*-
"""Causal 1h OHLCV + OrderFlow + 7d Funding Rate fetcher for BingX Bot #4 (ls_basket_12h, E6).

Fetches strictly closed 1h candles (open_ms + 3600s <= now_ms) and strictly settled
Funding Rate events (fundingTime <= cutoff_close_ms) from Binance Futures public REST
in parallel (~4-6 seconds for all 59 altcoins on Japan Oracle VPS).
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, Iterable, List, Optional, Tuple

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
            req = urllib.request.Request(url, headers={"User-Agent": "bingx5_46-ls4-e6/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status == 200:
                    raw_data = json.loads(resp.read().decode("utf-8"))
                    break
        except urllib.error.HTTPError as e:
            if e.code in (429, 418):
                time.sleep(1.5 * attempt)
            elif e.code in (400, 451):
                return pd.DataFrame()
            elif attempt < retries:
                time.sleep(0.5 * attempt)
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


def fetch_recent_funding_sums_binance(
    symbol: str,
    lookback_hours_list: Iterable[int] = (cfg.FR_LOOKBACK_HOURS, 24),
    limit: int = cfg.FR_FETCH_LIMIT,
    cutoff_ts_sec: Optional[int] = None,
    timeout: float = 10.0,
    retries: int = 3,
) -> Dict[int, Optional[float]]:
    """Fetch settled Funding Rate events once and aggregate multiple trailing windows strictly causally."""
    windows = [int(h) for h in lookback_hours_list if int(h) > 0]
    if not windows:
        return {}

    bsym = to_binance_symbol(symbol)
    params = urllib.parse.urlencode({
        "symbol": bsym,
        "limit": str(max(24, min(int(limit), 1000))),
    })
    url = f"{cfg.BINANCE_FAPI_FR_URL}?{params}"

    raw_data = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "bingx5_46-ls4-e6/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status == 200:
                    raw_data = json.loads(resp.read().decode("utf-8"))
                    break
        except urllib.error.HTTPError as e:
            if e.code in (429, 418):
                time.sleep(1.5 * attempt)
            elif e.code in (400, 451):
                return {h: None for h in windows}
            elif attempt < retries:
                time.sleep(0.5 * attempt)
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            if attempt < retries:
                time.sleep(0.5 * attempt)

    if not isinstance(raw_data, list) or not raw_data:
        return {h: None for h in windows}

    end_ms = (int(cutoff_ts_sec) * 1000) if cutoff_ts_sec is not None else int(time.time() * 1000)
    # Allow +60s tolerance for Binance fundingTime timestamps like HH:00:00.003
    upper_ms = end_ms + 60_000

    sums: Dict[int, float] = {h: 0.0 for h in windows}
    cnts: Dict[int, int] = {h: 0 for h in windows}
    lowers: Dict[int, int] = {h: end_ms - h * 3_600_000 - 60_000 for h in windows}

    for item in raw_data:
        if not isinstance(item, dict):
            continue
        try:
            ft_ms = int(item["fundingTime"])
            fv = float(item["fundingRate"])
        except (KeyError, TypeError, ValueError):
            continue
        if ft_ms > upper_ms:
            continue
        for h in windows:
            if ft_ms >= lowers[h]:
                sums[h] += fv
                cnts[h] += 1

    return {h: (float(sums[h]) if cnts[h] > 0 else None) for h in windows}


def fetch_recent_funding_sum_binance(
    symbol: str,
    lookback_hours: int = cfg.FR_LOOKBACK_HOURS,
    limit: int = cfg.FR_FETCH_LIMIT,
    cutoff_ts_sec: Optional[int] = None,
    timeout: float = 10.0,
    retries: int = 3,
) -> Optional[float]:
    """Fetch strictly settled Funding Rate events within the trailing `lookback_hours` window and return their sum.

    Handles both 8h-interval and 4h-interval contracts accurately by filtering on timestamp window.
    Returns None safely on network/HTTP error so strategy falls back gracefully.
    """
    h = int(lookback_hours)
    res = fetch_recent_funding_sums_binance(
        symbol=symbol,
        lookback_hours_list=(h,),
        limit=limit,
        cutoff_ts_sec=cutoff_ts_sec,
        timeout=timeout,
        retries=retries,
    )
    return res.get(h)


def fetch_btc_return_binance(
    symbol: str = cfg.PLAN3_BTC_SYMBOL,
    lookback_hours: int = cfg.PLAN3_BTC_LOOKBACK_HOURS,
    timeout: float = 12.0,
    retries: int = 3,
) -> Optional[float]:
    """Fetch strictly closed BTC 1h candles and return causal `lookback_hours` simple return (None on error)."""
    h = max(1, int(lookback_hours))
    df = fetch_closed_1h_orderflow_binance(symbol, limit=h + 24, timeout=timeout, retries=retries)
    if df.empty or len(df) < h + 1:
        return None
    try:
        c0 = float(df["close"].iloc[-1 - h])
        c1 = float(df["close"].iloc[-1])
        if c0 > 0.0 and c1 > 0.0:
            return float((c1 / c0) - 1.0)
    except (TypeError, ValueError, KeyError, IndexError):
        return None
    return None


def _fetch_one_symbol(
    sym: str,
    limit: int,
    include_fr: bool,
    fr_hours: int,
) -> Tuple[str, pd.DataFrame]:
    su = str(sym).strip().upper()
    df = fetch_closed_1h_orderflow_binance(su, limit=limit)
    if df.empty:
        return su, df
    if include_fr:
        # Strict causal cutoff: closed timestamp of latest 1h bar (ts_utc + 3600)
        cutoff_sec = int(df["ts_utc"].iloc[-1]) + 3600
        h_main = int(fr_hours)
        fr_map = fetch_recent_funding_sums_binance(
            su,
            lookback_hours_list=(h_main, 24) if h_main != 24 else (24,),
            cutoff_ts_sec=cutoff_sec,
        )
        fr_val = fr_map.get(h_main)
        if fr_val is not None:
            df.attrs["fr_sum_168h"] = float(fr_val)
        fr_24 = fr_map.get(24)
        if fr_24 is not None:
            df.attrs["fr_sum_24h"] = float(fr_24)
    return su, df


def fetch_universe_1h_orderflow(
    symbols: Optional[Iterable[str]] = None,
    limit: int = cfg.CANDLE_FETCH_HOURS,
    pace_sec: float = 0.02,
    include_fr: bool = True,
    fr_hours: int = cfg.FR_LOOKBACK_HOURS,
    max_workers: int = 6,
) -> Dict[str, pd.DataFrame]:
    """Fetch closed 1h OHLCV + OrderFlow (+ 7d Funding Rate sum in df.attrs) for the full altcoin universe."""
    target_syms: List[str] = [str(s).strip().upper() for s in (symbols or cfg.UNIVERSE_SYMBOLS)]
    if not target_syms:
        return {}

    out: Dict[str, pd.DataFrame] = {}
    workers = max(1, min(int(max_workers), len(target_syms)))
    if workers == 1:
        for sym in target_syms:
            su, df = _fetch_one_symbol(sym, limit=limit, include_fr=include_fr, fr_hours=fr_hours)
            if not df.empty:
                out[su] = df
            if pace_sec > 0:
                time.sleep(pace_sec)
        return out

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(_fetch_one_symbol, sym, limit, include_fr, fr_hours) for sym in target_syms]
        for fut in as_completed(futs):
            try:
                su, df = fut.result()
                if not df.empty:
                    out[su] = df
            except Exception:
                continue
    return out
