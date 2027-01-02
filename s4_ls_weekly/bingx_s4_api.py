# -*- coding: utf-8 -*-
"""Pure-Python BingX Futures REST API client for Bot #6 (s4_ls_weekly).

Features:
- Prod public market data SSoT (`open-api.bingx.com`) for 1h klines, settled FR, bookTicker, contracts
- Normalizes BingX funding rate intervals (8h / 4h / 1h) to exact 1h-equivalent FR
- Double physical safety lock (`ALLOW_LIVE_TRADING` & `BINGX_IS_LIVE` & `--live`)
- Fail-Closed CROSSED marginType gate with persistent cache (`INC-003`)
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

import s4_config as cfg
from config_loader import load_api_keys
from s4_strategy import quantize_qty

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


class BingXS4API:
    def __init__(
        self,
        mode: Optional[str] = None,
        is_air: Optional[bool] = None,
        data_dir: Optional[Path] = None,
    ) -> None:
        cli_mode = resolve_cli_mode() if mode is None else mode
        requested_mode = cli_mode or ("live" if cfg.BINGX_IS_LIVE else "demo")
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
        self._specs_map: Dict[str, Dict[str, float]] = {}
        self._specs_ts: float = 0.0
        self._crossed_confirmed: Set[str] = self._load_crossed_cache()

    def _load_crossed_cache(self) -> Set[str]:
        if not self.crossed_cache_path.exists():
            return set()
        try:
            data = json.loads(self.crossed_cache_path.read_text(encoding="utf-8"))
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

    def _private_request(self, method: str, endpoint: str, params: Optional[Dict[str, Any]] = None, timeout: float = 12.0, max_retries: int = 2) -> Dict[str, Any]:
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
                            retryable = int(payload.get("code", -1)) in TRANSIENT_BINGX_CODES
                        except Exception:
                            retryable = False
            except Exception as exc:
                last_res = {"code": -1, "msg": str(exc)}
                retryable = method_up == "GET"
            if retryable and (attempt + 1 < max_retries):
                time.sleep(0.8 * (2 ** attempt) + random.uniform(0.1, 0.3))
                continue
            return last_res
        return last_res

    # -------------------- Public Market Data --------------------

    def fetch_all_contract_specs(self, force: bool = False) -> Dict[str, Dict[str, float]]:
        now = time.time()
        if not force and self._specs_map and (now - self._specs_ts) < 600:
            return self._specs_map
        data = self._public_get_json("/openApi/swap/v2/quote/contracts", timeout=12.0)
        if data.get("code") == 0:
            out: Dict[str, Dict[str, float]] = {}
            for c in data.get("data") or []:
                sym = str(c.get("symbol", "")).upper()
                if not sym:
                    continue
                out[sym] = {
                    "qty_precision": float(c.get("quantityPrecision", 2)),
                    "price_precision": float(c.get("pricePrecision", 4)),
                    "min_qty": float(c.get("tradeMinQuantity", 0.01)),
                    "min_usdt": float(c.get("tradeMinUSDT", 5.0)),
                }
            if out:
                self._specs_map = out
                self._specs_ts = now
        return self._specs_map

    def fetch_book_ticker(self, symbol: str) -> Tuple[Optional[float], Optional[float], float]:
        data = self._public_get_json("/openApi/swap/v2/quote/bookTicker", params={"symbol": symbol}, timeout=6.0)
        if data.get("code") == 0:
            t = data.get("data") or {}
            if isinstance(t, dict) and "book_ticker" in t:
                t = t["book_ticker"]
            bid = float(t.get("bid_price") or t.get("bidPrice") or 0.0) or None
            ask = float(t.get("ask_price") or t.get("askPrice") or 0.0) or None
            spread_bps = ((ask - bid) / ((ask + bid) * 0.5) * 10_000.0) if (bid and ask and ask >= bid) else 9999.0
            return bid, ask, spread_bps
        return None, None, 9999.0

    def fetch_closed_1h_klines(self, symbol: str, limit: int = cfg.CANDLE_FETCH_1H_BARS) -> List[Dict[str, float]]:
        now_ms = int(time.time() * 1000)
        payload = self._public_get_json(
            "/openApi/swap/v3/quote/klines",
            params={"symbol": symbol, "interval": "1h", "limit": int(min(max(limit, 100), 1000))},
            timeout=12.0,
        )
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not rows:
            return []
        by_ts: Dict[int, Dict[str, float]] = {}
        for r in rows:
            t_open = int(r["time"])
            if t_open + 3_600_000 > now_ms:
                continue
            c = float(r["close"])
            v = float(r.get("volume", 0.0))
            by_ts[t_open] = {
                "t": t_open,
                "o": float(r["open"]),
                "h": float(r["high"]),
                "l": float(r["low"]),
                "c": c,
                "v": v,
                "qv": v * c,
            }
        return [by_ts[k] for k in sorted(by_ts.keys())]

    def fetch_1h_equiv_funding_rates(self, symbol: str, limit: int = 30) -> List[float]:
        """Fetch settled BingX funding rates and expand/normalize each settlement into 1h-equiv rates."""
        payload = self._public_get_json(
            "/openApi/swap/v2/quote/fundingRate",
            params={"symbol": symbol, "limit": int(limit)},
            timeout=8.0,
        )
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not rows or not isinstance(rows, list):
            return []
        parsed: List[Tuple[int, float]] = []
        for r in rows:
            try:
                ts = int(r.get("fundingTime") or 0)
                rate = float(r.get("fundingRate") or 0.0)
                if ts > 0:
                    parsed.append((ts, rate))
            except Exception:
                continue
        parsed.sort(key=lambda x: x[0])
        if not parsed:
            return []
        # Infer funding interval in hours (typically 8h or 4h or 1h)
        interval_h = 8
        if len(parsed) >= 2:
            diffs = [round((parsed[i][0] - parsed[i - 1][0]) / 3_600_000.0) for i in range(1, len(parsed))]
            valid_d = [int(d) for d in diffs if d in (1, 2, 4, 8)]
            if valid_d:
                interval_h = max(set(valid_d), key=valid_d.count)
        expanded: List[float] = []
        for _, rate in parsed:
            per_h = rate / float(interval_h)
            expanded.extend([per_h] * interval_h)
        return expanded[-48:]

    # -------------------- Fail-Closed Execution (for non-AIR modes) --------------------

    def ensure_crossed_and_leverage(self, symbol: str, leverage: int = cfg.EXCHANGE_LEVERAGE) -> Tuple[bool, str]:
        if self.is_air:
            return True, "air_ok"
        if not self.api_key:
            return False, "missing_api_key"
        sym_key = symbol.upper()
        if sym_key not in self._crossed_confirmed:
            res_m = self._private_request(
                "POST",
                "/openApi/swap/v2/trade/marginType",
                params={"symbol": symbol, "marginType": "CROSSED"},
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
                params={"symbol": symbol, "side": pos_side, "leverage": int(leverage)},
            )
            if res_l.get("code") != 0:
                return False, f"LEVERAGE_UNCONFIRMED({symbol},{pos_side}):{res_l}"
            time.sleep(0.4)
        return True, "ok"

    def market_open(self, symbol: str, side: str, notional_usdt: float, client_order_id: str) -> Tuple[bool, str, float, float]:
        ok_pre, msg_pre = self.ensure_crossed_and_leverage(symbol, cfg.EXCHANGE_LEVERAGE)
        if not ok_pre:
            return False, msg_pre, 0.0, 0.0
        bid, ask, _ = self.fetch_book_ticker(symbol)
        ref_px = float(ask if side == "LONG" else bid or 0.0)
        if ref_px <= 0.0:
            return False, f"no_book_ticker:{symbol}", 0.0, 0.0
        specs = self.fetch_all_contract_specs()
        spec = specs.get(symbol.upper(), {"qty_precision": 2.0, "min_qty": 0.01})
        qty = quantize_qty(notional_usdt / ref_px, int(spec["qty_precision"]))
        if qty < float(spec["min_qty"]):
            return False, f"qty_below_min({symbol},{qty})", 0.0, 0.0
        if self.is_air:
            return True, "air_open", ref_px, qty

        is_short = side.upper() == "SHORT"
        res = self._private_request(
            "POST",
            "/openApi/swap/v2/trade/order",
            params={
                "symbol": symbol,
                "side": "SELL" if is_short else "BUY",
                "positionSide": "SHORT" if is_short else "LONG",
                "type": "MARKET",
                "quantity": str(qty),
                "clientOrderId": client_order_id[:40],
            },
            max_retries=1,
        )
        if res.get("code") != 0:
            return False, str(res), 0.0, 0.0
        data = res.get("data") or {}
        ord_obj = data.get("order") if isinstance(data.get("order"), dict) else data
        avg_px = float(ord_obj.get("avgPrice") or ref_px)
        return True, str(ord_obj.get("orderId") or "opened"), avg_px, qty

    def market_close(self, symbol: str, side: str, qty: float) -> Tuple[bool, str, float]:
        bid, ask, _ = self.fetch_book_ticker(symbol)
        ref_px = float(bid if side == "LONG" else ask or 0.0)
        if self.is_air:
            return (ref_px > 0.0), "air_close", ref_px
        is_short = side.upper() == "SHORT"
        res = self._private_request(
            "POST",
            "/openApi/swap/v2/trade/order",
            params={
                "symbol": symbol,
                "side": "BUY" if is_short else "SELL",
                "positionSide": "SHORT" if is_short else "LONG",
                "type": "MARKET",
                "quantity": str(qty),
            },
            max_retries=1,
        )
        if res.get("code") != 0:
            return False, str(res), 0.0
        data = res.get("data") or {}
        ord_obj = data.get("order") if isinstance(data.get("order"), dict) else data
        avg_px = float(ord_obj.get("avgPrice") or ref_px)
        return True, str(ord_obj.get("orderId") or "closed"), avg_px
