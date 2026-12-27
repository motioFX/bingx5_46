# -*- coding: utf-8 -*-
"""Fixed SSoT configuration for BingX Bot #4 (ls_basket_12h: Next-Gen E7 Asymmetric Equal-Weight L:OF720 / S:+VKER720 VT25 Hyst6->9 / 12h)."""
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
BINANCE_FAPI_FR_URL: str = "https://fapi.binance.com/fapi/v1/fundingRate"
BINANCE_FAPI_EXCHANGE_INFO_URL: str = "https://fapi.binance.com/fapi/v1/exchangeInfo"
BINANCE_FAPI_TICKER_24H_URL: str = "https://fapi.binance.com/fapi/v1/ticker/24hr"

# ---------------------------------------------------------------------------
# Strategy SSoT (2021-2026 6年・180銘柄全12位相検証済み E7-ASYM-EQ + PLAN4 + B2 + G10 + S>=90d)
# ---------------------------------------------------------------------------
STRATEGY_NAME: str = "E7_ASYM_EQ_PLAN4_B2_G10_S90d_12h"
WEIGHT_SCHEME: str = "EQUAL"  # "EQUAL": 完全等金額(1/K=16.7%, 単一銘柄偏重ゼロ) / "INV_VOL": 旧逆ボラ加重(比較互換用)

# 検証済み 59 アルト（BingX 本番 59/59 上場・VST デモ 58/59 上場；稼働先非上場銘柄は実行時に自動除外）
UNIVERSE_SYMBOLS: List[str] = [
    "1000BONK-USDT", "1000PEPE-USDT", "1000SHIB-USDT", "AAVE-USDT", "ACT-USDT",
    "ADA-USDT", "AGT-USDT", "ALGO-USDT", "APE-USDT", "APT-USDT",
    "ARB-USDT", "AVAX-USDT", "BCH-USDT", "BIGTIME-USDT", "BNB-USDT",
    "CKB-USDT", "COMP-USDT", "CRV-USDT", "DASH-USDT", "DOGE-USDT",
    "DOT-USDT", "ENA-USDT", "ETC-USDT", "ETHFI-USDT", "FARTCOIN-USDT",
    "FET-USDT", "FIL-USDT", "HBAR-USDT", "HYPE-USDT", "ICP-USDT",
    "INIT-USDT", "INJ-USDT", "JUP-USDT", "LINK-USDT", "LTC-USDT",
    "MEME-USDT", "NEAR-USDT", "ONDO-USDT", "OP-USDT", "PARTI-USDT",
    "PENGU-USDT", "PORTAL-USDT", "QNT-USDT", "RENDER-USDT", "SOL-USDT",
    "STRK-USDT", "SUI-USDT", "TAO-USDT", "TIA-USDT", "TRX-USDT",
    "UNI-USDT", "VVV-USDT", "WIF-USDT", "WLD-USDT", "XLM-USDT",
    "XMR-USDT", "XRP-USDT", "ZEC-USDT", "ZRO-USDT",
]

# 非対称直交ウィンドウ (完全因果・確定 1h 足 + 確定 FR)
# Long  : KER168 + OF720 + FR_CARRY168 (3因子)
# Short : KER168 + OF720 + FR_CARRY168 + VKER720 (4因子: 出来高加重30日効率比で薄商い踏み上げを回避)
KER_LOOKBACK_HOURS: int = 168
OF_LOOKBACK_HOURS: int = 720     # 30日累積オーダーフロー
VKER_LOOKBACK_HOURS: int = 720   # 30日出来高加重トレンド効率比: sum(qv*r) / sum(qv*|r|)
FR_LOOKBACK_HOURS: int = 168
VOL_LOOKBACK_HOURS: int = 72
MOM_LOOKBACK_HOURS: int = 168    # 補助ログ・後方互換参照用
ASYM_SHORT_VKER_ENABLED: bool = True
MIN_REQUIRED_BARS: int = 721     # 720hリターン算出に 721本必須
CANDLE_FETCH_HOURS: int = 760    # 720h + 安全マージン40本 (Binance limit=1000 内で追加APIコールゼロ)
FR_FETCH_LIMIT: int = 60         # 4h周期銘柄でも直近168h(42件)以上を確実に網羅

