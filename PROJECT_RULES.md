# bingx5_46 BingX USDT無期限先物 自動売買ボット 公式運用・開発仕様書 (PROJECT_RULES)

**Single Source of Truth (`PROJECT_RULES.md`)**
本ドキュメントは、`d:\python_bitcoin\motiobtc\bingx\bingx5_46`（BingX USDT無期限先物 自動売買ボット / 決済通貨: `USDT`）における取引ロジック、SQLite データレイク、2段階ウォークフォワード OOS、3窓全体地合い＆2日振れ幅ゲート、発注執行・リスク管理、およびサーバー運用に関する唯一の仕様原本です。すべてのコード変更・テスト・デプロイは本仕様に完全準拠して実施します。
コアアルゴリズム（**F7 Two-Pillar 戦略体系 C7 オーダーフロー拡張仕様**: `F7_30mNoEU_Amp2d_S8bNoExhDisp2d_WF90d_OF`）は、C4 仕様（`hype5_45` 共通 SSoT）に 2021〜2026年全6年因果実証済みの市場約定フローガード（4条件）を統合した単一 SSoT（`strategy_f7_two_pillar.py`）とし、取引基盤として **BingX USDT無期限先物** および **BingX 公式 VST デモ口座（実 API 発注検証）** に特化しています。

---

## §0. システム全体像・起動シーケンス ＆ 二重安全ロック (`ALLOW_LIVE_TRADING`)

### 0.1 二重安全ロック ＆ VST デモ実 API 検証モード
[`bingx5_46_1futures_limit.py`](./bingx5_46_1futures_limit.py) および [`bingx5_46_2api.py`](./bingx5_46_2api.py) 冒頭のフラグで口座・実行モードを厳密に制御する：

```python
ALLOW_LIVE_TRADING = False  # 本番リアル口座への発注・キャンセル・STOP_MARKET を物理遮断
BINGX_IS_LIVE = False       # False: VSTデモ (open-api-vst.bingx.com) / True: 本番 (open-api.bingx.com)
BINGX_IS_AIR = ("--air" in sys.argv or "--mock" in sys.argv)  # False: 実API発注 / True: 仮想AIR
```

- **二重物理ロック**: 本番リアル発注（`open-api.bingx.com`）へ切り替える際は、`ALLOW_LIVE_TRADING = True` かつ `BINGX_IS_LIVE = True`（かつ非 AIR）の両方が揃う構造を維持し、誤発注を構造的に防止する。
- **VST デモ実 API 検証スタイル**: デフォルトでは BingX 公式 VST デモ口座（`https://open-api-vst.bingx.com`）に対して実際に REST API 発注・PostOnly キャンセル・`STOP_MARKET` 保険逆指値配置・ポジション照会・`/openApi/swap/v2/user/income` 損益同期を実行し、リアルタイム検証を行う。
- **共通投資枠 (`$15.0 USDT`) ＆ 米国時間24h稼働**: デモ・本番ともに 1枠基準サイズを `BINGX_TARGET_POSITION_VALUE_USDT = 15.0` USDT に統一し、`ALLOW_NY_SESSION_LIVE = True` により 24時間稼働してバックテスト（`WalkForwardConfig.position_cost_usdt = 15.0`）と 1:1 一致させる。

### 0.2 全体動作シーケンス（起動 ➔ 30秒リアルタイム監視ループ）
本システムは Oracle Cloud VPS #2 上で `python3 -u bingx5_46_1futures_limit.py --demo --loop --skip-history` として常駐稼働する自律 MTF ボットである。

```mermaid
flowchart TD
    subgraph Phase0 ["Phase 0: 起動 & 安全ロック初期化"]
        P0_1["プロセス起動 (python3 -u bingx5_46_1futures_limit.py --demo --loop)"] --> P0_2["TeeLogger 初期化 (端末 + bot_output.log + 日次ログ)"]
        P0_2 --> P0_3["二重安全ロック確認 (ALLOW_LIVE_TRADING=False / VSTデモ実API)"]
        P0_3 --> P0_4["Discord 起動バナー送信 (force_send=True)"]
    end

    subgraph PhaseA ["Phase A: データレイク同期 & F7 スクリーニング初期化"]
        P0_4 --> PA_1["データレイク (bingx_lake.db) 差分無制限蓄積 (5m SSoT -> 15m/30m/1h/4h) + OI/FR"]
        PA_1 --> PA_2["14d/7d/2d ノーマライズチャート3枚出力 & 3窓地合い判定 (23票) + 2日振れ幅(Amp2d/Disp2d)算出"]
        PA_2 --> PA_3["F7 状態確定: market_state.json / h3b_wf90d_state.json / 中堅18アルト監視構築"]
        PA_3 --> PA_4["既存保有ポジション監査 (avgPrice参照 / Graceful Exit 引継ぎ)"]
        PA_4 --> PA_5["起動時 取引所API同期 10日PnL(Clean/Detail 2枚) & 14日BT vs 実運用レポート送信"]
        PA_5 --> PA_6["bingx_ws_manager WebSocket 接続 (wss://open-api-swap.bingx.com/swap-market / >=4,800本シード)"]
    end

    subgraph PhaseB ["Phase B: 30秒リアルタイム監視ループ"]
        PA_6 --> PB_Loop["メイン常駐ループ (30秒サイクル / asyncio.sleep(30))"]

        subgraph PhaseB1 ["正時タスク (00:00〜00:05 JST) & 4h定期スクリーニング"]
            PB_Loop --> PB1_1["毎時00分: OI/FR スナップショット蓄積 & 軽量1h地合い更新 (地合い反転時のみPhase C即時発動)"]
            PB1_1 --> PB1_2["4時間定期枠 (01/05/09/13/17/21 JST): レイクWF & F7再評価 (01/09/17節目のみチャート/バナー送信)"]
            PB1_2 --> PB1_3["毎時サマリーテーブル送信 (3カラム統一 + F7状態行) / 09:00 JST 日次14d比較 / 月初月次レポート"]
        end

        subgraph PhaseB2 ["Phase B2: ポジション監視 & F7 SSoT 決済 (30秒ごと)"]
            PB_Loop --> PB2_1["建値取得 (avgPrice) & Soft Exit 判定 (Pillar1: TP/ATR-SL/FlipBE(SELL)/24h, Pillar2: S8bトレール/FlipBE(BUY)/120h)"]
            PB2_1 --> PB2_2["取引所ネイティブ STOP_MARKET (MARK_PRICE / 0.35%外側クッション / ラチェット更新) 同期"]
            PB2_2 -- "決済発動時" --> PB2_3["未約定指値全キャンセル -> 成行決済 -> 決済軌跡チャート & /user/income 損益同期"]
        end

        subgraph PhaseB3 ["Phase B3: F7 Two-Pillar ゲート判定 & Maker PostOnly 追随 (30秒ごと)"]
            PB_Loop --> PB3_1{"F7 地合い & 2日振れ幅ゲート"}
            PB3_1 -- "Pillar 1: ULTRA_BUY or (BUY & Amp2d>=11%) & 非EU(16-22JST)" --> PB3_L["val_poc_30m (30m足) 候補競合裁定 (vol_ratio DESC)"]
            PB3_1 -- "Pillar 2: SELL & Disp2d>=5% & WF90d ACTIVE" --> PB3_S["h3b_squeeze_1h (1h足 + NoExh) 候補競合裁定 (vol_ratio DESC)"]
            PB3_L --> PB3_Ord["空き枠確認 (MAX_ACTIVE_POSITIONS=2 / CB -$1.50) -> 本番bookTicker参照 PostOnly指値 & 5m足3回追随"]
            PB3_S --> PB3_Ord
        end
    end
```

