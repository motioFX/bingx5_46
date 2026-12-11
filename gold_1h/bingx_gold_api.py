# -*- coding: utf-8 -*-
"""BingX Futures API wrapper for bingx_gold_1h (VST Demo + Prod Market Data SSoT)."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import random
import sys
import time
import urllib.parse
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Optional, Sequence, Set, Tuple

import aiohttp
import pandas as pd
import requests

import gold_config as cfg
from config_loader import load_api_keys

# BingX transient busy / rate-limit error codes (pre-execution rejections safe to retry)
TRANSIENT_BINGX_CODES: Set[int] = {100410, 109500, 100421, 100400, 80001}
TRANSIENT_HTTP_STATUSES: Set[int] = {429, 500, 502, 503, 504}
IDEMPOTENT_POST_ENDPOINTS: Set[str] = {
    "/openApi/swap/v2/trade/marginType",
    "/openApi/swap/v2/trade/leverage",
}


def _load_directional_slot_filters(
    ls_state_file: Optional[Path] = None,
    pending_ttl_sec: float = 600.0,
) -> Tuple[Callable[[str], str], Set[str], Optional[Set[str]]]:
    """Return (normalize_fn, bot4_excluded_symbols, directional_allowed_symbols)."""
    parent_dir = str(cfg.BASE_DIR.parent)
    if parent_dir not in sys.path:
        sys.path.insert(0, parent_dir)
    ls_path = Path(ls_state_file) if ls_state_file is not None else Path(cfg.LS_BOT_STATE_FILE)
    try:
        import symbol_universe as su  # type: ignore

        norm_fn = su.normalize_symbol
        ls_syms = set(su.get_ls_basket_active_symbols(state_path=ls_path, pending_ttl_sec=pending_ttl_sec))
        allowed = {
            norm_fn(s)
            for s in (list(su.FIXED_TRADABLE_SYMBOLS) + list(su.EXTERNAL_BOT_SYMBOLS))
            if norm_fn(s)
        }
        return norm_fn, ls_syms, allowed
    except Exception:
        def _fallback_norm(s: str) -> str:
            t = str(s or "").strip().upper().replace("_", "-").replace("/", "-")
            if not t:
                return ""
            if t.endswith("-USDT"):
                return t
            if t.endswith("USDT") and "-" not in t and len(t) > 4:
                return f"{t[:-4]}-USDT"
            return f"{t}-USDT"

        ls_syms: Set[str] = set()
        if ls_path.exists():
            try:
                data = json.loads(ls_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    for s in (data.get("active_symbols") or []):
                        ns = _fallback_norm(str(s))
                        if ns:
                            ls_syms.add(ns)
                    pos = data.get("positions")
                    if isinstance(pos, dict):
                        for s in pos.keys():
                            ns = _fallback_norm(str(s))
                            if ns:
                                ls_syms.add(ns)
                    pend = data.get("pending_symbols") or []
                    if pend:
                        upd_ts = float(data.get("pending_symbols_updated_at") or 0.0)
                        if upd_ts <= 0.0 or (time.time() - upd_ts) <= float(pending_ttl_sec):
                            for s in pend:
                                ns = _fallback_norm(str(s))
                                if ns:
                                    ls_syms.add(ns)
            except Exception:
                pass
        return _fallback_norm, ls_syms, None


def sign_bingx(secret_key: str, query_str: str) -> str:
    """Create HMAC-SHA256 hex signature for BingX private endpoints."""
    return hmac.new(
        secret_key.encode("utf-8"),
        query_str.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def quantize_decimal(value: float, precision: int) -> float:
    """Quantize value to given decimal places using ROUND_HALF_UP."""
    if precision <= 0:
        return float(int(round(value)))
    step = Decimal("1").scaleb(-int(precision))
    return float(Decimal(str(value)).quantize(step, rounding=ROUND_HALF_UP))


def compute_fixed_notional_qty(
    price: float,
    fixed_notional_usdt: float,
    spec: Optional[Dict[str, float]] = None,
) -> float:
    """Compute quantized contract quantity strictly from fixed notional USDT."""
    if price <= 0 or fixed_notional_usdt <= 0:
        return 0.0
    s = spec or {}
    qty_precision = int(s.get("qty_precision", 4))
    min_qty = float(s.get("min_qty", 0.0006))
    raw_qty = float(fixed_notional_usdt) / float(price)
    qty = quantize_decimal(raw_qty, qty_precision)
    if qty <= 0.0:
        return 0.0
    return max(qty, min_qty)


def resolve_cli_mode(argv: Optional[Sequence[str]] = None) -> Optional[str]:
    """Allow per-bot --demo / --live CLI override (still gated by ALLOW_LIVE_TRADING)."""
    args = list(sys.argv if argv is None else argv)
    if "--demo" in args:
        return "demo"
    if "--live" in args:
        return "live"
    return None


def resolve_data_only_mode(argv: Optional[Sequence[str]] = None) -> bool:
    """Resolve whether GOLD bot runs in strict data-collection-only mode (no trading)."""
    args = list(sys.argv if argv is None else argv)
    if "--data-only" in args:
        return True
    if "--trade" in args:
        return False
    return bool(getattr(cfg, "DATA_ONLY_MODE", False))


class BingXGoldAPI:
    """Isolated BingX REST API client for NCCOGOLD2USD-USDT."""

    def __init__(
        self,
        symbol: str = cfg.SYMBOL,
        mode: Optional[str] = None,
        is_air: Optional[bool] = None,
        data_only: Optional[bool] = None,
    ) -> None:
        self.symbol = symbol
        # ALLOW_LIVE_TRADING=False の間は常に demo に強制ロック（--demo / --live 個別切替対応）
        cli_mode = resolve_cli_mode() if mode is None else mode
        requested_mode = cli_mode or ("live" if cfg.BINGX_IS_LIVE else "demo")
        self.mode = "live" if (requested_mode == "live" and cfg.ALLOW_LIVE_TRADING) else "demo"
        self.is_air = cfg.BINGX_IS_AIR if is_air is None else bool(is_air)
        self.data_only = resolve_data_only_mode() if data_only is None else bool(data_only)
        self.base_url = cfg.BINGX_LIVE_REST_URL if self.mode == "live" else cfg.BINGX_DEMO_REST_URL
        self.public_url = cfg.BINGX_PUBLIC_REST_URL

        creds = load_api_keys(mode=self.mode)
        self.api_key = creds.get("api_key", "")
        self.secret_key = creds.get("secret_key", "")
        self._spec_cache: Optional[Dict[str, float]] = None
        self._spec_cache_ts: float = 0.0
        self._http = requests.Session()

    def _is_live_trade_blocked(self, base_url: str, endpoint: str) -> bool:
        is_trade = "/openApi/swap/v2/trade/" in endpoint
        is_live_base = ("open-api.bingx.com" in base_url) and ("open-api-vst.bingx.com" not in base_url)
        return is_trade and is_live_base and (not cfg.ALLOW_LIVE_TRADING or self.is_air)

    @staticmethod
    def _is_transient_code(payload: Any) -> bool:
        if not isinstance(payload, dict):
            return False
        try:
            code = int(payload.get("code"))
        except (TypeError, ValueError):
            return False
        if code in TRANSIENT_BINGX_CODES:
            return True
        msg = str(payload.get("msg") or "").lower()
        return any(k in msg for k in ("busy", "try again", "too many", "rate limit", "稍后重试"))

    def _public_get_json(
        self,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: float = 10.0,
        max_retries: int = 4,
        base_backoff: float = 0.45,
        require_non_empty_data: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Execute production public GET with exponential backoff on BingX 100410/109500 & HTTP 429/5xx."""
        url = f"{self.public_url}{endpoint}"
        attempts = max(1, int(max_retries))
        last_err: Any = None
        for attempt in range(attempts):
            try:
                resp = self._http.get(url, params=params, timeout=timeout)
                if resp.status_code in TRANSIENT_HTTP_STATUSES:
                    last_err = f"HTTP {resp.status_code}"
                else:
                    payload = resp.json()
                    if isinstance(payload, dict):
                        code = payload.get("code")
                        data = payload.get("data")
                        if code == 0 and (not require_non_empty_data or bool(data)):
                            return payload
                        if self._is_transient_code(payload) or (code == 0 and require_non_empty_data and not data):
                            last_err = payload
                        else:
                            return payload
                    else:
                        last_err = f"unexpected payload type: {type(payload).__name__}"
            except Exception as exc:
                last_err = exc
            if attempt + 1 < attempts:
                delay = (base_backoff * (2 ** attempt)) + random.uniform(0.05, 0.25)
                time.sleep(delay)
        print(f"[BingX API] public GET exhausted ({endpoint} / {self.symbol}): {last_err}")
        return None

    async def _request(
        self,
        method: str,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        base_url: Optional[str] = None,
        signed: bool = False,
        timeout: int = 10,
        max_retries: int = 3,
        base_backoff: float = 0.5,
    ) -> Dict[str, Any]:
        target_base = base_url or self.base_url
        if self.data_only and "/openApi/swap/v2/trade/" in endpoint:
            return {"code": 0, "msg": "BLOCKED_DATA_ONLY_MODE", "data": {"orderId": "DATA_ONLY_BLOCKED"}}
        if self._is_live_trade_blocked(target_base, endpoint):
            return {"code": 0, "msg": "MOCK_ORDER_LIVE_TRADE_LOCKED", "data": {"orderId": "MOCK_LOCKED"}}
        if self.is_air and "/openApi/swap/v2/trade/" in endpoint:
            return {"code": 0, "msg": "MOCK_ORDER_AIR_MODE", "data": {"orderId": "MOCK_AIR"}}

        method_up = str(method).upper()
        # Never retry network-level exceptions for non-idempotent POST order placement (prevents duplicate orders)
        network_retry_safe = (method_up in ("GET", "DELETE")) or (endpoint in IDEMPOTENT_POST_ENDPOINTS)
        attempts = max(1, int(max_retries))
        headers = {"X-BX-APIKEY": self.api_key} if (signed and self.api_key) else {}
        if signed and (not self.api_key or not self.secret_key):
            return {"code": -1, "msg": "API credentials not configured"}

        last_res: Dict[str, Any] = {"code": -1, "msg": "request failed"}
        async with aiohttp.ClientSession() as session:
            for attempt in range(attempts):
                q = dict(params or {})
                if signed:
                    q["timestamp"] = int(time.time() * 1000)
                    query_str = urllib.parse.urlencode(sorted(q.items()))
                    sig = sign_bingx(self.secret_key, query_str)
                    url = f"{target_base}{endpoint}?{query_str}&signature={sig}"
                else:
                    query_str = urllib.parse.urlencode(q) if q else ""
                    url = f"{target_base}{endpoint}" + (f"?{query_str}" if query_str else "")

                retryable = False
                try:
                    async with session.request(
                        method_up,
                        url,
                        headers=headers,
                        timeout=aiohttp.ClientTimeout(total=timeout),
                    ) as resp:
                        if resp.status in TRANSIENT_HTTP_STATUSES:
                            last_res = {"code": -int(resp.status), "msg": f"HTTP {resp.status}"}
                            retryable = network_retry_safe or (resp.status == 429)
                        else:
                            payload = await resp.json(content_type=None)
                            if isinstance(payload, dict):
                                last_res = payload
                                if payload.get("code") == 0:
                                    return payload
                                # Explicit BingX busy/rate-limit rejection before execution is safe to retry
                                retryable = self._is_transient_code(payload)
                            else:
                                last_res = {"code": -1, "msg": f"invalid json response: {type(payload).__name__}"}
                                retryable = network_retry_safe
                except Exception as exc:
                    last_res = {"code": -1, "msg": str(exc)}
                    retryable = network_retry_safe

                if retryable and (attempt + 1 < attempts):
                    delay = (base_backoff * (2 ** attempt)) + random.uniform(0.05, 0.25)
                    await asyncio.sleep(delay)
                    continue
                return last_res
        return last_res

    # -------------------- Public Market Data (Production SSoT) --------------------

    def fetch_contract_spec(self, force: bool = False) -> Dict[str, float]:
        """Fetch contract precision metadata from production public API."""
        now = time.time()
        if not force and self._spec_cache and (now - self._spec_cache_ts) < 300:
            return self._spec_cache
        try:
            data = self._public_get_json("/openApi/swap/v2/quote/contracts", timeout=10.0, max_retries=3)
            if isinstance(data, dict) and data.get("code") == 0:
                for c in data.get("data", []):
                    if str(c.get("symbol", "")).upper() == self.symbol.upper():
                        self._spec_cache = {
                            "qty_precision": float(c.get("quantityPrecision", 4)),
                            "price_precision": float(c.get("pricePrecision", 2)),
                            "min_qty": float(c.get("tradeMinQuantity", 0.0006)),
                            "min_usdt": float(c.get("tradeMinUSDT", 2.0)),
                            "maker_fee": float(c.get("makerFeeRate", cfg.MAKER_FEE_RATE)),
                            "taker_fee": float(c.get("takerFeeRate", cfg.TAKER_FEE_RATE)),
                        }
                        self._spec_cache_ts = now
                        return self._spec_cache
        except Exception as exc:
            print(f"[BingX API] contract spec fallback ({self.symbol}): {exc}")
        return self._spec_cache or {
            "qty_precision": 4.0,
            "price_precision": 2.0,
            "min_qty": 0.0006,
            "min_usdt": 2.0,
            "maker_fee": cfg.MAKER_FEE_RATE,
            "taker_fee": cfg.TAKER_FEE_RATE,
        }

    def fetch_book_ticker(self) -> Tuple[Optional[float], Optional[float], float]:
        """Fetch best bid, best ask, and absolute spread from production API."""
        try:
            data = self._public_get_json(
                "/openApi/swap/v2/quote/bookTicker",
                params={"symbol": self.symbol},
                timeout=5.0,
                max_retries=3,
                base_backoff=0.3,
            )
            if isinstance(data, dict) and data.get("code") == 0:
                t = data.get("data", {})
                if isinstance(t, dict) and "book_ticker" in t:
                    t = t["book_ticker"]
                bid = float(t.get("bid_price") or t.get("bidPrice") or 0.0) or None
                ask = float(t.get("ask_price") or t.get("askPrice") or 0.0) or None
                spread = max(0.0, float(ask - bid)) if (bid and ask and ask >= bid) else 0.0
                return bid, ask, spread
        except Exception as exc:
            print(f"[BingX API] bookTicker error ({self.symbol}): {exc}")
        return None, None, 0.0

    def fetch_closed_1h_klines(self, limit: int = cfg.CANDLE_FETCH_LIMIT) -> pd.DataFrame:
        """Fetch closed 1h OHLCV candles from production API, dropping active unclosed bar."""
        try:
            payload = self._public_get_json(
                "/openApi/swap/v3/quote/klines",
                params={"symbol": self.symbol, "interval": "1h", "limit": int(limit)},
                timeout=10.0,
                max_retries=4,
                require_non_empty_data=True,
            )
            rows = payload.get("data", []) if isinstance(payload, dict) else []
            if not rows:
                return pd.DataFrame()
            df = pd.DataFrame(rows)
            for col in ("open", "high", "low", "close", "volume"):
                df[col] = df[col].astype(float)
            df["time_ms"] = df["time"].astype("int64")
            df = df.sort_values("time_ms").drop_duplicates(subset=["time_ms"]).reset_index(drop=True)
            now_ms = int(time.time() * 1000)
            # open_ms + 3600s <= now_ms の確定足のみ許可
            df = df[df["time_ms"] + 3_600_000 <= now_ms].reset_index(drop=True)
            df["timestamp"] = pd.to_datetime(df["time_ms"], unit="ms", utc=True)
            return df[["time_ms", "timestamp", "open", "high", "low", "close", "volume"]]
        except Exception as exc:
            print(f"[BingX API] klines error ({self.symbol}): {exc}")
            return pd.DataFrame()

    def fetch_closed_15m_klines(self, bars: int = cfg.CANDLE_FETCH_BARS_15M) -> pd.DataFrame:
        """本番公開 API から過去 `bars` 本分の確定 15m 足をページネーションで取得する（未確定足除外・リトライ付き）."""
        target_bars = max(1, int(bars))
        now_ms = int(time.time() * 1000)
        cur_end = now_ms
        all_rows = []
        single_page = target_bars <= 950
        req_limit = min(1000, max(target_bars + 4, 10)) if single_page else 1000
        max_pages = 1 if single_page else max(1, (target_bars // 900) + 2)
        try:
            for _ in range(max_pages):
                payload = self._public_get_json(
                    "/openApi/swap/v3/quote/klines",
                    params={
                        "symbol": self.symbol,
                        "interval": "15m",
                        "endTime": int(cur_end),
                        "limit": int(req_limit),
                    },
                    timeout=12.0,
                    max_retries=4,
                    require_non_empty_data=True,
                )
                rows = payload.get("data", []) if isinstance(payload, dict) else []
                if not rows:
                    break
                all_rows.extend(rows)
                if single_page:
                    break
                min_t = min(int(r["time"]) for r in rows)
                if len(rows) < 200 or len(all_rows) >= target_bars + 200:
                    break
                cur_end = min_t - 1
                time.sleep(0.15)
            if not all_rows:
                return pd.DataFrame()
            df = pd.DataFrame(all_rows)
            for col in ("open", "high", "low", "close", "volume"):
                df[col] = df[col].astype(float)
            df["time_ms"] = df["time"].astype("int64")
            df = df.sort_values("time_ms").drop_duplicates(subset=["time_ms"]).reset_index(drop=True)
            # 未確定足除外: open_ms + 900s <= now_ms
            df = df[df["time_ms"] + 900_000 <= now_ms].reset_index(drop=True)
            if len(df) > target_bars:
                df = df.iloc[-target_bars:].reset_index(drop=True)
            df["timestamp"] = pd.to_datetime(df["time_ms"], unit="ms", utc=True)
            return df[["time_ms", "timestamp", "open", "high", "low", "close", "volume"]]
        except Exception as exc:
            print(f"[BingX API] 15m klines error ({self.symbol}): {exc}")
            return pd.DataFrame()

    def fetch_market_snapshot(self) -> Dict[str, Optional[float]]:
        """本番公開 API から bookTicker / premiumIndex / openInterest を軽量取得する."""
        bid, ask, spread = self.fetch_book_ticker()
        mid = (0.5 * (bid + ask)) if (bid and ask and bid > 0 and ask > 0) else None
        spread_bps = ((spread / mid) * 10_000.0) if (mid and mid > 0) else None
        snap: Dict[str, Optional[float]] = {
            "bid": bid,
            "ask": ask,
            "spread_abs": spread if (bid and ask) else None,
            "spread_bps": round(spread_bps, 4) if spread_bps is not None else None,
            "mark_price": None,
            "index_price": None,
            "funding_rate": None,
            "open_interest": None,
        }
        try:
            r_prem = self._public_get_json(
                "/openApi/swap/v2/quote/premiumIndex",
                params={"symbol": self.symbol},
                timeout=6.0,
                max_retries=2,
                base_backoff=0.3,
            )
            if isinstance(r_prem, dict) and r_prem.get("code") == 0:
                d = r_prem.get("data") or {}
                if isinstance(d, list) and d:
                    d = d[0]
                if isinstance(d, dict):
                    if d.get("markPrice") is not None:
                        snap["mark_price"] = float(d["markPrice"])
                    if d.get("indexPrice") is not None:
                        snap["index_price"] = float(d["indexPrice"])
                    if d.get("lastFundingRate") is not None:
                        snap["funding_rate"] = float(d["lastFundingRate"])
        except Exception as exc:
            print(f"[BingX API] premiumIndex error ({self.symbol}): {exc}")

        try:
            r_oi = self._public_get_json(
                "/openApi/swap/v2/quote/openInterest",
                params={"symbol": self.symbol},
                timeout=6.0,
                max_retries=2,
                base_backoff=0.3,
            )
            if isinstance(r_oi, dict) and r_oi.get("code") == 0:
                d = r_oi.get("data") or {}
                if isinstance(d, dict) and d.get("openInterest") is not None:
                    snap["open_interest"] = float(d["openInterest"])
        except Exception as exc:
            print(f"[BingX API] openInterest error ({self.symbol}): {exc}")
        return snap

    # -------------------- Private Account / Execution (VST Demo or Live) --------------------

    async def get_balance(self) -> Dict[str, float]:
        """Query account USDT equity and available margin."""
        if self.is_air or not self.api_key:
            return {"equity": 1000.0, "available": 1000.0}
        res = await self._request("GET", "/openApi/swap/v2/user/balance", signed=True)
        if res.get("code") == 0:
            b = (res.get("data") or {}).get("balance") or {}
            return {
                "equity": float(b.get("equity") or b.get("balance") or 0.0),
                "available": float(b.get("availableMargin") or 0.0),
            }
        raise RuntimeError(f"BingX get_balance failed: {res}")

    async def get_position(self) -> Optional[Dict[str, Any]]:
        """Return active position dict using avgPrice as SSoT, or None if flat."""
        if self.is_air or not self.api_key:
            return None
        res = await self._request(
            "GET",
            "/openApi/swap/v2/user/positions",
            params={"symbol": self.symbol},
            signed=True,
        )
        if res.get("code") != 0:
            raise RuntimeError(f"BingX get_positions failed: {res}")
        for p in res.get("data") or []:
            if str(p.get("symbol", "")).upper() != self.symbol.upper():
                continue
            amt = float(p.get("positionAmt", 0.0) or 0.0)
            if abs(amt) <= 0.0:
                continue
            pside = str(p.get("positionSide", "")).upper()
            side = "short" if (pside == "SHORT" or (pside == "BOTH" and amt < 0)) else "long"
            avg_px = float(p.get("avgPrice") or p.get("entryPrice") or p.get("avgEntryPrice") or 0.0)
            return {
                "symbol": self.symbol,
                "side": side,
                "qty": abs(amt),
                "avg_price": avg_px,
                "unrealized_pnl": float(p.get("unrealizedProfit", 0.0) or 0.0),
                "update_time": p.get("updateTime"),
            }
        return None

    async def count_other_account_positions(
        self,
        excluded_symbols: Optional[Iterable[str]] = None,
        allowed_symbols: Optional[Iterable[str]] = None,
        ls_state_file: Optional[Path] = None,
    ) -> Optional[int]:
        """口座合算枠共有のため、自銘柄および4号機(L/S)銘柄を除いた他方向性ボットの保有銘柄数を返す。

        AIR モードまたは未認証時は 0、API エラー時は None を返す。
        """
        if self.is_air or not self.api_key:
            return 0
        try:
            res = await self._request(
                "GET",
                "/openApi/swap/v2/user/positions",
                signed=True,
            )
            if res.get("code") != 0:
                print(f"[BingX API] count_other_account_positions failed: {res}")
                return None

            norm_fn, ls_syms, default_allowed = _load_directional_slot_filters(ls_state_file=ls_state_file)
            self_norm = norm_fn(self.symbol)
            excluded_set: Set[str] = {self_norm} if self_norm else set()
            if excluded_symbols is None:
                excluded_set.update(ls_syms)
            else:
                for s in excluded_symbols:
                    ns = norm_fn(str(s))
                    if ns:
                        excluded_set.add(ns)

            allowed_set: Optional[Set[str]]
            if allowed_symbols is not None:
                allowed_set = {norm_fn(str(s)) for s in allowed_symbols if norm_fn(str(s))}
            else:
                allowed_set = default_allowed

            other_syms: Set[str] = set()
            for p in res.get("data") or []:
                sym = norm_fn(str(p.get("symbol", "")))
                if not sym or sym in excluded_set:
                    continue
                if allowed_set is not None and sym not in allowed_set:
                    continue
                amt = float(p.get("positionAmt", 0.0) or 0.0)
                if abs(amt) > 0.0:
                    other_syms.add(sym)
            return len(other_syms)
        except Exception as exc:
            print(f"[BingX API] count_other_account_positions error: {exc}")
            return None

    async def set_margin_type_crossed(self) -> bool:
        """Ensure CROSSED margin mode on startup/entry (safe no-op if already crossed)."""
        if self.is_air or not self.api_key:
            return True
        res = await self._request(
            "POST",
            "/openApi/swap/v2/trade/marginType",
            params={"symbol": self.symbol, "marginType": "CROSSED"},
            signed=True,
        )
        await asyncio.sleep(0.5)
        msg_low = str(res.get("msg", "")).lower()
        return (res.get("code") == 0) or any(k in msg_low for k in ("no need", "already", "same", "unchanged"))

    async def set_leverage(self, leverage: int = cfg.LEVERAGE) -> bool:
        """Set CROSSED margin & leverage on BOTH LONG and SHORT position sides with polite pacing."""
        if self.is_air or not self.api_key:
            return True
        await self.set_margin_type_crossed()
        ok = True
        for pos_side in ("LONG", "SHORT"):
            res = await self._request(
                "POST",
                "/openApi/swap/v2/trade/leverage",
                params={"symbol": self.symbol, "side": pos_side, "leverage": int(leverage)},
                signed=True,
            )
            if res.get("code") != 0:
                ok = False
            await asyncio.sleep(0.5)
        return ok

    async def cancel_all_orders(self) -> bool:
        """Cancel all open orders (including pending STOP_MARKET) for the gold symbol."""
        if self.is_air or not self.api_key:
            return True
        res = await self._request(
            "DELETE",
            "/openApi/swap/v2/trade/allOpenOrders",
            params={"symbol": self.symbol},
            signed=True,
        )
        return res.get("code") == 0

    async def cancel_order_by_id(self, order_id: Any) -> bool:
        """Cancel a specific order ID cleanly."""
        if not order_id or self.is_air or not self.api_key:
            return True
        res = await self._request(
            "DELETE",
            "/openApi/swap/v2/trade/order",
            params={"symbol": self.symbol, "orderId": str(order_id)},
            signed=True,
        )
        if res.get("code") == 0:
            return True
        msg_low = str(res.get("msg", "")).lower()
        return any(k in msg_low for k in ("not exist", "closed", "filled", "canceled", "cancelled", "80014", "80016"))

    async def place_market_entry(self, side: str, qty: float) -> Tuple[bool, str]:
        """Submit MARKET entry order for fixed notional gold size."""
        spec = self.fetch_contract_spec()
        q = quantize_decimal(qty, int(spec.get("qty_precision", 4)))
        if q < float(spec.get("min_qty", 0.0006)):
            return False, f"qty_below_min({q})"
        is_short = (str(side).lower() == "short")
        res = await self._request(
            "POST",
            "/openApi/swap/v2/trade/order",
            params={
                "symbol": self.symbol,
                "side": "SELL" if is_short else "BUY",
                "positionSide": "SHORT" if is_short else "LONG",
                "type": "MARKET",
                "quantity": str(q),
            },
            signed=True,
        )
        if res.get("code") == 0:
            data = res.get("data") or {}
            ord_obj = data.get("order") if isinstance(data.get("order"), dict) else data
            return True, str(ord_obj.get("orderId", "ok"))
        return False, str(res)

    async def place_stop_market(
        self,
        side: str,
        qty: float,
        stop_price: float,
        prev_order_id: Optional[str] = None,
    ) -> Optional[str]:
        """Place or update exchange STOP_MARKET stop-loss order (MARK_PRICE)."""
        spec = self.fetch_contract_spec()
        q = quantize_decimal(qty, int(spec.get("qty_precision", 4)))
        spx = quantize_decimal(stop_price, int(spec.get("price_precision", 2)))
        if q <= 0 or spx <= 0:
            return None
        if prev_order_id:
            await self.cancel_order_by_id(prev_order_id)
        is_short = (str(side).lower() == "short")
        res = await self._request(
            "POST",
            "/openApi/swap/v2/trade/order",
            params={
                "symbol": self.symbol,
                "side": "BUY" if is_short else "SELL",
                "positionSide": "SHORT" if is_short else "LONG",
                "type": "STOP_MARKET",
                "stopPrice": str(spx),
                "quantity": str(q),
                "workingType": "MARK_PRICE",
            },
            signed=True,
        )
        if res.get("code") == 0:
            data = res.get("data") or {}
            ord_obj = data.get("order") if isinstance(data.get("order"), dict) else data
            return str(ord_obj.get("orderId") or "placed")
        print(f"[BingX API] STOP_MARKET placement failed (stop={spx}): {res}")
        return None

    async def place_maker_limit_entry(
        self,
        side: str,
        qty: float,
        limit_price: float,
    ) -> Tuple[bool, str, float]:
        """リテスト待機用 Maker PostOnly 指値を配置する（交差時は best_bid/ask 外側退避リトライ付き）."""
        spec = self.fetch_contract_spec()
        qty_prec = int(spec.get("qty_precision", 4))
        px_prec = int(spec.get("price_precision", 2))
        tick = 10.0 ** (-px_prec)
        q = quantize_decimal(qty, qty_prec)
        if q < float(spec.get("min_qty", 0.0006)):
            return False, f"qty_below_min({q})", 0.0

        is_short = str(side).lower() == "short"
        target_px = quantize_decimal(float(limit_price), px_prec)
        if target_px <= 0:
            return False, "invalid_limit_price", 0.0

        await self.cancel_all_orders()
        last_res: Dict[str, Any] = {}
        for attempt in range(3):
            if attempt == 0:
                px_try = target_px
            else:
                bid, ask, _ = self.fetch_book_ticker()
                if is_short:
                    base = max(target_px, float(ask)) if ask else target_px
                    px_try = quantize_decimal(base + attempt * tick, px_prec)
                else:
                    base = min(target_px, float(bid)) if bid else target_px
                    px_try = quantize_decimal(base - attempt * tick, px_prec)

            res = await self._request(
                "POST",
                "/openApi/swap/v2/trade/order",
                params={
                    "symbol": self.symbol,
                    "side": "SELL" if is_short else "BUY",
                    "positionSide": "SHORT" if is_short else "LONG",
                    "type": "LIMIT",
                    "timeInForce": "PostOnly",
                    "price": str(px_try),
                    "quantity": str(q),
                },
                signed=True,
            )
            last_res = res
            if res.get("code") == 0:
                data = res.get("data") or {}
                ord_obj = data.get("order") if isinstance(data.get("order"), dict) else data
                st = str(ord_obj.get("status", "")).upper()
                oid = str(ord_obj.get("orderId") or "placed")
                if st not in ("CANCELLED", "CANCELED", "EXPIRED", "REJECTED"):
                    return True, oid, float(px_try)
            msg = str(res)
            if not any(k in msg for k in ("101215", "109425", "101209", "PostOnly", "post only", "CANCELLED")):
                break
        return False, str(last_res), float(target_px)

    async def place_take_profit_market(
        self,
        side: str,
        qty: float,
        tp_price: float,
        prev_order_id: Optional[str] = None,
    ) -> Optional[str]:
        """取引所ネイティブ TAKE_PROFIT_MARKET (MARK_PRICE) 利確注文を配置する."""
        spec = self.fetch_contract_spec()
        q = quantize_decimal(qty, int(spec.get("qty_precision", 4)))
        tpx = quantize_decimal(tp_price, int(spec.get("price_precision", 2)))
        if q <= 0 or tpx <= 0:
            return None
        if prev_order_id:
            await self.cancel_order_by_id(prev_order_id)
        is_short = str(side).lower() == "short"
        res = await self._request(
            "POST",
            "/openApi/swap/v2/trade/order",
            params={
                "symbol": self.symbol,
                "side": "BUY" if is_short else "SELL",
                "positionSide": "SHORT" if is_short else "LONG",
                "type": "TAKE_PROFIT_MARKET",
                "stopPrice": str(tpx),
                "quantity": str(q),
                "workingType": "MARK_PRICE",
            },
            signed=True,
        )
        if res.get("code") == 0:
            data = res.get("data") or {}
            ord_obj = data.get("order") if isinstance(data.get("order"), dict) else data
            return str(ord_obj.get("orderId") or "placed")
        print(f"[BingX API] TAKE_PROFIT_MARKET placement failed (tp={tpx}): {res}")
        return None

    async def close_position_market(self, side: str, qty: float) -> Tuple[bool, str]:
        """Cancel all open orders first, then flatten position via MARKET order."""
        await self.cancel_all_orders()
        spec = self.fetch_contract_spec()
        q = quantize_decimal(qty, int(spec.get("qty_precision", 4)))
        if q <= 0:
            return False, "zero_qty"
        is_short = (str(side).lower() == "short")
        res = await self._request(
            "POST",
            "/openApi/swap/v2/trade/order",
            params={
                "symbol": self.symbol,
                "side": "BUY" if is_short else "SELL",
                "positionSide": "SHORT" if is_short else "LONG",
                "type": "MARKET",
                "quantity": str(q),
            },
            signed=True,
        )
        if res.get("code") == 0:
            return True, str((res.get("data") or {}).get("orderId", "closed"))
        return False, str(res)