# ヒステリシス選定 (6L+6S, 9位圏内維持: $100基準でも1銘柄平均$15・VT25最小0.45x時もK劣化ゼロ)
TOP_K: int = 6
HYST_EXIT_K: int = 9
MIN_VALID_SYMBOLS: int = 24
DYNAMIC_F7_LOCK: bool = True

# 12h リバランス時刻 (05:05 / 17:05 UTC = 14:05 / 02:05 JST: ロンドンクローズ直後プラトー帯)
REBALANCE_UTC_HOURS: Tuple[int, ...] = (5, 17)
REBALANCE_UTC_MINUTE: int = 5
LOOP_POLL_SECONDS: int = 60
HOURLY_REPORT_ENABLED: bool = False  # 毎時通知は unified_portfolio_summary.py --hourly へ一本化
HOURLY_REPORT_JST_MINUTE: int = 1

# ---------------------------------------------------------------------------
# Position Sizing ($100 基準残高連動 + 初期実弾上限 $100 + VT25 動的ボラターゲット + 完全等金額), Costs & Safety Guards
# ---------------------------------------------------------------------------
BASE_EQUITY_USDT: float = 100.0           # スタート基準資金 $100 (VSTデモ/AIR複利追跡の初期残高)
LIVE_SYNC_EXCHANGE_EQUITY: bool = True    # 本番(LIVE)稼働時のみ口座実残高(USDT)へ建玉サイズ・CB基準を自動連動 (DEMO/AIRでは無効)
LIVE_EQUITY_CAP_USDT: float = 100.0       # 本番初期実弾の安全上限キャップ ($100.0; 0.0で上限解除)
SYNC_EXCHANGE_FUNDING_FEE: bool = True    # リバランス時に BingX /user/income から 4号機保有銘柄の確定 FUNDING_FEE を自動同期
GRADUATION_TARGET_SLOTS: int = 28         # 本番卒業観察目標スロット数 (14日間 x 2回/日 = 28スロット)
DEFAULT_SIDE_LEVERAGE: float = 0.90       # VT25 ウォームアップ中の標準片側レバ (片側 $90 = 6L均一 $15.0)
SIDE_NOTIONAL_USDT: float = 90.0          # 後方互換デフォルト基準値
MIN_LEG_NOTIONAL_USDT: float = 5.5        # BingX 全59銘柄最小注文額($2-$5)クリア保証
RESIZE_DIFF_THRESHOLD_USDT: float = 2.5   # 継続保有銘柄の最小リサイズ絶対閾値
RESIZE_DIFF_PCT: float = 0.20             # 継続保有銘柄の比率リサイズ閾値 (20%未満スキップで回転費抑制)
LEVERAGE: int = 10

# 動的サイジングモード切替 ("PLAN4": 次期本番仕様 0.90×BTC14d×Squeeze×Sh28 / "VT25": 旧14日ボラターゲット / "PLAN3_EDGE" / "PLAN3_E1")
SIZING_MODE: str = "PLAN4"

# 動的ボラティリティ・ターゲティング (VT25: 14日=28スロットの因果実現ボラで自動伸縮)
VOL_TARGET_ENABLED: bool = True
VOL_TARGET_ANNUAL: float = 0.25
VOL_TARGET_LOOKBACK_SLOTS: int = 28       # 14日間 (28 x 12h)
VOL_TARGET_MIN_SLOTS: int = 14            # 7日間蓄積後から動的制御開始
VOL_TARGET_MIN_SIDE_LEV: float = 0.45
VOL_TARGET_MAX_SIDE_LEV: float = 1.20