### 0.3 コアモジュール構成
| モジュール | 役割 |
|---|---|
| `symbol_universe.py` | 固定21アルト (`FIXED_TRADABLE_SYMBOLS`)、中堅18アルト (`TRADABLE_MID_CAP_SYMBOLS`)、除外超大型 (`EXCLUDED_TRADE_MEGA_CAPS`)、ベンチマーク (`BTC-USDT`)、除外大型 (`BTC-USDT`, `ETH-USDT`)、外部エイリアス (`PEPE` ➔ `1000PEPE-USDT` 等) の唯一定義 |
| `lake_store.py` | SQLite WAL データレイク (`Data/lake/bingx_lake.db`) 9テーブル管理（`backtest_simulated_trades` 時点地合い5カラム含む）・因果結合・軽量監査 CSV 出力 |
| `candle_5m_store.py` | 固定22銘柄 `5m` 足永続ストア・OKX 等からの過去分自動補完・確定足決定論的リサンプリング (`drop_unclosed=True`) |
| `bingx_oi_collector.py` | BingX 全対象銘柄の毎時 OI/FR スナップショット蓄積 (`Data/oi_store/{symbol}_oi.csv`) および過去補完 |
| `orderflow_store.py` | 独立 SQLite WAL オーダーフローDB (`Data/lake/orderflow_lake.db`) 管理・因果5mバケット集計 (`cvd_2h` / `absorption_long` / `trades_ratio` / `btc_bar_dr`)・Binance 公開 REST 初期ウォームアップ補完（標準ライブラリのみ・pandas 不使用） |
| `bingx_orderflow_collector.py` | 超軽量独立常駐プロセス（pandas 不使用・RAM ~35MB）。BingX WS `{symbol}@trade`（全22銘柄）を受信し、5分バケットへリアルタイム集約して `orderflow_lake.db` へ 10秒バッチ書き込み |
| `lake_backtest_engine.py` | リークゼロ 2段階ウォークフォワード OOS (`Opt 90d -> Eval 90d`)・時点1h地合い＋2日振れ幅再計算・旧6戦略ポートフォリオリプレイ |
| `strategy_f7_two_pillar.py` | **F7 Two-Pillar 戦略体系 SSoT**（`val_poc_30m` + `h3b_squeeze_1h`、2日振れ幅指標 `norm_amp_2d` / `norm_disp_2d`、C7 オーダーフローガード4条件・BT/ライブ共通判定・保険 SL 算出） |
| `lake_live_bridge.py` | `bingx5_46_1futures_limit.py` 用 F7/レイク接続・`run_f7_screening_for_bot`・`refresh_hourly_regime_for_bot`・`h3b_wf90d` 状態保存・実約定/決済書き戻し |
| `lake_reproduce.py` / `compare_screening_vs_lake.py` | 保存済み `run_id` からの再現検収 CLI および比較監査 |
| `record_regime_history.py` | 1h 確定足基準の 3窓地合い履歴 (`regime_snapshots` ＆ `Data/regime_history.csv`) 更新・再構築 |
| `show_symbol_status.py` | 固定21アルト選定・除外ステータス一覧ダッシュボード出力 & Discord 配信（クジラフィルター・24hクールダウン非表示） |
| `real_trade_tracker.py` | `/openApi/swap/v2/user/income` 損益＆手数料同期・決済軌跡チャート (`plot_exit_chart` MP期間同期)・10日/月次レポート・**14日間理論BT vs 実運用比較レポート＆白ベース2段グラフ** |
| `bingx5_46_4mix_candle_Merged_Alt10.py` | 14d/7d/2d ノーマライズ比較チャート（22銘柄・PMH/PML 重畳）・3窓全体地合い判定・`Data/market_state.json` 保存 |
| `monthly_key_levels.py` | 先月高安（PMH / PML）キャッシュ (`Data/monthly_key_levels.json`) の自動更新・維持 |
| `bingx_ws_manager.py` | `pybotters` ベース BingX Perpetual Swap WebSocket 管理（`wss://open-api-swap.bingx.com/swap-market`） |
| `bingx5_46_1futures_limit.py` | 30秒サイクル MTF リアルタイム監視・非ブロッキング PostOnly 指値追随・F7 決済・ネイティブ `STOP_MARKET` 同期・状態永続化 |
| `bingx5_46_2api.py` | BingX REST API ラッパー、本番単一参照 `get_bingx_orderbook` / `contracts`、`_place_maker_entry_limit`、`sync_protective_stop_order`、`avgPrice` 取得 |
| `bingx5_46_3logic.py` | 単一 MP 算出コア (`MPStrategy`)・3窓地合いティア算出・旧6戦略ロジック＆テスト後方互換 |
| `tests/verify_lake_acceptance.py` & `tests/test_*.py` | 受入検収テスト群 `(a)〜(j)` および F7 C4・PostOnly・Net PnL・日次14d比較等の単体テスト群 |

---

## §1. 銘柄ユニバース定義 ＆ 月次剪定運用 (`symbol_universe.py`)

- **固定21取引対象アルト (`FIXED_TRADABLE_SYMBOLS`)**:
  `HYPE-USDT`, `SOL-USDT`, `DOGE-USDT`, `XRP-USDT`, `SUI-USDT`, `AVAX-USDT`, `LINK-USDT`, `APT-USDT`, `NEAR-USDT`, `ARB-USDT`, `UNI-USDT`, `OP-USDT`, `TIA-USDT`, `RENDER-USDT`, `INJ-USDT`, `TAO-USDT`, `AAVE-USDT`, `ENA-USDT`, `ZEC-USDT`, `1000PEPE-USDT`, `WIF-USDT`
- **地合い先行指標 (`BENCHMARK_SYMBOL`)**: `BTC-USDT`（3窓地合い投票 2票専用。売買エントリー対象からは完全除外）。
- **データレイク・ノーマライズチャート対象 (`LAKE_UNIVERSE_SYMBOLS`)**: 上記固定21アルト ＋ `BTC-USDT` ＝ **計22銘柄**。
- **常時取引除外大型 (`EXCLUDED_MEGA_CAPS`)**: `["BTC-USDT", "ETH-USDT"]`（いかなる状況でも売買しない）。
- **独立稼働ボット専有・非干渉銘柄 (`EXTERNAL_BOT_SYMBOLS`)**:
  - `["NCCOGOLD2USD-USDT"]`（BingX GOLD 2号機 `gold_1h/` 専有銘柄）。
  - 同一口座（VSTデモ / 本番）共有時の誤介入・重複 SL 発注・誤決済・損益集計混入を構造的に防止するため、1号機の口座監査（`audit_and_retain_positions` / Graceful Exit）、全ポジション照会（`fetch_all_position_symbols_bingx` / `fetch_all_positions_dict_bingx`）、緊急一括決済（`flatten_all_positions_bingx`）、および取引所 API 実現損益同期・レポート集計（`real_trade_tracker.py`）の対象から完全に除外する（`is_external_bot_symbol`）。
- **実運用時の中堅アルト特化フィルタ (`EXCLUDED_TRADE_MEGA_CAPS` / `TRADABLE_MID_CAP_SYMBOLS`)**:
  - `SOL-USDT`, `DOGE-USDT`, `XRP-USDT` の超大型3銘柄は板厚・HFT 競争・タイムアウト傾向回避のためライブ選抜およびポートフォリオ評価から除外し、**中堅18アルト (`TRADABLE_MID_CAP_SYMBOLS`)** に集中する（データレイク基盤およびノーマライズ比較では22銘柄すべてを蓄積・評価する）。
- **外部データ銘柄表記の自動正規化 (`normalize_symbol`)**:
  - OKX / Binance 等の補完時は `PEPE` / `PEPE-USDT` ➔ `1000PEPE-USDT`、`RNDR` / `RNDR-USDT` ➔ `RENDER-USDT` へ統一する。
- **月次銘柄見直し原則**:
  - 月次メンテナンス時（毎月1日）に過去実績（流動性・約定頻度・24h 出来高・単体 PF・過剰最適化回避）を点検し、必要時のみ `symbol_universe.py` の構成銘柄を見直す。

---

## §2. SQLite WAL データレイク ＆ 2段階ウォークフォワード OOS 基盤

### 2.1 正本データベース仕様 (`Data/lake/bingx_lake.db`)
- **同期・整合プリミティブ**: `PRAGMA foreign_keys=ON; PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;`
- **データ保持期間（無制限蓄積）**: 旧仕様の「65日保持切り捨て」は完全撤廃済み。過去の `5m` 足およびリサンプリング足・OI/FR・地合い履歴・OOS トレード台帳を期限なしで追記・蓄積する。
- **正規化9テーブル構成**:
  1. `universe_symbols`: 22銘柄（21アルト + `BTC-USDT`）+ `ETH-USDT` のロール・取引可否メタ
  2. `market_candles`: 確定足 OHLCV（`5m`, `15m`, `30m`, `1h`, `4h`）。`ts_utc + tf_sec <= cutoff_utc` の確定足のみ許可
  3. `market_oi_fr`: BingX 自前蓄積（`Data/oi_store/`）および OKX / Bybit 補完の `open_interest`, `open_interest_val`, `mark_price`, `funding_rate`
  4. `regime_snapshots`: 3窓地合い判定および 2日振れ幅指標のスナップショット履歴（毎時因果再計算を含む）
  5. `backtest_runs`: WF 実行メタ（窓範囲・手数料・Git SHA・全設定JSON）
  6. `backtest_cells`: `(symbol, strategy, side, timeframe)` ごとの Opt/Eval 成績・格付け・最適パラメータ
  7. `backtest_simulated_trades`: 全約定・全キャンセル (`CANCEL_SIGNAL_END`)・全決済・`ext_atr`・時点地合い5カラム (`regime_at_signal`, `strength_tier_at_signal`, `net_score_at_signal`, `buy_votes_at_signal`, `sell_votes_at_signal`) 明細
  8. `daily_selections`: 定期選定結果および実行ステータス (`SELECTED` / `EXECUTED` / `NO_CANDIDATE` / `NO_TRADE_REGIME`)
  9. `live_trades`: VSTデモ/本番の実トレードエントリー〜決済実績および `selection_id` 紐付け記録

### 2.2 時間足構成・5分足 SSoT ＆ ウォームアップ保証
- `candle_5m_store.py` ＆ `Data/lake/bingx_lake.db` では確定済み **`5m`** 足を単一データ源泉（SSoT）とし、`drop_unclosed=True` で未確定足を完全除外した上で **`15m`**, **`30m`**, **`1h`**, **`4h`** を決定論的にリサンプリング・格納する（`1d` の生成は廃止維持）。
- **F7 Two-Pillar 本番ロジック使用足**: Pillar 1 (`val_poc_30m`) は **`30m` 足**、Pillar 2 (`h3b_squeeze_1h`) は **`1h` 足** を使用する。
- **最低 4,800 本確保規約**: ライブ監視および `1h` 足指標（168h ボリンジャーバンド幅分位＋BB20）のウォームアップ不足を防ぐため、ローカルストア・データレイク・WebSocket をマージし最低 **`>= 4,800` 本の `5m` 足**（過去分不足時は OKX REST `/api/v5/market/history-candles` 等で自動補完）を保持する。

### 2.3 建玉 (OI) ＆ ファンディングレート (FR) 因果結合
- 毎時00分（Phase B1）およびスクリーニング時に BingX 全対象銘柄の OI/FR スナップショットを `Data/oi_store/{symbol}_oi.csv` および `market_oi_fr` へ自動蓄積する。
- `enrich_candles_with_oi_fr` 等で特徴量結合を行う際は、各足確定時刻 `bar_close_utc = ts_utc + tf_sec` 以前の最新確定 OI/FR のみを `merge_asof(..., direction="backward", tolerance=7200)` で結合し、欠損値は `np.nan` 維持で未来参照を構造的に遮断する。

### 2.3.2 市場約定フロー (Orderflow) リアルタイム蓄積 ＆ 因果特徴量 (`orderflow_store.py` / `bingx_orderflow_collector.py`)
- **独立軽量プロセス ＆ 分離 WAL DB 規約**:
  - Oracle Cloud VPS #2（RAM 952 MiB）でのメモリ圧迫およびメイン売買ボットのイベントループ遅延を構造的に防ぐため、市場の約定ストリーム（`{symbol}@trade`、全22銘柄）の購読はメインボットと分離した超軽量プロセス `bingx_orderflow_collector.py`（pandas / numpy 不使用・RAM 目安 30〜40 MiB）が担い、専用 DB `Data/lake/orderflow_lake.db`（WAL モード・`busy_timeout=5000`・保持 120日）へ 10秒ごとにバッチ UPSERT する。
