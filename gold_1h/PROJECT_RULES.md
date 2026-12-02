# プロジェクトルール：bingx_gold_1h（BingX ゴールド 1時間足ブレイクアウト2号機）

**Single Source of Truth (`PROJECT_RULES.md`)**
本ドキュメントは、`D:\python_bitcoin\motiobtc\bingx\bingx5_46\gold_1h` における BingX 無期限先物ゴールド自動売買ボット（2号機）の設計・戦略・執行・運用の唯一の仕様原本です。

---

## §1. 目的とシステム構成（1号機との完全分離）

- **目的**: BingX 無期限先物（`NCCOGOLD2USD-USDT` / 表示名 `GOLD(XAU)-USDT` 固定銘柄）を対象とした、1時間足ドンチャンブレイクアウト × MA トレーリング戦略の自動売買ボットを構築・運用する。
- **独立稼働の原則**:
  - 既存の1号機（`bingx5_46` 本体）とは完全に分離したサブディレクトリ（ローカル: `D:\python_bitcoin\motiobtc\bingx\bingx5_46\gold_1h` / VPS: `/home/ubuntu/bingx5_46/gold_1h`）・別プロセス・別状態ファイル（`gold_1h/Data/`）で稼働させる。
  - 1号機のコード・設定・ログ・状態ファイル（`bingx5_46` 親側）には一切変更・干渉を加えず、認証 JSON のみ親ディレクトリを共有読み取りする。
- **インフラ流用と純化**:
  - 1号機の BingX API 認証・署名・本番単一参照（`bookTicker` / `contracts`）・注文/キャンセル/ポジション照会・WebSocket 堅牢化・Discord 通知パターンを独立複製し、アルトコインユニバースや Market Profile（VAH/VAL/POC）計算はすべて排除する。

---

## §2. 二重安全ロック・VST デモ検証 ＆ 銘柄仕様

- **安全ロック機構 (`gold_config.py` & `bingx_gold_api.py`)**:
  - `ALLOW_LIVE_TRADING = False`（本番リアル口座 `open-api.bingx.com` への発注・キャンセル・`STOP_MARKET` を物理遮断）
  - `BINGX_IS_LIVE = False`（デフォルトは公式 VST デモ口座 `open-api-vst.bingx.com` への実 API 検証）
  - `BINGX_IS_AIR = ("--air" in sys.argv or "--mock" in sys.argv)`（`--air` 指定時のみローカル仮想シミュレーション）
- **対象銘柄仕様 (`NCCOGOLD2USD-USDT` / GOLD(XAU)-USDT)**:
  - BingX 先物取引所には `XAU-USDT` / `XAUUSDT` 名義が存在しないため、金現物連動パーペチュアル `NCCOGOLD2USD-USDT`（status=1 / VSTデモ対応確認済み / 24h連続1h足）を固定採用する。
  - `quantityPrecision = 4`, `pricePrecision = 2`, `tradeMinQuantity = 0.0006`, `tradeMinUSDT = 2.0`
  - 手数料モデル: Maker `0.02%` (`0.0002`), Taker `0.05%` (`0.0005`), 想定スリッページ片道 `0.01%` (`0.0001`)。
- **本番 API 単一参照規約（デモ・本番共通）**:
  - VST デモ運用時であっても、契約仕様（`/openApi/swap/v2/quote/contracts`）、板気配値（`/openApi/swap/v2/quote/bookTicker`）、ローソク足（`/openApi/swap/v3/quote/klines`）および WebSocket（`wss://open-api-swap.bingx.com/swap-market`）は本番公開市場を参照する。発注・キャンセル・`STOP_MARKET`・残高・ポジション照会のみ `open-api-vst.bingx.com` へ送信する。

---

## §3. 日次自動最適化フェーズ（1日1回・直近1ヶ月バックテスト）

- **実行頻度 ＆ 保有中の安全待機**:
  - 起動時および **1日1回（毎日 `00:05 JST`）** に自動実行する。
  - 最適化時刻にポジションを保有中の場合はパラメータ即時上書きを行わず、`pending_optimization = True` として安全待機し、決済完了直後に自動実行する。
- **検証データ**:
  - 直近1ヶ月分（評価窓 `720本` ＝ 30日間 ＋ 計算ウォームアップ `100本` 以上、REST 900〜1000本の確定 1h 足）を取得し、実手数料・実測スプレッド・想定スリッページを控除したバックテストを実行する。
- **コストに対するボラティリティ計算**:
  - `round_trip_cost = spread_abs + price * (entry_fee_rate + exit_fee_rate + 2 * slippage_rate)`
  - `vol_cost_ratio_1h = ATR_1h(14) / round_trip_cost` および `vol_cost_ratio_1d = ATR_1d(14) / round_trip_cost` を毎時・日次最適化で算出・記録する。
- **探索パラメータ（計60通り）**:
  1. `donchian_period`: `15, 20, 25, 30, 35, 40`（直前 N 本確定足高安 `shift(1)`）
  2. `ma_period`: `20, 30, 40, 50, 60`
  3. `ma_type`: `SMA`, `EMA`
- **選定基準 ＆ 待機ガード**:
  - `trade_count >= 3`、`PF >= 1.15`、かつ `net_pnl_usdt > 0` を満たす組の中から純利益最大（同値時は PF 優先）を採用し、`Data/optimized_params.json` に保存する。
  - 期待値不足（`PF < 1.15` 等）または `vol_cost_ratio_1h < 0.80` の場合は **新規エントリー停止（待機モード `standby = True`）** とし、Discord へ通知する。

