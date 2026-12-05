# プロジェクトルール：bingx_gold_1h（BingX ゴールド 15m 東京ORB リテスト 2号機）

**Single Source of Truth (`PROJECT_RULES.md`)**
本ドキュメントは、`D:\python_bitcoin\motiobtc\bingx\bingx5_46\gold_1h` における BingX 無期限先物ゴールド自動売買ボット（2号機）の設計・戦略・執行・運用の唯一の仕様原本です。

---

## §1. 目的とシステム構成（1号機との完全分離）

- **目的**: BingX 無期限先物（`NCCOGOLD2USD-USDT` / 表示名 `GOLD(XAU)-USDT` 固定銘柄）を対象とした、**15分足 東京レンジ ORB リテスト Maker 指値 × 固定 TP 2.0R（`GOLD_ORB15M_RETEST_TP2R`）** 自動売買ボットを構築・運用する。
- **独立稼働の原則**:
  - 既存の1号機（`bingx5_46` 本体）とは完全に分離したサブディレクトリ（ローカル: `D:\python_bitcoin\motiobtc\bingx\bingx5_46\gold_1h` / VPS: `/home/ubuntu/bingx5_46/gold_1h`）・別プロセス・別状態ファイル（`gold_1h/Data/`）で稼働させる。
  - 1号機のコード・設定・ログ・状態ファイル（`bingx5_46` 親側）には一切変更・干渉を加えず、認証 JSON のみ親ディレクトリを共有読み取りする。
- **検証済み固定 SSoT 運用（日次最適化・一律約定フローガードの廃止）**:
  - 旧仕様の「日次30日60通り最適化（後追い過学習）」および「一律 `dir_dr >= +0.05` 約定フローガード（BingX 実測 `dr` 振幅との乖離）」は完全廃止する。
  - 2021〜2026年 6年間因果検証（`PAXGUSDT` 207,571本：近傍75通り 100% 黒字・IS/OOS 97.3% 同時黒字、6年純利益 `+$16.15` / `PF 1.51` / `DD $2.57`）および実戦3市場（Binance `XAUUSDT` / BingX `NCCOGOLD2USD-USDT` / Hyperliquid `xyz:GOLD`）全勝を実証した固定パラメータを SSoT として運用する。

---

## §2. 二重安全ロック・VST デモ検証 ＆ 銘柄仕様

- **安全ロック機構 (`gold_config.py` & `bingx_gold_api.py`)**:
  - `ALLOW_LIVE_TRADING = False`（本番リアル口座 `open-api.bingx.com` への発注・キャンセル・`STOP_MARKET`・`TAKE_PROFIT_MARKET` を物理遮断）
  - `BINGX_IS_LIVE = False`（デフォルトは公式 VST デモ口座 `open-api-vst.bingx.com` への実 API 検証）
  - `BINGX_IS_AIR = ("--air" in sys.argv or "--mock" in sys.argv)`（`--air` 指定時のみローカル仮想シミュレーション）
- **対象銘柄仕様 (`NCCOGOLD2USD-USDT` / GOLD(XAU)-USDT)**:
  - BingX 先物取引所には `XAU-USDT` / `XAUUSDT` 名義が存在しないため、金現物連動パーペチュアル `NCCOGOLD2USD-USDT`（status=1 / VSTデモ対応確認済み）を固定採用する。
  - `quantityPrecision = 4`, `pricePrecision = 2`, `tradeMinQuantity = 0.0006`, `tradeMinUSDT = 2.0`
  - 手数料モデル: Maker `0.02%` (`0.0002`), Taker `0.05%` (`0.0005`), 想定スリッページ片道 `0.01%` (`0.0001`)。
- **本番 API 単一参照規約（デモ・本番共通）**:
  - VST デモ運用時であっても、契約仕様（`/openApi/swap/v2/quote/contracts`）、板気配値（`/openApi/swap/v2/quote/bookTicker`）、15m ローソク足（`/openApi/swap/v3/quote/klines`）は本番公開市場を参照する。発注・キャンセル・`STOP_MARKET`・`TAKE_PROFIT_MARKET`・残高・ポジション照会のみ `open-api-vst.bingx.com` へ送信する。

---