- **5分バケット集約スキーマ (`orderflow_5m`)**:
  - 生ティックを保存せず、5分境界（`ts_utc = (T // 300000) * 300`）ごとに `open`, `close`, `quote_volume`, `tb_quote`（成行買い USDT：`m == False`）, `delta_quote`（`tb_quote - ts_quote`）, `trades`（約定回数）, `large_buy_usd` / `large_sell_usd`（1約定 `$10,000` 超の大口成行 USDT・将来検証用）, `source`（`bingx_ws` / `binance_rest`）を集約する。
- **起動時ウォームアップ補完 ＆ ソース一貫性規約**:
  - コレクター起動時に過去 36h 分の未収録バケットを Binance 先物公開 REST（`fapi/v1/klines`：`source='binance_rest'`）で自動補完し、`bingx_ws` の実測データが存在するバケットは上書きしない。
  - 無次元比率指標（`bar_dr`, `cvd_2h`, `absorption_long`, `btc_bar_dr`）は取引所間の出来高スケール差を受けないため起動直後から即時有効化する。一方、`trades_ratio`（約定回数比）は取引所ごとの絶対件数差による歪みを防ぐため、過去 20h＋直近 1h の全 21h が同一ソース（`bingx_ws` 充足率 `>= 90%`、または全 `binance_rest`）である場合のみ評価し、混在遷移中は `None`（安全透過）とする。
- **フェイルセーフ透過原則**:
  - オーダーフロー DB 未生成・コレクター停止・鮮度切れ（直近確定足に欠損あり）時はエントリー処理を停止・例外終了させず、警告ログを出した上でオーダーフローガードを安全透過（現行 C4 相当として動作継続）する。

### 2.4 未来リーク遮断 ＆ 2段階ウォークフォワード OOS (`WalkForwardConfig`)
- **時系列窓分割**:
  1. `Optimization Window` (`opt_days = 90日`): 検証窓と分離して最良パラメータを探索
  2. `Embargo` (`embargo_bars = 0`): 境界ポジションをリセットした上で評価窓へ移行
  3. `Evaluation OOS Window` (`eval_days = 90日`): Opt パラメータを凍結固定し未知区間で純粋 OOS 評価
- **悲観的検証コスト規約**: レイク WF エンジンおよび F7 シミュレータはともに往復 **`0.08%`**（`fee_maker = 0.0002`, `fee_taker = 0.0006`）、`position_cost_usdt = 15.0` を厳格控除する（実運用 BingX 往復 `0.07%` より保守的に設定）。
- **OOS 格付け (`select_eval_winner` / 旧6戦略および比較監査用)**:
  - `QUALIFIED`: `eval_trades >= 30` かつ `eval_ev > 0`
  - `PROVISIONAL`: `10 <= eval_trades < 30` かつ `eval_ev > 0`
  - `REJECTED_EV`: `eval_trades >= 10` かつ `eval_ev <= 0` / `INSUFFICIENT_N`: `eval_trades < 10`

### 2.5 スクリーニング周期 (`ANALYSIS_HOURS`)・差分同期・軽量監査 CSV 出力
- **定期スクリーニング周期 (`ANALYSIS_HOURS = [1, 5, 9, 13, 17, 21]`) ＆ 毎時反転検知**:
  - CPU 負荷分散と 30秒監視ループの高稼働維持のため、定期フル選定・WF再評価は JST **4時間間隔（`01:00, 05:00, 09:00, 13:00, 17:00, 21:00 JST`）** を標準とする（`--analysis-hours` / `--reset-hours` で上書き可）。
  - 主要チャート画像・定期バナー・10日間レポートの Discord 送信は **8時間節目（`01:00, 09:00, 17:00 JST`）** および起動時のみ実行し、中間枠（`05:00, 13:00, 21:00 JST`）や地合い反転時はローカル更新のみ行う。
  - 定期選定非該当の正時（Phase B1）では `refresh_hourly_regime_for_bot` による軽量 1h 地合い＋2日振れ幅更新のみを実行し、`overall_regime` が前回選定時点から反転した場合にのみオフスケジュールの即時 Phase C（再スクリーニング）を発動する。また LONG 解放条件（`ULTRA_BUY` または `BUY & norm_amp_2d >= 11.0%`）が変化した場合は Discord 通知を行う。
- **インクリメンタル履歴同期 (`sync_incremental_candles_for_symbol`)**:
  - 稼働中銘柄は全 CSV 再取込や全上位足再構築を行わず、直近確定足からの差分追記と境界整列による部分リサンプリングのみを実行する。
- **軽量監査 CSV エクスポート (`export_audit_csvs`)**:
  - `include_heavy_history=False`（デフォルト）では軽量テーブル・最新 Run 分（`backtest_cells_latest.csv`, `backtest_simulated_trades_latest.csv`）・直近14日地合い履歴（`regime_snapshots_recent.csv`）のみを出力し、メモリ負荷を抑える。

---

## §3. 3窓全体地合いエンジン・2日振れ幅指標 ＆ ノーマライズ監査

### 3.1 3期間全体地合い判定（23票体制）
- `1h` 確定足を用い、直近 **14日（336h）・7日（168h）・2日（48h）** の3窓で、`BTC-USDT`（2票）＋ 固定21アルト（各1票）＝ **計23票体制**（過半数 12票）で各窓の状態（`BUY` / `SELL` / `NEUTRAL`）を判定し、3窓の多数決で総合地合い `overall_regime`（`BUY` / `SELL` / `NEUTRAL`）を決定する。
- **強度ティア (`strength_tier`) ＆ `net_score`**:
  - `mean_buy = (buy_14d + buy_7d + buy_2d) / 3.0`, `mean_sell = (sell_14d + sell_7d + sell_2d) / 3.0`
  - `net_score = (mean_buy - mean_sell) / 23.0`（`-1.0 〜 +1.0`）
  - **BUY 系**: `ULTRA_BUY`（3窓すべて BUY）/ `STRONG_BUY`（`mean_buy >= 16.0`）/ `MODERATE_BUY`（`13.0 <= mean_buy < 16.0`）/ `WEAK_BUY`（`mean_buy < 13.0`）
  - **NEUTRAL 系**: `LEAN_BUY`（`net_score >= +0.15`）/ `BALANCED`（`-0.15 < net_score < +0.15`）/ `LEAN_SELL`（`net_score <= -0.15`）
  - **SELL 系**: `WEAK_SELL`（`mean_sell < 13.0`）/ `MODERATE_SELL`（`13.0 <= mean_sell < 16.0`）/ `STRONG_SELL`（`mean_sell >= 16.0`）/ `ULTRA_SELL`（3窓すべて SELL）
- **永続履歴記録 (`Data/regime_history.csv` & `Data/market_state.json`)**:
  - 起動時・4h定期選定時・毎時軽量更新時に最新地合い・2日振れ幅・除外リスト・`btc_ret14d`・`sym_ret14d_map`・`h3b_wf90d` 状態を `Data/market_state.json` へ保存し、履歴を `Data/regime_history.csv`（および SQLite `regime_snapshots`）へ時系列追記する。

### 3.2 2日ノーマライズ振れ幅指標 (`norm_amp_2d` / `norm_disp_2d`)
直近 **48時間（48本）の確定 `1h` 足**（先頭バー終値で正規化した `norm = close / close[0]`）から、銘柄横断のボラティリティと分散度を毎時算出する（`compute_norm_2d_vol_metrics_from_close_arrays`）：
- **`norm_amp_2d`（2日振幅中央値, `%`）**: 各有効銘柄の `(max(norm) - min(norm)) * 100` の全銘柄中央値。通常 `BUY` 相場でレンジ押し目（`val_poc_30m`）が利幅を確保できるボラ環境（`>= 11.0%`）にあるかを判定する。
- **`norm_disp_2d`（2日銘柄間分散, `%`）**: 各有効銘柄の48h最終正規化値 `final_norm = norm[-1]` における全銘柄分布の `(P90 - P10) * 100`。全銘柄が同じ値幅に張り付く団子相場（`< 5.0%`）を検知してスクイーズ売り（`h3b_squeeze_1h`）のダマシを回避する。

### 3.3 ノーマライズ前半高安監査 ＆ クジラフィルター完全廃止
- **ノーマライズ前半高安監査**: 14d / 7d / 2d 各窓で正規化推移を監査し、買い相場（`BUY`）では「前半50%以内に高値があり現在値がレンジ半値未満」の銘柄を `is_norm_excluded` としてロング対象から除外、売り相場（`SELL`）では「前半50%以内に安値があり現在値がレンジ半値超え」の銘柄を `is_norm_excluded` としてショート対象から除外する。なお F7 モードでは当該除外判定のみを厳格適用する（後半高値/安値維持銘柄を温存）。
- **クジラセンチメントフィルター完全廃止（2026-11-16 撤廃）**: 後追い・少数アドレス偏重による機会損失を排除するため、`fetch_whale_sentiment.py` の定期呼び出し、クジラ判定による銘柄除外・エントリー遮断・毎時サマリー表示はすべて廃止済み。

---

## §4. F7 Two-Pillar 戦略体系 (`strategy_f7_two_pillar.py` SSoT / `USE_F7_TWO_PILLAR_MODE = True`)

2021年〜2026年11月（51,495時間 / 全6暦年・中堅18アルト固定 `$15.0` 枠・往復 `0.08%` コスト控除後）の因果検証において、IS（2021〜2023）・OOS（2024〜2026）ともに優位性と広域パラメータ頑健性（全6年黒字・最大DD 47%削減）を実証した **C7 オーダーフロー拡張仕様（`F7_30mNoEU_Amp2d_S8bNoExhDisp2d_WF90d_OF`）** を、ライブ（VSTデモ / 本番）およびバックテスト共通の単一仕様（SSoT）として運用する。