---

## §4. データ取得・判定タイミング ＆ 売買ロジック

- **データ取得と判定タイミング**:
  - WebSocket（`NCCOGOLD2USD-USDT@kline_1h` および **`NCCOGOLD2USD-USDT@trade`**）でリアルタイム購読＋自動再接続し、市場約定を 1h バケットへ集約して専用 SQLite WAL DB（`Data/gold_orderflow.db`、`source='bingx_ws'`）へ 10秒ごとにバッチ蓄積する。
  - 起動時および日次最適化前に過去 1000h の未収録 1h 約定フローを Binance 公開 REST（`fapi/v1/klines` `XAUUSDT` 優先 / 米国 IP 制限時は `data-api.binance.vision` `PAXGUSDT` 自動フォールバック、`INSERT OR IGNORE` で既存 `bingx_ws` 実測は一切上書きしない）で補完する。
  - 判定直前に WS 進行中バケットをフラッシュの上、REST（`/openApi/swap/v3/quote/klines`）で未確定足を除外した確定 `1h` 足を同期し、`gold_orderflow.db` の確定足 `bar_dr` を因果結合する。
  - 確定足判定は **毎時 `00分05秒 JST` ごと（同一確定足 `bar_open_ms` につき1回のみ）** 実行する。
- **エントリー条件（ノーポジ時 かつ 非待機モード時のみ）**:
  - **ロング**: 直近確定足終値 `> donchian_high`（直前 `donchian_period` 本の最高値）かつ **約定フロー順方向デルタ `dir_dr = +bar_dr >= 0.05`**
  - **ショート**: 直近確定足終値 `< donchian_low`（直前 `donchian_period` 本の最安値）かつ **約定フロー順方向デルタ `dir_dr = -bar_dr >= 0.05`**
  - ※ 約定フローガード（`dir_dr >= 0.05`）は全3市場（`fapi XAUUSDT` / `fapi PAXGUSDT` / `spot PAXGUSDT`）の日次ローリング WF 検証で全市場黒字転換・最大 DD 約半減を実証した SSoT 条件として **日次30日最適化 (`run_daily_optimization`) とライブ執行の両方に統一適用 (`Opt+Live`)** する。DB 未収録・欠損（`NaN`）時は安全透過する。
- **フィルター（スパイク・スプレッド・コスト対ボラティリティ）**:
  - 直近確定足の値幅 `(high - low) >= ATR(14) * 2.5` の異常スパイク足は見送り。
  - 発注時スプレッド `> ATR(14) * 0.15` または `vol_cost_ratio_1h < 0.80` は見送り。
- **損切り（SL）と MA トレーリング利確・エグジット**:
  - **初期 SL**: ロング `max(entry_px - ATR(14) * 2.0, donchian_low)` / ショート `min(entry_px + ATR(14) * 2.0, donchian_high)`（2ATR と反対側チャネルの近い方）。取引所側へ `STOP_MARKET` (`workingType="MARK_PRICE"`) を配置する。
  - **MA トレーリング利確**: 毎時の確定足判定で採用 `ma_type` / `ma_period` の MA 値を算出し、SL を有利方向（ロングは切り上げ、ショートは切り下げ）にのみ更新する。確定足終値が MA を逆抜け（ロング `close <= MA` / ショート `close >= MA`）した場合は即座に未約定注文キャンセル後に成行決済する。**固定 TP は設けない。**

---

## §5. 資金管理・通知 ＆ VPS 運用規約

- **2号機専用固定運用枠（1号機との完全非干渉 ＆ 口座合算最大2枠共有）**:
  - 口座残高全体（1号機と共有の USDT 証拠金残高）からの比例計算は一切禁止し、2号機専用 config で固定した **1トレード想定元本 `$15.0 USDT`（レバレッジ 10 倍）** のみで数量を算出・発注する。
  - 証拠金圧迫防止のため、新規エントリー直前に取引所 API 全建玉数（自銘柄除く）および親1号機ハートビート（`../Data/bot_heartbeat.json` 読み取り専用・鮮度180秒以内）の使用枠を参照し、他ボット使用枠が **`MAX_SHARED_ACCOUNT_POSITIONS = 2`** 以上（口座合算上限到達）の場合は新規エントリーを見送る（既存保有ポジションの SL 更新・決済監視は妨げない）。
  - `avgPrice`（`/openApi/swap/v2/user/positions`）を建値参照の SSoT とし、成行決済直前には必ず全未約定注文（既存 `STOP_MARKET` 含む）をキャンセルする。
- **状態・通知管理**:
  - 状態ファイルは `Data/state_gold.json`、最適化結果は `Data/optimized_params.json`、取引履歴は `Data/trades_history.json` に永続化する。
  - Discord 通知は全件冒頭に `🥇 [BingX GOLD 2号機]` を付与して1号機と明確に識別する。
- **VPS 運用（Oracle Cloud VPS #2 / Git デプロイ厳守）**:
  - ホスト: `158.101.157.117` (`ubuntu`) / ディレクトリ: `/home/ubuntu/bingx5_46/gold_1h` / 仮想環境: `/home/ubuntu/pybot-env`
  - 1号機同様、`.py` / `.sh` の SCP 直接上書きを禁止し、`git pull origin main` ＋ 5分間隔 cron `/home/ubuntu/bingx5_46/gold_1h/check_and_restart.sh`（5世代ログ退避、`python3 -u bingx_gold_bot.py --demo --loop`）で運用する。
