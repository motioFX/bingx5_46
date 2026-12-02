# -*- coding: utf-8 -*-
"""Configuration and safety interlocks for bingx_gold_1h (Bot #2)."""
from __future__ import annotations

import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "Data"
LOGS_DIR = DATA_DIR / "logs"

# 二重物理安全ロック: ALLOW_LIVE_TRADING=True かつ BINGX_IS_LIVE=True まで本番発注を遮断
ALLOW_LIVE_TRADING: bool = False
BINGX_IS_LIVE: bool = False
BINGX_IS_AIR: bool = ("--air" in sys.argv or "--mock" in sys.argv)

# 対象銘柄 (BingX 無期限先物 金現物連動ペア)
SYMBOL: str = "NCCOGOLD2USD-USDT"
DISPLAY_SYMBOL: str = "GOLD(XAU)-USDT"

# 2号機専用 固定運用枠 (1号機残高と干渉させないため固定想定元本を使用)
FIXED_NOTIONAL_USDT: float = 15.0
LEVERAGE: int = 10

# 口座合算最大同時保有枠共有 (1号機 + 2号機 合算で最大 2 枠厳守)
MAX_SHARED_ACCOUNT_POSITIONS: int = 2
PARENT_BOT_HEARTBEAT_FILE = BASE_DIR.parent / "Data" / "bot_heartbeat.json"
PARENT_HEARTBEAT_STALE_SEC: int = 180

# コスト・スリッページ前提 (実手数料: Maker 0.02% / Taker 0.05%)
MAKER_FEE_RATE: float = 0.0002
TAKER_FEE_RATE: float = 0.0005
ASSUMED_SLIPPAGE_RATE: float = 0.0001  # 片道想定スリッページ

# API エンドポイント規約: 市場データは本番単一参照 / 発注・照会はモード切替
BINGX_PUBLIC_REST_URL: str = "https://open-api.bingx.com"
BINGX_DEMO_REST_URL: str = "https://open-api-vst.bingx.com"
BINGX_LIVE_REST_URL: str = "https://open-api.bingx.com"
BINGX_WS_URL: str = "wss://open-api-swap.bingx.com/swap-market"

# 日次最適化探索グリッド (6 * 5 * 2 = 60通り)
DONCHIAN_PERIODS = (15, 20, 25, 30, 35, 40)
MA_PERIODS = (20, 30, 40, 50, 60)
MA_TYPES = ("SMA", "EMA")

# 戦略・フィルター・リスク管理定数
ATR_PERIOD: int = 14
SPIKE_ATR_MULT: float = 2.5
SPREAD_ATR_MAX_RATIO: float = 0.15
INIT_SL_ATR_MULT: float = 2.0
MIN_PF: float = 1.15
MIN_TRADES_OPT: int = 3
MIN_VOL_COST_RATIO_1H: float = 0.80
MIN_DIR_DELTA_RATIO: float = 0.05  # 実証最適値 (Opt+Live統一: Long bar_dr>=+0.05 / Short bar_dr<=-0.05)

# 約定フロー蓄積設定 (2号機専用 WAL DB)
ORDERFLOW_DB_PATH = DATA_DIR / "gold_orderflow.db"
ORDERFLOW_BACKFILL_HOURS: int = 1000
ORDERFLOW_FLUSH_INTERVAL_SEC: float = 10.0
ORDERFLOW_RETENTION_DAYS: int = 120

# 市場データ長 & 実行スケジュール
OPT_LOOKBACK_HOURS: int = 720  # 30日
OPT_WARMUP_HOURS: int = 100
CANDLE_FETCH_LIMIT: int = 1000
DAILY_OPTIMIZE_HOUR_JST: int = 0
EVAL_DELAY_SEC: int = 5
LOOP_SLEEP_SEC: int = 15
HEARTBEAT_INTERVAL_SEC: int = 30

# 永続化ファイルパス
STATE_FILE = DATA_DIR / "state_gold.json"
OPTIMIZED_PARAMS_FILE = DATA_DIR / "optimized_params.json"
TRADES_HISTORY_FILE = DATA_DIR / "trades_history.json"
HEARTBEAT_FILE = DATA_DIR / "bot_heartbeat.json"
CREDENTIALS_FILE = BASE_DIR / "bingx_credentials.json"