## §3. 戦略仕様：`GOLD_ORB15M_RETEST_TP2R`（`gold_strategy.py` SSoT）

- **データ取得と判定タイミング**:
  - 本番公開 REST（`/openApi/swap/v3/quote/klines`, `interval="15m"`）を `endTime` ページネーションで遡り、過去 **40日分（約 `3,840` 本）** の確定 `15m` 足（未確定足 `time_ms + 900_000 > now_ms` を厳格除外）を取得する（`EMA(1920)` および日足 `ATR(14)` の完全収束保証）。
  - 確定足判定は **毎15分（`:00, :15, :30, :45` の `5秒` 後）** に実行し、同一確定足 `bar_open_ms` につき 1 回のみ評価する。
  - ポジション約定・決済検知および待機指値の監視はメインループ（`15秒` ごと）でも軽量監視する。
- **営業日境界 ＆ 東京レンジ定義**:
  - 営業日境界は **`07:00 JST`**（NY 引けまでを同一営業日 `trading_day_id` として扱う）。
  - **東京レンジ**: 平日 `09:00〜15:00 JST`（15m 確定足 24本、最低 3本以上有効）の最高値 `rng_hi` と最安値 `rng_lo`。
  - 土日（JST 土曜・日曜）は新規エントリー対象外とする。
- **上位足方向フィルタ (`HTF_5_20`)**:
  - 15m 確定足終値から因果算出した **`EMA(5日 = 480本)`** と **`EMA(20日 = 1,920本)`** を比較：
    - `EMA(480) > EMA(1920)`: **ロングのみ許可**
    - `EMA(480) < EMA(1920)`: **ショートのみ許可**
- **ブレイク検知 ＆ リテスト Maker 指値配置**:
  - 検知時間帯: 平日 **`15:00〜24:00 JST`**（ノーポジ・待機指値なし・当日未約定 `last_traded_day_id != cur_day_id` の場合のみ）。
  - 15m 確定足終値が `close > rng_hi`（ロング許可時）または `close < rng_lo`（ショート許可時）でブレイクを検知したら、**`rng_hi`（ロング）または `rng_lo`（ショート）へ Maker PostOnly 指値 (`type="LIMIT", timeInForce="PostOnly"`)** を配置する。
  - ※すでに現在板気配が指値水準より有利側へ押し戻しており PostOnly 交差リジェクトとなる場合は、最新 `best_bid`（ロング）/ `best_ask`（ショート）から 1ティック外側退避リトライ付きで PostOnly 配置する。
  - **待機上限 (TTL)**: 配置から **12 本（3 時間）** または営業日切替（翌 `07:00 JST`）までに未約定の場合は自動キャンセルする（未約定キャンセル時は 1 日 1 トレード枠を消費しない）。
- **固定 SL / TP 2.0R（超シンプル完結）**:
  - 日足確定足（確定済み前日までの `1D` リサンプリング）から Wilder `ATR(14)` (`atr_1d`) を因果算出。
  - リスク幅: **`risk = max(1.0 * atr_1d, entry_px * 0.008)`**（最低 `0.8%` 保証により手数料負けを構造的に防止）。
  - **初期 SL**: `entry_px - risk`（ロング） / `entry_px + risk`（ショート）➔ 約定検知直後に取引所側 **`STOP_MARKET` (`workingType="MARK_PRICE"`)** を配置。
  - **固定 TP (`2.0R`)**: `entry_px + 2.0 * risk`（ロング） / `entry_px - 2.0 * risk`（ショート）➔ 約定検知直後に取引所側 **`TAKE_PROFIT_MARKET` (`workingType="MARK_PRICE"`)** を配置。
  - 決済検知（取引所側 SL または TP 発動により建玉が消滅）時は、直ちに `cancel_all_orders()` で反対側の保護注文を必ず全キャンセルし、トレード履歴を記録・Discord 通知する。また、保護注文配置失敗時に備えたボット側 SL/TP フォールバック成行決済を維持する。
  - 途中 BE 移動・MA トレーリング・タイムアウト決済は設けない。

---

## §4. 資金管理・通知 ＆ VPS 運用規約

