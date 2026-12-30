# -*- coding: utf-8 -*-
"""Multi-symbol BingX Futures API client for Bot #4 (ls_basket_12h).

Follows AGENTS.md strictly:
- Production public API (`https://open-api.bingx.com`) for contracts & bookTicker SSoT
- VST Demo API (`https://open-api-vst.bingx.com`) for orders/positions (with double physical live lock)
- Strict precision & min-quantity quantization
- Always cancel open orders before closing a position
- avgPrice as entry price SSoT
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
import urllib.parse
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import aiohttp
import requests

import ls_config as cfg
from config_loader import load_api_keys


def sign_bingx(secret_key: str, query_str: str) -> str:
    return hmac.new(secret_key.encode("utf-8"), query_str.encode("utf-8"), hashlib.sha256).hexdigest()


def quantize_decimal(value: float, precision: int) -> float:
    if precision <= 0:
        return float(int(round(value)))
    step = Decimal("1").scaleb(-int(precision))
    return float(Decimal(str(value)).quantize(step, rounding=ROUND_HALF_UP))


def quantize_decimal_ceil(value: float, precision: int) -> float:
    if precision <= 0:
        return float(int(Decimal(str(value)).to_integral_value(rounding=ROUND_CEILING)))
    step = Decimal("1").scaleb(-int(precision))
    return float(Decimal(str(value)).quantize(step, rounding=ROUND_CEILING))


def quantize_price_to_tick(
    price: float,
    tick_size: float = 0.0,
    price_precision: int = 4,
) -> float:
    """Quantize price strictly to exchange tickSize when available, else 10**(-price_precision)."""
    px = float(price or 0.0)
    if px <= 0.0:
        return 0.0
    ts = float(tick_size or 0.0)
    if ts > 0.0:
        d_px = Decimal(str(px))
        d_ts = Decimal(str(ts))
        steps = (d_px / d_ts).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        if steps <= 0:
            steps = Decimal("1")
        q = float(steps * d_ts)
        return quantize_decimal(q, max(int(price_precision), max(0, -d_ts.as_tuple().exponent)))
    return quantize_decimal(max(10.0 ** (-int(price_precision)), px), int(price_precision))


def _calc_slippage_bps(fill_price: float, ref_price: float, order_side: str) -> float:
    """Execution cost vs reference price in bps (positive = adverse slippage, negative = price improvement)."""
    if fill_price <= 0.0 or ref_price <= 0.0:
        return 0.0
    raw = ((float(fill_price) - float(ref_price)) / float(ref_price)) * 10000.0
    return round(raw if str(order_side).upper() == "BUY" else -raw, 2)


def compute_qty_for_notional(
    price: float,
    notional_usdt: float,
    spec: Optional[Dict[str, float]] = None,
) -> float:
    if price <= 0.0 or notional_usdt <= 0.0:
        return 0.0
    s = spec or {}
    qty_prec = int(s.get("qty_precision", 2))
    min_qty = float(s.get("min_qty", 0.0))
    min_usdt = float(s.get("min_usdt", 5.0))
    eff_notional = max(float(notional_usdt), min_usdt)
    qty = quantize_decimal(eff_notional / float(price), qty_prec)
    if qty <= 0.0:
        qty = quantize_decimal_ceil(eff_notional / float(price), qty_prec)
    if qty <= 0.0:
        return 0.0
    if min_qty > 0.0 and qty < min_qty:
        qty = quantize_decimal_ceil(min_qty, qty_prec)
    # Invariant: quantized qty * price must never dip below exchange min_usdt
    if min_usdt > 0.0 and (qty * float(price)) < (min_usdt - 1e-9):
        exact_min = float(Decimal(str(min_usdt)) / Decimal(str(float(price))))
        qty = quantize_decimal_ceil(exact_min, qty_prec)
    return float(qty)


class BingXLSAPI:
    """Multi-symbol BingX Futures REST client for Bot #4 (ls_basket_12h)."""

    def __init__(
        self,
        mode: Optional[str] = None,
        is_air: Optional[bool] = None,
        crossed_cache_path: Optional[Path] = None,
    ) -> None:
        requested = mode or ("live" if cfg.BINGX_IS_LIVE else "demo")
        self.mode = "live" if (requested == "live" and cfg.ALLOW_LIVE_TRADING) else "demo"
        self.is_air = cfg.BINGX_IS_AIR if is_air is None else bool(is_air)
        self.base_url = cfg.BINGX_LIVE_REST_URL if self.mode == "live" else cfg.BINGX_DEMO_REST_URL
        self.public_url = cfg.BINGX_PUBLIC_REST_URL

        creds = load_api_keys(mode=self.mode)
        self.api_key = creds.get("api_key", "")
        self.secret_key = creds.get("secret_key", "")

        self._specs_cache: Dict[str, Dict[str, float]] = {}
        self._specs_cache_ts: float = 0.0
        self._tradable_cache: set[str] = set()
        self._tradable_cache_ts: float = 0.0
        self._leverage_configured: set[str] = set()
        self._margin_configured: set[str] = set()
        self._crossed_cache_path: Optional[Path] = (
            Path(crossed_cache_path)
            if crossed_cache_path is not None
            else (cfg.DATA_DIR / "crossed_margin_live.json" if (self.mode == "live" and not self.is_air) else None)
        )
        self._load_crossed_cache()
        self._http_session: Optional[aiohttp.ClientSession] = None
        self._http_session_loop: Optional[asyncio.AbstractEventLoop] = None

    def _load_crossed_cache(self) -> None:
        if self._crossed_cache_path is None or not self._crossed_cache_path.exists():
            return
        try:
            raw = json.loads(self._crossed_cache_path.read_text(encoding="utf-8"))
            syms = raw.get("crossed_symbols") if isinstance(raw, dict) else []
            if isinstance(syms, list):
                for s in syms:
                    su = str(s).strip().upper()
                    if su:
                        self._margin_configured.add(su)
        except Exception:
            pass

    def _save_crossed_cache(self) -> None:
        if self._crossed_cache_path is None:
            return
        try:
            self._crossed_cache_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "crossed_symbols": sorted(self._margin_configured),
                "updated_utc": datetime.now(timezone.utc).isoformat(),
            }
            tmp = self._crossed_cache_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._crossed_cache_path)
        except Exception:
            pass

    async def _get_session(self) -> aiohttp.ClientSession:
        """Return a reusable aiohttp.ClientSession bound to the current running event loop."""
        cur_loop = asyncio.get_running_loop()
        if (
            self._http_session is None
            or self._http_session.closed
            or self._http_session_loop is not cur_loop
        ):
            self._http_session = aiohttp.ClientSession()
            self._http_session_loop = cur_loop
        return self._http_session

    async def close(self) -> None:
        """Close the reusable HTTP session cleanly."""
        if self._http_session is not None and not self._http_session.closed:
            try:
                await self._http_session.close()
            except Exception:
                pass
        self._http_session = None
        self._http_session_loop = None

    def _is_live_trade_blocked(self, base_url: str, endpoint: str) -> bool:
        is_trade = "/openApi/swap/v2/trade/" in endpoint
        is_live_base = ("open-api.bingx.com" in base_url) and ("open-api-vst.bingx.com" not in base_url)
        return is_trade and is_live_base and (not cfg.ALLOW_LIVE_TRADING or self.is_air)

    async def _request(
        self,
        method: str,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        base_url: Optional[str] = None,
        signed: bool = False,
        timeout: int = 10,
    ) -> Dict[str, Any]:
        target_base = base_url or self.base_url
        if self._is_live_trade_blocked(target_base, endpoint):
            return {"code": 0, "msg": "MOCK_ORDER_LIVE_TRADE_LOCKED", "data": {"orderId": "MOCK_LOCKED"}}
        if self.is_air and "/openApi/swap/v2/trade/" in endpoint:
            return {"code": 0, "msg": "MOCK_ORDER_AIR_MODE", "data": {"orderId": "MOCK_AIR"}}

        idempotent = (method.upper() != "POST") or any(
            ep in endpoint for ep in ("/marginType", "/leverage")
        )
        max_attempts = 3 if idempotent else 1
        last_res: Dict[str, Any] = {"code": -1, "msg": "NO_RESPONSE"}
        for attempt in range(1, max_attempts + 1):
            q = dict(params or {})
            headers = {"X-BX-APIKEY": self.api_key} if (signed and self.api_key) else {}
            if signed:
                if not self.api_key or not self.secret_key:
                    return {"code": -1, "msg": "API credentials not configured"}
                q["timestamp"] = int(time.time() * 1000)
                query_str = urllib.parse.urlencode(sorted(q.items()))
                sig = sign_bingx(self.secret_key, query_str)
                url = f"{target_base}{endpoint}?{query_str}&signature={sig}"
            else:
                query_str = urllib.parse.urlencode(q) if q else ""
                url = f"{target_base}{endpoint}" + (f"?{query_str}" if query_str else "")

            try:
                session = await self._get_session()
                async with session.request(method, url, headers=headers, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
                    data = await resp.json(content_type=None)
                    last_res = data if isinstance(data, dict) else {"code": -1, "msg": str(data)}
            except Exception as exc:
                last_res = {"code": -1, "msg": str(exc)}

            code_val = last_res.get("code")
            msg_low = str(last_res.get("msg", "")).lower()
            is_rl = (code_val == 100410) or ("rate limit" in msg_low) or ("frequency limit" in msg_low)
            if not is_rl or attempt >= max_attempts:
                return last_res
            await asyncio.sleep(1.5 * attempt)
        return last_res

    # -------------------- Public Market Data (Production SSoT) --------------------

    def fetch_all_contract_specs(self, force: bool = False) -> Dict[str, Dict[str, float]]:
        now = time.time()
        if not force and self._specs_cache and (now - self._specs_cache_ts) < 300:
            return self._specs_cache
        try:
            resp = requests.get(f"{self.public_url}/openApi/swap/v2/quote/contracts", timeout=10)
            data = resp.json()
            if data.get("code") == 0:
                parsed: Dict[str, Dict[str, float]] = {}
                for c in data.get("data", []):
                    sym = str(c.get("symbol", "")).upper()
                    if not sym:
                        continue
                    p_prec = float(c.get("pricePrecision", 4))
                    raw_tick = c.get("tickSize") or c.get("priceStep") or c.get("minPrice") or 0.0
                    try:
                        tick_sz = float(raw_tick)
                    except (TypeError, ValueError):
                        tick_sz = 0.0
                    if tick_sz <= 0.0:
                        tick_sz = 10.0 ** (-int(p_prec))
                    parsed[sym] = {
                        "qty_precision": float(c.get("quantityPrecision", 2)),
                        "price_precision": p_prec,
                        "tick_size": tick_sz,
                        "min_qty": float(c.get("tradeMinQuantity", 0.0)),
                        "min_usdt": float(c.get("tradeMinUSDT", 5.0)),
                    }
                if parsed:
                    self._specs_cache = parsed
                    self._specs_cache_ts = now
        except Exception as exc:
            print(f"[BingX LS API] contracts fetch warning: {exc}")
        return self._specs_cache

    def get_spec(self, symbol: str) -> Dict[str, float]:
        specs = self.fetch_all_contract_specs()
        return specs.get(
            symbol.upper(),
            {"qty_precision": 2.0, "price_precision": 4.0, "tick_size": 0.0001, "min_qty": 0.0, "min_usdt": 5.0},
        )

    def fetch_tradable_symbols(self, force: bool = False) -> set[str]:
        """Fetch active (status==1) tradable symbols on the actual execution endpoint (VST Demo or Live).

        Automatically excludes contracts not listed on VST Demo (e.g. ICP-USDT) before ranking/ordering.
        Returns empty set on transient network error so callers fall back gracefully.
        """
        now = time.time()
        if not force and self._tradable_cache and (now - self._tradable_cache_ts) < 600:
            return set(self._tradable_cache)
        try:
            resp = requests.get(f"{self.base_url}/openApi/swap/v2/quote/contracts", timeout=10)
            data = resp.json()
            if data.get("code") == 0:
                active = {
                    str(c.get("symbol", "")).upper()
                    for c in (data.get("data") or [])
                    if c.get("symbol") and int(c.get("status", 1)) == 1
                }
                if active:
                    self._tradable_cache = active
                    self._tradable_cache_ts = now
                    return set(active)
        except Exception as exc:
            print(f"[BingX LS API] tradable contracts fetch warning ({self.mode}): {exc}")
        return set(self._tradable_cache)

    def fetch_book_ticker(self, symbol: str) -> Tuple[Optional[float], Optional[float]]:
        try:
            resp = requests.get(
                f"{self.public_url}/openApi/swap/v2/quote/bookTicker",
                params={"symbol": symbol.upper()},
                timeout=5,
            )
            data = resp.json()
            if data.get("code") == 0:
                t = data.get("data", {})
                if isinstance(t, dict) and "book_ticker" in t:
                    t = t["book_ticker"]
                bid = float(t.get("bid_price") or t.get("bidPrice") or 0.0) or None
                ask = float(t.get("ask_price") or t.get("askPrice") or 0.0) or None
                return bid, ask
        except Exception as exc:
            print(f"[BingX LS API] bookTicker error ({symbol}): {exc}")
        return None, None

    async def fetch_book_ticker_async(self, symbol: str) -> Tuple[Optional[float], Optional[float]]:
        """Non-blocking production bookTicker fetch using the persistent aiohttp session."""
        if "fetch_book_ticker" in self.__dict__:
            return self.fetch_book_ticker(symbol)
        try:
            session = await self._get_session()
            url = f"{self.public_url}/openApi/swap/v2/quote/bookTicker"
            async with session.get(
                url,
                params={"symbol": symbol.upper()},
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                data = await resp.json(content_type=None)
            if isinstance(data, dict) and data.get("code") == 0:
                t = data.get("data", {})
                if isinstance(t, dict) and "book_ticker" in t:
                    t = t["book_ticker"]
                bid = float(t.get("bid_price") or t.get("bidPrice") or 0.0) or None
                ask = float(t.get("ask_price") or t.get("askPrice") or 0.0) or None
                return bid, ask
        except Exception as exc:
            print(f"[BingX LS API] async bookTicker error ({symbol}): {exc}")
        return None, None

    async def fetch_bingx_funding_rates_async(self) -> Dict[str, float]:
        """Fetch latest BingX public funding rates for cross-exchange FR divergence monitoring."""
        try:
            session = await self._get_session()
            url = f"{self.public_url}/openApi/swap/v2/quote/premiumIndex"
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                data = await resp.json(content_type=None)
            if isinstance(data, dict) and data.get("code") == 0:
                rows = data.get("data") or []
                if isinstance(rows, dict):
                    rows = [rows]
                out: Dict[str, float] = {}
                for r in rows:
                    if not isinstance(r, dict):
                        continue
                    sym = str(r.get("symbol") or "").upper()
                    fr_raw = r.get("lastFundingRate")
                    if sym and fr_raw is not None:
                        try:
                            out[sym] = float(fr_raw)
                        except (TypeError, ValueError):
                            pass
                return out
        except Exception as exc:
            print(f"[BingX LS API] premiumIndex fetch warning: {exc}")
        return {}

    async def get_open_orders(self, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        """Fetch open orders (including clientOrderId) for orphan reconciliation."""
        if self.is_air:
            return []
        params: Dict[str, Any] = {}
        if symbol:
            params["symbol"] = symbol.upper()
        res = await self._request("GET", "/openApi/swap/v2/trade/openOrders", params=params, signed=True)
        if res.get("code") != 0:
            return []
        raw = res.get("data")
        if isinstance(raw, dict):
            rows = raw.get("orders") or []
        elif isinstance(raw, list):
            rows = raw
        else:
            rows = []
        return [r for r in rows if isinstance(r, dict)]

    # -------------------- Account & Execution (VST Demo / Live) --------------------

    async def ensure_margin_type(self, symbol: str, margin_type: str = "CROSSED", pace_sec: float = 1.0) -> Tuple[bool, bool]:
        """Set and verify symbol margin mode to CROSSED (cross margin) so L/S legs share collateral safely.

        Fail-closed: only marks symbol verified when exchange confirms target marginType.
        Returns (ok_or_already_set, rate_limited).
        """
        su = symbol.upper()
        target_mt = str(margin_type).upper()
        if self.is_air or (target_mt == "CROSSED" and su in self._margin_configured):
            return True, False
        res = await self._request(
            "POST",
            "/openApi/swap/v2/trade/marginType",
            params={"symbol": su, "marginType": target_mt},
            signed=True,
        )
        if pace_sec > 0.0:
            await asyncio.sleep(pace_sec)
        code_val = res.get("code")
        msg_low = str(res.get("msg", "")).lower()
        data_dict = res.get("data") if isinstance(res.get("data"), dict) else {}
        data_mt = str(data_dict.get("marginType") or "").strip().upper()
        if code_val == 0:
            if data_mt and data_mt != target_mt:
                print(f"[BingX LS API] marginType({su}->{target_mt}) MISMATCH: exchange returned {data_mt}")
                self._margin_configured.discard(su)
                self._save_crossed_cache()
                return False, False
            if target_mt == "CROSSED":
                self._margin_configured.add(su)
                self._save_crossed_cache()
            return True, False
        if any(k in msg_low for k in ("no need", "already", "same", "unchanged")) and ("isolated" not in msg_low):
            if target_mt == "CROSSED":
                self._margin_configured.add(su)
                self._save_crossed_cache()
            return True, False
        is_rl = (code_val == 100410) or ("rate limit" in msg_low) or ("frequency limit" in msg_low)
        print(f"[BingX LS API] marginType({su}->{target_mt}) note: code={code_val} msg={res.get('msg')}")
        return False, is_rl

    async def ensure_startup_cross_margin(
        self,
        symbols: List[str],
        skip_symbols: Optional[set[str]] = None,
        pace_sec: float = 1.2,
    ) -> Dict[str, int]:
        """Politely switch unheld universe symbols to CROSSED at startup with anti-100410 pacing."""
        if self.is_air:
            return {"ok": len(symbols), "skipped": 0, "failed": 0, "rate_limited": 0}
        skip_u = {str(s).strip().upper() for s in (skip_symbols or set())}
        ok_n, skip_n, fail_n, rl_n = 0, 0, 0, 0
        for sym in symbols:
            su = str(sym).strip().upper()
            if su in skip_u:
                skip_n += 1
                continue
            ok, is_rl = await self.ensure_margin_type(su, margin_type="CROSSED", pace_sec=pace_sec)
            if ok:
                ok_n += 1
            else:
                fail_n += 1
                if is_rl:
                    rl_n += 1
                    print(f"[BingX LS API] Startup marginType paused on 100410 rate limit; remaining symbols will auto-configure on first trade.")
                    break
        return {"ok": ok_n, "skipped": skip_n, "failed": fail_n, "rate_limited": rl_n}

    async def ensure_leverage(self, symbol: str, leverage: int = cfg.LEVERAGE) -> bool:
        """Enforce CROSSED margin first (fail-closed) and configure target leverage.

        Returns True iff CROSSED margin is confirmed (or AIR mode); False blocks OPEN orders.
        """
        su = symbol.upper()
        if self.is_air:
            return True
        margin_ok, _is_rl = await self.ensure_margin_type(su, margin_type="CROSSED", pace_sec=1.0)
        if not margin_ok:
            print(f"[BingX LS API] BLOCKING OPEN on {su}: CROSSED marginType unconfirmed!")
            return False
        if su in self._leverage_configured:
            return True
        all_ok = True
        for side in ("LONG", "SHORT"):
            res = await self._request(
                "POST",
                "/openApi/swap/v2/trade/leverage",
                params={"symbol": su, "side": side, "leverage": int(leverage)},
                signed=True,
            )
            if res.get("code") != 0:
                all_ok = False
            await asyncio.sleep(0.5)
        if all_ok:
            self._leverage_configured.add(su)
        return True

    async def get_account_balance(self) -> Optional[Dict[str, float]]:
        """Return {'equity': float, 'available_margin': float} from execution account (None in AIR or on error)."""
        if self.is_air:
            return None
        res = await self._request("GET", "/openApi/swap/v2/user/balance", signed=True)
        if res.get("code") != 0:
            print(f"[BingX LS API] get_account_balance error: {res.get('msg')}")
            return None
        bal = (res.get("data") or {}).get("balance") or {}
        if not isinstance(bal, dict):
            return None
        try:
            equity = float(bal.get("equity") or bal.get("balance") or 0.0)
            avail = float(bal.get("availableMargin") or 0.0)
        except (TypeError, ValueError):
            return None
        if equity <= 0.0:
            return None
        return {"equity": equity, "available_margin": avail}

    async def get_income_history(
        self,
        start_ms: int,
        end_ms: Optional[int] = None,
        limit: int = 1000,
        max_pages: int = 10,
    ) -> Optional[List[Dict[str, Any]]]:
        """Read-only paginated fetch of /openApi/swap/v2/user/income (returns None on API error, [] in AIR)."""
        if self.is_air:
            return []
        cur_start = max(0, int(start_ms))
        eff_end = int(end_ms) if end_ms is not None else int(time.time() * 1000)
        if eff_end <= cur_start:
            return []
        eff_limit = max(1, min(int(limit), 1000))
        out: List[Dict[str, Any]] = []
        seen: set[tuple] = set()
        for page in range(max(1, int(max_pages))):
            res = await self._request(
                "GET",
                "/openApi/swap/v2/user/income",
                params={"startTime": cur_start, "endTime": eff_end, "limit": eff_limit},
                signed=True,
                timeout=15,
            )
            if res.get("code") != 0:
                print(f"[BingX LS API] get_income_history error: {res.get('msg')}")
                return None if page == 0 else out
            rows = res.get("data") or []
            if not isinstance(rows, list) or not rows:
                break
            added = 0
            max_t = cur_start
            for r in rows:
                if not isinstance(r, dict):
                    continue
                key = (r.get("tranId"), r.get("time"), r.get("symbol"), r.get("incomeType"), r.get("income"))
                if key not in seen:
                    seen.add(key)
                    out.append(r)
                    added += 1
                t_val = int(r.get("time") or 0)
                if t_val > max_t:
                    max_t = t_val
            if len(rows) < eff_limit or added == 0 or max_t <= cur_start:
                break
            cur_start = max_t + 1
            await asyncio.sleep(0.15)
        return out

    async def get_all_positions_by_leg(self) -> Optional[Dict[Tuple[str, str], Dict[str, Any]]]:
        """Return {(SYMBOL, SIDE): {symbol, side, qty, entry_price (avgPrice), unrealized_pnl}} or None on error."""
        if self.is_air:
            return {}
        res = await self._request("GET", "/openApi/swap/v2/user/positions", signed=True)
        if res.get("code") != 0:
            print(f"[BingX LS API] get_all_positions error: {res.get('msg')}")
            return None
        raw_data = res.get("data")
        if not isinstance(raw_data, list):
            return None
        out: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for p in raw_data:
            amt = float(p.get("positionAmt", 0.0) or 0.0)
            if abs(amt) <= 0.0:
                continue
            sym = str(p.get("symbol", "")).upper()
            pside = str(p.get("positionSide", "")).upper()
            side = pside if pside in ("LONG", "SHORT") else ("LONG" if amt > 0 else "SHORT")
            avg_px = float(p.get("avgPrice") or p.get("entryPrice") or 0.0)
            mark_px = float(p.get("markPrice") or 0.0)
            upnl = float(p.get("unrealizedProfit", 0.0) or 0.0)
            liq_px = float(p.get("liquidationPrice") or 0.0)
            iso_val = p.get("isolated")
            isolated = bool(iso_val) if iso_val is not None else None
            if isolated is False and sym not in self._margin_configured:
                self._margin_configured.add(sym)
                self._save_crossed_cache()
            elif isolated is True and sym in self._margin_configured:
                self._margin_configured.discard(sym)
                self._save_crossed_cache()
            out[(sym, side)] = {
                "symbol": sym,
                "side": side,
                "qty": abs(amt),
                "entry_price": avg_px,
                "mark_price": mark_px,
                "unrealized_pnl": upnl,
                "liquidation_price": liq_px,
                "isolated": isolated,
            }
        return out

    async def get_all_positions(self) -> Optional[Dict[str, Dict[str, Any]]]:
        """Return {SYMBOL: {side, qty, entry_price (avgPrice), unrealized_pnl}} or None on error."""
        by_leg = await self.get_all_positions_by_leg()
        if by_leg is None:
            return None
        return {sym: info for (sym, _side), info in by_leg.items()}

    async def cancel_all_orders(self, symbol: str) -> bool:
        if self.is_air:
            return True
        res = await self._request(
            "DELETE",
            "/openApi/swap/v2/trade/allOpenOrders",
            params={"symbol": symbol.upper()},
            signed=True,
        )
        return res.get("code") == 0

    async def get_order_status(self, symbol: str, order_id: str) -> Dict[str, Any]:
        if self.is_air:
            return {"status": "FILLED"}
        res = await self._request(
            "GET",
            "/openApi/swap/v2/trade/order",
            params={"symbol": symbol.upper(), "orderId": str(order_id)},
            signed=True,
        )
        if res.get("code") == 0:
            od = (res.get("data") or {}).get("order") or res.get("data") or {}
            return {
                "status": str(od.get("status", "")).upper(),
                "avg_price": float(od.get("avgPrice") or od.get("price") or 0.0),
                "executed_qty": float(od.get("executedQty") or 0.0),
            }
        return {"status": "UNKNOWN"}

    async def _resolve_market_fill(
        self,
        symbol: str,
        order_dict: Dict[str, Any],
        fallback_price: float,
        fallback_qty: float,
    ) -> Tuple[float, float]:
        """Resolve real MARKET fill avgPrice & executedQty; re-query order status if avgPrice <= 0."""
        avg_px = float(order_dict.get("avgPrice") or 0.0)
        exec_qty = float(order_dict.get("executedQty") or 0.0)
        oid = str(order_dict.get("orderId") or "").strip()
        if avg_px <= 0.0 and oid and (not self.is_air):
            for _ in range(2):
                st = await self.get_order_status(symbol, oid)
                q_px = float(st.get("avg_price") or 0.0)
                q_qty = float(st.get("executed_qty") or 0.0)
                if q_px > 0.0:
                    avg_px = q_px
                    if q_qty > 0.0:
                        exec_qty = q_qty
                    break
                await asyncio.sleep(0.25)
        return (avg_px if avg_px > 0.0 else float(fallback_price)), (exec_qty if exec_qty > 0.0 else float(fallback_qty))

    async def place_entry_order(
        self,
        symbol: str,
        position_side: str,
        qty: float,
        ref_price: float,
        market_fallback: bool = True,
        client_order_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Place PostOnly Maker entry (3-tick backoff) with optional Market fallback to preserve neutrality."""
        su = symbol.upper()
        pside = position_side.upper()
        order_side = "BUY" if pside == "LONG" else "SELL"
        spec = self.get_spec(su)
        p_prec = int(spec.get("price_precision", 4))
        q_prec = int(spec.get("qty_precision", 2))
        q_val = quantize_decimal(qty, q_prec)
        if q_val <= 0.0:
            return {"ok": False, "msg": "QTY_ZERO"}

        if self.is_air:
            return {"ok": True, "fill_price": float(ref_price), "qty": q_val, "order_type": "AIR_MAKER", "slippage_bps": 0.0}

        if (await self.ensure_leverage(su)) is False:
            return {"ok": False, "msg": "MARGIN_TYPE_CROSSED_UNCONFIRMED"}
        await self.cancel_all_orders(su)
        tick = float(spec.get("tick_size") or (10.0 ** (-p_prec)))

        # Capture pre-order leg quantity for double-fill guard before market fallback
        pre_qty: Optional[float] = None
        pre_legs = await self.get_all_positions_by_leg()
        if pre_legs is not None:
            pre_info = pre_legs.get((su, pside))
            pre_qty = float(pre_info.get("qty", 0.0)) if pre_info else 0.0

        placed_oid = ""
        mid_px = float(ref_price)
        for attempt in range(cfg.POSTONLY_MAX_RETRIES):
            bid, ask = await self.fetch_book_ticker_async(su)
            if attempt == 0 and bid and ask and bid > 0.0 and ask > 0.0:
                mid_px = 0.5 * (bid + ask)
            base_px = (bid if pside == "LONG" else ask) or float(ref_price)
            if ref_price > 0.0 and abs(base_px - ref_price) / ref_price > 0.01:
                base_px = float(ref_price)
            px = base_px - attempt * tick if pside == "LONG" else base_px + attempt * tick
            px = quantize_price_to_tick(max(tick, px), tick, p_prec)

            lim_params: Dict[str, Any] = {
                "symbol": su,
                "side": order_side,
                "positionSide": pside,
                "type": "LIMIT",
                "timeInForce": "PostOnly",
                "price": px,
                "quantity": q_val,
            }
            if client_order_id:
                lim_params["clientOrderId"] = f"{str(client_order_id)[:33]}-L{attempt}"
            res = await self._request(
                "POST",
                "/openApi/swap/v2/trade/order",
                params=lim_params,
                signed=True,
            )
            if res.get("code") == 0:
                od = (res.get("data") or {}).get("order") or res.get("data") or {}
                oid = str(od.get("orderId", ""))
                st = str(od.get("status", "")).upper()
                if st == "FILLED":
                    fpx = float(od.get("avgPrice") or od.get("price") or ref_price)
                    fqty = float(od.get("executedQty") or q_val)
                    return {
                        "ok": True,
                        "fill_price": fpx,
                        "qty": fqty,
                        "order_type": "MAKER",
                        "slippage_bps": _calc_slippage_bps(fpx, mid_px, order_side),
                    }
                if oid and st not in ("CANCELLED", "CANCELED", "REJECTED"):
                    placed_oid = oid
                    break
            await asyncio.sleep(0.3)

        exec_qty = 0.0
        exec_avg = 0.0
        final_status = "NONE"
        if placed_oid:
            deadline = time.time() + float(cfg.POSTONLY_WAIT_SECONDS)
            while time.time() < deadline:
                st_info = await self.get_order_status(su, placed_oid)
                st_str = st_info.get("status", "")
                final_status = st_str
                if st_str == "FILLED":
                    fpx = float(st_info.get("avg_price") or ref_price)
                    fqty = float(st_info.get("executed_qty") or q_val)
                    return {
                        "ok": True,
                        "fill_price": fpx,
                        "qty": fqty,
                        "order_type": "MAKER",
                        "slippage_bps": _calc_slippage_bps(fpx, mid_px, order_side),
                    }
                if st_str in ("CANCELLED", "CANCELED", "REJECTED"):
                    exec_qty = float(st_info.get("executed_qty") or 0.0)
                    exec_avg = float(st_info.get("avg_price") or ref_price)
                    break
                await asyncio.sleep(1.5)
            else:
                await self.cancel_all_orders(su)
                st_final = {"status": "UNKNOWN"}
                for _ in range(3):
                    st_final = await self.get_order_status(su, placed_oid)
                    final_status = str(st_final.get("status", "UNKNOWN")).upper()
                    if final_status != "UNKNOWN":
                        break
                    await asyncio.sleep(0.5)
                exec_qty = float(st_final.get("executed_qty") or 0.0)
                exec_avg = float(st_final.get("avg_price") or ref_price)

        # Invariant guard: verify actual exchange position delta before any market fallback
        # to eliminate duplicate fills even if get_order_status lagged or returned UNKNOWN.
        pos_verified = False
        if placed_oid:
            post_legs = await self.get_all_positions_by_leg()
            if post_legs is not None and pre_qty is not None:
                pos_verified = True
                post_info = post_legs.get((su, pside))
                post_qty = float(post_info.get("qty", 0.0)) if post_info else 0.0
                pos_added = max(0.0, post_qty - pre_qty)
                if pos_added > exec_qty:
                    exec_qty = quantize_decimal(pos_added, q_prec)
                    if post_info and float(post_info.get("entry_price") or 0.0) > 0.0:
                        exec_avg = float(post_info["entry_price"])

        tol = 0.5 * (10.0 ** (-q_prec))
        if exec_qty > 0.0 and exec_qty >= (q_val - tol):
            fpx = exec_avg or float(ref_price)
            return {
                "ok": True,
                "fill_price": fpx,
                "qty": exec_qty,
                "order_type": "MAKER",
                "slippage_bps": _calc_slippage_bps(fpx, mid_px, order_side),
            }

        # Fail closed (never double-order) when both order status and exchange position are unknown
        if placed_oid and final_status == "UNKNOWN" and not pos_verified:
            return {"ok": False, "msg": "ORDER_STATUS_AND_POS_UNKNOWN"}

        rem_qty = quantize_decimal(max(0.0, q_val - exec_qty), q_prec)
        min_usdt = float(spec.get("min_usdt", 5.0))
        min_qty = float(spec.get("min_qty", 0.0))
        eff_exec_px = exec_avg or float(ref_price)
        if exec_qty > 0.0 and (
            rem_qty <= 0.0
            or (min_qty > 0.0 and rem_qty < min_qty)
            or (eff_exec_px > 0.0 and (rem_qty * eff_exec_px) < min_usdt)
        ):
            return {
                "ok": True,
                "fill_price": eff_exec_px,
                "qty": exec_qty,
                "order_type": "MAKER_PARTIAL",
                "slippage_bps": _calc_slippage_bps(eff_exec_px, mid_px, order_side),
            }

        if not market_fallback:
            if exec_qty > 0.0:
                return {
                    "ok": True,
                    "fill_price": eff_exec_px,
                    "qty": exec_qty,
                    "order_type": "MAKER_PARTIAL",
                    "slippage_bps": _calc_slippage_bps(eff_exec_px, mid_px, order_side),
                    "partial_fallback_failed": True,
                }
            return {"ok": False, "msg": "POSTONLY_UNFILLED"}

        fallback_qty = rem_qty if exec_qty > 0.0 else q_val
        mkt_params: Dict[str, Any] = {
            "symbol": su,
            "side": order_side,
            "positionSide": pside,
            "type": "MARKET",
            "quantity": fallback_qty,
        }
        if client_order_id:
            mkt_params["clientOrderId"] = str(client_order_id)[:36]
        res_m = await self._request(
            "POST",
            "/openApi/swap/v2/trade/order",
            params=mkt_params,
            signed=True,
        )
        if res_m.get("code") == 0:
            od = (res_m.get("data") or {}).get("order") or res_m.get("data") or {}
            m_px, m_qty = await self._resolve_market_fill(su, od, float(ref_price), float(fallback_qty))
            if exec_qty > 0.0:
                total_qty = quantize_decimal(exec_qty + m_qty, q_prec)
                comb_px = ((eff_exec_px * exec_qty) + (m_px * m_qty)) / (exec_qty + m_qty)
                return {
                    "ok": True,
                    "fill_price": comb_px,
                    "qty": total_qty,
                    "order_type": "PARTIAL_PLUS_MARKET",
                    "slippage_bps": _calc_slippage_bps(comb_px, mid_px, order_side),
                }
            return {
                "ok": True,
                "fill_price": m_px,
                "qty": m_qty,
                "order_type": "MARKET_FALLBACK",
                "slippage_bps": _calc_slippage_bps(m_px, mid_px, order_side),
            }
        if exec_qty > 0.0:
            return {
                "ok": True,
                "fill_price": eff_exec_px,
                "qty": exec_qty,
                "order_type": "MAKER_PARTIAL",
                "slippage_bps": _calc_slippage_bps(eff_exec_px, mid_px, order_side),
                "partial_fallback_failed": True,
            }
        return {"ok": False, "msg": str(res_m.get("msg", "MARKET_ORDER_FAILED"))}

    async def wait_for_normal_spread(
        self,
        symbol: str,
        ref_price: float = 0.0,
        max_wait_seconds: Optional[float] = None,
        poll_seconds: Optional[float] = None,
        max_spread_pct: Optional[float] = None,
    ) -> Tuple[float, float, bool]:
        """Wait briefly if production bookTicker spread exceeds abnormal threshold before MARKET execution.

        Returns (mid_price, spread_pct, is_normal). Normal spreads (>99% of cases) return immediately with 0 wait.
        """
        su = symbol.upper()
        if self.is_air:
            return float(ref_price), 0.0, True

        eff_max_wait = max(0.0, float(getattr(cfg, "MARKET_SPREAD_WAIT_MAX_SECONDS", 60.0) if max_wait_seconds is None else max_wait_seconds))
        eff_poll = max(0.05, float(getattr(cfg, "MARKET_SPREAD_POLL_SECONDS", 3.0) if poll_seconds is None else poll_seconds))
        eff_thresh = max(0.0001, float(getattr(cfg, "MARKET_SPREAD_GUARD_PCT", 0.005) if max_spread_pct is None else max_spread_pct))

        deadline = time.time() + eff_max_wait
        last_mid = float(ref_price)
        last_spread = 0.0
        waited = False
        while True:
            bid, ask = await self.fetch_book_ticker_async(su)
            if bid and ask and bid > 0.0 and ask >= bid:
                mid = 0.5 * (bid + ask)
                sp_pct = (ask - bid) / mid if mid > 0.0 else 0.0
                last_mid = float(mid)
                last_spread = float(sp_pct)
                if sp_pct <= eff_thresh:
                    if waited:
                        print(f"[BingX LS API] {su} spread normalized ({sp_pct*100:.2f}% <= {eff_thresh*100:.2f}%), proceeding with MARKET")
                    return last_mid, last_spread, True
                if not waited:
                    print(f"[BingX LS API] {su} abnormal spread {sp_pct*100:.2f}% > {eff_thresh*100:.2f}%; waiting up to {eff_max_wait:.0f}s before MARKET")
                    waited = True
            else:
                # Book ticker unavailable -> do not stall execution
                return last_mid, last_spread, True

            rem = deadline - time.time()
            if rem <= 0.0:
                print(f"[BingX LS API] {su} spread guard timeout ({last_spread*100:.2f}%); executing MARKET now")
                return last_mid, last_spread, False
            await asyncio.sleep(min(eff_poll, rem))

    async def place_market_order_guarded(
        self,
        symbol: str,
        position_side: str,
        action: str,
        qty: float,
        ref_price: float,
        client_order_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Execute OPEN or CLOSE directly at MARKET.

        - Normal spread (<= MARKET_SPREAD_GUARD_PCT, >99% of cases): 0s wait, immediate MARKET
          (with exchange qty cap on CLOSE and avgPrice==0 re-query).
        - Abnormal spread (> MARKET_SPREAD_GUARD_PCT): place best-quote PostOnly limit while waiting
          for spread normalization (up to MARKET_SPREAD_WAIT_MAX_SECONDS), checking real exchange
          position delta before any fallback MARKET order to prevent double fills.
        """
        su = symbol.upper()
        pside = position_side.upper()
        act = str(action or "OPEN").upper()
        order_side = ("BUY" if pside == "LONG" else "SELL") if act == "OPEN" else ("SELL" if pside == "LONG" else "BUY")
        spec = self.get_spec(su)
        q_prec = int(spec.get("qty_precision", 2))
        p_prec = int(spec.get("price_precision", 4))
        tick = float(spec.get("tick_size") or (10.0 ** (-p_prec)))
        tol = 0.5 * (10.0 ** (-q_prec))
        q_val = quantize_decimal(qty, q_prec)
        if q_val <= 0.0:
            return {
                "ok": (act == "CLOSE"),
                "fill_price": float(ref_price),
                "qty": 0.0,
                "order_type": "ALREADY_FLAT" if act == "CLOSE" else "QTY_ZERO",
                "slippage_bps": 0.0,
                "msg": "" if act == "CLOSE" else "QTY_ZERO",
            }

        if self.is_air:
            return {
                "ok": True,
                "fill_price": float(ref_price),
                "qty": q_val,
                "order_type": "AIR_CLOSE" if act == "CLOSE" else "AIR_MARKET",
                "slippage_bps": 0.0,
            }

        if act == "OPEN":
            if (await self.ensure_leverage(su)) is False:
                return {"ok": False, "msg": "MARGIN_TYPE_CROSSED_UNCONFIRMED"}
        await self.cancel_all_orders(su)

        eff_thresh = max(0.0001, float(getattr(cfg, "MARKET_SPREAD_GUARD_PCT", 0.005)))
        eff_max_wait = max(0.0, float(getattr(cfg, "MARKET_SPREAD_WAIT_MAX_SECONDS", 60.0)))
        eff_poll = max(0.05, float(getattr(cfg, "MARKET_SPREAD_POLL_SECONDS", 3.0)))
        use_guard_limit = bool(getattr(cfg, "MARKET_SPREAD_GUARD_USE_LIMIT", True))

        bid, ask = await self.fetch_book_ticker_async(su)
        mid_px = float(ref_price)
        sp_pct = 0.0
        is_abnormal = False
        if bid and ask and bid > 0.0 and ask >= bid:
            mid_px = 0.5 * (bid + ask)
            sp_pct = (ask - bid) / mid_px if mid_px > 0.0 else 0.0
            is_abnormal = sp_pct > eff_thresh

        filled_maker_qty = 0.0
        maker_px_sum = 0.0
        maker_qty_sum = 0.0
        rem_q = q_val
        initial_mid = mid_px if mid_px > 0.0 else float(ref_price)

        if is_abnormal and eff_max_wait > 0.0:
            pre_legs = await self.get_all_positions_by_leg() if use_guard_limit else None
            if use_guard_limit and pre_legs is not None:
                pre_info = pre_legs.get((su, pside))
                pre_qty = float(pre_info.get("qty", 0.0)) if pre_info else 0.0
                if act == "CLOSE":
                    q_val = quantize_decimal(min(q_val, pre_qty), q_prec)
                    rem_q = q_val
                    if q_val <= 0.0:
                        return {
                            "ok": True,
                            "fill_price": initial_mid,
                            "qty": 0.0,
                            "order_type": "ALREADY_FLAT",
                            "slippage_bps": 0.0,
                        }

                def _delta_q(legs_map: Dict[Tuple[str, str], Dict[str, Any]]) -> Tuple[float, float]:
                    info = legs_map.get((su, pside))
                    cq = float(info.get("qty", 0.0)) if info else 0.0
                    if act == "OPEN":
                        return max(0.0, cq - pre_qty), cq
                    return max(0.0, pre_qty - cq), cq

                best_px = float(bid if order_side == "BUY" else ask)
                print(
                    f"[BingX LS API] {su} abnormal spread {sp_pct*100:.2f}% > {eff_thresh*100:.2f}%; "
                    f"posting best PostOnly ({best_px}) for up to {eff_max_wait:.0f}s"
                )
                placed = await self._place_single_postonly_limit(su, order_side, pside, rem_q, best_px, spec)
                if placed.get("filled"):
                    fpx = float(placed.get("price") or best_px)
                    fqty = float(placed.get("exec_qty") or rem_q)
                    return {
                        "ok": True,
                        "fill_price": fpx,
                        "qty": quantize_decimal(fqty, q_prec),
                        "order_type": "SPREAD_GUARD_MAKER_CLOSE" if act == "CLOSE" else "SPREAD_GUARD_MAKER",
                        "slippage_bps": _calc_slippage_bps(fpx, initial_mid, order_side),
                        "spread_pct": round(sp_pct, 6),
                    }

                order_id = str(placed.get("order_id", ""))
                placed_px = float(placed.get("price") or best_px)
                prev_checked_filled = 0.0
                deadline = time.time() + eff_max_wait

                while time.time() < deadline:
                    rem_time = deadline - time.time()
                    if rem_time <= 0.0:
                        break
                    await asyncio.sleep(min(eff_poll, rem_time))

                    cur_legs = await self.get_all_positions_by_leg()
                    if cur_legs is not None:
                        fq, cq = _delta_q(cur_legs)
                        inc = max(0.0, fq - prev_checked_filled)
                        if inc > 0.0 and placed_px > 0.0:
                            maker_px_sum += inc * placed_px
                            maker_qty_sum += inc
                            prev_checked_filled = fq
                        filled_maker_qty = max(filled_maker_qty, fq)
                        if filled_maker_qty >= (q_val - tol) or (act == "CLOSE" and cq <= tol):
                            await self.cancel_all_orders(su)
                            avg_mk = (maker_px_sum / maker_qty_sum) if maker_qty_sum > 0.0 else placed_px
                            if order_id:
                                od_st = await self.get_order_status(su, order_id)
                                if float(od_st.get("avg_price") or 0.0) > 0.0:
                                    avg_mk = float(od_st["avg_price"])
                            print(f"[BingX LS API] {su} filled via spread-guard PostOnly @ {avg_mk}")
                            return {
                                "ok": True,
                                "fill_price": avg_mk,
                                "qty": quantize_decimal(min(filled_maker_qty, q_val) if act == "CLOSE" else filled_maker_qty, q_prec),
                                "order_type": "SPREAD_GUARD_MAKER_CLOSE" if act == "CLOSE" else "SPREAD_GUARD_MAKER",
                                "slippage_bps": _calc_slippage_bps(avg_mk, initial_mid, order_side),
                                "spread_pct": round(sp_pct, 6),
                            }

                    nb, na = await self.fetch_book_ticker_async(su)
                    if nb and na and nb > 0.0 and na >= nb:
                        mid_px = 0.5 * (nb + na)
                        sp_pct = (na - nb) / mid_px if mid_px > 0.0 else 0.0
                        if sp_pct <= eff_thresh:
                            print(f"[BingX LS API] {su} spread normalized ({sp_pct*100:.2f}%); switching remaining to MARKET")
                            break
                        new_best = float(nb if order_side == "BUY" else na)
                        if (not order_id) or abs(new_best - placed_px) >= (tick * 0.5):
                            if order_id:
                                await self.cancel_all_orders(su)
                                fresh_legs = await self.get_all_positions_by_leg()
                                if fresh_legs is None:
                                    order_id = ""
                                    continue
                                fq, cq = _delta_q(fresh_legs)
                                inc = max(0.0, fq - prev_checked_filled)
                                if inc > 0.0 and placed_px > 0.0:
                                    maker_px_sum += inc * placed_px
                                    maker_qty_sum += inc
                                    prev_checked_filled = fq
                                filled_maker_qty = max(filled_maker_qty, fq)
                                rem_q = quantize_decimal(max(0.0, q_val - filled_maker_qty), q_prec)
                                if act == "CLOSE":
                                    rem_q = quantize_decimal(min(rem_q, cq), q_prec)
                                if filled_maker_qty >= (q_val - tol) or rem_q <= tol or (act == "CLOSE" and cq <= tol):
                                    avg_mk = (maker_px_sum / maker_qty_sum) if maker_qty_sum > 0.0 else placed_px
                                    return {
                                        "ok": True,
                                        "fill_price": avg_mk,
                                        "qty": quantize_decimal(filled_maker_qty, q_prec),
                                        "order_type": "SPREAD_GUARD_MAKER_CLOSE" if act == "CLOSE" else "SPREAD_GUARD_MAKER",
                                        "slippage_bps": _calc_slippage_bps(avg_mk, initial_mid, order_side),
                                        "spread_pct": round(sp_pct, 6),
                                    }
                            re_p = await self._place_single_postonly_limit(su, order_side, pside, rem_q, new_best, spec)
                            if re_p.get("filled"):
                                fpx = float(re_p.get("price") or new_best)
                                fqty = float(re_p.get("exec_qty") or rem_q)
                                maker_px_sum += fqty * fpx
                                maker_qty_sum += fqty
                                filled_maker_qty += fqty
                                avg_mk = (maker_px_sum / maker_qty_sum) if maker_qty_sum > 0.0 else fpx
                                return {
                                    "ok": True,
                                    "fill_price": avg_mk,
                                    "qty": quantize_decimal(filled_maker_qty, q_prec),
                                    "order_type": "SPREAD_GUARD_MAKER_CLOSE" if act == "CLOSE" else "SPREAD_GUARD_MAKER",
                                    "slippage_bps": _calc_slippage_bps(avg_mk, initial_mid, order_side),
                                    "spread_pct": round(sp_pct, 6),
                                }
                            order_id = str(re_p.get("order_id", ""))
                            placed_px = float(re_p.get("price") or new_best)

                # Cancel any resting spread-guard limit and verify exact exchange position delta before MARKET
                await self.cancel_all_orders(su)
                post_legs = await self.get_all_positions_by_leg()
                if post_legs is None:
                    return {"ok": False, "msg": "POST_SPREAD_GUARD_POS_UNKNOWN"}
                fq, cq = _delta_q(post_legs)
                inc = max(0.0, fq - prev_checked_filled)
                if inc > 0.0 and placed_px > 0.0:
                    maker_px_sum += inc * placed_px
                    maker_qty_sum += inc
                filled_maker_qty = max(filled_maker_qty, fq)
                rem_q = quantize_decimal(max(0.0, q_val - filled_maker_qty), q_prec)
                if act == "CLOSE":
                    rem_q = quantize_decimal(min(rem_q, cq), q_prec)
                if rem_q <= tol or (act == "CLOSE" and cq <= tol):
                    avg_mk = (maker_px_sum / maker_qty_sum) if maker_qty_sum > 0.0 else placed_px
                    return {
                        "ok": True,
                        "fill_price": avg_mk,
                        "qty": quantize_decimal(filled_maker_qty, q_prec),
                        "order_type": "SPREAD_GUARD_MAKER_CLOSE" if act == "CLOSE" else "SPREAD_GUARD_MAKER",
                        "slippage_bps": _calc_slippage_bps(avg_mk, initial_mid, order_side),
                        "spread_pct": round(sp_pct, 6),
                    }
                min_usdt = float(spec.get("min_usdt", 5.0))
                min_qty = float(spec.get("min_qty", 0.0))
                if act == "OPEN" and filled_maker_qty > 0.0 and (
                    (min_qty > 0.0 and rem_q < min_qty) or (rem_q * max(mid_px, ref_price) < min_usdt)
                ):
                    avg_mk = (maker_px_sum / maker_qty_sum) if maker_qty_sum > 0.0 else placed_px
                    return {
                        "ok": True,
                        "fill_price": avg_mk,
                        "qty": quantize_decimal(filled_maker_qty, q_prec),
                        "order_type": "SPREAD_GUARD_MAKER",
                        "slippage_bps": _calc_slippage_bps(avg_mk, initial_mid, order_side),
                        "spread_pct": round(sp_pct, 6),
                    }
            else:
                mid_px, sp_pct, _ = await self.wait_for_normal_spread(su, ref_price=float(ref_price))

        else:
            # Normal spread CLOSE: cap order quantity strictly to live exchange leg quantity
            if act == "CLOSE":
                live_legs = await self.get_all_positions_by_leg()
                if live_legs is not None:
                    live_info = live_legs.get((su, pside))
                    live_qty = float(live_info.get("qty", 0.0)) if live_info else 0.0
                    rem_q = quantize_decimal(min(rem_q, live_qty), q_prec)
                    if rem_q <= 0.0:
                        return {
                            "ok": True,
                            "fill_price": initial_mid,
                            "qty": 0.0,
                            "order_type": "ALREADY_FLAT",
                            "slippage_bps": 0.0,
                            "spread_pct": round(sp_pct, 6),
                        }

        ref_mid = mid_px if mid_px > 0.0 else float(ref_price)
        mkt_params: Dict[str, Any] = {
            "symbol": su,
            "side": order_side,
            "positionSide": pside,
            "type": "MARKET",
            "quantity": rem_q,
        }
        if client_order_id:
            mkt_params["clientOrderId"] = str(client_order_id)[:36]
        res = await self._request(
            "POST",
            "/openApi/swap/v2/trade/order",
            params=mkt_params,
            signed=True,
        )
        if res.get("code") == 0:
            od = (res.get("data") or {}).get("order") or res.get("data") or {}
            m_px, m_qty = await self._resolve_market_fill(su, od, float(ref_mid or ref_price), float(rem_q))
            if filled_maker_qty > 0.0:
                avg_mk = (maker_px_sum / maker_qty_sum) if maker_qty_sum > 0.0 else initial_mid
                tot_q = quantize_decimal(filled_maker_qty + m_qty, q_prec)
                comb_px = ((avg_mk * filled_maker_qty) + (m_px * m_qty)) / max(1e-12, filled_maker_qty + m_qty)
                return {
                    "ok": True,
                    "fill_price": comb_px,
                    "qty": tot_q,
                    "order_type": "PARTIAL_PLUS_MARKET",
                    "slippage_bps": _calc_slippage_bps(comb_px, initial_mid, order_side),
                    "spread_pct": round(sp_pct, 6),
                }
            return {
                "ok": True,
                "fill_price": m_px,
                "qty": quantize_decimal(m_qty if m_qty > 0.0 else rem_q, q_prec),
                "order_type": "MARKET_CLOSE" if act == "CLOSE" else "MARKET",
                "slippage_bps": _calc_slippage_bps(m_px, ref_mid, order_side),
                "spread_pct": round(sp_pct, 6),
            }
        return {"ok": False, "msg": str(res.get("msg", "MARKET_ORDER_FAILED"))}

    async def close_position_market(
        self,
        symbol: str,
        position_side: str,
        qty: float,
        ref_price: float,
        client_order_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Cancel open orders first (AGENTS.md rule), wait out abnormal spread if any, then close at MARKET."""
        return await self.place_market_order_guarded(
            symbol, position_side, "CLOSE", qty, ref_price, client_order_id=client_order_id,
        )

    def _safe_best_maker_price(
        self,
        symbol: str,
        order_side: str,
        fallback_px: float,
    ) -> Tuple[float, float]:
        """Fetch production best_bid (BUY) or best_ask (SELL) and mid price with spread sanity guard."""
        bid, ask = self.fetch_book_ticker(symbol)
        if bid and ask and bid > 0.0 and ask > 0.0 and bid <= ask:
            mid = 0.5 * (bid + ask)
            spread_pct = (ask - bid) / mid if mid > 0.0 else 1.0
            if spread_pct <= float(getattr(cfg, "POSTONLY_MAX_SPREAD_PCT", 0.02)):
                px = bid if order_side == "BUY" else ask
                return float(px), float(mid)
        return float(fallback_px), float(fallback_px)

    async def _safe_best_maker_price_async(
        self,
        symbol: str,
        order_side: str,
        fallback_px: float,
    ) -> Tuple[float, float]:
        """Async best maker quote using persistent aiohttp session (honors monkeypatched sync fetch_book_ticker)."""
        bid, ask = await self.fetch_book_ticker_async(symbol)
        if bid and ask and bid > 0.0 and ask > 0.0 and bid <= ask:
            mid = 0.5 * (bid + ask)
            spread_pct = (ask - bid) / mid if mid > 0.0 else 1.0
            if spread_pct <= float(getattr(cfg, "POSTONLY_MAX_SPREAD_PCT", 0.02)):
                px = bid if order_side == "BUY" else ask
                return float(px), float(mid)
        return float(fallback_px), float(fallback_px)

    async def _place_single_postonly_limit(
        self,
        symbol: str,
        order_side: str,
        position_side: str,
        qty: float,
        base_px: float,
        spec: Dict[str, float],
        client_order_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Submit a PostOnly LIMIT order with up to POSTONLY_MAX_RETRIES tick-backoff attempts."""
        p_prec = int(spec.get("price_precision", 4))
        q_prec = int(spec.get("qty_precision", 2))
        q_val = quantize_decimal(qty, q_prec)
        if q_val <= 0.0:
            return {"placed": False, "filled": False, "order_id": "", "price": 0.0, "msg": "QTY_ZERO"}
        tick = float(spec.get("tick_size") or (10.0 ** (-p_prec)))
        last_msg = "POSTONLY_REJECTED"
        for attempt in range(max(1, int(cfg.POSTONLY_MAX_RETRIES))):
            cur_base, _ = (
                await self._safe_best_maker_price_async(symbol, order_side, base_px)
                if attempt > 0
                else (base_px, base_px)
            )
            raw_px = (cur_base - attempt * tick) if order_side == "BUY" else (cur_base + attempt * tick)
            px = quantize_price_to_tick(max(tick, raw_px), tick, p_prec)
            lim_params: Dict[str, Any] = {
                "symbol": symbol,
                "side": order_side,
                "positionSide": position_side,
                "type": "LIMIT",
                "timeInForce": "PostOnly",
                "price": px,
                "quantity": q_val,
            }
            if client_order_id:
                lim_params["clientOrderId"] = f"{str(client_order_id)[:33]}-L{attempt}"
            res = await self._request(
                "POST",
                "/openApi/swap/v2/trade/order",
                params=lim_params,
                signed=True,
            )
            if res.get("code") == 0:
                od = (res.get("data") or {}).get("order") or res.get("data") or {}
                oid = str(od.get("orderId", ""))
                st = str(od.get("status", "")).upper()
                if st == "FILLED":
                    fpx = float(od.get("avgPrice") or od.get("price") or px)
                    fqty = float(od.get("executedQty") or q_val)
                    return {"placed": True, "filled": True, "order_id": oid, "price": fpx, "exec_qty": fqty}
                if oid and st not in ("CANCELLED", "CANCELED", "REJECTED"):
                    return {"placed": True, "filled": False, "order_id": oid, "price": px, "exec_qty": 0.0}
                last_msg = f"STATUS_{st}"
            else:
                last_msg = str(res.get("msg", f"CODE_{res.get('code')}"))
            await asyncio.sleep(0.25)
        return {"placed": False, "filled": False, "order_id": "", "price": 0.0, "msg": last_msg}

    async def execute_parallel_maker_batch(
        self,
        tasks: List[Dict[str, Any]],
        max_wait_seconds: Optional[float] = None,
        chase_interval_seconds: Optional[float] = None,
        poll_interval_seconds: Optional[float] = None,
        market_fallback: bool = True,
        heartbeat_cb: Optional[Callable[[], None]] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """Execute a batch of OPEN/CLOSE orders in parallel via PostOnly LIMIT with periodic top-of-book chase.

        Guarantees:
          - Position-delta truth (`get_all_positions_by_leg`) before every chase replace and market fallback (zero over-fill).
          - Fail-closed if exchange position snapshot is unavailable.
          - Skips cancel/replace when best_bid/best_ask is unchanged to preserve queue priority & avoid rate limits.
          - Periodic `heartbeat_cb()` keeps watchdog heartbeat and Bot #1 TOCTOU pending_symbols TTL fresh.
        """
        if not tasks:
            return {}

        eff_max_wait = float(cfg.POSTONLY_WAIT_SECONDS if max_wait_seconds is None else max_wait_seconds)
        eff_chase = max(0.05, float(cfg.POSTONLY_CHASE_INTERVAL_SECONDS if chase_interval_seconds is None else chase_interval_seconds))
        eff_poll = max(0.01, min(eff_chase, float(cfg.POSTONLY_POLL_SECONDS if poll_interval_seconds is None else poll_interval_seconds)))

        results: Dict[str, Dict[str, Any]] = {}
        if self.is_air:
            for t in tasks:
                su = str(t["symbol"]).upper()
                act = str(t.get("action", "OPEN")).upper()
                spec = self.get_spec(su)
                q_val = quantize_decimal(float(t.get("qty", 0.0)), int(spec.get("qty_precision", 2)))
                results[su] = {
                    "ok": q_val > 0.0,
                    "fill_price": float(t.get("ref_price", 0.0)),
                    "qty": q_val,
                    "order_type": "AIR_MAKER_CLOSE" if act == "CLOSE" else "AIR_MAKER",
                    "slippage_bps": 0.0,
                }
            return results

        pre_legs = await self.get_all_positions_by_leg()
        if pre_legs is None:
            for t in tasks:
                results[str(t["symbol"]).upper()] = {"ok": False, "msg": "PRE_POSITION_FETCH_FAILED"}
            return results

        active: Dict[str, Dict[str, Any]] = {}
        now_ts = time.time()
        for t in tasks:
            su = str(t["symbol"]).upper()
            pside = str(t["position_side"]).upper()
            act = str(t.get("action", "OPEN")).upper()
            order_side = ("BUY" if pside == "LONG" else "SELL") if act == "OPEN" else ("SELL" if pside == "LONG" else "BUY")
            spec = self.get_spec(su)
            q_prec = int(spec.get("qty_precision", 2))
            p_prec = int(spec.get("price_precision", 4))
            ref_px = float(t.get("ref_price", 0.0))
            pre_info = pre_legs.get((su, pside))
            pre_qty = float(pre_info.get("qty", 0.0)) if pre_info else 0.0
            req_qty = quantize_decimal(float(t.get("qty", 0.0)), q_prec)
            if act == "CLOSE":
                req_qty = quantize_decimal(min(req_qty, pre_qty), q_prec)
            if req_qty <= 0.0:
                results[su] = {
                    "ok": (act == "CLOSE"),
                    "fill_price": ref_px,
                    "qty": 0.0,
                    "order_type": "ALREADY_FLAT" if act == "CLOSE" else "QTY_ZERO",
                    "slippage_bps": 0.0,
                    "msg": "" if act == "CLOSE" else "QTY_ZERO",
                }
                continue

            if act == "OPEN":
                if (await self.ensure_leverage(su)) is False:
                    results[su] = {"ok": False, "msg": "MARGIN_TYPE_CROSSED_UNCONFIRMED"}
                    continue
            await self.cancel_all_orders(su)

            best_px, mid_px = await self._safe_best_maker_price_async(su, order_side, ref_px)
            cid = str(t.get("client_order_id") or "").strip() or None
            placed = await self._place_single_postonly_limit(su, order_side, pside, req_qty, best_px, spec, client_order_id=cid)
            if placed.get("filled"):
                fpx = float(placed.get("price") or best_px)
                fqty = float(placed.get("exec_qty") or req_qty)
                results[su] = {
                    "ok": True,
                    "fill_price": fpx,
                    "qty": fqty,
                    "order_type": "MAKER_CLOSE" if act == "CLOSE" else "MAKER",
                    "slippage_bps": _calc_slippage_bps(fpx, mid_px, order_side),
                }
            else:
                active[su] = {
                    "symbol": su,
                    "position_side": pside,
                    "action": act,
                    "order_side": order_side,
                    "spec": spec,
                    "q_prec": q_prec,
                    "p_prec": p_prec,
                    "tick": float(spec.get("tick_size") or (10.0 ** (-p_prec))),
                    "tol": 0.5 * (10.0 ** (-q_prec)),
                    "client_order_id": cid,
                    "ref_px": ref_px,
                    "mid_px": mid_px,
                    "pre_qty": pre_qty,
                    "target_qty": req_qty,
                    "order_id": str(placed.get("order_id", "")),
                    "placed_px": float(placed.get("price") or best_px),
                    "last_valid_px": best_px,
                    "last_chase_ts": now_ts,
                    "filled_qty": 0.0,
                    "weighted_px_sum": 0.0,
                    "weighted_qty_sum": 0.0,
                    "prev_checked_filled": 0.0,
                }
            await asyncio.sleep(0.25)

        def _delta_filled(st: Dict[str, Any], legs_map: Dict[Tuple[str, str], Dict[str, Any]]) -> Tuple[float, float]:
            info = legs_map.get((st["symbol"], st["position_side"]))
            cur_qty = float(info.get("qty", 0.0)) if info else 0.0
            if st["action"] == "OPEN":
                return max(0.0, cur_qty - st["pre_qty"]), cur_qty
            return max(0.0, st["pre_qty"] - cur_qty), cur_qty

        def _record_incremental_fill(st: Dict[str, Any], new_filled: float, est_px: float) -> None:
            inc = max(0.0, new_filled - st["prev_checked_filled"])
            if inc > 0.0 and est_px > 0.0:
                st["weighted_px_sum"] += inc * est_px
                st["weighted_qty_sum"] += inc
                st["prev_checked_filled"] = new_filled
            st["filled_qty"] = max(st["filled_qty"], new_filled)

        def _avg_maker_px(st: Dict[str, Any]) -> float:
            if st["weighted_qty_sum"] > 0.0:
                return st["weighted_px_sum"] / st["weighted_qty_sum"]
            return st["placed_px"] or st["last_valid_px"] or st["ref_px"]

        deadline = time.time() + max(0.0, eff_max_wait)
        last_hb_ts = time.time()
        while active and time.time() < deadline:
            sleep_s = min(eff_poll, max(0.01, deadline - time.time()))
            await asyncio.sleep(sleep_s)

            now_loop = time.time()
            if heartbeat_cb is not None and (now_loop - last_hb_ts) >= min(30.0, eff_chase):
                try:
                    heartbeat_cb()
                except Exception:
                    pass
                last_hb_ts = now_loop

            cur_legs = await self.get_all_positions_by_leg()
            if cur_legs is None:
                continue

            for su in list(active.keys()):
                st = active[su]
                filled_q, cur_q = _delta_filled(st, cur_legs)
                _record_incremental_fill(st, filled_q, st["placed_px"] or st["last_valid_px"])

                if filled_q >= (st["target_qty"] - st["tol"]) or (st["action"] == "CLOSE" and cur_q <= st["tol"]):
                    await self.cancel_all_orders(su)
                    fpx = _avg_maker_px(st)
                    if st["order_id"]:
                        od_st = await self.get_order_status(su, st["order_id"])
                        if float(od_st.get("avg_price") or 0.0) > 0.0:
                            fpx = float(od_st["avg_price"])
                    results[su] = {
                        "ok": True,
                        "fill_price": fpx,
                        "qty": quantize_decimal(min(filled_q, st["target_qty"]) if st["action"] == "CLOSE" else filled_q, st["q_prec"]),
                        "order_type": "MAKER_CLOSE" if st["action"] == "CLOSE" else "MAKER",
                        "slippage_bps": _calc_slippage_bps(fpx, st["mid_px"], st["order_side"]),
                    }
                    active.pop(su, None)
                    continue

                rem_q = quantize_decimal(max(0.0, st["target_qty"] - filled_q), st["q_prec"])
                min_usdt = float(st["spec"].get("min_usdt", 5.0))
                min_qty = float(st["spec"].get("min_qty", 0.0))
                if st["action"] == "OPEN" and filled_q > 0.0 and (
                    rem_q <= 0.0 or (min_qty > 0.0 and rem_q < min_qty) or (rem_q * st["last_valid_px"] < min_usdt)
                ):
                    await self.cancel_all_orders(su)
                    fpx = _avg_maker_px(st)
                    results[su] = {
                        "ok": True,
                        "fill_price": fpx,
                        "qty": quantize_decimal(filled_q, st["q_prec"]),
                        "order_type": "MAKER_PARTIAL",
                        "slippage_bps": _calc_slippage_bps(fpx, st["mid_px"], st["order_side"]),
                    }
                    active.pop(su, None)
                    continue

                if (now_loop - st["last_chase_ts"]) >= eff_chase and time.time() < deadline:
                    st["last_chase_ts"] = now_loop
                    new_best, _ = await self._safe_best_maker_price_async(su, st["order_side"], st["last_valid_px"])
                    st["last_valid_px"] = new_best
                    price_moved = abs(new_best - st["placed_px"]) >= (st["tick"] * 0.5)
                    if (not st["order_id"]) or price_moved:
                        if st["order_id"]:
                            await self.cancel_all_orders(su)
                            fresh_legs = await self.get_all_positions_by_leg()
                            if fresh_legs is None:
                                st["order_id"] = ""
                                continue
                            filled_q, cur_q = _delta_filled(st, fresh_legs)
                            _record_incremental_fill(st, filled_q, st["placed_px"] or new_best)
                            rem_q = quantize_decimal(max(0.0, st["target_qty"] - filled_q), st["q_prec"])
                            if filled_q >= (st["target_qty"] - st["tol"]) or (st["action"] == "CLOSE" and cur_q <= st["tol"]):
                                fpx = _avg_maker_px(st)
                                results[su] = {
                                    "ok": True,
                                    "fill_price": fpx,
                                    "qty": quantize_decimal(filled_q, st["q_prec"]),
                                    "order_type": "MAKER_CLOSE" if st["action"] == "CLOSE" else "MAKER",
                                    "slippage_bps": _calc_slippage_bps(fpx, st["mid_px"], st["order_side"]),
                                }
                                active.pop(su, None)
                                continue
                            if st["action"] == "CLOSE":
                                rem_q = quantize_decimal(min(rem_q, cur_q), st["q_prec"])
                        if rem_q > 0.0:
                            re_p = await self._place_single_postonly_limit(
                                su, st["order_side"], st["position_side"], rem_q, new_best, st["spec"],
                            )
                            if re_p.get("filled"):
                                _record_incremental_fill(st, st["filled_qty"] + float(re_p.get("exec_qty") or rem_q), float(re_p.get("price") or new_best))
                                fpx = _avg_maker_px(st)
                                results[su] = {
                                    "ok": True,
                                    "fill_price": fpx,
                                    "qty": quantize_decimal(st["filled_qty"], st["q_prec"]),
                                    "order_type": "MAKER_CLOSE" if st["action"] == "CLOSE" else "MAKER",
                                    "slippage_bps": _calc_slippage_bps(fpx, st["mid_px"], st["order_side"]),
                                }
                                active.pop(su, None)
                            else:
                                st["order_id"] = str(re_p.get("order_id", ""))
                                st["placed_px"] = float(re_p.get("price") or new_best)
                            await asyncio.sleep(0.25)

        if active:
            for su in list(active.keys()):
                await self.cancel_all_orders(su)
                await asyncio.sleep(0.15)

            final_legs = await self.get_all_positions_by_leg()
            for su, st in active.items():
                if final_legs is None:
                    results[su] = {"ok": False, "msg": "FINAL_POS_UNKNOWN_FAIL_CLOSED"}
                    continue
                filled_q, cur_q = _delta_filled(st, final_legs)
                _record_incremental_fill(st, filled_q, st["placed_px"] or st["last_valid_px"])
                rem_q = quantize_decimal(max(0.0, st["target_qty"] - filled_q), st["q_prec"])
                if st["action"] == "CLOSE":
                    rem_q = quantize_decimal(min(rem_q, cur_q), st["q_prec"])

                if rem_q <= st["tol"] or (st["action"] == "CLOSE" and cur_q <= st["tol"]):
                    fpx = _avg_maker_px(st)
                    results[su] = {
                        "ok": True,
                        "fill_price": fpx,
                        "qty": quantize_decimal(filled_q, st["q_prec"]),
                        "order_type": "MAKER_CLOSE" if st["action"] == "CLOSE" else "MAKER",
                        "slippage_bps": _calc_slippage_bps(fpx, st["mid_px"], st["order_side"]),
                    }
                    continue

                min_usdt = float(st["spec"].get("min_usdt", 5.0))
                min_qty = float(st["spec"].get("min_qty", 0.0))
                if st["action"] == "OPEN" and filled_q > 0.0 and (
                    (min_qty > 0.0 and rem_q < min_qty) or (rem_q * st["last_valid_px"] < min_usdt)
                ):
                    fpx = _avg_maker_px(st)
                    results[su] = {
                        "ok": True,
                        "fill_price": fpx,
                        "qty": quantize_decimal(filled_q, st["q_prec"]),
                        "order_type": "MAKER_PARTIAL",
                        "slippage_bps": _calc_slippage_bps(fpx, st["mid_px"], st["order_side"]),
                    }
                    continue

                if not market_fallback:
                    if filled_q > 0.0:
                        fpx = _avg_maker_px(st)
                        results[su] = {
                            "ok": True,
                            "fill_price": fpx,
                            "qty": quantize_decimal(filled_q, st["q_prec"]),
                            "order_type": "MAKER_PARTIAL",
                            "slippage_bps": _calc_slippage_bps(fpx, st["mid_px"], st["order_side"]),
                        }
                    else:
                        results[su] = {"ok": False, "msg": "POSTONLY_TIMEOUT_NO_FALLBACK"}
                    continue

                mkt_fb_params: Dict[str, Any] = {
                    "symbol": su,
                    "side": st["order_side"],
                    "positionSide": st["position_side"],
                    "type": "MARKET",
                    "quantity": rem_q,
                }
                if st.get("client_order_id"):
                    mkt_fb_params["clientOrderId"] = str(st["client_order_id"])[:36]
                res_m = await self._request(
                    "POST",
                    "/openApi/swap/v2/trade/order",
                    params=mkt_fb_params,
                    signed=True,
                )
                if res_m.get("code") == 0:
                    od = (res_m.get("data") or {}).get("order") or res_m.get("data") or {}
                    m_px, m_qty = await self._resolve_market_fill(
                        su, od, float(st["last_valid_px"] or st["ref_px"]), float(rem_q),
                    )
                    tot_q = quantize_decimal(filled_q + m_qty, st["q_prec"])
                    maker_px = _avg_maker_px(st)
                    comb_px = ((maker_px * filled_q) + (m_px * m_qty)) / max(filled_q + m_qty, 1e-12)
                    if st["action"] == "CLOSE":
                        otype = "PARTIAL_MAKER_CLOSE" if filled_q > 0.0 else "MARKET_CLOSE"
                    else:
                        otype = "PARTIAL_PLUS_MARKET" if filled_q > 0.0 else "MARKET_FALLBACK"
                    results[su] = {
                        "ok": True,
                        "fill_price": comb_px,
                        "qty": tot_q,
                        "order_type": otype,
                        "slippage_bps": _calc_slippage_bps(comb_px, st["mid_px"], st["order_side"]),
                    }
                elif filled_q > 0.0:
                    fpx = _avg_maker_px(st)
                    results[su] = {
                        "ok": True,
                        "fill_price": fpx,
                        "qty": quantize_decimal(filled_q, st["q_prec"]),
                        "order_type": "MAKER_PARTIAL",
                        "slippage_bps": _calc_slippage_bps(fpx, st["mid_px"], st["order_side"]),
                        "partial_fallback_failed": True,
                    }
                else:
                    results[su] = {"ok": False, "msg": str(res_m.get("msg", "MARKET_FALLBACK_FAILED"))}
                await asyncio.sleep(0.25)

        return results
