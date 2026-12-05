from __future__ import annotations
from bingx5_46_3logic import send_discord, backtester, PositionSizer, calc_add_pct, VPTrailingManager
from symbol_universe import is_external_bot_symbol, is_ls_basket_active_symbol
from decimal import Decimal, ROUND_HALF_UP
import time
import pandas as pd
import numpy as np
import pybotters
import asyncio
import math
import sys
import json
import requests
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import hashlib
import hmac
import urllib.parse

try:
    import aiohttp
    HAS_AIOHTTP = True
except ImportError:
    HAS_AIOHTTP = False

#====================〇 API 設定値〇====================
# ユーザー指示: 本番リアル口座への誤発注防止のため、本番トレードは完全安全ロック
ALLOW_LIVE_TRADING = False  # 本番口座(Live)への発注APIを物理的に完全遮断

bingx_mode = 'demo'  # 'live' または 'demo'
BINGX_TARGET_POSITION_VALUE_USDT = 15.0
LEVERAGE_FACTOR = 10.0
is_air = False  # デモモード時は実際のBingX VSTデモ取引所へ実発注連携（--air引数指定時のみモック）

# Helper to read values
def _to_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default

#====================〇アカウント情報ロード〇====================
bingx_config_path = Path(__file__).resolve().parent / "bingx_credentials.json"

try:
    with open(bingx_config_path, "r", encoding="utf-8") as fp:
        bingx_cfg = json.load(fp)
    apis_raw = bingx_cfg.get("apis", {})
    if "win32" in apis_raw or "default" in apis_raw or "linux" in apis_raw:
        apis_raw = apis_raw.get(sys.platform) or apis_raw.get("default") or {}
    default_key = bingx_cfg.get("api_key", "")
    default_secret = bingx_cfg.get("secret_key", "")
    main_key = apis_raw.get("bingx", {}).get("api_key") or default_key
    main_secret = apis_raw.get("bingx", {}).get("secret_key") or default_secret
    trade_key = apis_raw.get("bingx_trade", {}).get("api_key") or default_key
    trade_secret = apis_raw.get("bingx_trade", {}).get("secret_key") or default_secret
    demo_key = apis_raw.get("bingx_demo", {}).get("api_key") or main_key
    demo_secret = apis_raw.get("bingx_demo", {}).get("secret_key") or main_secret
    apis_bingx = {
        "bingx": {
            "api_key": main_key,
            "secret_key": main_secret
        },
        "bingx_trade": {
            "api_key": trade_key,
            "secret_key": trade_secret
        },
        "bingx_demo": {
            "api_key": demo_key,
            "secret_key": demo_secret
        }
    }
except Exception as e:
    apis_bingx = {
        "bingx": {"api_key": "", "secret_key": ""},
        "bingx_trade": {"api_key": "", "secret_key": ""},
        "bingx_demo": {"api_key": "", "secret_key": ""}
    }

apis = apis_bingx

# ポジションログの頻度制御（秒）。
POSITION_LOG_INTERVAL_SEC = 60 * 60
_last_position_log_ts = 0.0

RestAPI_url = {
    'bingx': 'https://open-api.bingx.com',
    'bingx_demo': 'https://open-api-vst.bingx.com',
}

discord = send_discord()

# Symbol Normalization Helpers
DEFAULT_PRODUCT_TYPE = "SWAP"

def normalize_product_type(product_type: str) -> str:
    return "SWAP"

def normalize_symbol(symbol: str) -> str:
    sym = str(symbol).strip().upper()
    if "_" in sym:
        sym = sym.replace("_", "-")
    if sym.endswith("-USDT"):
        return sym
    if sym.endswith("USDT") and "-" not in sym:
        return f"{sym[:-4]}-USDT"
    if sym.endswith("-USDC"):
        return sym
    if sym.endswith("USDC") and "-" not in sym:
        return f"{sym[:-4]}-USDC"
    if "-" not in sym:
        return f"{sym}-USDT"
    return sym

def split_symbol_and_product_type(symbol: str, product_type: str) -> tuple[str, str]:
    return normalize_symbol(symbol), "SWAP"

def build_contract_symbol(symbol: str, product_type: str) -> str:
    return normalize_symbol(symbol)

def quantize_quantity(quantity: float, step: float) -> float:
    if step <= 0:
        return quantity
    decimal_step = Decimal(str(step)).normalize()
    return float(Decimal(str(quantity)).quantize(decimal_step, rounding=ROUND_HALF_UP))

# ==================== BingX 署名・通信ヘルパー ====================
def sign_bingx(secret_key: str, query_str: str) -> str:
    return hmac.new(
        secret_key.encode('utf-8'),
        query_str.encode('utf-8'),
        hashlib.sha256
    ).hexdigest()

_bingx_contracts_cache: Dict[str, Any] = {}
_bingx_contracts_last_fetch: float = 0.0

def get_bingx_contracts(base_url: Optional[str] = None, mode: str = 'demo') -> List[Dict[str, Any]]:
    global _bingx_contracts_cache, _bingx_contracts_last_fetch
    now = time.time()
    if _bingx_contracts_cache and (now - _bingx_contracts_last_fetch < 300):
        return list(_bingx_contracts_cache.values())
    # PROJECT_RULES準拠: 契約仕様は常に本番取引所(open-api.bingx.com)を参照
    base_url = 'https://open-api.bingx.com'
    try:
        resp = requests.get(f"{base_url}/openApi/swap/v2/quote/contracts", timeout=10)
        if resp.status_code == 200:
            data = resp.json()
            if data.get("code") == 0:
                contracts = data.get("data", [])
                _bingx_contracts_cache = {c["symbol"].upper(): c for c in contracts if "symbol" in c}
                _bingx_contracts_last_fetch = now
                return contracts
    except Exception as e:
        print(f"Failed to fetch BingX contracts: {e}")
    return list(_bingx_contracts_cache.values())

def fetch_instrument_spec_bingx(symbol: str, mode: str = 'demo') -> Optional[Dict[str, float]]:
    clean_sym = normalize_symbol(symbol).upper()
    get_bingx_contracts(mode=mode)
    contract = _bingx_contracts_cache.get(clean_sym)
    if contract:
        qty_precision = float(contract.get("quantityPrecision", 2))
        price_precision = float(contract.get("pricePrecision", 2))
        trade_min_qty = float(contract.get("tradeMinQuantity", 10 ** (-qty_precision) if qty_precision > 0 else 1.0))
        max_leverage = float(contract.get("maxLongLeverage", LEVERAGE_FACTOR))
        return {
            "sz_decimals": qty_precision,
            "qty_step": 10 ** (-qty_precision) if qty_precision > 0 else 1.0,
            "min_qty": trade_min_qty,
            "max_qty": float("inf"),
            "min_notional": float(contract.get("minNotional", 5.0)),
            "max_leverage": max_leverage,
            "price_place": price_precision,
        }
    return {
        "sz_decimals": 2.0,
        "qty_step": 0.01,
        "min_qty": 0.01,
        "max_qty": float("inf"),
        "min_notional": 5.0,
        "max_leverage": LEVERAGE_FACTOR,
        "price_place": 2.0,
    }