# 次期動的サイジング ★案3単体 (PLAN3_EDGE: 6年全12位相12/12全勝・CAGR 177.6%・DD 22.5%・Calmar 7.87 検証済み)
# ※ 2週間テスト完了後に SIZING_MODE = "PLAN3_EDGE" へ1行切替で即時有効化可能
PLAN3_BASE_LEV: float = 0.78
PLAN3_MIN_SIDE_LEV: float = 0.35
PLAN3_MAX_SIDE_LEV: float = 1.15
PLAN3_BTC_SYMBOL: str = "BTC-USDT"
PLAN3_BTC_LOOKBACK_HOURS: int = 336       # BTC 14日リターン (336h確定足)
PLAN3_BTC_RET_LOW: float = -0.10
PLAN3_BTC_RET_HIGH: float = 0.10
PLAN3_BTC_MULT_LOW: float = 0.45
PLAN3_BTC_MULT_HIGH: float = 1.30
PLAN3_SQZ_RET24_LOW: float = 0.02         # 24h全アルト中央値リターン急反発ブレーキ開始 (+2%)
PLAN3_SQZ_RET24_HIGH: float = 0.08        # 24h急反発ブレーキ最大 (+8%)
PLAN3_SQZ_RET24_CUT: float = 0.35
PLAN3_SQZ_FR24_LOW: float = -0.0010       # ショート候補最小24h累積FR警戒開始 (-0.10%)
PLAN3_SQZ_FR24_HIGH: float = -0.0050      # ショート候補最小24h累積FR警戒最大 (-0.50%)
PLAN3_SQZ_FR24_CUT: float = 0.35
PLAN3_SQZ_FLOOR: float = 0.50
PLAN3_SH_LOOKBACK_SLOTS: int = 28         # 直近14日 (28スロット) 実現Sharpe
PLAN3_SH_MIN_SLOTS: int = 14              # 7日ウォームアップ未満は 1.0x 中立
PLAN3_SH_LOW: float = -2.0
PLAN3_SH_HIGH: float = 4.0
PLAN3_SH_MULT_LOW: float = 0.70
PLAN3_SH_MULT_HIGH: float = 1.25

# 次期動的サイジング ★案4【第一候補】(PLAN4: 0.90×BTC14d×Squeeze×Sh28, 0.35-1.20x, ETH依存ゼロの3因子SSoT)
# ※ 2021-2026-12-23 全12位相12/12全勝・MedCAGR 209.9%・MedDD -28.5%・MedCalmar 7.17・MedSharpe 2.53・16bps Calmar 4.26
# ※ MaxDD -30.5% のため初期移行時は現行 MAX_DD_KILL_SWITCH_PCT=0.25 維持で安全確認する
# ※ 2週間テスト完了後に SIZING_MODE = "PLAN4" へ1行切替（または --sizing-mode plan4）で即時有効化可能
PLAN4_BASE_LEV: float = 0.90
PLAN4_MIN_SIDE_LEV: float = 0.35
PLAN4_MAX_SIDE_LEV: float = 1.20

# 次期動的サイジング ★E1 (PLAN3_E1: 現行Plan3 × BTC+ETH 7日トレンド効率比 abs KER168 ブースト専用)
# ※ 2021-2026-12-23 全12位相12/12全勝・12位相MedCAGR 208.4%・MedCalmar 7.28・MinCalmar 5.77・16bps Calmar 4.28 検証済み
# ※ MaxDD -30.7% のため初期移行時は現行 MAX_DD_KILL_SWITCH_PCT=0.25 維持で安全確認する
# ※ 2週間テスト完了後に SIZING_MODE = "PLAN3_E1" へ1行切替（または --sizing-mode plan3_e1）で即時有効化可能
PLAN3_E1_ETH_SYMBOL: str = "ETH-USDT"
PLAN3_E1_KER_LOOKBACK_HOURS: int = 168    # BTC+ETH 7日トレンド効率比 (168h確定足 = 169本必要)
PLAN3_E1_KER_LOW: float = 0.08            # ブースト開始閾値 (<=0.08は 1.00x 中立・現行Plan3と同一)
PLAN3_E1_KER_HIGH: float = 0.18           # 最大ブースト到達閾値 (>=0.18で 1.35x)
PLAN3_E1_MULT_LOW: float = 1.00           # ブースト専用下限 (レンジでも下げない)
PLAN3_E1_MULT_HIGH: float = 1.35          # ブースト上限倍率
PLAN3_E1_MAX_SIDE_LEV: float = 1.35       # トレンド発生時のみ片側レバ上限を 1.35x まで解放

