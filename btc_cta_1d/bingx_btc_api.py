# -*- coding: utf-8 -*-
"""Pure-Python BingX Futures REST API client for Bot #5 (btc_cta_1d).

Features:
- Prod public market data SSoT (`open-api.bingx.com`) even in VST Demo mode
- Double physical safety lock (`ALLOW_LIVE_TRADING` & `BINGX_IS_LIVE` & `--live`)
- Fail-Closed CROSSED marginType & leverage gate with persistent cache (`INC-003`)
- Paginated closed 1h klines fetcher (`>= 1,600` bars, strictly causal)
- Hedge-mode MARKET entry, MARK_PRICE STOP_MARKET insurance SL, cancel-before-close
"""
from __future__ import annotations

import hashlib
import hmac
import json
import random
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import requests

import btc_config as cfg
from btc_strategy import quantize_price, quantize_qty
from config_loader import load_api_keys

TRANSIENT_BINGX_CODES: Set[int] = {100410, 109500, 100421, 100400, 80001}
TRANSIENT_HTTP_STATUSES: Set[int] = {429, 500, 502, 503, 504}


def sign_bingx(secret_key: str, query_str: str) -> str:
    return hmac.new(secret_key.encode("utf-8"), query_str.encode("utf-8"), hashlib.sha256).hexdigest()


def resolve_cli_mode(argv: Optional[Sequence[str]] = None) -> Optional[str]:
    args = list(sys.argv if argv is None else argv)
    if "--demo" in args:
        return "demo"
    if "--live" in args:
        return "live"
    return None