- **2号機専用固定運用枠（1号機との完全非干渉 ＆ 口座合算最大2枠共有）**:
  - 1トレード想定元本は **`$15.0 USDT`（レバレッジ 10 倍）** 固定。
  - 新規リテスト指値配置直前に、取引所 API 全建玉数（自銘柄除く）および親1号機ハートビート（`../Data/bot_heartbeat.json` 読み取り専用・鮮度180秒以内）の使用枠を参照し、他ボット使用枠が **`MAX_SHARED_ACCOUNT_POSITIONS = 2`** 以上の場合は見送る。
  - `avgPrice`（`/openApi/swap/v2/user/positions`）を建値参照の SSoT とし、成行決済直前には必ず `cancel_all_orders()` を実行する。
- **状態・通知管理**:
  - 状態は `Data/state_gold.json`（`position`, `pending_order`, `last_evaluated_bar_ms`, `last_traded_day_id`）、履歴は `Data/trades_history.json`、ハートビートは `Data/bot_heartbeat.json` へ保存。
  - Discord 通知は全件冒頭に `🥇 [BingX GOLD 2号機]` を付与して1号機と明確に識別する。
- **VPS 運用（Oracle Cloud VPS #2 / Git デプロイ厳守）**:
  - ホスト: `158.101.157.117` (`ubuntu`) / ディレクトリ: `/home/ubuntu/bingx5_46/gold_1h` / 仮想環境: `/home/ubuntu/pybot-env`
  - `.py` / `.sh` の SCP 直接上書きを禁止し、`git pull origin main` ＋ 5分間隔 cron `/home/ubuntu/bingx5_46/gold_1h/check_and_restart.sh`（現行デフォルト: 超軽量データ収録コレクター `python3 -u gold_data_collector.py`）で運用する。

---

## §5. 超軽量データ採取・収録専用コレクター (`gold_data_collector.py` / 脱 pandas)

- **目的**: 売買ロジック・戦略監視（EMA/ORB/ATR 計算）・発注 API・認証キー読込・`pandas` / `numpy` を一切ロードせず、Oracle VPS (1GB RAM) 上で **RSS ~15–25 MB** の超軽量プロセスとして GOLD 市場データ一式の採取・永続収録のみに専念する。
- **物理的な非取引構造**:
  - `gold_data_collector.py` は本番公開マーケットデータ（認証不要）のみを参照し、取引エンドポイント（`/openApi/swap/v2/trade/`）の呼び出しコードおよび認証情報読込を一切持たない。
  - 口座共有枠（`MAX_SHARED_ACCOUNT_POSITIONS = 2`）は 0 枠消費固定。
  - 既存の売買本体（`bingx_gold_bot.py`）は将来再開用に温存し、`DATA_ONLY_MODE = True` による二重遮断も維持する。
- **永続収録データ（3系統・無制限蓄積）**:
  1. **15m 確定足 OHLCV (`Data/gold_market_data.db` / `gold_candles_15m`)**:
     - 初回のみ直近 40日分（`3,840` 本）を補完し、以降は毎15分確定後に未収録足がある場合のみ単一非同期 GET（最新 `64` 本）で差分 UPSERT。
  2. **15m 板気配・FR・OI スナップショット (`Data/gold_market_data.db` / `gold_market_snapshots`)**:
     - 毎15分確定足タイミングで `bookTicker`（bid/ask/spread_bps）、`premiumIndex`（mark/index/funding_rate）、`openInterest` を並列取得・記録。
  3. **リアルタイム 1h 約定フロー (`Data/gold_orderflow.db` / `gold_orderflow_1h`)**:
     - `BingXGoldWS`（`kline_1h` + `@trade`）と `GoldOrderflowStore` を常駐稼働させ、欠損時は起動時にバックグラウンド補完しつつ、実測約定フロー（出来高・デルタ・大口売買）を 10秒バッチで永続収録する。
- **ハートビート・統合サマリー連携**:
  - `Data/bot_heartbeat.json` に `mode: "DATA_ONLY"`, `data_only: true`, `collector: "gold_data_collector"`, `candles_15m_rows`, `snapshots_rows`, `orderflow_rows`, `ws_connected`, `last_close`, `rss_mb` を出力し、`unified_portfolio_summary.py` 上で `📊 データ収集専用` として正常稼働表示する。