# ---------------------------------------------------------------------------
# Next-Gen Dynamic Universe (★B2) + Fresh-Listing Vitality Gate (★G10) + Asymmetric Short Age Guard (S>=90d)
# ※ 2026-12-27 02:05 JST の 28/28 卒業監査 PASS 完了に伴い、VST デモ実 API 検証として有効化 (ALLOW_LIVE_TRADING=False 維持)
# ---------------------------------------------------------------------------
DYNAMIC_UNIVERSE_ENABLED: bool = True                   # True または --dynamic-universe で月次30日日次中央値Top80を有効化
DYNAMIC_UNIVERSE_TOP_N: int = 80                        # 月次選定上位銘柄数 (★B2 実証最適値: 80)
DYNAMIC_UNIVERSE_MIN_AGE_DAYS: float = 30.0             # ユニバース採用最小上場日数 (30日未満除外)
DYNAMIC_UNIVERSE_MED_DAYS: int = 30                     # 日次出来高中央値の集計日数 (確定1d足30本)
DYNAMIC_UNIVERSE_MIN_24H_PREFILTER_USD: float = 1_000_000.0  # API負荷軽減用の事前足切り ($1M/day未満除外)
DYNAMIC_UNIVERSE_PREFILTER_LIMIT: int = 160             # 24h出来高上位160候補について30日中央値を厳密計算

# 非対称ショート上場日数ガード (★F: L>=30d / S>=90d; 180銘柄12位相 MedCalmar 5.95 / MedOOS 2.03 / 2026 +463.3%)
ASYM_SHORT_MIN_AGE_ENABLED: bool = True                 # True または --short-min-age でショートのみ上場90日未満を除外
SHORT_MIN_LISTING_AGE_DAYS: float = 90.0

# 新規上場アルファ供給 稼働前提ゲート (★G10: Top80内の30-180日 & 日次中央値出来高>=$10M銘柄数 HV10_Fr180)
FRESH_LISTING_GATE_ENABLED: bool = True                 # True または --fresh-gate で 0->0.0x停止 / 1->0.5x半減 / 2+->1.0x通常 を実効化
FRESH_LISTING_MONITOR_ENABLED: bool = True              # ゲート無効時も読み取り専用で HV10_Fr180 / BN_new90d を監視・Discord表示
FRESH_LISTING_MIN_AGE_DAYS: float = 30.0
FRESH_LISTING_MAX_AGE_DAYS: float = 180.0
FRESH_LISTING_MIN_MED_DAILY_VOL_USD: float = 10_000_000.0
FRESH_LISTING_SCARCE_MULT: float = 0.50                 # HV10_Fr180 == 1 の減速倍率
FRESH_LISTING_DRY_MULT: float = 0.0                     # HV10_Fr180 == 0 の待機倍率 (0.0x = 全決済＆新規停止)