def get_bingx_universe_symbols(mode: str = 'demo') -> Set[str]:
    contracts = get_bingx_contracts(mode=mode)
    return {c["symbol"].upper() for c in contracts if "symbol" in c}

def get_bingx_orderbook(symbol: str, base_url: Optional[str] = None, mode: str = 'demo') -> Tuple[Optional[float], Optional[float]]:
    try:
        # PROJECT_RULES準拠: 相場板情報 (bookTicker) はデモ口座であっても常に本番取引所 (https://open-api.bingx.com) を参照する
        # （BingX Web UI の取引板および約定判定が本番市場のリアル板に完全同期しているため）
        quote_url = 'https://open-api.bingx.com'
        clean_sym = normalize_symbol(symbol)
        resp = requests.get(f"{quote_url}/openApi/swap/v2/quote/bookTicker?symbol={clean_sym}", timeout=5)
        if resp.status_code == 200:
            data = resp.json()
            if data.get("code") == 0:
                ticker = data.get("data", {})
                if "book_ticker" in ticker:
                    ticker = ticker["book_ticker"]
                best_bid = float(ticker.get("bid_price") or ticker.get("bidPrice") or 0.0) or None
                best_ask = float(ticker.get("ask_price") or ticker.get("askPrice") or 0.0) or None
                return best_bid, best_ask
    except Exception as e:
        print(f"Failed to fetch orderbook for {symbol}: {e}")
    return None, None

async def _async_bingx_request(
    method: str,
    base_url: str,
    endpoint: str,
    api_key: str,
    secret_key: str,
    params: Optional[dict] = None,
    timeout: int = 10
) -> dict:
    # 取引安全ブロック:
    # 1. 本番取引所 (open-api.bingx.com) への発注は ALLOW_LIVE_TRADING=True かつ not is_air の時のみ許可
    # 2. デモ取引所 (open-api-vst.bingx.com) への発注は not is_air の時に許可 (ALLOW_LIVE_TRADING=False でも安全にVSTデモ取引可能)
    is_trade_endpoint = "/openApi/swap/v2/trade/" in endpoint
    is_live_base = ("open-api.bingx.com" in base_url) and ("open-api-vst.bingx.com" not in base_url)
    if is_trade_endpoint:
        if is_live_base and (not ALLOW_LIVE_TRADING or is_air):
            return {"code": 0, "msg": "MOCK_ORDER_LIVE_TRADE_LOCKED", "data": {"orderId": "MOCK_AIR_ORDER"}}
        elif is_air:
            return {"code": 0, "msg": "MOCK_ORDER_AIR_MODE_ENABLED", "data": {"orderId": "MOCK_AIR_ORDER"}}

    params = params.copy() if params else {}
    is_public = endpoint.startswith("/openApi/swap/v2/quote/")
    headers = {"X-BX-APIKEY": api_key} if api_key else {}
    
    if not is_public and secret_key and not secret_key.startswith("YOUR_"):
        params["timestamp"] = int(time.time() * 1000)
        sorted_params = sorted(params.items())
        query_str = urllib.parse.urlencode(sorted_params)
        signature = sign_bingx(secret_key, query_str)
        full_url = f"{base_url}{endpoint}?{query_str}&signature={signature}"
    else:
        query_str = urllib.parse.urlencode(params) if params else ""
        full_url = f"{base_url}{endpoint}" + (f"?{query_str}" if query_str else "")

    if HAS_AIOHTTP:
        try:
            async with aiohttp.ClientSession() as session:
                async with session.request(
                    method, full_url, headers=headers,
                    timeout=aiohttp.ClientTimeout(total=timeout)
                ) as resp:
                    return await resp.json()
        except Exception:
            pass

    try:
        resp = requests.request(method, full_url, headers=headers, timeout=timeout)
        return resp.json()
    except Exception as e:
        return {"code": -1, "msg": str(e)}

