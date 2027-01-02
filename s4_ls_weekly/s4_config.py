# -*- coding: utf-8 -*-
"""Configuration and physical safety interlocks for BingX Bot #6 (s4_ls_weekly: S4_V2)."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import List

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "Data"
LOGS_DIR = DATA_DIR / "logs"

# ---------------------------------------------------------------------------
# Physical Double Safety Lock (AGENTS.md 準拠)
# ---------------------------------------------------------------------------
ALLOW_LIVE_TRADING: bool = False
BINGX_IS_LIVE: bool = False
BINGX_IS_AIR: bool = ("--air" in sys.argv) or ("--mock" in sys.argv)

BINGX_PUBLIC_REST_URL: str = "https://open-api.bingx.com"
BINGX_DEMO_REST_URL: str = "https://open-api-vst.bingx.com"
BINGX_LIVE_REST_URL: str = "https://open-api.bingx.com"

# Strategy Preset ("A9": 4v4 combo_sharpe_carry [default] / "A7": 5v5 mom14_carry)
STRATEGY_PRESET: str = "A9"
STRATEGY_NAME: str = "S4_V2_A9_4v4_WEEKLY_VT25"

# Fixed 21-Altcoin Universe (BingX Futures format)
UNIVERSE_SYMBOLS: List[str] = [
    "HYPE-USDT", "SOL-USDT", "DOGE-USDT", "XRP-USDT", "SUI-USDT",
    "AVAX-USDT", "LINK-USDT", "APT-USDT", "NEAR-USDT", "ARB-USDT",
    "UNI-USDT", "OP-USDT", "TIA-USDT", "RENDER-USDT", "INJ-USDT",
    "TAO-USDT", "AAVE-USDT", "ENA-USDT", "ZEC-USDT", "1000PEPE-USDT",
    "WIF-USDT",
]

# Rebalance Schedule: Weekly Monday UTC 01:00 (10:00 JST)
REBALANCE_WEEKDAY_UTC: int = 0   # 0 = Monday
REBALANCE_HOUR_UTC: int = 1
REBALANCE_INTERVAL_SEC: int = 7 * 86400

# Factor & Guard Parameters (MKT-017 Verified)
MIN_24H_QUOTE_VOL_USDT: float = 5_000_000.0
MIN_ATR24_PCT: float = 0.005
SHORT_FR_GUARD_1H_RATE: float = -0.000020   # -0.20 bp/h -> ban shorting
MAX_SINGLE_LEG_WEIGHT_SHARE: float = 0.35   # anti-INC-001 single-coin concentration cap
CANDLE_FETCH_1H_BARS: int = 760             # 30d (720h) + 40h safety margin

# Sizing & Risk Controls
BASE_EQUITY_USDT: float = 100.0
LIVE_EQUITY_CAP_USDT: float = 100.0
DEFAULT_SIDE_LEV: float = 0.75              # 0.75x Long + 0.75x Short = 1.50x Gross max
VOL_TARGET_ANNUAL: float = 0.25
VOL_TARGET_LOOKBACK_WEEKS: int = 8
VOL_TARGET_MIN_WEEKS: int = 4
VOL_TARGET_MIN_SIDE_LEV: float = 0.30
VOL_TARGET_MAX_SIDE_LEV: float = 0.75

DD_BRAKE_START_PCT: float = 0.08
DD_BRAKE_MAX_PCT: float = 0.25
DD_BRAKE_FLOOR: float = 0.25
YELLOW_ALERT_DD_PCT: float = 0.15
RED_KILL_DD_PCT: float = 0.25
EMERGENCY_SINGLE_LEG_SL_PCT: float = 0.45   # Only catastrophe stop (-45%); no tight SL!

EXCHANGE_LEVERAGE: int = 5
MIN_LEG_NOTIONAL_USDT: float = 5.5
MAX_LEG_NOTIONAL_USDT: float = 500.0
ASSUMED_RT_COST_RATE: float = 0.0022        # Conservative BingX 0.22% RT cost in AIR mode

LOOP_SLEEP_SEC: int = 60
HEARTBEAT_INTERVAL_SEC: int = 60
EMERGENCY_CHECK_INTERVAL_SEC: int = 300

STATE_FILE = DATA_DIR / "s4_state.json"
TRADES_HISTORY_FILE = DATA_DIR / "s4_history.json"
HEARTBEAT_FILE = DATA_DIR / "bot_heartbeat.json"
CROSSED_CACHE_TEMPLATE = "crossed_margin_{mode}.json"
CREDENTIALS_FILE = BASE_DIR / "bingx_credentials.json"