### 4.1 Pillar 仕様一覧（単発 `$15.0 USDT` 固定・ナンピン完全ゼロ）
| 項目 | Pillar 1: `val_poc_30m` (LONG) | Pillar 2: `h3b_squeeze_1h` (SHORT) |
|---|---|---|
| **時間足 / 地合い解放条件** | **`30m` 足** / **`ULTRA_BUY` または (`overall_regime == "BUY"` かつ `norm_amp_2d >= 11.0%`)** | **`1h` 足** / **`overall_regime == "SELL"`** |
| **除外・前提フィルタ** | `not is_norm_excluded`（BUY除外なし）<br>**欧州時間 (`16:00〜22:00 JST`) 新規禁止 (`NoEU`)**<br>中堅18アルト対象 (`SOL`/`DOGE`/`XRP`/`BTC`/`ETH` 除外)<br>**約定フローガード (C7)**:<br>① 2h累積デルタ `cvd_2h >= -0.13`（落ちるナイフ回避）<br>② 足内吸収スコア `absorption_long >= -0.05`（貫通陰線回避）<br>※`orderflow_lake.db` 未充足・鮮度切れ時は安全透過 | `not is_norm_excluded`（SELL除外なし）<br>**2日団子相場除外 (`norm_disp_2d >= 5.0%`)**（※`WF90d` ペーパー台帳にも同一適用）<br>**疲れ切り除外 (`NoExh`: `btc_ret14d >= -10%` かつ `sym_ret14d >= -20%`)**<br>**因果90日 WF ヒステリシスゲート (`WF90d`: 直近90日確定台帳 `n >= 10` で `net < -3.00 & pf < 0.85` 休止 / `pf >= 1.00 or net >= 0` 解除)**<br>**約定フローガード (C7)**:<br>③ テープスピード `trades_ratio >= 1.8`（ストップ連鎖発火確認）<br>④ BTC 1h デルタ比率 `btc_bar_dr >= -0.13`（BTCパニック売り底追い回避）<br>※DB未充足・ソース混在遷移時は安全透過 |
| **エントリー条件** | `warmup >= 155`<br>指数減衰 MP(`period=120`, `half_life=60`, `bins=50`, `va=0.70`)<br>`VAL * 0.965 <= close <= VAL * 1.002`<br>`vol_ratio >= 1.2` | `warmup >= 170`<br>`BB(20, ddof=0)` 幅 `<= q25(168h, min_periods=50)` on `shift(1)`<br>`vol_ratio >= 1.5`<br>`close < low.rolling(48).min().shift(1)` |
| **利確 (TP) / 損切り (SL)** | TP = `max(VAL + (VAH - VAL) * 0.70, epx * 1.006)`（`VAL >= VAH` 等は `poc` 基準フォールバック）<br>SL = `epx - min(2.0 * ATR14, epx * 0.040)` | **S8b 段階的防衛トレール**:<br>初期 SL = `epx + 2.0 * ATR14`<br>翌足以降 `min(init_sl, trough + 2.0 * prev_atr)`<br>利益 `(epx - min_trough) >= 1.5 * entry_atr` 到達で **`BE_LOCK_SL = epx * 0.9980`** ロック |
| **地合い反転撤退 (`FlipBE`)** | **`overall_regime == "SELL"` 時のみ** `>= epx * 1.0020` (+0.20%) で決済（`NEUTRAL` では決済しない） | **`overall_regime == "BUY"` 時のみ** `<= epx * 0.9980` (-0.20%) で決済（`NEUTRAL` では決済しない） |
| **最大保有 (`MaxHold`) / タイムアウト** | **MaxHold `1440分` (24時間 / 48本)**<br>（4h タイムアウト強制損切りなし） | **MaxHold `7200分` (120時間 / 120本)**<br>（4h タイムアウト強制損切りなし） |
| **候補競合裁定 / 指値追随** | 同時候補は `(vol_ratio DESC, symbol ASC)` で空き枠 (`MAX_ACTIVE_POSITIONS = 2`) へ配分<br>PostOnly 指値（Best Bid）・5m確定足ごと最大 **3サイクル** 追随 | 同時候補は `(vol_ratio DESC, symbol ASC)` で空き枠 (`MAX_ACTIVE_POSITIONS = 2`) へ配分<br>PostOnly 指値（Best Ask）・5m確定足ごと最大 **3サイクル** 追随 |

#### 4.1.1 F7 実運用堅牢化仕様
- **取引所ネイティブ保険逆指値 (`STOP_MARKET` / `MARK_PRICE`) 併用**:
  - `bingx5_46_1futures_limit.py` による 30秒ソフト SL（`eff_sl`）を第一執行としつつ、VPS 瞬断・通信遅延時の最終防衛線として、保有中および S8b トレール/`BE_LOCK` による `eff_sl` 有利化時に `sync_protective_stop_order` で取引所側 `STOP_MARKET`（`workingType: "MARK_PRICE"`）を配置・ラチェット更新する。
  - 配置価格は `eff_sl` の **`0.35%` 外側**（`F7_INSURANCE_SL_BUFFER_PCT = 0.0035`：Long `eff_sl * 0.9965` / Short `eff_sl * 1.0035`）とし、現在値から最低 **`0.20%`**（`F7_INSURANCE_SL_MIN_GAP_PCT = 0.0020`）の安全距離を確保した上で、有利方向へ **`0.05%`**（`F7_INSURANCE_SL_MIN_STEP_PCT = 0.0005`）以上移動した時のみ更新する（配置失敗時は `120秒` クールダウン）。
- **`WF90d` 同一 1h 確定足キャッシュ**:
  - `Data/h3b_wf90d_state.json` の `evaluated_at_utc == cutoff_1h` かつ `mode_name == F7_MODE_NAME` の場合は SQLite 全履歴再走査を省略しキャッシュ値を即時返却する（モード名更新・キャッシュ未存在・時刻更新時は因果再評価）。
- **毎時 F7 状態行 ＆ 軽量取得**:
  - `USE_F7_TWO_PILLAR_MODE = True` 時は旧 `safe_make_logic` 計算をスキップし WS バッファ・本番板気配から高速に現在値を取得し、正時サマリーに `🏛️ F7状態:` 行を出力する。

#### 4.1.2 2日ノーマライズ振れ幅ゲート（C4 仕様）の因果検証根拠（2021〜2026年11月 / 50,786時間）
2021年1月〜2026年11月（中堅1hパネル / 往復 `0.08%` 手数料・同時最大2枠・日次CB `-$1.50` 適用）の因果バックテスト比較において、C4 仕様は最大純利益・最小最大DD・全6暦年黒字を達成している：

| 構成案 | ロング条件 (`val_poc_30m`) | ショート条件 (`h3b_squeeze_1h`) | 取引数 | 勝率 | 純損益 (Net) | PF | 最大DD | 黒字年 |
|---|---|---|---:|---:|---:|---:|---:|---:|
| C0 (旧F7) | `ULTRA_BUY` 限定 | `SELL` + `NoExh` + `WF90d` | 1015 | 49.2% | +\$63.87 | 1.39 | \$8.17 | 6/6 |
| C2 (Long拡張) | `ULTRA_BUY` or (`BUY` & `amp_2d >= 11%`) | 現行と同等 | 1102 | 49.7% | +\$74.30 | 1.41 | \$7.32 | 6/6 |
| C3 (Long厳選) | `ALL_BUY` & `amp_2d >= 11%` | 現行と同等 | 722 | 51.5% | +\$69.57 | 1.60 | \$7.18 | 6/6 |
| **C4 (旧採用仕様)** | `ULTRA_BUY` or (`BUY` & `amp_2d >= 11%`) | 現行 + **`disp_2d >= 5.0%`** | **966** | **50.7%** | **+\$76.80** | **1.47** | **\$6.92** | **6/6** |

#### 4.1.3 市場約定フローガード（C7 仕様）の因果検証根拠（2021〜2026年11月 / Binance 5m オーダーフロー全22銘柄）
Binance 先物 5分足オーダーフローデータ（2021年1月〜2026年11月 / 往復 `0.08%` 手数料・同時最大2枠・日次CB `-$1.50` 適用）を用いた IS（2021〜2023）および OOS（2024〜2026）分割検証において、以下の 4 条件（C7）は全近傍20パターンのプラトー上で全6年黒字と最大DD半減を実証している：

- **特徴量定義（確定時刻 `sig_bar_close_ts` 以前の厳密因果計算）**:
  - `bar_dr = sum(delta_quote) / sum(quote_volume)`（LONG: 30m=5m×6本 / SHORT: 1h=5m×12本）
  - `cvd_2h = sum_24bars(delta_quote) / sum_24bars(quote_volume)`（直近2時間）
  - `absorption_long = bar_dr - 0.15 * clip(((close - open) / open) / 0.01, -3.0, 3.0)`（30m足内での下落に対する買い吸収度）
  - `trades_ratio = sum_1h(trades) / mean_prev_20h(trades_1h)`（1h足のテープスピード急増比）
  - `btc_bar_dr` = 同時刻 `BTC-USDT` 1h 確定足の `bar_dr`

| 構成案 | 取引数 | 勝率 | PF | 純損益 (Net) | 最大DD | Ret/DD | IS PF (21-23) | OOS PF (24-26) | 黒字年 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| C4 ベースライン（Binance 5m 6年パネル） | 1,018 | 49.9% | 1.31 | +\$55.00 | \$10.67 | 5.16 | 1.21 (+\$18.18) | 1.40 (+\$36.82) | 5/6 |
| **C7 (採用仕様: 4約定フローガード)** | **747** | **51.3%** | **1.52** | **+\$65.33** | **\$5.65** | **11.55** | **1.38** (+\$23.25) | **1.64** (+\$42.08) | **6/6** |