# ==================== BingX API Helper クラス ====================
class api_bingx_helper:
    def __init__(self, symbol='BTC-USDT', product_type='SWAP', coin='USDT', mode='demo', instrument_spec=None):
        self.symbol = normalize_symbol(symbol)
        self.product_type = "SWAP"
        self.coin = coin
        self.mode = mode
        cred_key = 'bingx_demo' if self.mode in ('paper', 'demo', 'testnet') else 'bingx'
        self.base_url = RestAPI_url.get(cred_key, 'https://open-api-vst.bingx.com' if self.mode in ('paper', 'demo', 'testnet') else 'https://open-api.bingx.com')
        
        self.creds = apis_bingx.get(cred_key) or {}
        self.api_key = self.creds.get("api_key", "")
        self.secret_key = self.creds.get("secret_key", "")
        if not self.api_key:
            fallback = apis_bingx.get('bingx', {})
            self.api_key = fallback.get("api_key", "")
            self.secret_key = fallback.get("secret_key", "")
        self.instrument_spec = instrument_spec or fetch_instrument_spec_bingx(self.symbol, self.mode) or {}

    def is_symbol_supported(self, symbol: Optional[str] = None) -> bool:
        sym = normalize_symbol(symbol or self.symbol)
        universe = get_bingx_universe_symbols(self.mode)
        return sym in universe

    def update_instrument_spec(self, spec=None):
        self.instrument_spec = spec or fetch_instrument_spec_bingx(self.symbol, self.mode) or {}

    def _get_spec_value(self, key: str, default: float) -> float:
        spec = self.instrument_spec or {}
        value = spec.get(key, default)
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    def _quantize_quantity(self, quantity: float) -> float:
        sz_decimals = int(self._get_spec_value("sz_decimals", 2.0))
        min_qty = self._get_spec_value("min_qty", 0.01)
        try:
            if sz_decimals == 0:
                q = float(int(round(quantity)))
            else:
                q = float(round(quantity, sz_decimals))
            return max(q, min_qty) if q > 0 else 0.0
        except Exception:
            return quantity

    def _quantize_price(self, price: float) -> float:
        if price is None or price <= 0:
            return price
        price_place = int(self._get_spec_value("price_place", 2.0))
        try:
            if price_place == 0:
                return float(int(round(price)))
            return float(round(price, price_place))
        except Exception:
            return float(round(price, 2))

    async def get_account(self, silent: bool = False) -> float:
        if not self.api_key or self.api_key.startswith("YOUR_") or is_air:
            return 1000.0  # Fallback demo/air balance

        try:
            res = await _async_bingx_request(
                "GET", self.base_url, "/openApi/swap/v2/user/balance",
                self.api_key, self.secret_key, timeout=10
            )
            if res.get("code") == 0:
                data = res.get("data", {})
                balance_data = data.get("balance", {})
                equity = float(balance_data.get("equity") or balance_data.get("balance") or 0.0)
                available = float(balance_data.get("availableMargin") or 0.0)
                if not silent:
                    discord.print_log(
                        f"BingX {self.coin} 口座総残高: {equity:.2f} USDT (利用可能: {available:.2f} USDT) [mode={self.mode}]",
                        level="debug"
                    )
                return equity if equity > 0 else 1000.0
        except Exception as e:
            discord.print_log(f"BingX get_account error: {e}")
        return 1000.0

    async def get_positions(self, lot_size=None) -> dict:
        def build_default_position() -> dict:
            return {
                'buy': 0.00,
                'sell': 0.00,
                'buy_pos': 0.00,
                'sell_pos': 0.00,
                'profit': 0.000,
                'raw_pnl': 0.000,
                'total_fee': 0.000,
                'pos_count': 0.0,
                'buy_count': 0,
                'sell_count': 0,
                'margin_mode': 'crossed',
                'updateTime': None,
            }

        def finalize_position(pos: dict) -> dict:
            buy_qty = pos["buy"]
            sell_qty = pos["sell"]
            if lot_size and lot_size > 0:
                buy_size = max(round(buy_qty / lot_size), 0)
                sell_size = max(round(sell_qty / lot_size), 0)
                pos['buy_count'] = buy_size
                pos['sell_count'] = sell_size
                PositionSizer.build_cumulative_dict()
                stage = PositionSizer.get_stage_from_position_size(max(buy_size, sell_size))
                pos['pos_count'] = float(stage)
            else:
                pos['buy_count'] = 0 if buy_qty == 0 else 1
                pos['sell_count'] = 0 if sell_qty == 0 else 1
                pos['pos_count'] = float(max(pos['buy_count'], pos['sell_count']))
            return pos

        position = build_default_position()
        if not self.api_key or self.api_key.startswith("YOUR_") or is_air:
            return finalize_position(position)

        try:
            res = await _async_bingx_request(
                "GET", self.base_url, "/openApi/swap/v2/user/positions",
                self.api_key, self.secret_key, params={"symbol": self.symbol}, timeout=10
            )
            if res.get("code") == 0:
                pos_list = res.get("data", [])
                for p in pos_list:
                    sym = normalize_symbol(p.get("symbol", ""))
                    if sym == self.symbol:
                        amt = float(p.get("positionAmt", 0.0))
                        entry_px = float(p.get("avgPrice") or p.get("entryPrice") or p.get("avgEntryPrice") or 0.0)
                        unrealized_pnl = float(p.get("unrealizedProfit", 0.0))
                        side = str(p.get("positionSide", "")).upper()
                        
                        if side == "LONG" or (side == "BOTH" and amt > 0):
                            if abs(amt) > 0:
                                position['buy'] = abs(amt)
                                position['buy_pos'] = entry_px
                                position['profit'] = unrealized_pnl
                                position['raw_pnl'] = unrealized_pnl
                                position['updateTime'] = p.get("updateTime")
                        elif side == "SHORT" or (side == "BOTH" and amt < 0):
                            if abs(amt) > 0:
                                position['sell'] = abs(amt)
                                position['sell_pos'] = entry_px
                                position['profit'] = unrealized_pnl
                                position['raw_pnl'] = unrealized_pnl
                                position['updateTime'] = p.get("updateTime")
        except Exception as e:
            discord.print_log(f"BingX get_positions error: {e}")

        return finalize_position(position)

    async def get_open_orders(self) -> list[dict]:
        if not self.api_key or self.api_key.startswith("YOUR_") or is_air:
            return []
        try:
            res = await _async_bingx_request(
                "GET", self.base_url, "/openApi/swap/v2/trade/openOrders",
                self.api_key, self.secret_key, params={"symbol": self.symbol}, timeout=10
            )
            if res.get("code") == 0:
                orders = res.get("data", {}).get("orders", [])
                return [o for o in orders if normalize_symbol(o.get("symbol", "")) == self.symbol]
        except Exception as e:
            discord.print_log(f"BingX get_open_orders error: {e}")
        return []

    async def get_open_plan_orders(self) -> list[dict]:
        return await self.get_open_orders()

    async def active_order_cancel(self) -> bool:
        if is_air:
            discord.print_log(f"[AIR MODE] BingX cancel orders for {self.symbol} (Mocked)")
            return True
        if not self.api_key or self.api_key.startswith("YOUR_"):
            return True
        try:
            res = await _async_bingx_request(
                "DELETE", self.base_url, "/openApi/swap/v2/trade/allOpenOrders",
                self.api_key, self.secret_key, params={"symbol": self.symbol}, timeout=10
            )
            is_ok = (res.get("code") == 0)
            if is_ok:
                discord.print_log(f"[{self.symbol}] 全未約定指値の取り消しに成功しました。", level="debug")
            else:
                discord.print_log(f"[{self.symbol}] 指値取り消し結果: {res.get('msg', res)}", level="debug")
            return is_ok
        except Exception as e:
            discord.print_log(f"BingX active_order_cancel error: {e}", level="debug")
            return False

    async def cancel_order_by_id(self, order_id: Any) -> bool:
        """指定 orderId の未約定指値/逆指値注文をキャンセルする。"""
        if not order_id or is_air:
            return True
        if not ALLOW_LIVE_TRADING and str(self.mode).lower() == "live":
            discord.print_log(
                f"🛡️ [SAFEGUARD] ALLOW_LIVE_TRADING=False のため本番注文キャンセルを遮断しました: {self.symbol}",
                level="warning",
            )
            return False
        if not self.api_key or self.api_key.startswith("YOUR_"):
            return True
        try:
            res = await _async_bingx_request(
                "DELETE",
                self.base_url,
                "/openApi/swap/v2/trade/order",
                self.api_key,
                self.secret_key,
                params={"symbol": self.symbol, "orderId": str(order_id)},
                timeout=10,
            )
            if isinstance(res, dict) and res.get("code") == 0:
                return True
            msg_low = str((res or {}).get("msg", "")).lower()
            if any(k in msg_low for k in ("not exist", "closed", "filled", "canceled", "cancelled", "80014", "80016")):
                return True
            discord.print_log(f"[{self.symbol}] 個別注文キャンセル結果(orderId={order_id}): {res}", level="debug")
            return False
        except Exception as e:
            discord.print_log(f"[{self.symbol}] cancel_order_by_id error: {e}", level="debug")
            return False

    async def sync_protective_stop_order(
        self,
        side: str,
        quantity: float,
        stop_price: float,
        prev_order_id: Any = None,
    ) -> Optional[str]:
        """取引所ネイティブ STOP_MARKET (MARK_PRICE) 保険逆指値を配置・ラチェット更新する。"""
        q = self._quantize_quantity(quantity)
        s_px = self._quantize_price(stop_price)
        if not (q > 0.0 and s_px and s_px > 0.0):
            return None
        if not ALLOW_LIVE_TRADING and str(self.mode).lower() == "live":
            discord.print_log(
                f"🛡️ [SAFEGUARD] ALLOW_LIVE_TRADING=False のため本番 STOP_MARKET 配置を遮断しました: {self.symbol}",
                level="warning",
            )
            return None
        if is_air:
            oid_air = f"air_sl_{self.symbol}_{int(time.time() * 1000)}"
            discord.print_log(
                f"🛡️ [AIR MODE] [{self.symbol}] 仮想ネイティブ保険SL同期: side={side}, stop={s_px}, qty={q}",
                level="debug",
            )
            return oid_air
        if not self.api_key or self.api_key.startswith("YOUR_"):
            return None
        if prev_order_id:
            await self.cancel_order_by_id(prev_order_id)

        is_short_pos = str(side or "").lower() == "short"
        order_params = {
            "symbol": self.symbol,
            "side": "BUY" if is_short_pos else "SELL",
            "positionSide": "SHORT" if is_short_pos else "LONG",
            "type": "STOP_MARKET",
            "stopPrice": str(s_px),
            "quantity": str(q),
            "workingType": "MARK_PRICE",
        }
        try:
            res = await _async_bingx_request(
                "POST",
                self.base_url,
                "/openApi/swap/v2/trade/order",
                self.api_key,
                self.secret_key,
                params=order_params,
                timeout=10,
            )
            if isinstance(res, dict) and res.get("code") == 0:
                data_obj = res.get("data") if isinstance(res.get("data"), dict) else {}
                order_obj = data_obj.get("order") if isinstance(data_obj.get("order"), dict) else {}
                new_oid = order_obj.get("orderId") or data_obj.get("orderId") or "placed"
                discord.print_log(
                    f"🛡️ [{self.symbol}] 取引所ネイティブ保険SL設定完了: "
                    f"{'SHORT' if is_short_pos else 'LONG'} stopPrice=${s_px}, qty={q}, orderId={new_oid}",
                    level="info",
                )
                return str(new_oid)
            discord.print_log(
                f"⚠️ [{self.symbol}] ネイティブ保険SL配置失敗 (stopPrice={s_px}, qty={q}): {res}",
                level="warning",
            )
            return None
        except Exception as e:
            discord.print_log(f"⚠️ [{self.symbol}] ネイティブ保険SL配置例外: {e}", level="warning")
            return None

    async def set_leverage(self, leverage: int = 10) -> bool:
        if is_air or not self.api_key or self.api_key.startswith("YOUR_"):
            return True
        try:
            for side in ["LONG", "SHORT"]:
                await _async_bingx_request(
                    "POST", self.base_url, "/openApi/swap/v2/trade/leverage",
                    self.api_key, self.secret_key,
                    params={"symbol": self.symbol, "leverage": leverage, "side": side}, timeout=5
                )
            return True
        except Exception:
            return False

    async def get_candle(self, df, interval, interval_int) -> pd.DataFrame:
        mapping = {
            '1': '1m', '3': '3m', '5': '5m', '15': '15m', '30': '30m',
            '60': '1h', '120': '2h', '240': '4h', '360': '4h', '720': '12h',
            'D': '1d',
            '1m': '1m', '3m': '3m', '5m': '5m', '15m': '15m', '30m': '30m',
            '1h': '1h', '4h': '4h', '6h': '4h', '12h': '12h', '1d': '1d'
        }
        bx_interval = mapping.get(str(interval), '1h')
        
        try:
            res = await _async_bingx_request(
                "GET", self.base_url, "/openApi/swap/v2/quote/klines",
                "", "", params={"symbol": self.symbol, "interval": bx_interval, "limit": 500}, timeout=15
            )
            if res.get("code") == 0:
                rows = res.get("data", [])
                if rows:
                    tmp_df = pd.DataFrame(rows)
                    tmp_df = tmp_df.rename(columns={
                        'time': 'timestamp',
                        'open': 'open',
                        'high': 'high',
                        'low': 'low',
                        'close': 'close',
                        'volume': 'volume'
                    })
                    numeric_cols = ['open', 'high', 'low', 'close', 'volume']
                    for col in numeric_cols:
                        tmp_df[col] = pd.to_numeric(tmp_df[col], errors='coerce')
                    tmp_df['timestamp'] = pd.to_datetime(tmp_df['timestamp'].astype(float), unit='ms')
                    return tmp_df.sort_values('timestamp').reset_index(drop=True)
        except Exception as e:
            print(f"BingX get_candle error for {self.symbol}: {e}")

        # ローカルキャッシュ CSV からのフォールバック
        data_dir = Path(__file__).resolve().parent / "Data"
        csv_path = data_dir / f"merged_{self.symbol.replace('-', '')}.csv"
        if csv_path.exists():
            try:
                c_df = pd.read_csv(csv_path)
                if not c_df.empty and 'timestamp' in c_df.columns:
                    c_df['timestamp'] = pd.to_datetime(c_df['timestamp'])
                    return c_df.sort_values('timestamp').reset_index(drop=True)
            except Exception:
                pass
        return pd.DataFrame()

