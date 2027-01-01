# -*- coding: utf-8 -*-
"""Configuration and safety interlocks for bingx_gold_1h (Bot #2: 15m Tokyo ORB Retest TP 2.0R)."""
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
# データ収集専用モード: False で VST デモ実 API トレード稼働（--data-only 指定時のみ発注遮断）
DATA_ONLY_MODE: bool = False
DATA_ONLY_INCREMENTAL_BARS: int = 64

# 対象銘柄 (BingX 無期限先物 金現物連動ペア)
SYMBOL: str = "NCCOGOLD2USD-USDT"
DISPLAY_SYMBOL: str = "GOLD(XAU)-USDT"

# 2号機専用 運用枠 (基準 $15.0 USDT × ML動的ロット管理 [0.3334x..1.80x] = $5.0..$27.0 USDT)
FIXED_NOTIONAL_USDT: float = 15.0
LEVERAGE: int = 10

# ML ロット管理 SSoT (LR_COMPACT6_RP_V1: pure-numpy L2 LogReg x 凸型サイジング x ATRリスク均等化)
ML_SIZING_ENABLED: bool = True
ML_SIZING_MODEL_NAME: str = "LR_COMPACT6_RP_V1"
ML_PRIOR_TRADES_FILE = BASE_DIR / "ml_prior_trades_paxg_6y.json"
ML_REG_C: float = 0.20
ML_LOT_MIN_RAW: float = 0.30
ML_LOT_MAX_RAW: float = 1.90
ML_CONVEX_GAMMA: float = 1.50
ML_RP_CLIP_MIN: float = 0.55
ML_RP_CLIP_MAX: float = 1.65
ML_FINAL_MULT_MIN: float = 0.3334   # $5.00 on $15.0 base (BingX min ~$2.16 safely cleared)
ML_FINAL_MULT_MAX: float = 1.80     # $27.00 on $15.0 base
ML_MIN_TRAIN_SAMPLES: int = 50

# 口座合算最大同時保有枠共有 (1号機 + 2号機 + 3号機 合算で最大 2 枠厳守 / 4号機 L/S 銘柄は完全除外)
MAX_SHARED_ACCOUNT_POSITIONS: int = 2
PARENT_BOT_HEARTBEAT_FILE = BASE_DIR.parent / "Data" / "bot_heartbeat.json"
SP500_BOT_STATE_FILE = BASE_DIR.parent / "sp500_1d" / "Data" / "state_sp500.json"
LS_BOT_STATE_FILE = BASE_DIR.parent / "ls_basket_12h" / "Data" / "ls_state.json"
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

# 新戦略 SSoT 定数 (案3: 15m 東京レンジ ORB リテスト Maker × 固定 TP 2.0R)
STRATEGY_NAME: str = "GOLD_ORB15M_RETEST_TP2R"
TIMEFRAME_MIN: int = 15
TRADING_DAY_ANCHOR_HOUR_JST: int = 7     # 営業日境界 (07:00 JST)
TOKYO_START_HOUR_JST: int = 9            # 東京レンジ開始 (09:00 JST)
TOKYO_END_HOUR_JST: int = 15             # 東京レンジ終了 / ブレイク検知開始 (15:00 JST)
ENTRY_END_HOUR_JST: int = 24             # ブレイク検知終了 (24:00 JST)
EMA_FAST_DAYS: int = 5                   # 5日 EMA (15m × 480本)
EMA_SLOW_DAYS: int = 20                  # 20日 EMA (15m × 1920本)
DAILY_ATR_PERIOD: int = 14               # 確定日足 Wilder ATR(14)
SL_ATR_1D_MULT: float = 1.0              # 初期 SL = max(1.0 * atr_1d, px * MIN_RISK_PCT)
MIN_RISK_PCT: float = 0.008              # 最低リスク幅 0.8% (手数料負け防止)
TP_R_MULT: float = 2.0                   # 固定 TP = +2.0R
RETEST_TTL_BARS: int = 12                # リテスト指値待機上限 (15m × 12本 = 3時間)
RETEST_STRICT_PENETRATION: float = 0.0002  # AIR厳格約定貫通マージン (0.02%)
MIN_TOKYO_RANGE_BARS: int = 3            # 東京レンジ最小有効本数
SKIP_WEEKEND: bool = True                # 土日 (JST) 新規エントリー除外
MAX_TRADES_PER_DAY: int = 1              # 1営業日最大1約定

# 市場データ長 & 実行スケジュール (40日分 = 3840本で EMA1920 完全収束保証)
CANDLE_FETCH_BARS_15M: int = 3840
EVAL_DELAY_SEC: int = 5
LOOP_SLEEP_SEC: int = 15
HEARTBEAT_INTERVAL_SEC: int = 30

# 旧仕様後方互換定数 (既存テスト参照用)
DONCHIAN_PERIODS = (15, 20, 25, 30, 35, 40)
MA_PERIODS = (20, 30, 40, 50, 60)
MA_TYPES = ("SMA", "EMA")
ATR_PERIOD: int = 14
SPIKE_ATR_MULT: float = 2.5
SPREAD_ATR_MAX_RATIO: float = 0.15
INIT_SL_ATR_MULT: float = 2.0
MIN_PF: float = 1.15
MIN_TRADES_OPT: int = 3
MIN_VOL_COST_RATIO_1H: float = 0.80
MIN_DIR_DELTA_RATIO: float = 0.05
ORDERFLOW_DB_PATH = DATA_DIR / "gold_orderflow.db"
ORDERFLOW_BACKFILL_HOURS: int = 1000
ORDERFLOW_FLUSH_INTERVAL_SEC: float = 10.0
ORDERFLOW_RETENTION_DAYS: int = 120
OPT_LOOKBACK_HOURS: int = 720
OPT_WARMUP_HOURS: int = 100
CANDLE_FETCH_LIMIT: int = 1000
DAILY_OPTIMIZE_HOUR_JST: int = 0

# 永続化ファイルパス
STATE_FILE = DATA_DIR / "state_gold.json"
OPTIMIZED_PARAMS_FILE = DATA_DIR / "optimized_params.json"
TRADES_HISTORY_FILE = DATA_DIR / "trades_history.json"
HEARTBEAT_FILE = DATA_DIR / "bot_heartbeat.json"
MARKET_DATA_DB_PATH = DATA_DIR / "gold_market_data.db"
CREDENTIALS_FILE = BASE_DIR / "bingx_credentials.json"
