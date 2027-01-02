# -*- coding: utf-8 -*-
"""Configuration and physical safety interlocks for BingX Bot #5 (btc_cta_1d: BTC_1D_CONVEXITY_V1)."""
from __future__ import annotations

import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "Data"
LOGS_DIR = DATA_DIR / "logs"

# ---------------------------------------------------------------------------
# Physical Double Safety Lock (AGENTS.md 準拠)
# ---------------------------------------------------------------------------
ALLOW_LIVE_TRADING: bool = False
BINGX_IS_LIVE: bool = False
BINGX_IS_AIR: bool = ("--air" in sys.argv) or ("--mock" in sys.argv)

# API Endpoints: Prod Market Data SSoT even in VST Demo
BINGX_PUBLIC_REST_URL: str = "https://open-api.bingx.com"
BINGX_DEMO_REST_URL: str = "https://open-api-vst.bingx.com"
BINGX_LIVE_REST_URL: str = "https://open-api.bingx.com"

# Target Symbol (0% overlap with Bots #1-#4)
SYMBOL: str = "BTC-USDT"
STRATEGY_NAME: str = "BTC_1D_CONVEXITY_V1"

# ---------------------------------------------------------------------------
# Strategy SSoT Constants (9-Year 2018-2026 Verified)
# ---------------------------------------------------------------------------
EVAL_HOUR_UTC: int = 1
EMA_PERIOD_1D: int = 50
DONCHIAN_LOOKBACK_1D: int = 20
ATR_PERIOD_1D: int = 14
ALLOW_LONG: bool = True
ALLOW_SHORT: bool = True

INIT_SL_ATR_MULT: float = 1.5
INIT_SL_MIN_PCT: float = 0.020
INIT_SL_MAX_PCT: float = 0.070

BE_TRIGGER_ATR_MULT: float = 1.5
BE_LOCK_PCT: float = 0.0020
TRAIL_ATR_MULT: float = 3.0
MAX_HOLD_DAYS: int = 30
INSURANCE_SL_BUFFER_PCT: float = 0.0035

# Risk Parity + Continuous DD Brake + Pre-Committed Kill-Switch (METH-013)
BASE_EQUITY_USDT: float = 100.0
LIVE_EQUITY_CAP_USDT: float = 100.0
RISK_PER_TRADE_PCT: float = 0.030
MAX_EFFECTIVE_LEVERAGE: float = 1.5
EXCHANGE_LEVERAGE: int = 5
MAX_MARGIN_USAGE_RATIO: float = 0.85
MIN_NOTIONAL_USDT: float = 10.5
MAX_NOTIONAL_USDT: float = 500.0

DD_BRAKE_START_PCT: float = 0.08
DD_BRAKE_MAX_PCT: float = 0.25
DD_BRAKE_FLOOR: float = 0.25
YELLOW_ALERT_DD_PCT: float = 0.20
RED_KILL_DD_PCT: float = 0.25
DAILY_LOSS_CB_PCT: float = 0.15
DAILY_RESET_HOUR_JST: int = 9
SL_COOLDOWN_HOURS: float = 24.0

# Orderbook & Cost Guard
MAX_SPREAD_BPS: float = 15.0
ASSUMED_RT_COST_RATE: float = 0.0012  # BingX BTC Taker ~0.05%x2 + 0.02% slip = 0.12% RT

# Data & Scheduling
FETCH_1H_BARS: int = 1600
MIN_CONTIGUOUS_1H_BARS: int = 1320
MIN_DAILY_BARS: int = 55
LOOP_SLEEP_SEC: int = 15
HEARTBEAT_INTERVAL_SEC: int = 30
DAILY_SUMMARY_HOUR_JST: int = 9
DAILY_SUMMARY_MINUTE_JST: int = 5

# Persistence Paths
STATE_FILE = DATA_DIR / "state_btc_cta.json"
TRADES_HISTORY_FILE = DATA_DIR / "trades_history.json"
HEARTBEAT_FILE = DATA_DIR / "bot_heartbeat.json"
CROSSED_CACHE_TEMPLATE = "crossed_margin_{mode}.json"
CREDENTIALS_FILE = BASE_DIR / "bingx_credentials.json"