# ==================== ロット計算ヘルパー ====================
def compute_bingx_lot_size(price: float, target_value: float, spec: dict) -> float:
    sz_decimals = int(spec.get("sz_decimals", 2.0))
    min_qty = float(spec.get("min_qty", 10 ** (-sz_decimals) if sz_decimals > 0 else 1.0))
    
    base_qty = target_value / price if price > 0 else min_qty
    if sz_decimals == 0:
        quantity = float(int(round(base_qty)))
    else:
        quantity = float(round(base_qty, sz_decimals))
    return max(quantity, min_qty)




# ==================== メイン API クラス (api_bingx) ====================
class api_bingx:
    def __init__(self, symbol='BTC-USDT', category='linear', coin='USDT', mode='demo', instrument_spec=None):
        self.symbol = normalize_symbol(symbol)
        self.category = category
        self.coin = coin
        self.mode = mode
        self.instrument_spec = instrument_spec or {}
        
        self.bingx_mode = bingx_mode
        self.bingx = api_bingx_helper(self.symbol, 'SWAP', coin, mode)

        try:
            bx_spec = fetch_instrument_spec_bingx(self.symbol, mode)
            if bx_spec:
                self.bingx.update_instrument_spec(bx_spec)
        except Exception as e:
            discord.print_log(f"[API] Error fetching BingX spec for {symbol}: {e}")

    def update_instrument_spec(self, spec=None):
        self.instrument_spec = spec or {}
        self.bingx.update_instrument_spec(spec)

    def _get_spec_value(self, key: str, default: float) -> float:
        return self.bingx._get_spec_value(key, default)

    def is_symbol_supported(self, symbol: Optional[str] = None) -> bool:
        return self.bingx.is_symbol_supported(symbol)

    def _quantize_quantity(self, quantity: float) -> float:
        return self.bingx._quantize_quantity(quantity)

    def _quantize_price(self, price: float) -> float:
        return self.bingx._quantize_price(price)

    async def get_account(self, silent: bool = False):
        return await self.bingx.get_account(silent=silent)

    async def get_candle(self, df, interval, interval_int):
        return await self.bingx.get_candle(df, interval, interval_int)

    async def get_positions(self, lot_size=None):
        return await self.bingx.get_positions(lot_size)

    async def active_order_cancel(self):
        return await self.bingx.active_order_cancel()

    async def get_open_orders(self, include_stop: bool = True) -> list[dict]:
        return await self.bingx.get_open_orders()

    async def cancel_order_by_id(self, order_id: Any) -> bool:
        return await self.bingx.cancel_order_by_id(order_id)

    async def sync_protective_stop_order(
        self,
        side: str,
        quantity: float,
        stop_price: float,
        prev_order_id: Any = None,
    ) -> Optional[str]:
        return await self.bingx.sync_protective_stop_order(side, quantity, stop_price, prev_order_id=prev_order_id)

    async def _place_maker_entry_limit(
        self,
        df,
        position,
        usdt_onhand_amount,
        lot_size,
        max_lot,
        side: str,
        max_stage: int = 1,
        is_scale_in: bool = False,
        stage_num: int = 1,
        is_nanpin: bool = False,
    ) -> bool:
        """Long / Short 共通の非ブロッキング Maker 指値配置ヘルパー (`LIMIT PostOnly` / Maker保証・最大3回ティック退避リトライ)。"""
        if lot_size == 0:
            raise ValueError("lot_size cannot be zero")
        is_short = (str(side).lower() == "short")
        is_scale = is_scale_in or is_nanpin
        current_stage = int(position.get("pos_count", 0)) if isinstance(position, dict) else 0
        if not is_scale and current_stage >= max_stage:
            return False
        sig_col = "short" if is_short else "long"
        if not is_scale and df is not None and sig_col in df.columns and not df[sig_col].iloc[-1]:
            return False

        current_price = float(df["close"].iloc[-1])
        spec = self.bingx.instrument_spec or {}
        base_lot = compute_bingx_lot_size(current_price, BINGX_TARGET_POSITION_VALUE_USDT, spec)
        lot = self.bingx._quantize_quantity(base_lot)
        if lot <= 0:
            return False

        lotamount = (current_price * lot) / LEVERAGE_FACTOR
        if usdt_onhand_amount < lotamount:
            discord.print_log(
                f"Insufficient funds for BingX {'short' if is_short else 'long'} entry: "
                f"need {lotamount:.2f} (with {LEVERAGE_FACTOR:.0f}x leverage), have {usdt_onhand_amount:.2f}"
            )
            return False

        MAX_SPREAD_TOLERANCE = 0.005  # 0.5%

        def determine_target_price(bid: Optional[float], ask: Optional[float], ref_price: float) -> tuple[float, str]:
            if is_short:
                if ask is not None and ask > 0 and ask >= ref_price * (1.0 - MAX_SPREAD_TOLERANCE):
                    return ask, f"Maker Best Ask (${ask:.4f})"
                return ref_price, f"Safe Ref Price (${ref_price:.4f})"
            if bid is not None and bid > 0 and bid <= ref_price * (1.0 + MAX_SPREAD_TOLERANCE):
                return bid, f"Maker Best Bid (${bid:.4f})"
            return ref_price, f"Safe Ref Price (${ref_price:.4f})"

        best_bid, best_ask = get_bingx_orderbook(self.symbol, self.bingx.base_url)
        order_price, price_type_str = determine_target_price(best_bid, best_ask, current_price)
        final_price = self.bingx._quantize_price(order_price)
        side_label = "Short" if is_short else "Long"
        stage_label = f"Stage {stage_num}" if is_scale else "Stage 1"
        discord.print_log(
            f"[BINGX] Placing {stage_label} {side_label} ({price_type_str}): Price {final_price}, Target Qty {lot}",
            level="debug",
        )

        if is_air:
            discord.print_log(
                f"[AIR MODE] Executed BingX {side_label} Entry: {self.symbol} Qty={lot} Price={final_price} (Mock)",
                level="debug",
            )
            self.entry_val = float(df["VAL"].iloc[-1]) if "VAL" in df.columns else (current_price * 0.99)
            self.entry_vah = float(df["VAH"].iloc[-1]) if "VAH" in df.columns else (current_price * 1.01)
            return True

        if not self.bingx.api_key or self.bingx.api_key.startswith("YOUR_"):
            discord.print_log("[BINGX] API Key not configured. Skipping live order.", level="debug")
            return False

        await self.bingx.set_leverage(int(LEVERAGE_FACTOR))
        await self.active_order_cancel()

        def _is_postonly_crossing_reject(res_obj: Any) -> bool:
            if not isinstance(res_obj, dict):
                return False
            code_v = res_obj.get("code")
            msg_low = str(res_obj.get("msg", "")).lower()
            if code_v == 0:
                data_obj = res_obj.get("data")
                order_obj = data_obj.get("order") if isinstance(data_obj, dict) else None
                status_up = str(order_obj.get("status", "")).upper() if isinstance(order_obj, dict) else ""
                return status_up in ("CANCELLED", "CANCELED", "REJECTED", "EXPIRED")
            if code_v in (101215, 109425, 101209):
                return True
            return any(k in msg_low for k in ("post only", "postonly", "post_only", "immediately", "maker"))

        price_place = max(0, int(self.bingx._get_spec_value("price_place", 2.0)))
        tick_size = 10.0 ** (-price_place)

        for attempt_idx in range(3):
            cur_bid, cur_ask = get_bingx_orderbook(self.symbol, self.bingx.base_url)
            current_target, order_mode_label = determine_target_price(cur_bid, cur_ask, current_price)
            if attempt_idx > 0:
                raw_target = (
                    current_target + (attempt_idx * tick_size)
                    if is_short
                    else max(tick_size, current_target - (attempt_idx * tick_size))
                )
            else:
                raw_target = current_target
            attempt_price = self.bingx._quantize_price(raw_target)

            order_params = {
                "symbol": self.symbol,
                "side": "SELL" if is_short else "BUY",
                "positionSide": "SHORT" if is_short else "LONG",
                "type": "LIMIT",
                "price": str(attempt_price),
                "quantity": str(lot),
                "timeInForce": "PostOnly",
            }
            try:
                res = await _async_bingx_request(
                    "POST",
                    self.bingx.base_url,
                    "/openApi/swap/v2/trade/order",
                    self.bingx.api_key,
                    self.bingx.secret_key,
                    params=order_params,
                    timeout=10,
                )
                discord.print_log(
                    f"BingX {side_label} Limit ({order_mode_label} / PostOnly#{attempt_idx + 1}): "
                    f"price={attempt_price}, qty={lot}, result={res}",
                    level="debug",
                )
            except Exception as e:
                discord.print_log(f"BingX {side_label} entry exception: {e}", level="warning")
                return False

            if isinstance(res, dict) and res.get("code") == 0 and not _is_postonly_crossing_reject(res):
                self.entry_val = float(df["VAL"].iloc[-1]) if "VAL" in df.columns else (current_price * 0.99)
                self.entry_vah = float(df["VAH"].iloc[-1]) if "VAH" in df.columns else (current_price * 1.01)
                return True

            if _is_postonly_crossing_reject(res):
                discord.print_log(
                    f"[{self.symbol}] PostOnly交差キャンセル (試行 {attempt_idx + 1}/3, price={attempt_price}) -> 次回{attempt_idx + 1}ティック外側へ退避",
                    level="debug",
                )
                continue

            code = res.get("code") if isinstance(res, dict) else None
            msg = res.get("msg", "") if isinstance(res, dict) else str(res)
            discord.print_log(f"⚠️ [{self.symbol}] BingX 注文拒絶 (code={code}): {msg}", level="warning")
            return False

        discord.print_log(
            f"[{self.symbol}] PostOnly 3回試行すべて交差のため今回見送り（次サイクルで再試行）",
            level="debug",
        )
        return False

    async def long_entry(self, df, position, usdt_onhand_amount, lot_size, max_lot, max_stage=1, is_scale_in=False, stage_num=1, is_nanpin=False):
        return await self._place_maker_entry_limit(
            df, position, usdt_onhand_amount, lot_size, max_lot,
            side="long", max_stage=max_stage, is_scale_in=is_scale_in, stage_num=stage_num, is_nanpin=is_nanpin,
        )

    async def long_close(self, df, position, commission, sl_margin_pct=1.0, strategy_type="range", is_new_candle=False, entry_candle_time=None):
        pos_qty = float(position["buy"])
        if pos_qty <= 0:
            self.vp_trailing = None
            return False

        current_price = float(df['close'].iloc[-1])
        close_price = float(df['close'].iloc[-1])
        val_price = float(df['VAL'].iloc[-1]) if 'VAL' in df.columns else current_price * 0.99
        poc_price = float(df['POC'].iloc[-1]) if 'POC' in df.columns else current_price
        vah_price = float(df['VAH'].iloc[-1]) if 'VAH' in df.columns else current_price * 1.01
        avg_entry = float(position.get('buy_pos', 0)) or current_price

        init_m = (sl_margin_pct / 100.0) if sl_margin_pct > 0.0 else 0.01
        entry_val = getattr(self, 'entry_val', val_price)
        entry_vah = getattr(self, 'entry_vah', vah_price)
        if not hasattr(self, 'vp_trailing') or self.vp_trailing is None or self.vp_trailing.side != "LONG":
            self.vp_trailing = VPTrailingManager(
                "LONG", avg_entry, fee_margin_pct=0.0005, initial_margin_pct=init_m,
                strategy_type=strategy_type, entry_val=entry_val, entry_vah=entry_vah
            )

        should_close, reason, info = self.vp_trailing.update(
            current_price=current_price, close_price=close_price,
            val=val_price, poc=poc_price, vah=vah_price
        )

        discord.print_log(
            f"[BINGX-VP-TRAIL] LONG Step={info['step_name']}({info['step']}), "
            f"Price={current_price:.4f}, Stop={info['current_stop']:.4f}, Reason={reason}"
        )

        if should_close:
            discord.print_log(f"[BINGX] VP Trailing Triggered ({reason}): Price {current_price} < Stop {info['current_stop']}")
            self.vp_trailing = None
            await self.bingx.active_order_cancel()
            await asyncio.sleep(0.5)
            await flatten_current_position_bingx(self.symbol, self.coin, self.mode, f"VPTrailing_{reason}", force_market=True)
            return True
        return False

    async def short_entry(self, df, position, usdt_onhand_amount, lot_size, max_lot):
        return await self._place_maker_entry_limit(
            df, position, usdt_onhand_amount, lot_size, max_lot,
            side="short", max_stage=1, is_scale_in=False, stage_num=1, is_nanpin=False,
        )

    async def short_close(self, df, position, commission, sl_margin_pct=1.0, strategy_type="range", is_new_candle=False, entry_candle_time=None):
        pos_qty = float(position["sell"])
        if pos_qty <= 0:
            self.vp_trailing = None
            return False

        current_price = float(df['close'].iloc[-1])
        close_price = float(df['close'].iloc[-1])
        avg_entry = float(position.get('sell_pos', 0)) or current_price
        val_price = float(df['VAL'].iloc[-1]) if 'VAL' in df.columns else current_price * 0.99
        poc_price = float(df['POC'].iloc[-1]) if 'POC' in df.columns else current_price
        vah_price = float(df['VAH'].iloc[-1]) if 'VAH' in df.columns else current_price * 1.01

        init_m = (sl_margin_pct / 100.0) if sl_margin_pct > 0.0 else 0.01
        if not hasattr(self, 'vp_trailing') or self.vp_trailing is None or self.vp_trailing.side != "SHORT":
            self.vp_trailing = VPTrailingManager("SHORT", avg_entry, fee_margin_pct=0.0005, initial_margin_pct=init_m, strategy_type=strategy_type)

        should_close, reason, info = self.vp_trailing.update(
            current_price=current_price, close_price=close_price,
            val=val_price, poc=poc_price, vah=vah_price
        )

        discord.print_log(
            f"[BINGX-VP-TRAIL] SHORT Step={info['step_name']}({info['step']}), "
            f"Price={current_price:.4f}, Stop={info['current_stop']:.4f}, Reason={reason}"
        )

        if should_close:
            discord.print_log(f"[BINGX] VP Trailing Triggered ({reason}): Price {current_price} > Stop {info['current_stop']}")
            self.vp_trailing = None
            await self.bingx.active_order_cancel()
            await asyncio.sleep(0.5)
            await flatten_current_position_bingx(self.symbol, self.coin, self.mode, f"VPTrailing_{reason}", force_market=True)
            return True
        return False