class BingXBTCCTAAPI:
    def __init__(
        self,
        symbol: str = cfg.SYMBOL,
        mode: Optional[str] = None,
        is_air: Optional[bool] = None,
        data_dir: Optional[Path] = None,
    ) -> None:
        self.symbol = symbol
        cli_mode = resolve_cli_mode() if mode is None else mode
        requested_mode = cli_mode or ("live" if cfg.BINGX_IS_LIVE else "demo")
        # Physical 3-way lock: ALLOW_LIVE_TRADING & BINGX_IS_LIVE & requested_mode == "live"
        self.mode = (
            "live"
            if (requested_mode == "live" and cfg.ALLOW_LIVE_TRADING and cfg.BINGX_IS_LIVE)
            else "demo"
        )
        self.is_air = cfg.BINGX_IS_AIR if is_air is None else bool(is_air)
        self.base_url = cfg.BINGX_LIVE_REST_URL if self.mode == "live" else cfg.BINGX_DEMO_REST_URL
        self.public_url = cfg.BINGX_PUBLIC_REST_URL
        self.data_dir = Path(data_dir) if data_dir is not None else cfg.DATA_DIR
        self.crossed_cache_path = self.data_dir / cfg.CROSSED_CACHE_TEMPLATE.format(mode=self.mode)

        creds = load_api_keys(mode=self.mode)
        self.api_key = creds.get("api_key", "")
        self.secret_key = creds.get("secret_key", "")
        self._http = requests.Session()
        self._spec_cache: Optional[Dict[str, float]] = None
        self._spec_cache_ts: float = 0.0
        self._crossed_confirmed: Set[str] = self._load_crossed_cache()

    def _load_crossed_cache(self) -> Set[str]:
        if not self.crossed_cache_path.exists():
            return set()
        try:
            data = json.loads(self.crossed_cache_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return {str(s).upper() for s in data}
            if isinstance(data, dict):
                return {str(s).upper() for s in (data.get("symbols") or [])}
        except Exception:
            pass
        return set()

    def _save_crossed_cache(self) -> None:
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            payload = {"mode": self.mode, "updated_at": time.time(), "symbols": sorted(self._crossed_confirmed)}
            self.crossed_cache_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _public_get_json(self, endpoint: str, params: Optional[Dict[str, Any]] = None, timeout: float = 10.0, max_retries: int = 3) -> Dict[str, Any]:
        url = f"{self.public_url}{endpoint}"
        last_err = "unknown"
        for attempt in range(max_retries):
            try:
                resp = self._http.get(url, params=params, timeout=timeout)
                if resp.status_code in TRANSIENT_HTTP_STATUSES:
                    last_err = f"HTTP {resp.status_code}"
                else:
                    data = resp.json()
                    if isinstance(data, dict) and data.get("code") == 0:
                        return data
                    last_err = str(data)
            except Exception as exc:
                last_err = str(exc)
            if attempt + 1 < max_retries:
                time.sleep(0.4 * (2 ** attempt) + random.uniform(0.05, 0.2))
        return {"code": -1, "msg": last_err}

    def _private_request(
        self,
        method: str,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: float = 12.0,
        max_retries: int = 2,
    ) -> Dict[str, Any]:
        if not self.api_key or not self.secret_key:
            return {"code": -1, "msg": "API credentials not configured"}
        method_up = method.upper()
        headers = {"X-BX-APIKEY": self.api_key}
        last_res: Dict[str, Any] = {"code": -1, "msg": "request failed"}
        for attempt in range(max_retries):
            q = dict(params or {})
            q["timestamp"] = int(time.time() * 1000)
            query_str = urllib.parse.urlencode(sorted(q.items()))
            sig = sign_bingx(self.secret_key, query_str)
            url = f"{self.base_url}{endpoint}?{query_str}&signature={sig}"
            retryable = False
            try:
                resp = self._http.request(method_up, url, headers=headers, timeout=timeout)
                if resp.status_code in TRANSIENT_HTTP_STATUSES:
                    last_res = {"code": -int(resp.status_code), "msg": f"HTTP {resp.status_code}"}
                    retryable = True
                else:
                    payload = resp.json()
                    if isinstance(payload, dict):
                        last_res = payload
                        if payload.get("code") == 0:
                            return payload
                        try:
                            code_int = int(payload.get("code", -1))
                        except Exception:
                            code_int = -1
                        retryable = code_int in TRANSIENT_BINGX_CODES
                    else:
                        last_res = {"code": -1, "msg": f"invalid response: {type(payload).__name__}"}
            except Exception as exc:
                last_res = {"code": -1, "msg": str(exc)}
                retryable = method_up == "GET"
            if retryable and (attempt + 1 < max_retries):
                time.sleep(0.8 * (2 ** attempt) + random.uniform(0.1, 0.3))
                continue
            return last_res
        return last_res

    # -------------------- Public Market Data (Production SSoT) --------------------

    def fetch_contract_spec(self, force: bool = False) -> Dict[str, float]:
        now = time.time()
        if not force and self._spec_cache and (now - self._spec_cache_ts) < 300:
            return self._spec_cache
        data = self._public_get_json("/openApi/swap/v2/quote/contracts", timeout=10.0)
        if data.get("code") == 0:
            for c in data.get("data") or []:
                if str(c.get("symbol", "")).upper() == self.symbol.upper():
                    self._spec_cache = {
                        "qty_precision": float(c.get("quantityPrecision", 4)),
                        "price_precision": float(c.get("pricePrecision", 1)),
                        "min_qty": float(c.get("tradeMinQuantity", 0.0001)),
                        "min_usdt": float(c.get("tradeMinUSDT", 5.0)),
                    }
                    self._spec_cache_ts = now
                    return self._spec_cache
        return self._spec_cache or {
            "qty_precision": 4.0,
            "price_precision": 1.0,
            "min_qty": 0.0001,
            "min_usdt": 5.0,
        }

    def fetch_book_ticker(self) -> Tuple[Optional[float], Optional[float], float]:
        data = self._public_get_json("/openApi/swap/v2/quote/bookTicker", params={"symbol": self.symbol}, timeout=6.0)
        if data.get("code") == 0:
            t = data.get("data") or {}
            if isinstance(t, dict) and "book_ticker" in t:
                t = t["book_ticker"]
            bid = float(t.get("bid_price") or t.get("bidPrice") or 0.0) or None
            ask = float(t.get("ask_price") or t.get("askPrice") or 0.0) or None
            spread_bps = ((ask - bid) / ((ask + bid) * 0.5) * 10_000.0) if (bid and ask and ask >= bid) else 9999.0
            return bid, ask, spread_bps
        return None, None, 9999.0

    def fetch_closed_1h_klines(self, n_bars: int = cfg.FETCH_1H_BARS) -> List[Dict[str, float]]:
        """Paginate BingX public 1h klines to return >= n_bars strictly closed bars."""
        now_ms = int(time.time() * 1000)
        by_ts: Dict[int, Dict[str, float]] = {}
        end_ms = now_ms
        max_pages = max(2, (int(n_bars) // 900) + 2)

        for _ in range(max_pages):
            params = {
                "symbol": self.symbol,
                "interval": "1h",
                "limit": 1000,
                "endTime": int(end_ms),
            }
            payload = self._public_get_json("/openApi/swap/v3/quote/klines", params=params, timeout=12.0)
            rows = payload.get("data") if isinstance(payload, dict) else None
            if not rows:
                break
            oldest_ts = None
            added = 0
            for r in rows:
                t_open = int(r["time"])
                if t_open + 3_600_000 > now_ms:
                    continue
                if t_open not in by_ts:
                    by_ts[t_open] = {
                        "t": t_open,
                        "o": float(r["open"]),
                        "h": float(r["high"]),
                        "l": float(r["low"]),
                        "c": float(r["close"]),
                        "v": float(r.get("volume", 0.0)),
                    }
                    added += 1
                if oldest_ts is None or t_open < oldest_ts:
                    oldest_ts = t_open
            if len(by_ts) >= int(n_bars) + 48 or oldest_ts is None or added == 0:
                break
            end_ms = oldest_ts - 1
            time.sleep(0.15)

        ordered = [by_ts[k] for k in sorted(by_ts.keys())]
        return ordered[-(int(n_bars) + 48) :] if len(ordered) > int(n_bars) + 48 else ordered

    # -------------------- Private Account & Execution (Fail-Closed) --------------------

    def get_account_equity_usdt(self) -> Optional[float]:
        if self.is_air or not self.api_key:
            return None
        res = self._private_request("GET", "/openApi/swap/v2/user/balance")
        if res.get("code") != 0:
            return None
        bal = (res.get("data") or {}).get("balance") or {}
        eq = float(bal.get("equity") or bal.get("balance") or 0.0)
        return eq if eq > 0.0 else None

    def get_position(self) -> Optional[Dict[str, Any]]:
        if self.is_air or not self.api_key:
            return None
        res = self._private_request("GET", "/openApi/swap/v2/user/positions", params={"symbol": self.symbol})
        if res.get("code") != 0:
            raise RuntimeError(f"BingX get_positions failed: {res}")
        for p in res.get("data") or []:
            if str(p.get("symbol", "")).upper() != self.symbol.upper():
                continue
            amt = float(p.get("positionAmt", 0.0) or 0.0)
            if abs(amt) <= 0.0:
                continue
            pside = str(p.get("positionSide", "")).upper()
            side = "SHORT" if (pside == "SHORT" or (pside == "BOTH" and amt < 0)) else "LONG"
            avg_px = float(p.get("avgPrice") or p.get("entryPrice") or 0.0)
            isolated = bool(p.get("isolated", False))
            if isolated:
                self._crossed_confirmed.discard(self.symbol.upper())
                self._save_crossed_cache()
            return {
                "symbol": self.symbol,
                "side": side,
                "qty": abs(amt),
                "avg_price": avg_px,
                "unrealized_pnl": float(p.get("unrealizedProfit", 0.0) or 0.0),
                "isolated": isolated,
            }
        return None

    def ensure_crossed_and_leverage(self, leverage: int = cfg.EXCHANGE_LEVERAGE) -> Tuple[bool, str]:
        """Fail-Closed CROSSED margin & leverage confirmation (INC-003 compliant)."""
        if self.is_air:
            return True, "air_ok"
        if not self.api_key:
            return False, "missing_api_key"

        sym_key = self.symbol.upper()
        if sym_key not in self._crossed_confirmed:
            res_m = self._private_request(
                "POST",
                "/openApi/swap/v2/trade/marginType",
                params={"symbol": self.symbol, "marginType": "CROSSED"},
            )
            msg_low = str(res_m.get("msg", "")).lower()
            ok_m = (res_m.get("code") == 0) or any(k in msg_low for k in ("no need", "already", "same", "unchanged"))
            if not ok_m:
                return False, f"MARGIN_TYPE_CROSSED_UNCONFIRMED:{res_m}"
            self._crossed_confirmed.add(sym_key)
            self._save_crossed_cache()
            time.sleep(1.0)

        for pos_side in ("LONG", "SHORT"):
            res_l = self._private_request(
                "POST",
                "/openApi/swap/v2/trade/leverage",
                params={"symbol": self.symbol, "side": pos_side, "leverage": int(leverage)},
            )
            if res_l.get("code") != 0:
                return False, f"LEVERAGE_UNCONFIRMED({pos_side}):{res_l}"
            time.sleep(0.5)
        return True, "ok"

    def cancel_all_orders(self) -> bool:
        if self.is_air or not self.api_key:
            return True
        res = self._private_request("DELETE", "/openApi/swap/v2/trade/allOpenOrders", params={"symbol": self.symbol})
        return res.get("code") == 0

    def cancel_order_by_id(self, order_id: Any) -> bool:
        if not order_id or self.is_air or not self.api_key:
            return True
        res = self._private_request(
            "DELETE",
            "/openApi/swap/v2/trade/order",
            params={"symbol": self.symbol, "orderId": str(order_id)},
        )
        if res.get("code") == 0:
            return True
        msg_low = str(res.get("msg", "")).lower()
        return any(k in msg_low for k in ("not exist", "closed", "filled", "canceled", "cancelled", "80014", "80016"))

    def place_market_entry(self, side: str, qty: float, client_order_id: str) -> Tuple[bool, str, float]:
        """Execute Fail-Closed MARKET entry in Hedge Mode."""
        ok_pre, reason_pre = self.ensure_crossed_and_leverage(cfg.EXCHANGE_LEVERAGE)
        if not ok_pre:
            return False, reason_pre, 0.0

        spec = self.fetch_contract_spec()
        q = quantize_qty(qty, int(spec["qty_precision"]))
        if q < float(spec["min_qty"]):
            return False, f"qty_below_min({q})", 0.0

        if self.is_air:
            bid, ask, _ = self.fetch_book_ticker()
            fill_px = float(ask if side == "LONG" else bid or 0.0)
            return (fill_px > 0.0), "air_filled", fill_px

        is_short = side.upper() == "SHORT"
        res = self._private_request(
            "POST",
            "/openApi/swap/v2/trade/order",
            params={
                "symbol": self.symbol,
                "side": "SELL" if is_short else "BUY",
                "positionSide": "SHORT" if is_short else "LONG",
                "type": "MARKET",
                "quantity": str(q),
                "clientOrderId": client_order_id[:40],
            },
            max_retries=1,
        )
        if res.get("code") != 0:
            return False, str(res), 0.0
        data = res.get("data") or {}
        ord_obj = data.get("order") if isinstance(data.get("order"), dict) else data
        avg_px = float(ord_obj.get("avgPrice") or 0.0)
        oid = str(ord_obj.get("orderId") or "filled")
        if avg_px <= 0.0:
            time.sleep(0.5)
            pos = self.get_position()
            if pos and pos.get("avg_price", 0.0) > 0.0:
                avg_px = float(pos["avg_price"])
        return True, oid, avg_px

    def place_stop_market(self, side: str, qty: float, stop_price: float, prev_order_id: Optional[str] = None) -> Optional[str]:
        if self.is_air:
            return "air_stop"
        spec = self.fetch_contract_spec()
        q = quantize_qty(qty, int(spec["qty_precision"]))
        spx = quantize_price(stop_price, int(spec["price_precision"]), side_bias="down" if side == "LONG" else "up")
        if q <= 0.0 or spx <= 0.0:
            return None
        if prev_order_id:
            self.cancel_order_by_id(prev_order_id)
        is_short = side.upper() == "SHORT"
        res = self._private_request(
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
            max_retries=2,
        )
        if res.get("code") == 0:
            data = res.get("data") or {}
            ord_obj = data.get("order") if isinstance(data.get("order"), dict) else data
            return str(ord_obj.get("orderId") or "stop_placed")
        print(f"[BingX BTC CTA API] STOP_MARKET failed (stop={spx}): {res}")
        return None

    def close_position_market(self, side: str, qty: float) -> Tuple[bool, str, float]:
        self.cancel_all_orders()
        if self.is_air:
            bid, ask, _ = self.fetch_book_ticker()
            fill_px = float(bid if side == "LONG" else ask or 0.0)
            return (fill_px > 0.0), "air_closed", fill_px
        spec = self.fetch_contract_spec()
        q = quantize_qty(qty, int(spec["qty_precision"]))
        if q <= 0.0:
            return False, "zero_qty", 0.0
        is_short = side.upper() == "SHORT"
        res = self._private_request(
            "POST",
            "/openApi/swap/v2/trade/order",
            params={
                "symbol": self.symbol,
                "side": "BUY" if is_short else "SELL",
                "positionSide": "SHORT" if is_short else "LONG",
                "type": "MARKET",
                "quantity": str(q),
            },
            max_retries=1,
        )
        if res.get("code") == 0:
            data = res.get("data") or {}
            ord_obj = data.get("order") if isinstance(data.get("order"), dict) else data
            avg_px = float(ord_obj.get("avgPrice") or 0.0)
            return True, str(ord_obj.get("orderId") or "closed"), avg_px
        return False, str(res), 0.0