MAKER_FEE_RATE: float = 0.0002
TAKER_FEE_RATE: float = 0.0006
EXECUTION_MODE: str = "MARKET"                        # "MARKET": 決済・新規とも即成行統一 / "POSTONLY": 並列PostOnly追随
MARKET_SPREAD_GUARD_PCT: float = 0.005                # 異常スプレッド閾値 (0.5% = 50bps 超時は最良PostOnly指値で待機)
MARKET_SPREAD_GUARD_USE_LIMIT: bool = True            # 異常スプレッド待機中に最良指値(PostOnly)を置いて約定を狙う
MARKET_SPREAD_WAIT_MAX_SECONDS: float = 60.0          # 異常スプレッド時の最大待機時間 (60秒) ➔ 収束後または上限で未約定残を成行執行
MARKET_SPREAD_POLL_SECONDS: float = 3.0               # 異常スプレッド監視＆最良指値更新間隔 (3秒)
POSTONLY_MAX_RETRIES: int = 3
POSTONLY_WAIT_SECONDS: float = 600.0                  # POSTONLYモード時の新規追随上限 (10分)
POSTONLY_CHASE_INTERVAL_SECONDS: float = 60.0         # POSTONLYモード時の新規追随間隔 (60秒)
POSTONLY_CLOSE_MAX_WAIT_SECONDS: float = 300.0        # POSTONLYモード時の決済追随上限 (5分)
POSTONLY_CLOSE_CHASE_INTERVAL_SECONDS: float = 10.0   # POSTONLYモード時の決済追随間隔 (10秒)
POSTONLY_POLL_SECONDS: float = 10.0                   # POSTONLYモード時の約定監視間隔 (10秒)
POSTONLY_MAX_SPREAD_PCT: float = 0.02                 # 板スプレッド 2% 超の異常気配ガード
POSTONLY_PARALLEL_MAKER_CLOSE: bool = False           # MARKET統一時は False (POSTONLY切替時のみ有効)

# リスク管理 (6年監査の反例に基づき通常単銘柄-15% SLは標準無効化、異常破綻ハードキャップ+ポートフォリオMTM CB/DDキルスイッチで制御)
DAILY_CB_LOSS_PCT: float = 0.10           # 当日MTM損失 <= -10% (確定+含み損) で全建玉フラット化＋停止
DAILY_CB_LOSS_USDT: float = 10.0
MAX_DD_KILL_SWITCH_PCT: float = 0.25      # 口座MTMピーク比 -25% 到達で全建玉フラット化＋自動停止
EMERGENCY_SINGLE_LEG_SL_ENABLED: bool = False
EMERGENCY_SINGLE_LEG_SL_PCT: float = 0.35 # 旧設定互換用 (通常SLは無効)
CATASTROPHIC_HARD_CAP_ENABLED: bool = True
CATASTROPHIC_SINGLE_LEG_LOSS_PCT: float = 0.45  # 単銘柄異常暴騰/暴落 (-45%) 緊急破綻ハードキャップ
DELTA_IMBALANCE_MAX_RATIO: float = 0.25   # 片張り不均衡閾値 |Long-Short|/target > 25% で自動中立化/全決済
MAX_SINGLE_ORDER_NOTIONAL_USDT: float = 500.0   # 1注文あたり想定元本ハード上限 (Fetalia_lumin バックエンドガード)
MARGIN_SAFETY_MULTIPLIER: float = 1.25    # 発注前 availableMargin 必要証拠金安全倍率
STALE_CANDLE_GUARD_ENABLED: bool = True
STALE_CANDLE_MAX_AGE_SECONDS: float = 900.0     # 最新確定1h足クローズ鮮度上限 (15分)
CROSS_EXCHANGE_FR_DIVERGENCE_WARN_BPS: float = 5.0  # Binance vs BingX 8h換算FR乖離警告閾値 (5bps = 年率約55%)
AUDIT_MAX_ONE_WAY_COST_BPS: float = 8.5   # Stage 1 実効片道総コスト合格ライン (PROJECT_RULES §10 準拠)

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
BASE_DIR: Path = Path(__file__).resolve().parent
PARENT_DIR: Path = BASE_DIR.parent
DATA_DIR: Path = BASE_DIR / "Data"
STATE_PATH: Path = DATA_DIR / "ls_state.json"
TRADES_HISTORY_PATH: Path = DATA_DIR / "trades_history.json"
HEARTBEAT_PATH: Path = DATA_DIR / "bot_heartbeat.json"
REBALANCE_AUDIT_JSONL_PATH: Path = DATA_DIR / "ls_rebalance_audit.jsonl"
DYNAMIC_UNIVERSE_STATE_PATH: Path = DATA_DIR / "dynamic_universe_state.json"
BOT1_STATE_PATH: Path = PARENT_DIR / "Data" / "bot_state.json"
BOT1_HEARTBEAT_PATH: Path = PARENT_DIR / "Data" / "bot_heartbeat.json"