# ==================== グローバル関数 & エイリアス ====================
async def fetch_bingx_candles(symbol: str, interval: str = "1h", limit: int = 100) -> pd.DataFrame:
    interval_map = {'1': 1, '3': 3, '5': 5, '15': 15, '30': 30, '60': 60, '1h': 60, '2h': 120, '4h': 240, '1d': 1440}
    api = api_bingx(symbol=symbol, mode="demo")
    df = pd.DataFrame()
    interval_int = interval_map.get(interval, 60)
    return await api.get_candle(df, interval, interval_int)

async def flatten_current_position_bingx(
    symbol: str,
    coin: str = 'USDT',
    mode: str = 'demo',
    reason: str = "",
    take_profit_pct: float = 0.0015,
    force_market: bool = True,
    product_type: str = 'SWAP'
) -> bool:
    local_api = api_bingx_helper(symbol, 'SWAP', coin, mode)

    # 1. 成行クローズ前に、まず必ず全ての未約定指値（利確指値・ナンピン指値等）を先行キャンセル
    discord.print_log(f"[BINGX] {reason}: 成行決済シーケンス開始。まず【{symbol}】の全未約定指値を先行キャンセルします...", level="debug")
    await local_api.active_order_cancel()
    # 取引所側での指値取り消し・ポジション数量のロック解除を確実に待機 (0.5秒)
    await asyncio.sleep(0.5)

    # 2. ロック解除後の最新ポジション状態を再取得
    position = await local_api.get_positions()
    buy_qty = float(position.get("buy", 0.0))
    sell_qty = float(position.get("sell", 0.0))

    if buy_qty <= 0 and sell_qty <= 0:
        discord.print_log(f"[BINGX] {reason}: 保有ポジションなし (FLAT確認済み)。決済完了。", level="debug")
        return True

    discord.print_log(f"[BINGX] {reason}: 全未約定指値キャンセル完了。成行決済発注を実行 (buy_qty={buy_qty}, sell_qty={sell_qty}).", level="debug")
    if is_air:
        discord.print_log(f"[AIR MODE] BingX flatten execution skipped: Reason: {reason} (Mock only)", level="debug")
        return True

    if not local_api.api_key or local_api.api_key.startswith("YOUR_"):
        return True

    try:
        if buy_qty > 0:
            order_qty = local_api._quantize_quantity(buy_qty)
            params = {
                "symbol": local_api.symbol,
                "side": "SELL",
                "positionSide": "LONG",
                "type": "MARKET",
                "quantity": str(order_qty)
            }
            res = await _async_bingx_request("POST", local_api.base_url, "/openApi/swap/v2/trade/order", local_api.api_key, local_api.secret_key, params=params)
            discord.print_log(f"BingX market_close Long (Qty={order_qty}) result: {res}", level="debug")
        elif sell_qty > 0:
            order_qty = local_api._quantize_quantity(sell_qty)
            params = {
                "symbol": local_api.symbol,
                "side": "BUY",
                "positionSide": "SHORT",
                "type": "MARKET",
                "quantity": str(order_qty)
            }
            res = await _async_bingx_request("POST", local_api.base_url, "/openApi/swap/v2/trade/order", local_api.api_key, local_api.secret_key, params=params)
            discord.print_log(f"BingX market_close Short (Qty={order_qty}) result: {res}", level="debug")

        # 3. 成行決済後のポジション解消確認 (0.5秒待機)
        await asyncio.sleep(0.5)
        after_pos = await local_api.get_positions()
        after_buy = float(after_pos.get("buy", 0.0))
        after_sell = float(after_pos.get("sell", 0.0))
        if after_buy == 0 and after_sell == 0:
            discord.print_log(f"[BINGX] 🏁 【{symbol}】成行クローズ正常完了 (残存ポジション: 0 FLAT)", level="debug")
        else:
            discord.print_log(f"[BINGX] ⚠️ 【{symbol}】成行クローズ後に残存建玉を検出: buy={after_buy}, sell={after_sell}", level="debug")
        return True
    except Exception as e:
        discord.print_log(f"BingX flatten error: {e}", level="debug")
        return False