### 4.2 旧セッション連動 Pure 6大戦略体系（後方互換・テスト参照用）
*(旧 `5m/15m` 6戦略・126通りグリッド・`select_session_entry_spec` は `tests/` 後方互換および `USE_F7_TWO_PILLAR_MODE = False` 用に保守維持。通常運用 `USE_F7_TWO_PILLAR_MODE = True` では §4.1 F7 C4 ロジックのみが稼働する)*
| セッション (JST) | 対象時間足 | 許可戦略 (ロング) | 許可戦略 (ショート) | 役割・参照パラメータ |
|---|---|---|---|---|
| 東京 (`09:00〜16:00`) | `5m` / `15m` | `val_poc`, `rsima` | `vah_poc`, `rsima_short` | レンジ逆張り専用 (`range_params`) |
| ロンドン (`16:00〜22:00`) | `5m` / `15m` | `vah_break` | `val_break` | ブレイクアウト専用 (`breakout_params`) |
| NY (`22:00〜翌09:00`) | `5m` / `15m` | `best_overall` (地合い連動) | `best_overall` (地合い連動) | 24h稼働 (`ALLOW_NY_SESSION_LIVE = True`) / 4hタイムアウト・8h MAX_HOLD |

---

## §5. BingX 発注執行（VSTデモ / 本番）＆ ポジション・リスク管理規約

### 5.1 Maker PostOnly 指値・本番板単一参照・非ブロッキング追随 (`_place_maker_entry_limit`)
- **本番 API 単一参照規約（デモ・本番共通）**:
  - BingX Web UI の板および約定判定は VST デモ時でも本番リアル板に同期しているため、契約仕様（`/openApi/swap/v2/quote/contracts`・300秒キャッシュ）および相場板気配値（`/openApi/swap/v2/quote/bookTicker`）は VST デモ運用時であっても**常に本番公開 API（`https://open-api.bingx.com`）から取得**する。発注・キャンセル・`STOP_MARKET`・ポジション照会のみ VST デモ API（`https://open-api-vst.bingx.com`）へルーティングする。
- **PostOnly 指値発注 ＆ 3回ティック退避リトライ**:
  - Long エントリーは **`best_bid`**（`side="BUY", positionSide="LONG"`）、Short エントリーは **`best_ask`**（`side="SELL", positionSide="SHORT"`）に対し `type="LIMIT", timeInForce="PostOnly"` で配置する（ただし最良気配値が参照終値から `0.5%` 超乖離時は参照価格へフォールバック）。
  - 既存未約定注文をキャンセル後、最大 **3回**（`attempt_idx = 0, 1, 2`）試行し、PostOnly 交差リジェクト検知時（`CANCELLED` 等またはエラーコード `101215 / 109425 / 101209`）は最新 `bookTicker` から `attempt_idx * tick_size`（`tick_size = 10 ** (-price_place)`）外側へ自動退避して再配置する。3回とも交差した場合は見送り、次サイクルで再評価する。
- **非ブロッキング追随 (`pending_entry_orders`)**:
  - 指値配置後は即座にリターンし、`pending_entry_orders` で一括管理する。F7 モードでは 5m 確定足ごとに最大 **3サイクル**（`max_chase = 3`）まで追随を許可し、同一確定足重複抑止（`last_signal_tf_close_map`）を適用する。
  - シグナル消滅・追随上限到達・稼働戦略切替・`NoExh` / `WF90d` / `Amp2d` / `Disp2d` ゲート無効化・地合い中立・日次 CB 発動時は即座に `active_order_cancel()` で撤去する。

### 5.2 平均建値 (`avgPrice`)・決済安全手順・数量丸め・資金管理
- **平均取得価格 (`avgPrice`) 厳格参照**: `/openApi/swap/v2/user/positions` は `avgPrice` を基準に返却するため、建値・評価損益・SL/FlipBE 判定は常に `p.get("avgPrice")` を最優先で参照する（フォールバック: `entryPrice` / `avgEntryPrice`）。
- **決済 (Flatten) 前全キャンセル規約**: TP / SL / FlipBE / MaxHold いずれの成行決済時も、実行直前に必ず `active_order_cancel()` で対象銘柄の既存未約定指値および保護逆指値を全キャンセルしてから成行一括決済（`close_long` / `close_short`）を実行する。
- **数量・価格の丸め込み (`Quantization`)**: 取引所 `contracts` メタデータの `quantityPrecision`、`pricePrecision`、`tradeMinQuantity` に従って厳格に丸め込み、端数拒否エラーを防止する。
- **レバレッジ・目標サイズ・必要証拠金**: `LEVERAGE_FACTOR = 10.0`（API 経由で設定）、1枠基準想定元本 `BINGX_TARGET_POSITION_VALUE_USDT = 15.0` USDT。発注直前に必要証拠金 `(current_price * lot) / LEVERAGE_FACTOR` が口座利用可能残高を下回る場合は新規発注をスキップする。

### 5.3 同時保有枠・日次損失サーキットブレーカー・状態永続化
- **同時保有上限 & 単発1本固定（2号機・3号機との口座合算最大2枠共有・先着順）**:
  - `MAX_ACTIVE_POSITIONS = 2`（1号機保有ポジション ＋ 1号機未約定待機指値 ＋ 2号機 `gold_1h` ＋ 3号機 `sp500_1d` の `EXTERNAL_BOT_SYMBOLS` 使用枠の**口座合算合計**）および `MAX_TRADES_COUNT = 1`（初期1枠のみ・ナンピン `ADD_ENTRY` 完全ゼロ）を厳守する。
  - 2号機（`gold_1h`: `NCCOGOLD2USD-USDT`）および 3号機（`sp500_1d`: `NCSISP5002USD-USDT`、`SP500_DIP_EMA100_RSI2` 平日1d押し目買い）が保有または待機中の場合、各ボットが相互に他2ボットの枠数を参照し、口座全体で先着2枠を超えないよう制御する（他ボット専有銘柄への監視・SL・決済・損益同期は完全非干渉を維持）。
- **日次回数制限解除 (`DAILY_MAX_TRADES = 0`) ＆ 日次損失 CB (`-$1.50 USDT`)**:
  - 1日あたりのトレード回数上限は撤廃済み。JST 09:00（UTC 00:00）を営業日境界として `Data/daily_trade_state.json` に当日確定損益（推定往復手数料 `0.02% + 0.05%` 控除後ベース）を累積し、未決済含み損を加算した実効損失 `effective_loss = daily_pnl_usdt + min(0, total_unrealized_pnl)` が **`-$1.50 USDT`**（`DAILY_MAX_LOSS_USDT = 1.50`）以下に達した時点で当日の新規エントリーを全面停止し、翌朝 09:00 JST まで待機する（既存ポジションの決済監視は継続）。
- **24時間 SL クールダウン完全撤廃 (`SL_COOLDOWN_HOURS = 0.0`)**:
  - 損切り・タイムアウト後の 24時間クールダウンおよび 20分間任意再発注停止は廃止済み。同一シグナル確定足での重複エントリー抑止のみ行う。
- **状態永続化 ＆ Graceful Exit 原則**:
  - 約定直後に `Data/scale_in_state.json`（および互換メタ `Data/active_positions_meta.json`）へ `strategy`、`timeframe`、`entry_atr`、`init_sl`、`target_tp`、`trough_price`、`be_locked`、`protective_sl_price` / `protective_sl_order_id`、`lake_trade_id`・`lake_selection_id`・`lake_run_id` を永続化し、再起動やスクリーニング対象外化後であっても保有中ポジションはエントリー時の戦略・パラメータで最後まで決済監視（Graceful Exit）する。決済完了時は `record_live_exit_to_lake` でレイクへ書き戻す。ただし `EXTERNAL_BOT_SYMBOLS`（2号機専有銘柄）は Graceful Exit 引き継ぎ対象から完全除外し、一切干渉しない。

---

## §6. レポーティング・取引所 API 損益同期 ＆ Discord 通知運用

- **文字化け防止 & 数式誤爆防止**: Discord Webhook へのファイル送信は必ず `payload_json`（UTF-8）を使用し、すべての matplotlib グラフ生成モジュールで `plt.rcParams["text.parse_math"] = False` を設定する。
- **起動バナー (`force_send=True`)**: 起動時のみ `AUTO TRADING SYSTEM START` バナー（最新 F7 C4 態勢・単発 `$15.0` 枠表記）を即時送信する（8時間節目 `01:00, 09:00, 17:00 JST` の定期アスキーアートバナーは送信しない）。
- **毎時ステータスサマリーテーブル（正時 00:00〜00:05 JST / 3カラム統一）**:
  - ヘッダーに口座残高（VST Demo / Live）、本日トレード進捗・CB 状態、全体地合い（`overall_regime` / 強度説明）、および **`🏛️ F7状態:` 行**（`NoExh`・`WF90d`・`NoEU`・`2d振れ幅:Amp{x}%/Disp{y}%`・`BUY+Amp2d`・`Disp2d団子<5%`・地合いティア）を表示。
  - テーブルは **`銘柄` / `現在価格` / `ポジション`** の 3カラム固定幅（`-USDT` 省略ティッカー、`保有S({sign}$X.XX/1枠)` / `保有L({sign}$X.XX/1枠)` / `指値($X.XXXX)` / **`ノーポジ`**）に統一する（クジラ列なし）。
- **ノーマライズ比較チャート（14d / 7d / 2d・計22銘柄）**:
  - 起動時および 8時間節目（`01:00, 09:00, 17:00 JST`）に、`LAKE_UNIVERSE_SYMBOLS`（固定21アルト ＋ `BTC-USDT` ＝ **22銘柄**、14d チャートは先月高安 PMH/PML 点線・除外タグ付き）の比較チャート3枚と 3窓全体地合いサマリーを Discord 送信する（中間 4h 枠・反転時はローカル更新のみ）。
