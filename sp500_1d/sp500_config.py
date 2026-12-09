# -*- coding: utf-8 -*-
"""Configuration and safety interlocks for bingx_sp500_1d (Bot #3: S&P 500 Daily DipBuy EMA100 RSI2<25 ExitEMA5)."""
from __future__ import annotations

import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "Data"
LOGS_DIR = DATA_DIR / "logs"

# 二重物理安全ロック: ALLOW_LIVE_TRADING=True かつ BINGX_IS_LIVE=True まで本番リアル発注を物理遮断
ALLOW_LIVE_TRADING: bool = False
BINGX_IS_LIVE: bool = False
BINGX_IS_AIR: bool = ("--air" in sys.argv or "--mock" in sys.argv)

# 対象銘柄 (BingX 無期限先物 S&P 500 連動ペア)
SYMBOL: str = "NCSISP5002USD-USDT"
DISPLAY_SYMBOL: str = "SP500-USDT"

# 3号機専用 固定運用枠 (単発固定・ナンピンゼロ・自動ハイレバ禁止)
FIXED_NOTIONAL_USDT: float = 15.0
LEVERAGE: int = 10

# 口座合算最大同時保有枠共有 (1号機 + 2号機 + 3号機 合算で最大 2 枠厳守・先着順 / 4号機 L/S 銘柄は完全除外)
MAX_SHARED_ACCOUNT_POSITIONS: int = 2
PARENT_BOT_HEARTBEAT_FILE = BASE_DIR.parent / "Data" / "bot_heartbeat.json"
GOLD_BOT_STATE_FILE = BASE_DIR.parent / "gold_1h" / "Data" / "state_gold.json"
LS_BOT_STATE_FILE = BASE_DIR.parent / "ls_basket_12h" / "Data" / "ls_state.json"
PARENT_HEARTBEAT_STALE_SEC: int = 180

# コスト・スリッページ前提 (実手数料: Maker 0.02% / Taker 0.05%)
MAKER_FEE_RATE: float = 0.0002
TAKER_FEE_RATE: float = 0.0005
ASSUMED_SLIPPAGE_RATE: float = 0.0001

# API エンドポイント規約: 市場データ・板気配は本番単一参照 / 発注・照会はモード切替
BINGX_PUBLIC_REST_URL: str = "https://open-api.bingx.com"
BINGX_DEMO_REST_URL: str = "https://open-api-vst.bingx.com"
BINGX_LIVE_REST_URL: str = "https://open-api.bingx.com"

# 戦略 SSoT 定数 (案B: S&P 500 平日日足 EMA100上・RSI(2)<25 押し目買い / EMA5決済)
STRATEGY_NAME: str = "SP500_DIP_EMA100_RSI2"
TREND_EMA_PERIOD: int = 100              # 長期上昇トレンド判定 (平日100日 EMA)
EXIT_EMA_PERIOD: int = 5                 # 短期反発利確ライン (平日5日 EMA)
RSI_PERIOD: int = 2                      # 短期売られすぎ判定 (Wilder RSI 2)
RSI_ENTRY_THRESHOLD: float = 25.0        # エントリー閾値 (RSI2 < 25.0)
ATR_PERIOD: int = 14                     # 平日確定日足 Wilder ATR(14)
SL_ATR_MULT: float = 1.5                 # 初期 SL = max(1.5 * ATR14, entry * MIN_RISK_PCT)
MIN_RISK_PCT: float = 0.008              # 最低リスク幅 0.8%
SKIP_WEEKEND_BARS: bool = True           # UTC土日薄商い足を除外して指標計算（実市場実証必須仕様）

# Maker 指値待機・追随パラメータ (PostOnly 優先・高値追い防止)
MAKER_LIMIT_REFRESH_SEC: int = 1800      # 30分未約定で best_bid へ再配置
MAKER_LIMIT_MAX_REFRESH: int = 3         # 最大3回追随 (合計2時間TTL)
MAKER_LIMIT_TTL_SEC: int = 7200          # 2時間未約定で自動キャンセル
AIR_STRICT_PENETRATION: float = 0.0002   # AIR厳格約定貫通マージン (0.02%)

# 市場データ長 & 実行スケジュール (320日取得 -> 平日約228本で EMA100 完全収束)
CANDLE_FETCH_DAYS: int = 320
EVAL_DELAY_SEC: int = 10
LOOP_SLEEP_SEC: int = 15
HEARTBEAT_INTERVAL_SEC: int = 30
DAILY_SUMMARY_HOUR_JST: int = 9
DAILY_SUMMARY_MINUTE_JST: int = 5

# 永続化ファイルパス
STATE_FILE = DATA_DIR / "state_sp500.json"
TRADES_HISTORY_FILE = DATA_DIR / "trades_history.json"
HEARTBEAT_FILE = DATA_DIR / "bot_heartbeat.json"
CREDENTIALS_FILE = BASE_DIR / "bingx_credentials.json"