async def fetch_all_position_symbols_bingx(
    coin: str = 'USDT',
    mode: str = 'demo',
    exclude_external_bots: bool = True,
) -> list[str]:
    cred_key = 'bingx_demo' if mode in ("paper", "demo", "testnet") else 'bingx'
    creds = apis_bingx.get(cred_key) or apis_bingx.get('bingx') or {}
    api_key = creds.get("api_key", "")
    secret_key = creds.get("secret_key", "")
    if not api_key or api_key.startswith("YOUR_") or is_air:
        return []
    base_url = RestAPI_url.get(cred_key, 'https://open-api-vst.bingx.com' if mode in ('paper', 'demo', 'testnet') else 'https://open-api.bingx.com')
    try:
        res = await _async_bingx_request("GET", base_url, "/openApi/swap/v2/user/positions", api_key, secret_key)
        if res.get("code") == 0:
            positions = res.get("data", [])
            symbols = []
            for p in positions:
                amt = float(p.get("positionAmt", 0.0))
                if abs(amt) > 0:
                    sym = normalize_symbol(p.get("symbol", ""))
                    if exclude_external_bots and (is_external_bot_symbol(sym) or is_ls_basket_active_symbol(sym)):
                        continue
                    symbols.append(sym)
            return list(set(symbols))
    except Exception as exc:
        discord.print_log(f"BingX fetch_all_position_symbols error: {exc}")
    return []