- **エントリー通知・決済軌跡チャート集約**:
  - **エントリー約定時**: 画像出力は廃止し、約定価格・数量・戦略・TP/SL 条件等のテキスト通知のみ即時送信する。
  - **決済確定時**: `plot_exit_chart`（採用戦略の本来の `mp_period` 完全同期・約定足/決済足時間軸同期・トレード軌跡点線・損益/理由注記）のみを生成・送信し、続けて直近10日間実トレード損益レポート（Clean版・Detail版 2枚）を更新送信する。
- **取引所 API 実損益同期 (`/openApi/swap/v2/user/income` SSoT / `real_trade_tracker.py`)**:
  - 起動時・決済直後・定期実行時に `/openApi/swap/v2/user/income` を `incomeType` フィルタなしで一括取得し、`REALIZED_PNL`・`TRADING_FEE`・`FUNDING_FEE` を合算して真の純損益（`Net PnL = gross_pnl + fee`）を `Data/real_trades_history.json` / `Data/trades_history.csv` へ同期する（`EXTERNAL_BOT_SYMBOLS` に該当する別ボット専有銘柄の損益レコードは同期・集計から完全除外する）。
  - `tranId` 未紐付けのボット決済レコード（`CLOSE`）は、同一銘柄・方向において時刻差 **`900秒`（15分）以内** かつ損益差 **`±$0.50 USDT` 以内** のうち時刻差最小の取引所 `REALIZED_PNL` と照合して統合・重複排除し、手動成行決済（Manual Flatten）や外部決済も漏れなく自動取り込みする。
- **日次 14日間 理論BT vs 実運用比較レポート ＆ 月次レポート ＆ 3ボット統合サマリー**:
  - 起動時（日次送信枠 `Data/last_daily_14d_report_sent.json` は非消費）および毎日 `09:00 JST`（同日重複防止管理付き）に、直近14日間の理論BT（F7 C4 SSoT: `F7_30mNoEU_Amp2d_S8bNoExhDisp2d_WF90d`・時点1h地合い・2日振れ幅ゲート・2枠・CB `-$1.50`・往復 `0.08%` 手数料）と取引所 API 同期済み実運用 PnL の比較表＆白背景 (`#ffffff`) 2段比較チャート (`Data/daily_14d_bt_vs_live.png`) を送信する。
  - 毎月1日 `09:00 JST`（重複防止付き）に前月月次確定レポートと月次チャート (`monthly_performance_YYYYMM.png`) を配信する。
  - 毎日 `09:10 JST` および毎週日曜 `09:15 JST` に、独立読み取り専用スクリプト `unified_portfolio_summary.py` により 1・2・3号機の口座残高・共有枠（`/2`）・稼働異常検知・7日/30日合算損益を Discord へ配信する。
- **ウォークスルー・検証レポート・プロジェクトルールの配信運用（Discord 音声＋テキスト ＆ Drive 使い分け）**:
  - ウォークスルーや長文の検証まとめをユーザーへ報告する際は、Google Drive を経由せず `bingx_credentials.json` の `webhooks.test4_backtest` へ **`edge-tts`（`ja-JP-NanamiNeural`, `+5%`）による自然な日本語ナレーション MP3（10MB 未満・`payload_json` 付き）** と、**直後にスマホで追いやすい整理テキスト（1通 `<=1,900` 文字に分割）** をセット送信する（画面オフのバックグラウンド再生と同一画面でのテキスト確認を両立）。
  - **`PROJECT_RULES.md` を作成・更新した際**は、**① Google Drive `アンチグラビティ` フォルダ（ID: `1cEJuXaSRu5ZBxI0N4YBPAAXPZBo4kNUV`）へ `.md` ファイルをアップロード** し、**② 同時に Discord（`test4_backtest`）へも音声 MP3 ＋ 整理テキストをセット送信** する。

---

## §7. 本番運用環境 (Oracle Cloud VPS #2)・Git デプロイ ＆ 堅牢化規約

- **稼働 VPS ＆ プロセス管理**:
  - **ホスト**: Oracle Cloud VPS #2 (`158.101.157.117`) / ユーザー: `ubuntu`
  - **SSH秘密鍵**: `C:\Users\user\OneDrive\Desktop\OracleVPS\id_rsa.oracle2`
  - **ディレクトリ / 仮想環境**: `/home/ubuntu/bingx5_46` / `/home/ubuntu/pybot-env`
  - **自動死活監視 (`check_and_restart.sh`)**: 5分間隔 cron (`*/5 * * * *`) にて以下 2 プロセスを監視し、停止時は既存ログを最大5世代退避の上でアンバッファ自動復旧・5秒後クラッシュ検知を行う：
    1. メイン売買ボット: `bingx5_46_1futures_limit.py`（`nohup nice -n 10 /home/ubuntu/pybot-env/bin/python3 -u bingx5_46_1futures_limit.py --demo --loop --skip-history > bot_output.log 2>&1 &`）
    2. 市場約定フローコレクター: `bingx_orderflow_collector.py`（`nohup nice -n 12 /home/ubuntu/pybot-env/bin/python3 -u bingx_orderflow_collector.py > orderflow_collector.log 2>&1 &` / pandas 不使用・RAM 目安 30〜40 MiB）
- **標準 Git デプロイ規約（`.py` / `.sh` の SCP 上書き厳禁）**:
  1. ローカル検証（`python -m py_compile`・`python -m unittest discover -s tests -p "test_*.py" -v`）
  2. ローカル Git コミット ＆ プッシュ（`git add` ➔ `git commit` ➔ `git push origin main`）
  3. VPS 側 `git pull origin main` による同期
  4. ボット安全再起動 ＆ `bot_output.log` 正常稼働確認（※ログ・CSV・JSON・PNG のダウンロード用 SCP は許可）
- **クロスプラットフォーム ＆ 例外隔離**:
  - すべてのファイル I/O に `encoding="utf-8"` と `pathlib.Path` を使用し、`.gitattributes`（`*.sh text eol=lf`）で LF 改行を保証する。外部 API 通信やバックグラウンド処理は例外隔離ブロックで保護し、メインループ停止を防止する。
- **WebSocket リアルタイム通信堅牢化 (`bingx_ws_manager.py`)**:
  - 接続先: `wss://open-api-swap.bingx.com/swap-market`（`pybotters >= 1.11.2` 使用）。
  - 送信前 `getattr(ws, "closed", False)` チェックおよび `_safe_send_str` による完全例外隔離を行う。
  - `asyncio.create_task` 生成タスク（Pong 応答等）は `self._bg_tasks: Set[asyncio.Task]` に強参照登録し、`add_done_callback(self._bg_tasks.discard)` で自動解放して `Task exception was never retrieved` を根絶する。`stop()` 時は全残存タスクをキャンセル・`asyncio.gather(..., return_exceptions=True)` で回収する。
- **CPU バウンド計算時の GIL 協調解放**:
  - 重いバックテスト・最適化ループの合間に `time.sleep(0.005)` 等を挿入して OS レベルで GIL を解放し、メインイベントループの WebSocket Keep-Alive・価格更新・30秒監視ループの遅延を防止する。
- **デプロイ前標準検収コマンド**:
  1. 構文検証: `python -m py_compile`（対象 `.py` 一式）
  2. 受入＆単体テスト: `python -m unittest discover -s tests -p "*.py" -v`
  3. ステータス確認: `python show_symbol_status.py`


---

## §10. 4 号機：次世代非対称アルト・クロスセクション L/S ボット (`ls_basket_12h/`)

2021〜2026 年（6 年間・59 アルト・実測 Funding Rate 33万イベント・全12位相すべて6/6全黒字・2026年後半12/12全勝・コスト2倍ストレス・未来参照ゼロ破壊テスト誤差 `0.00e+00` 検証済み）を実証した **次世代 非対称ショート防御・完全等金額マーケットニュートラルモデル (`E7_ASYM_EQ_L_OF720_S_VKER720_VT25_Hyst6to9_12h`)** を、BingX 4 号機（主力 L/S エンジン）として独立稼働させる。

