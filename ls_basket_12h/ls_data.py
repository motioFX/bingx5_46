# -*- coding: utf-8 -*-
"""Causal 1h OHLCV + OrderFlow + 7d Funding Rate fetcher for BingX Bot #4 (ls_basket_12h, E6).

Fetches strictly closed 1h candles (open_ms + 3600s <= now_ms) and strictly settled
Funding Rate events (fundingTime <= cutoff_close_ms) from Binance Futures public REST
in parallel (~4-6 seconds for all 59 altcoins on Japan Oracle VPS).
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import numpy as np
import pandas as pd

import ls_config as cfg

DYNAMIC_UNIVERSE_EXCLUDE_BASES: Set[str] = {
    "BTC", "ETH", "USDC", "USDE", "FDUSD", "TUSD", "BUSD", "DAI", "USDP", "USTC",
    "PAXG", "XAUT", "BTCDOM", "DEFI", "BLUEBIRD", "EUR", "GBP", "JPY", "AUD", "CAD",
    "USD1", "RLUSD", "PYUSD", "BFUSD", "XAU", "XAG",
}


def to_binance_symbol(bingx_sym: str) -> str:
    return str(bingx_sym or "").strip().upper().replace("-", "").replace("/", "")


def to_bingx_symbol(binance_sym: str) -> str:
    s = str(binance_sym or "").strip().upper().replace("/", "-")
    if "-" in s:
        return s
    if s.endswith("USDT") and len(s) > 4:
        return f"{s[:-4]}-USDT"
    return s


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


def fetch_btc_eth_trend_inputs_binance(
    btc_symbol: str = cfg.PLAN3_BTC_SYMBOL,
    eth_symbol: str = cfg.PLAN3_E1_ETH_SYMBOL,
    ret_lookback_hours: int = cfg.PLAN3_BTC_LOOKBACK_HOURS,
    ker_lookback_hours: int = cfg.PLAN3_E1_KER_LOOKBACK_HOURS,
    timeout: float = 12.0,
    retries: int = 3,
) -> Dict[str, Optional[float]]:
    """Fetch strictly closed BTC & ETH 1h candles and compute causal Plan3 E1 trend inputs.

    Returns dict with keys:
      - btc_ret_336h: BTC trailing `ret_lookback_hours` simple return (or None)
      - btc_abs_ker_168: BTC trailing `ker_lookback_hours` price-based abs KER (or None)
      - eth_abs_ker_168: ETH trailing `ker_lookback_hours` price-based abs KER (or None)
    Never raises on network/parse error; missing entries safely return None.
    """
    from ls_strategy import compute_abs_ker_from_closes

    h_ret = max(1, int(ret_lookback_hours))
    h_ker = max(1, int(ker_lookback_hours))
    btc_limit = max(h_ret, h_ker) + 24
    eth_limit = h_ker + 24

    btc_ret: Optional[float] = None
    btc_aker: Optional[float] = None
    eth_aker: Optional[float] = None

    try:
        df_btc = fetch_closed_1h_orderflow_binance(btc_symbol, limit=btc_limit, timeout=timeout, retries=retries)
        if not df_btc.empty:
            closes_b = df_btc["close"].to_numpy(dtype=float)
            if len(closes_b) >= h_ret + 1:
                c0 = float(closes_b[-1 - h_ret])
                c1 = float(closes_b[-1])
                if c0 > 0.0 and c1 > 0.0:
                    btc_ret = float((c1 / c0) - 1.0)
            btc_aker = compute_abs_ker_from_closes(closes_b, lookback_hours=h_ker)
    except Exception:
        pass

    try:
        df_eth = fetch_closed_1h_orderflow_binance(eth_symbol, limit=eth_limit, timeout=timeout, retries=retries)
        if not df_eth.empty:
            closes_e = df_eth["close"].to_numpy(dtype=float)
            eth_aker = compute_abs_ker_from_closes(closes_e, lookback_hours=h_ker)
    except Exception:
        pass

    return {
        "btc_ret_336h": btc_ret,
        "btc_abs_ker_168": btc_aker,
        "eth_abs_ker_168": eth_aker,
    }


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


def _http_get_json_public(url: str, timeout: float = 15.0, retries: int = 3) -> Any:
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "bingx5_46-ls4-b2/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (429, 418):
                time.sleep(1.5 * attempt)
            elif e.code in (400, 451):
                return None
            elif attempt < retries:
                time.sleep(0.5 * attempt)
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            if attempt < retries:
                time.sleep(0.5 * attempt)
    return None


def fetch_binance_perp_metadata(timeout: float = 15.0, retries: int = 3) -> Dict[str, Any]:
    """Fetch all active Binance USDT-M perpetual onboard dates (strictly causal public REST)."""
    raw = _http_get_json_public(cfg.BINANCE_FAPI_EXCHANGE_INFO_URL, timeout=timeout, retries=retries)
    if not isinstance(raw, dict) or not isinstance(raw.get("symbols"), list):
        return {"ok": False, "onboard_sec_by_sym": {}, "all_alt_onboard_secs": []}

    ob_by_sym: Dict[str, int] = {}
    all_alt_obs: List[int] = []
    for row in raw["symbols"]:
        if not isinstance(row, dict):
            continue
        if row.get("contractType") != "PERPETUAL" or row.get("status") != "TRADING" or row.get("quoteAsset") != "USDT":
            continue
        bsym = str(row.get("symbol", "")).strip().upper()
        ob_ms = int(row.get("onboardDate") or 0)
        if not bsym.endswith("USDT") or ob_ms <= 0:
            continue
        base = bsym[:-4]
        ob_sec = ob_ms // 1000
        bx_sym = to_bingx_symbol(bsym)
        ob_by_sym[bx_sym] = ob_sec
        if base not in DYNAMIC_UNIVERSE_EXCLUDE_BASES:
            all_alt_obs.append(ob_sec)

    all_alt_obs.sort()
    return {
        "ok": len(ob_by_sym) > 0,
        "onboard_sec_by_sym": ob_by_sym,
        "all_alt_onboard_secs": all_alt_obs,
    }


def fetch_binance_24h_quote_volumes(timeout: float = 15.0, retries: int = 3) -> Dict[str, float]:
    """Fetch 24h USDT quoteVolume for all Binance Futures symbols (keyed by BingX symbol format)."""
    raw = _http_get_json_public(cfg.BINANCE_FAPI_TICKER_24H_URL, timeout=timeout, retries=retries)
    if not isinstance(raw, list):
        return {}
    out: Dict[str, float] = {}
    for row in raw:
        if not isinstance(row, dict):
            continue
        bsym = str(row.get("symbol", "")).strip().upper()
        if not bsym.endswith("USDT"):
            continue
        try:
            qv = float(row.get("quoteVolume") or 0.0)
        except (TypeError, ValueError):
            continue
        if qv > 0.0:
            out[to_bingx_symbol(bsym)] = qv
    return out


def fetch_30d_median_daily_volume_binance(
    symbol: str,
    days: int = cfg.DYNAMIC_UNIVERSE_MED_DAYS,
    timeout: float = 12.0,
    retries: int = 3,
) -> Optional[float]:
    """Fetch strictly closed 1d klines from Binance Futures and return trailing `days` median daily USDT volume."""
    bsym = to_binance_symbol(symbol)
    n_days = max(7, min(int(days), 90))
    params = urllib.parse.urlencode({
        "symbol": bsym,
        "interval": "1d",
        "limit": str(n_days + 2),
    })
    raw = _http_get_json_public(f"{cfg.BINANCE_FAPI_KLINES_URL}?{params}", timeout=timeout, retries=retries)
    if not isinstance(raw, list) or not raw:
        return None
    now_ms = int(time.time() * 1000)
    closed_qvs: List[float] = []
    for k in raw:
        if not isinstance(k, list) or len(k) < 8:
            continue
        open_ms = int(k[0])
        if open_ms + 86_400_000 > now_ms:
            continue
        try:
            qv = float(k[7])
        except (TypeError, ValueError):
            continue
        if np.isfinite(qv) and qv >= 0.0:
            closed_qvs.append(qv)
    if not closed_qvs:
        return None
    tail = closed_qvs[-n_days:]
    return float(np.median(tail))


def compute_med_daily_vol_from_1h_map(
    ohlcv_by_sym: Dict[str, pd.DataFrame],
    days: int = cfg.DYNAMIC_UNIVERSE_MED_DAYS,
) -> Dict[str, float]:
    """Compute strictly causal 30d median daily quote volume directly from already-fetched 1h OHLCV frames (0 extra API calls)."""
    out: Dict[str, float] = {}
    n_days = max(7, int(days))
    for sym, df in (ohlcv_by_sym or {}).items():
        if df is None or df.empty or "quote_volume" not in df.columns:
            continue
        qv = pd.to_numeric(df["quote_volume"], errors="coerce").to_numpy(dtype=np.float64)
        n_full_days = min(n_days, len(qv) // 24)
        if n_full_days < 7:
            continue
        blocks = qv[-(n_full_days * 24):].reshape(n_full_days, 24)
        daily_sums = np.nansum(blocks, axis=1)
        if np.any(np.isfinite(daily_sums)):
            out[str(sym).strip().upper()] = float(np.nanmedian(daily_sums))
    return out


def refresh_monthly_dynamic_universe(
    tradable_symbols: Optional[Set[str]] = None,
    state_path: Path = cfg.DYNAMIC_UNIVERSE_STATE_PATH,
    now_utc: Optional[datetime] = None,
    top_n: int = cfg.DYNAMIC_UNIVERSE_TOP_N,
    min_age_days: float = cfg.DYNAMIC_UNIVERSE_MIN_AGE_DAYS,
    med_days: int = cfg.DYNAMIC_UNIVERSE_MED_DAYS,
    min_24h_prefilter_usd: float = cfg.DYNAMIC_UNIVERSE_MIN_24H_PREFILTER_USD,
    prefilter_limit: int = cfg.DYNAMIC_UNIVERSE_PREFILTER_LIMIT,
    force_refresh: bool = False,
    max_workers: int = 6,
) -> Dict[str, Any]:
    """Build or load monthly B2 dynamic universe (30d median daily USDT volume Top N, age >= min_age_days).

    Persisted per UTC month in `state_path` so intermediate 12h rebalances incur ZERO extra kline calls.
    Falls back safely to previous valid cache or static `cfg.UNIVERSE_SYMBOLS` on any API failure.
    """
    now_t = now_utc or datetime.now(timezone.utc)
    month_key = now_t.strftime("%Y-%m")
    now_s = now_t.timestamp()

    cached: Dict[str, Any] = {}
    if state_path.exists():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cached = loaded
        except Exception:
            cached = {}

    if (
        (not force_refresh)
        and cached.get("month_key") == month_key
        and isinstance(cached.get("symbols"), list)
        and len(cached["symbols"]) >= cfg.MIN_VALID_SYMBOLS
    ):
        syms_c = [str(s).strip().upper() for s in cached["symbols"]]
        if tradable_symbols:
            syms_c = [s for s in syms_c if s in tradable_symbols]
        if len(syms_c) >= cfg.MIN_VALID_SYMBOLS:
            return {
                "ok": True,
                "source": "CACHE_MONTHLY_B2",
                "month_key": month_key,
                "symbols": syms_c,
                "med_daily_vol_usd_by_sym": dict(cached.get("med_daily_vol_usd_by_sym") or {}),
                "onboard_sec_by_sym": dict(cached.get("onboard_sec_by_sym") or {}),
                "all_alt_onboard_secs": list(cached.get("all_alt_onboard_secs") or []),
            }

    meta = fetch_binance_perp_metadata()
    vol24 = fetch_binance_24h_quote_volumes()
    if (not meta.get("ok")) or (not vol24):
        if isinstance(cached.get("symbols"), list) and len(cached["symbols"]) >= cfg.MIN_VALID_SYMBOLS:
            return {
                "ok": False,
                "source": "FALLBACK_STALE_CACHE",
                "month_key": str(cached.get("month_key") or ""),
                "symbols": [str(s).strip().upper() for s in cached["symbols"]],
                "med_daily_vol_usd_by_sym": dict(cached.get("med_daily_vol_usd_by_sym") or {}),
                "onboard_sec_by_sym": dict(cached.get("onboard_sec_by_sym") or {}),
                "all_alt_onboard_secs": list(cached.get("all_alt_onboard_secs") or []),
            }
        return {
            "ok": False,
            "source": "FALLBACK_STATIC_U59",
            "month_key": "",
            "symbols": list(cfg.UNIVERSE_SYMBOLS),
            "med_daily_vol_usd_by_sym": {},
            "onboard_sec_by_sym": {},
            "all_alt_onboard_secs": [],
        }

    ob_map: Dict[str, int] = meta["onboard_sec_by_sym"]
    all_alt_obs: List[int] = meta["all_alt_onboard_secs"]

    # Filter eligible Binance ∩ BingX altcoins with age >= min_age_days
    pre_cands: List[Tuple[float, str]] = []
    for bx_sym, ob_sec in ob_map.items():
        if not bx_sym.endswith("-USDT"):
            continue
        base = bx_sym[:-5]
        if base in DYNAMIC_UNIVERSE_EXCLUDE_BASES or base.startswith("NCCO") or base.startswith("NCSI"):
            continue
        if not base.isascii():
            continue
        if tradable_symbols and bx_sym not in tradable_symbols:
            continue
        age_d = (now_s - float(ob_sec)) / 86400.0
        if age_d < float(min_age_days):
            continue
        v24 = float(vol24.get(bx_sym, 0.0) or 0.0)
        if v24 >= float(min_24h_prefilter_usd):
            pre_cands.append((v24, bx_sym))

    pre_cands.sort(reverse=True)
    shortlist = [s for _, s in pre_cands[: max(int(top_n), int(prefilter_limit))]]

    med_map: Dict[str, float] = {}
    if shortlist:
        workers = max(1, min(int(max_workers), len(shortlist)))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(fetch_30d_median_daily_volume_binance, s, med_days): s for s in shortlist}
            for fut in as_completed(futs):
                sym_s = futs[fut]
                try:
                    mv = fut.result()
                    if mv is not None and mv > 0.0:
                        med_map[sym_s] = float(mv)
                except Exception:
                    continue

    ranked = sorted(med_map.keys(), key=lambda s: (-med_map[s], s))[: int(top_n)]
    if len(ranked) < cfg.MIN_VALID_SYMBOLS:
        return {
            "ok": False,
            "source": "FALLBACK_STATIC_U59",
            "month_key": "",
            "symbols": list(cfg.UNIVERSE_SYMBOLS),
            "med_daily_vol_usd_by_sym": {},
            "onboard_sec_by_sym": ob_map,
            "all_alt_onboard_secs": all_alt_obs,
        }

    payload = {
        "month_key": month_key,
        "updated_utc": now_t.isoformat(),
        "rule": f"B2_MONTHLY_MED{int(med_days)}D_TOP{int(top_n)}_MINAGE{int(min_age_days)}D",
        "symbols": ranked,
        "med_daily_vol_usd_by_sym": {s: round(med_map[s], 2) for s in ranked},
        "onboard_sec_by_sym": {s: int(ob_map[s]) for s in ranked if s in ob_map},
        "all_alt_onboard_secs": all_alt_obs,
    }
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_path.with_suffix(state_path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, state_path)
    except Exception:
        pass

    return {
        "ok": True,
        "source": "REFRESHED_MONTHLY_B2",
        **payload,
    }


def fetch_market_top80_vitality_inputs(
    top_n: int = cfg.DYNAMIC_UNIVERSE_TOP_N,
    min_age_days: float = cfg.FRESH_LISTING_MIN_AGE_DAYS,
    max_age_days: float = cfg.FRESH_LISTING_MAX_AGE_DAYS,
    med_days: int = cfg.DYNAMIC_UNIVERSE_MED_DAYS,
    now_ts_sec: Optional[float] = None,
) -> Dict[str, Any]:
    """Lightweight (~0.5s, 2 REST calls) read-only market Top 80 vitality fetcher for monitoring when B2 is disabled."""
    now_s = float(now_ts_sec if now_ts_sec is not None else time.time())
    meta = fetch_binance_perp_metadata()
    vol24 = fetch_binance_24h_quote_volumes()
    if (not meta.get("ok")) or (not vol24):
        return {
            "api_ok": False,
            "universe_symbols": [],
            "onboard_sec_by_sym": {},
            "med_daily_vol_usd_by_sym": {},
            "all_alt_onboard_secs": [],
        }

    ob_map: Dict[str, int] = meta["onboard_sec_by_sym"]
    cands: List[Tuple[float, str]] = []
    for bx_sym, ob_sec in ob_map.items():
        if not bx_sym.endswith("-USDT"):
            continue
        base = bx_sym[:-5]
        if base in DYNAMIC_UNIVERSE_EXCLUDE_BASES or base.startswith("NCCO") or base.startswith("NCSI"):
            continue
        if not base.isascii():
            continue
        if (now_s - float(ob_sec)) / 86400.0 < float(min_age_days):
            continue
        v24 = float(vol24.get(bx_sym, 0.0) or 0.0)
        if v24 > 0.0:
            cands.append((v24, bx_sym))

    cands.sort(reverse=True)
    top_syms = [s for _, s in cands[: int(top_n)]]
    med_map: Dict[str, float] = {s: float(vol24.get(s, 0.0)) for s in top_syms}

    # For any coin inside Top N that falls in the [min_age, max_age] fresh window, fetch exact 30d median daily vol
    fresh_cands = [
        s for s in top_syms
        if float(min_age_days) <= ((now_s - float(ob_map.get(s, 0))) / 86400.0) <= float(max_age_days)
    ]
    if fresh_cands:
        with ThreadPoolExecutor(max_workers=min(6, len(fresh_cands))) as ex:
            futs = {ex.submit(fetch_30d_median_daily_volume_binance, s, med_days): s for s in fresh_cands}
            for fut in as_completed(futs):
                s = futs[fut]
                try:
                    mv = fut.result()
                    if mv is not None:
                        med_map[s] = float(mv)
                except Exception:
                    pass

    return {
        "api_ok": True,
        "universe_symbols": top_syms,
        "onboard_sec_by_sym": ob_map,
        "med_daily_vol_usd_by_sym": med_map,
        "all_alt_onboard_secs": meta["all_alt_onboard_secs"],
    }