_LAST_EXTERNAL_BOT_POSITION_SYMBOLS: Set[str] = set()
_LAST_EXTERNAL_BOT_SNAPSHOT_OK: bool = False


def get_last_external_bot_positions_count() -> int:
    """直近の fetch_all_positions_dict_bingx 呼び出し時に検出した別ボット専有銘柄の保有件数を返す。"""
    return len(_LAST_EXTERNAL_BOT_POSITION_SYMBOLS)


def _count_subbot_state_slot(state_path: Path, count_pending: bool = True) -> int:
    try:
        if state_path.exists():
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                has_pos = isinstance(data.get("position"), dict) and bool(data.get("position"))
                has_pend = count_pending and isinstance(data.get("pending_order"), dict) and bool(data.get("pending_order"))
                if has_pos or has_pend:
                    return 1
    except Exception:
        pass
    return 0


def count_external_bot_positions_bingx(
    gold_state_file: Optional[Path] = None,
    use_api_cache: bool = True,
    sp500_state_file: Optional[Path] = None,
) -> int:
    """口座合算最大枠共有のため、別ボット（2号機 gold_1h / 3号機 sp500_1d）の現在使用枠数を読み取り専用で返す。

    実API（デモ/本番）で直近スナップショットが取得済みの場合は取引所API結果と待機指値を合算し、
    AIR モードまたはスナップショット未取得時は各サブボットの state JSON をフォールバック参照する。
    """
    base_dir = Path(__file__).resolve().parent
    gold_path = gold_state_file or (base_dir / "gold_1h" / "Data" / "state_gold.json")
    check_sp500 = (sp500_state_file is not None) or (gold_state_file is None)
    sp500_path = sp500_state_file or (base_dir / "sp500_1d" / "Data" / "state_sp500.json")

    if use_api_cache and (not is_air) and _LAST_EXTERNAL_BOT_SNAPSHOT_OK:
        api_active = len(_LAST_EXTERNAL_BOT_POSITION_SYMBOLS)
        # 未約定待機指値も先着枠に含める (既に保有中の銘柄は二重計上しない)
        pending_extra = 0
        for sym, spath in (
            ("NCCOGOLD2USD-USDT", gold_path),
            ("NCSISP5002USD-USDT", sp500_path if check_sp500 else None),
        ):
            if spath is None or sym in _LAST_EXTERNAL_BOT_POSITION_SYMBOLS:
                continue
            try:
                if spath.exists():
                    data = json.loads(spath.read_text(encoding="utf-8"))
                    if isinstance(data, dict) and isinstance(data.get("pending_order"), dict) and data.get("pending_order"):
                        pending_extra += 1
            except Exception:
                pass
        return api_active + pending_extra

    total = _count_subbot_state_slot(gold_path, count_pending=True)
    if check_sp500:
        total += _count_subbot_state_slot(sp500_path, count_pending=True)
    return total