> **2026-12-10 銘柄選定・構造ブレイクスルー ＆ 2026-12-13 完全等金額（`1/K`）簡素化実証記録**:
> - **2026-12-10（非対称ショート防御 `E7-ASYM`）**: L/S 損益分解で足かせがショート側踏み上げであることを特定し、低相関かつ 2026年後半単独ネットSharpe `+2.09` の **出来高加重30日効率比 `vker_720`** をショート側専用第4因子として追加＋`6L+6S`（`Hyst 6→9`）へ上位集中。
> - **2026-12-13（完全等金額 `WEIGHT_SCHEME = "EQUAL"` への無破壊簡素化）**: 実稼働監査で旧 `1/vol_72` 逆ボラ加重は上限キャップ不在のため 6 年間で最大単一銘柄占有率 **`73.8%`**（`TRX` 979回・`BNB` 208回・30%超発生率 `43.5%`、2026-12-12実デモでも `TRX 51.4%` 偏重）を起こし、BTC相関 `-0.156` の隠れベータ漏れと不要リサイズ回転を誘発していたことを特定。`vol_72` 配分依存を完全撤廃した **完全等金額 (`1/K = 16.7%`)** へ簡素化した結果、追加パラメータゼロで全指標が大幅改善：
>   - **実証成績（05/17 UTC・保守片道 8.0bps / BingX実測 6.7bps）**: 最終残高（`\$100`→）**`\$8,680` / `\$9,281`**（旧 `1/vol` の 2.8 倍）、CAGR **`+114.5%` / `+117.1%`**、Sharpe **`2.54`**（IS `2.51` / OOS `2.57` の完全一貫性）、MaxDD **`-23.0%`**、Calmar **`4.99`**、2026年 **`+76.4%`**、平均回転率 **`16%`**（旧 `19%`）、BTC相関 **`-0.059`**（旧 `-0.156`）、平均片側レバ **`0.61x`**。全12位相で **6/6全勝 `12/12`**（12位相中央 Sharpe **`2.52`**・最低 **`2.21`**）・2026年後半 **`12/12`全勝**、コスト2倍（片道 16bps）ストレスでも **Sharpe `2.18`・CAGR `+91.5%`** を維持。さらに `\$90〜\$100` の少額口座でも全 6 銘柄均等（通常 `\$15.0`・VT25 最小 `0.45x` でも `\$7.5 >= \$5.5`）となり最小ロット壁を根本解消。
> - **不採用記録（再探索防止）**: `E7a`（`ker336+of720+fr168`: 前半3年IS低下）、`E7b`（`norm_pos` 追加: MDD `-36.2%` 悪化）、`E7c`（OF除外: 大幅低下）、`up_down_vol` / `idio_ker` / `sharpe_mom` 置換（12位相劣後）、旧 `1/vol_72` 無制限加重（最大 73.8% 偏重・Sharpe 2.07 止まり）、BTC β中立化・残差BTCヘッジ・高β/低β除外・短期出来高スパイク回避・流動性/ボラ下限カットの全17派生（2026-12-13 オフライン6年・12位相検証で現行等金額 `E7-ASYM-EQ` に全敗のため不採用）、および `案3 × DownCap` 単純掛け算（2026-12-18 検証：二重ブレーキによる底打ち後 V 字回復取り逃がしで最大 DD が `22.5% → 24.8%` へ悪化するため不採用）。
> - **2026-12-19（次期動的ロット調整 `PLAN3_EDGE` / ★案3単体の因果実証 ＆ 無破壊先行実装）**:
>   - 2021〜2026-12-17（全 4,292 スロット・59 アルト＋実測 FR）の解剖により、4 号機は強い正の歪度（`Skew = +1.17`）を持つため現行 `VT25`（両側標準偏差割り）は大勝高ボラ相場で `0.45x〜0.53x` へ縮み・低ボラレンジ（2022年 `0.72x`）で膨らむ構造的逆転を起こしていたことを特定。
>   - 因果 3 因子モデル **`PLAN3_EDGE`（`0.78 × BTC14d × Squeeze × Sh28`、片側レバ `0.35x〜1.15x`）** を実証：Phase 5（保守片道 8.0bps 全成行・`$100` 開始）で最終残高 **`$40,206`**（現行 `$7,908` の 5.1 倍）、CAGR **`+177.6%`**、Sharpe **`2.50`**（OOS **`2.62`**）、最大 DD **`-22.5%`**（現行 `-23.0%` 以下）、Calmar **`7.87`**（現行 `4.81`）、大勝/大敗レバ比 `W/L = 1.11`、**全 12 位相で Sharpe・Calmar とも `12/12` 全勝**、コスト 2 倍（16bps）でも Calmar **`5.67`**・全 6 年黒字を確認。
>   - **14 日間デモ卒業監査の凍結保護**: ローカルコード（`ls_config.py` / `ls_data.py` / `ls_strategy.py` / `bingx_ls_bot.py` / `tests/test_ls_bot.py` 全 35 テスト PASS・Colab 6 年パリティ一致）へ先行実装・Git 管理済みだが、デフォルトは **`SIZING_MODE = "VT25"` のまま凍結維持（VPS 未デプロイ）** とし、2026-12-27 `02:05 JST`（`28/28` スロット完了）まで現行デモ観察を見守ったうえで切替可否を判断する。

- **対象ユニバース**: BingX 検証済み **59 アルト**（BTC/ETH 除外、`1000BONK-USDT`〜`ZRO-USDT`）。リバランス直前に稼働先 API（VST デモまたは本番）の実上場・取引可能コントラクト一覧（`status == 1`）と自動照合し、非上場銘柄（例：VST 未上場の `ICP-USDT`）を自動除外する。
- **非対称スコア算出（完全因果・確定 1h 足 760本取得 ＋ 確定 FR 履歴・追加APIコールゼロ）**:
  - `ker_168 = sum_168h(ret_1h) / sum_168h(|ret_1h|)`（7 日トレンド効率比）
  - `of_dr_720 = sum_720h(delta_quote) / sum_720h(quote_volume)`（30 日累積成行買い比率）
  - `fr_carry_168 = -sum_168h(funding_rate)`（7 日累積 FR の逆順位：過熱ロング回避＆FRキャリー獲得）
  - **【ショート側専用 第4因子】`vker_720 = sum_720h(quote_volume * ret_1h) / sum_720h(quote_volume * |ret_1h|)`**（30 日出来高加重トレンド効率比：薄商いの踏み上げ予備軍をショートから排除し、大商いの本物下落トレンドを選別）
  - **Long スコア (`score_long`)**: `(rk_ker + rk_of + rk_fr) / 3.0`（FR 未取得時は `ker_168 + of_dr_720` の 2 因子フォールバック）
  - **Short スコア (`score_short`)**: `(rk_ker + rk_of + rk_fr + rk_vker) / 4.0`（FR 未取得時は `ker_168 + of_dr_720 + vker_720` の 3 因子フォールバック）
  - Binance `/fapi/v1/klines` `limit=760 <= 1000`（`MIN_REQUIRED_BARS = 721`）により追加 API コールゼロで全59銘柄を約2〜3秒で取得する。
- **バスケット構築・時間帯・全成行執行 ＆ 異常スプレッド最良指値保護**:
  - **時刻**: 12 時間ごと（**`05:05 UTC` / `17:05 UTC` ＝ `14:05 JST` / `02:05 JST`**、ロンドンクローズ直後プラトー帯）。
  - **全成行統一（`EXECUTION_MODE = "MARKET"`）＋異常スプレッド保護**: 平常時（スプレッド `<= 0.5%`）は Phase 1（決済）・Phase 2（新規＋リサイズ）とも待機 0 秒で即座に成行執行（逆選択ドリフトゼロ・所要 5〜10 秒）。スプレッドが **`0.5%`（50bps）超の異常時のみ**最良 `PostOnly` 指値を配置して 3 秒間隔・最大 60 秒待機し、約定すれば Maker 決済／収束または上限到達時はキャンセル＋取引所実建玉差分確認後に未約定残量のみ成行執行する（二重発注を物理防止）。
  - **非対称ヒステリシス選定 (`Hyst 6→9`, 重複ゼロ保証) ＆ 完全等金額配分 (`WEIGHT_SCHEME = "EQUAL"`)**: `score_long` 上位 **6 銘柄ロング**・`score_short` 下位 **6 銘柄ショート**（`6L + 6S`、継続保有銘柄は各自の 9 位圏内なら維持し、ロング/ショート重複を厳格排除）。各サイドの想定元本を `K` 銘柄へ **完全均等配分（`1/K = 16.7%`）** することで単一銘柄偏重を構造的に根絶し、`$100` 基準残高でも全銘柄均一 `$15.0`（VT25 最小 `0.45x` 時も全銘柄 `$7.5 >= $5.5`）を保証する。
  - **スタート資金 `$100` 基準・初期実弾上限キャップ (`LIVE_EQUITY_CAP_USDT = 100.0`) ＆ 動的レバレッジ制御 (`VT25`) ＆ 実 FR 同期**:
    - VST デモ/AIR 時は `virtual_equity_usdt`（初期 `$100.0 USDT`・確定 PnL ＋ BingX `/openApi/swap/v2/user/income` の確定 `FUNDING_FEE` 実受払い複利連動）、本番 (`--live`) 稼働時は取引所実口座残高 (`LIVE_SYNC_EXCHANGE_EQUITY = True`、初期安全上限 `LIVE_EQUITY_CAP_USDT = 100.0` でサイズ上限を隔離・拡大時は設定変更可) に対し、直近 14 日（28 スロット）の 4 号機純粋因果実現ボラティリティから目標年率ボラ `25%` となる片側レバレッジ（`0.45x〜1.20x`、ウォームアップ中初期値 `0.90x`）を動的算出する。残高制約時は最小注文額不変条件に基づき `K` を自動調整し、継続保有銘柄は `max($2.5, target * 20%)` 未満の微調整リサイズをスキップする。
- **14日間（28スロット）4ゲート卒業監査 (`ls_basket_12h/audit_bt_vs_live.py`) ＆ 本番切替前事前点検 (`live_preflight_check.py`)**:
  - 本番移行前は **`14日間（28スロット＝VT25 1周期）`** ロジックを凍結して VST デモで連続稼働させ、読み取り専用監査 CLI `python3 ls_basket_12h/audit_bt_vs_live.py --mode demo` で以下 4 ゲートを機械判定する：①実行漏れ・クラッシュゼロ（28/28）、②理論 BT との銘柄一致・残高カーブ一致・実測コスト（手数料＋スリッページ）`<= 8.0 bps`・実 FR 収支確認、③8日目以降の VT25 正常遷移・単一銘柄偏重ゼロ（`<= 17%`）・1〜3号機非干渉、④`python3 live_preflight_check.py --mode live` 合格（両建てモード・残高・他ボットロック維持）＋`--archive-demo-state --confirm` 退避後に 4 号機のみ二重ロック解除。
- **1〜3 号機との双方向「完全非干渉・動的排他ロック」規約**:
  - 4 号機はリバランス直前に 1 号機保有・待機銘柄を動的除外 (`DYNAMIC_F7_LOCK = True`) し、残余銘柄から 6L/6S を選定する。
  - 1 号機（`symbol_universe.is_ls_basket_active_symbol()`）・2 号機ゴールド（`gold_1h`）・3 号機 S&P500（`sp500_1d`）はいずれも 4 号機保有・予約銘柄（`ls_basket_12h/Data/ls_state.json`）およびホワイトリスト外銘柄を方向性 2 枠共有カウントから完全除外し、4 号機のポジションが他ボットのエントリーを阻害しない構造を保証する。
