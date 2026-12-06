# -*- coding: utf-8 -*-
"""Fixed SSoT configuration for BingX Bot #4 (ls_basket_12h: LS3 MOM168+OF168 Hyst4-6/12h)."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import List, Tuple

# ---------------------------------------------------------------------------
# Execution & Physical Safety Locks (AGENTS.md 準拠)
# ---------------------------------------------------------------------------
ALLOW_LIVE_TRADING: bool = False  # 本番リアル口座への発注 API を物理的に遮断
BINGX_IS_LIVE: bool = False       # True: 本番口座 / False: VST デモ口座
BINGX_IS_AIR: bool = ("--air" in sys.argv) or ("--mock" in sys.argv)

BINGX_PUBLIC_REST_URL: str = "https://open-api.bingx.com"
BINGX_DEMO_REST_URL: str = "https://open-api-vst.bingx.com"
BINGX_LIVE_REST_URL: str = "https://open-api.bingx.com"
BINANCE_FAPI_KLINES_URL: str = "https://fapi.binance.com/fapi/v1/klines"

# ---------------------------------------------------------------------------
# Strategy SSoT (2021-2026 6年因果検証済み LS3: MOM168+OF168 Hyst4-6/12h)
# ---------------------------------------------------------------------------
STRATEGY_NAME: str = "LS3_MOM168_OF168_Hyst4to6_12h"
UNIVERSE_SYMBOLS: List[str] = [
    "HYPE-USDT",
    "SOL-USDT",
    "DOGE-USDT",
    "XRP-USDT",
    "SUI-USDT",
    "AVAX-USDT",
    "LINK-USDT",
    "APT-USDT",
    "NEAR-USDT",
    "ARB-USDT",
    "UNI-USDT",
    "OP-USDT",
    "TIA-USDT",
    "RENDER-USDT",
    "INJ-USDT",
    "TAO-USDT",
    "AAVE-USDT",
    "ENA-USDT",
    "ZEC-USDT",
    "1000PEPE-USDT",
    "WIF-USDT",
]

MOM_LOOKBACK_HOURS: int = 168
OF_LOOKBACK_HOURS: int = 168
VOL_LOOKBACK_HOURS: int = 72
MIN_REQUIRED_BARS: int = 169
CANDLE_FETCH_HOURS: int = 200

TOP_K: int = 4
HYST_EXIT_K: int = 6
MIN_VALID_SYMBOLS: int = 10
DYNAMIC_F7_LOCK: bool = True

# 12h リバランス時刻 (00:05 UTC = 09:05 JST / 12:05 UTC = 21:05 JST)
REBALANCE_UTC_HOURS: Tuple[int, ...] = (0, 12)
REBALANCE_UTC_MINUTE: int = 5
LOOP_POLL_SECONDS: int = 60
HOURLY_REPORT_ENABLED: bool = False  # 毎時通知は unified_portfolio_summary.py --hourly へ一本化（--hourly-report で単発可）
HOURLY_REPORT_JST_MINUTE: int = 1  # 単発・有効化時の送信分 (JST)

# ---------------------------------------------------------------------------
# Position Sizing, Costs & Safety Guards
# ---------------------------------------------------------------------------
SIDE_NOTIONAL_USDT: float = 30.0          # 片側 $30 (4L 計 $30 + 4S 計 $30 = 両側 $60)
MIN_LEG_NOTIONAL_USDT: float = 5.5        # BingX 最小注文金額クリア保証
RESIZE_DIFF_THRESHOLD_USDT: float = 2.5   # 継続保有銘柄の微調整リサイズ閾値 (無駄手数料抑制)
LEVERAGE: int = 10

MAKER_FEE_RATE: float = 0.0002
TAKER_FEE_RATE: float = 0.0006
POSTONLY_MAX_RETRIES: int = 3
POSTONLY_WAIT_SECONDS: float = 8.0        # Maker 待機後未約定なら成行フォールバックしてドル中立を維持

DAILY_CB_LOSS_USDT: float = 3.00          # 当日確定損益 <= -$3.00 で新規リバランス停止 (00:00 UTC リセット)
EMERGENCY_SINGLE_LEG_SL_PCT: float = 0.15 # 単銘柄 -15% 急変時の異常遮断

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
BASE_DIR: Path = Path(__file__).resolve().parent
PARENT_DIR: Path = BASE_DIR.parent
DATA_DIR: Path = BASE_DIR / "Data"
STATE_PATH: Path = DATA_DIR / "ls_state.json"
TRADES_HISTORY_PATH: Path = DATA_DIR / "trades_history.json"
HEARTBEAT_PATH: Path = DATA_DIR / "bot_heartbeat.json"
BOT1_STATE_PATH: Path = PARENT_DIR / "Data" / "bot_state.json"
BOT1_HEARTBEAT_PATH: Path = PARENT_DIR / "Data" / "bot_heartbeat.json"