async def fetch_all_positions_dict_bingx(
    mode: str = 'demo',
    exclude_external_bots: bool = True,
) -> Optional[Dict[str, dict]]:
    """BingX API から全保有ポジションを一括取得し、{symbol: position_dict} を返す。
    通信エラーやタイムアウト時は None を返し、誤判定によるポジション消失扱いを防止する。
    exclude_external_bots=True の場合、2号機等の専有銘柄は非干渉のため除外しつつ、
    枠共有カウント用に別ボット保有銘柄集合のみ内部スナップショットへ記録する。"""
    global _LAST_EXTERNAL_BOT_POSITION_SYMBOLS, _LAST_EXTERNAL_BOT_SNAPSHOT_OK
    cred_key = 'bingx_demo' if mode in ("paper", "demo", "testnet") else 'bingx'
    creds = apis_bingx.get(cred_key) or apis_bingx.get('bingx') or {}
    api_key = creds.get("api_key", "")
    secret_key = creds.get("secret_key", "")
    if not api_key or api_key.startswith("YOUR_") or is_air:
        return {}
    base_url = RestAPI_url.get(cred_key, 'https://open-api-vst.bingx.com' if mode in ('paper', 'demo', 'testnet') else 'https://open-api.bingx.com')
    try:
        res = await _async_bingx_request("GET", base_url, "/openApi/swap/v2/user/positions", api_key, secret_key, timeout=10)
        if res.get("code") == 0:
            positions_data = res.get("data", [])
            pos_map: Dict[str, dict] = {}
            ext_syms: Set[str] = set()
            for p in positions_data:
                sym = normalize_symbol(p.get("symbol", ""))
                amt = float(p.get("positionAmt", 0.0))
                if is_external_bot_symbol(sym):
                    if abs(amt) > 0:
                        ext_syms.add(sym)
                    if exclude_external_bots:
                        continue
                if exclude_external_bots and is_ls_basket_active_symbol(sym):
                    continue
                entry_px = float(p.get("avgPrice") or p.get("entryPrice") or p.get("avgEntryPrice") or 0.0)
                unrealized_pnl = float(p.get("unrealizedProfit", 0.0))
                side = str(p.get("positionSide", "")).upper()
                
                pos_entry = {
                    'buy': 0.0,
                    'sell': 0.0,
                    'buy_pos': 0.0,
                    'sell_pos': 0.0,
                    'profit': unrealized_pnl,
                    'raw_pnl': unrealized_pnl,
                    'pos_count': 1.0 if abs(amt) > 0 else 0.0,
                    'buy_count': 1 if (side == "LONG" or (side == "BOTH" and amt > 0)) and abs(amt) > 0 else 0,
                    'sell_count': 1 if (side == "SHORT" or (side == "BOTH" and amt < 0)) and abs(amt) > 0 else 0,
                    'margin_mode': 'crossed',
                }
                if side == "LONG" or (side == "BOTH" and amt > 0):
                    if abs(amt) > 0:
                        pos_entry['buy'] = abs(amt)
                        pos_entry['buy_pos'] = entry_px
                elif side == "SHORT" or (side == "BOTH" and amt < 0):
                    if abs(amt) > 0:
                        pos_entry['sell'] = abs(amt)
                        pos_entry['sell_pos'] = entry_px
                pos_map[sym] = pos_entry
            _LAST_EXTERNAL_BOT_POSITION_SYMBOLS = ext_syms
            _LAST_EXTERNAL_BOT_SNAPSHOT_OK = True
            return pos_map
    except Exception as exc:
        discord.print_log(f"BingX fetch_all_positions_dict error: {exc}", level="warning")
    return None


async def flatten_all_positions_bingx(
    coin: str = 'USDT',
    mode: str = 'demo',
    reason: str = "",
    take_profit_pct: float = 0.0015,
    force_market: bool = True,
    product_type: str = 'SWAP'
) -> bool:
    symbols = await fetch_all_position_symbols_bingx(coin, mode, exclude_external_bots=True)
    if not symbols:
        return True
    all_ok = True
    for sym in symbols:
        if is_external_bot_symbol(sym) or is_ls_basket_active_symbol(sym):
            continue
        ok = await flatten_current_position_bingx(sym, coin, mode, reason, take_profit_pct, force_market)
        all_ok = all_ok and ok
    return all_ok

# ==================== 汎用エイリアス ====================
flatten_current_position = flatten_current_position_bingx
flatten_all_positions = flatten_all_positions_bingx
fetch_all_position_symbols = fetch_all_position_symbols_bingx


fetch_all_positions_dict = fetch_all_positions_dict_bingx