- **安全ガード ＆ 死活監視・毎時通知**:
  - `ALLOW_LIVE_TRADING = False` / `BINGX_IS_LIVE = False` 二重物理ロック（VST デモ実 API 標準）。
  - **単銘柄 `-15%` 緊急 SL の撤廃 (`EMERGENCY_SINGLE_LEG_SL_ENABLED = False`)**: 6 年監査で片側 SL はヘッジ崩れにより最大 DD を悪化させる反例が実証されたため標準無効化し、5 分間隔の Mark-to-Market 監視とポートフォリオ全体の `VT25`・日次確定損失 CB（`-$10.0 USDT` ＝ 基準残高の `-10%`）でリスクを統制する。
  - **公式 Google Colab 検証ノートブック ＆ 実運用干ばつ許容基準**: リポジトリ [`notebooks/BingX_Bot4_E7_ASYM_EQ_6L6S_Colab.ipynb`](file:///d:/python_bitcoin/motiobtc/bingx/bingx5_46/notebooks/BingX_Bot4_E7_ASYM_EQ_6L6S_Colab.ipynb)（Cell 9: 動的ロット全 8 案比較セル収録）および Google Drive `アンチグラビティ` フォルダ内 `BingX_Bot4_E7_ASYM_EQ_6L6S_Colab.ipynb`（＋スマホ版 Gemini 閲覧用 Google ドキュメント `BingX_Bot4_E7_ASYM_EQ_6L6S_Colab_Gemini閲覧用`）を SSoT とする。6年保守コスト（片道 8.0bps・完全等金額 `E7-ASYM-EQ`）における正常干ばつ上限は **最大DD `-23.0%`・最長DD回復 `157.5日`・最悪7日間 `-14.3%`・最悪30日間 `-17.6%`・最大連続マイナス `9スロット（4.5日）`** と定義し、短期の通常ノイズによる早計なロジック変更を防ぐ。
  - **全 4 ボット＋コレクター毎時統合 Discord 通知**: `unified_portfolio_summary.py --hourly --send`（Cron 毎時 `:02 JST`）および `ls_basket_12h/check_and_restart.sh`（5 分間隔 Cron）を継続維持する。
- **実弾移行前レッドチーム監査に基づく必須修正事項（14日間デモ卒業完了後・`ALLOW_LIVE_TRADING = True` 解禁前のブロッカー要件）**:
  > **凍結運用原則**: 2026-12-13 `14:05 JST`（`2026-12-13T05 UTC`）開始の 14 日間（28 スロット）VST デモ卒業監査期間中は現行稼働コードを一切変更・再起動せず凍結維持し、卒業完了後・実弾解禁前に以下 6 項目をすべて実装・単体テスト検証してから本番切替を行う。
  1. **発注タイムアウト／強制終了時の孤児ポジション・過剰エントリー根絶**:
     - 全注文への決定的 `clientOrderId` 付与、および **1 銘柄約定ごとの即時 `ls_state.json` 保存**（`finally` 一括保存依存を撤廃し、`kill -9`・OOM・VPS 再起動時のステート消失を防止）。
     - 起動時および 3 分後スロット再試行時に、`pending_symbols`（および 4 号機 `clientOrderId`）と取引所実建玉を突合して `owned_pos` へ自動回収する処理を実装し、通信タイムアウトで約定済みの自社ポジションを `collect_bot1_locked_symbols()` が「外部（1 号機）ロック銘柄」と誤認して永久放置（孤児化）＋次順位銘柄を追加発注する構造バグを根絶する。
  2. **口座隔離（サブアカウント分離推奨）＆ 証拠金余力検査・異常破綻ハードキャップ**:
     - 他ボット（1〜3 号機・外部建玉）とのクロス証拠金巻き添え清算を遮断するため、原則として **BingX サブアカウントによる 4 号機専用口座（初期 `\$100`）への物理分離** を推奨する。同一口座同居時は発注前の `availableMargin` 余力検査を必須化する。
     - 通常の `-15%` 単銘柄 SL はヘッジ崩れ防止のため無効を維持しつつ、ショート中の草アルト単発仕手暴騰（`+300%` 級の青天井損失）による口座全損を防ぐ **異常破綻ハードキャップ（単銘柄 `-45%〜-50%` 緊急カット）** を 5 分監視ループで有効化する。
  3. **片張り（デルタ崩壊）検知・自動中立化 ＆ MTM（含み損込み）全決済キルスイッチ**:
     - リバランス終了（3 回リトライ上限到達時を含む）時点で **`|Long総額 - Short総額| / 片側目標元本 > 25%`** の片張り不均衡が残存した場合、反対側を自動縮小して中立化するか、解消不能なら全建玉を成行決済（Flatten）して自動停止する。
     - 日次 CB（`-10%`）および新設する **累積最大 DD キルスイッチ（口座 MTM ピーク比 `-25%`）** は、確定損益のみではなく **含み損益（Unrealized PnL）込みの口座 MTM 基準** で判定し、発動時は「リバランス見送り（負け建玉の放置）」ではなく **全建玉の即時成行フラット化＋新規稼働停止** とする。
  4. **死活監視スクリプト (`check_and_restart.sh`) の `--demo` 固定解除 ＆ 監査ログ永続化**:
     - `check_and_restart.sh` の `--demo --loop` ハードコードを設定連動へ改修し、本番 `--live` 稼働中の自動再起動でデモモードへ先祖返りして本番ポジションが放置される事故を防止する。
     - 再起動時の `> "$LOG_FILE"` 白紙上書きを廃止（追記化＋リバランス結果の専用 `ls_rebalance_audit.jsonl` 永続化）し、プロセス再起動による `audit_bt_vs_live.py` の過去スロット欠損誤判定を根絶する。
  5. **コスト監査補正（Taker `6.0 bps`）・約定単価再照会・決済数量キャップ・非同期通信化**:
     - `audit_bt_vs_live.py` の全成行片道手数料前提を `5.0 bps` から実態の **BingX Taker `6.0 bps`（`0.06%`）** へ補正し、`05:00 / 17:00 UTC` 確定足終値からの約 5.5 分ラグ（Implementation Shortfall）込みの実効片道コストを計測する。成行注文レスポンスで `avgPrice == 0` が返却された場合は `get_order_status` で実約定単価を再照会し、`0 bps` 過小記録を防ぐ。
     - 通常成行クローズ時の取引所実保有数量キャップ（`min(req_qty, ex_qty)`）、減額リサイズ（`TRIM`）後の残存ダスト（`< min_usdt`）防止、契約別 `tickSize` 実値丸め、および `aiohttp.ClientSession` 再利用・非同期 `bookTicker` 化（同期 `requests.get` によるイベントループ停止解消）を行う。
  6. **データ鮮度（Stale Candle）ガード ＆ クロス取引所 FR 乖離監視**:
     - Binance 1h 足データの最新確定時刻鮮度検証（リバランス時刻に対し最新確定足クローズが 15 分以内であること）を追加し、API 障害時の古いローソク足による誤発注を遮断する。あわせてシグナル（Binance）と執行（BingX）の極端な FR 乖離を監視ログへ記録する。
- **Stage 1 最小ロット実弾（`\$100` キャップ固定）の定量合格・増額基準 ＆ 即時撤退（Kill）基準**:
  - **保守前提**: 6 年バックテスト（Sharpe `2.54` / MDD `-23.0%`）には 2026 年生存 59 銘柄固定による生存者バイアスおよびモデル構造選択バイアスが含まれるため、実運用での期待 Sharpe は BT の 5〜6 割（`1.3〜1.5` 程度）へ減衰する前提で資金管理を行う。14 日間（28 スロット）の VST デモ卒業監査＋上記必須修正完了後、**`LIVE_EQUITY_CAP_USDT = 100.0`（`\$100` 固定）のまま最低 30 日間（60 スロット・約 200 レッグ以上）** を Stage 1 実弾検証期間とする。
  - **Stage 1 合格（増額検討）ライン**:
    1. `/user/income` 実測手数料＋`05:00 / 17:00 UTC` 確定足終値基準スリッページ込みの **実効片道総コスト `<= 8.5 bps`（許容上限 `9.0 bps`）**。
    2. 理論 BT との銘柄一致率 **`>= 95%`**（F7 排他ロック除く）、かつコスト差調整後の月次リターン乖離 **`±3.0%` 以内**。
    3. スロット欠損・二重発注・孤児ポジション・片張り放置・強制清算（`INSURANCE_CLEAR`）すべて **`0 件`**。
    4. 期間中の口座 MTM 最大 DD **`> -15%`** かつ 60 スロット経過時点で手数料・実 FR 込み純損益プラス。
  - **即時稼働停止（Kill / 撤退）ライン**:
    1. 10 スロット移動平均の実効片道総コストが **`> 10.5 bps`** で定着（コスト負け）。
    2. 口座 MTM ピーク比 **`-25%` 到達**（6 年 BT 最大 DD `-23.0%` 超過）、または 1 スロット単発 **`-10%` 超の異常損失**。
    3. 二重発注・孤児ポジション・片張り放置・`INSURANCE_CLEAR` が **`1 回` でも発生** した時点で全建玉を即時成行決済し稼働停止する。

---

## §11. 開発・改善の実行姿勢 ＆ 品質基準（勝利への執念 ＆ 100倍思考）
- **勝利への執念**: すべてのタスク（戦略研究・実装・デバッグ・改善）において「とりあえず動く」で妥協せず、**勝利への執念** を持って最高水準の結果を取りにいくこと。
- **100倍よくする基準（高い目標から逆算する）**:
  - 改善・設計の際は小手先の微修正に留まらず、「100倍速く・100倍堅牢に・100倍シンプルにできないか」という水準から発想すること。
  - **無破壊の簡素化**: 既存動作を一切壊さず、不要な複雑さや重複コードを大胆に削減できないか常に検討すること。
  - **再発根絶テスト**: バグや仕様漏れを修正した際は単発修正で終わらせず、同種バグを網羅的に防ぐテスト（境界値・プロパティベース検証等）へ落とし込むこと。
  - **暗黙の不変条件と反例探索**: コードや戦略に潜む暗黙の前提・不変条件をすべて洗い出し、成立を確認するとともに、それを破る反例（ルックアヘッド、欠損、急変、エッジケース）を自ら探して潰すこと。
- **安全・客観性との両立**: 上記の徹底した追求と並行し、既存の安全ロック・稼働中の仕様保護・データドリブンな客観性（過学習の回避・誇張表現の禁止）は絶対に損なわないこと。
