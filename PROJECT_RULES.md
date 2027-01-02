# bingx5_46 BingX USDT無期限先物 自動売買システム 公式運用・開発仕様書 (PROJECT_RULES)

**Single Source of Truth (`PROJECT_RULES.md`) / 最終精査日: 2026-12-28**
本ドキュメントは、`d:\python_bitcoin\motiobtc\bingx\bingx5_46`（BingX USDT無期限先物 自動売買スイート / 決済通貨: `USDT`）における全 4 ボット＋約定フローコレクターの取引ロジック、データ基盤、発注執行・リスク管理、およびサーバー運用に関する唯一の仕様原本です。すべてのコード変更・テスト・デプロイは本仕様に完全準拠して実施します。

---

## §0. システム全体像・4ボット構成 ＆ 二重安全ロック

### 0.1 稼働 4 ボット＋コレクター一覧（Oracle Cloud VPS #2 常駐）
| 号機 / プロセス | ディレクトリ・主スクリプト | 対象・ロジック SSoT | 枠・資金管理 | 口座モード（現在） |
|---|---|---|---|---|
| **1号機（F7 アルト）** | `bingx5_46_1futures_limit.py` | 中堅 18 アルト / **F7 Two-Pillar C7** (`val_poc_30m` + `h3b_squeeze_1h` + 4約定フローガード) | 1〜3号機共有 **先着最大 2 枠** / 単発 `\$15.0` 固定・日次 CB `-\$1.50` | VST デモ（二重ロック `False`） |
| **約定フロー収集** | `bingx_orderflow_collector.py` | 全 22 銘柄 WS `@trade` ➔ `Data/lake/orderflow_lake.db`（5m バケット集約・pandas 不使用・RAM ~35MiB） | 読み取り専用データ供給 | 常駐稼働 |
| **2号機（Gold 1h）** | `gold_1h/` | `NCCOGOLD2USD-USDT` 専有（1〜3号機共有枠参照・相互非干渉） | 共有 2 枠内 | VST デモ（`False`） |
| **3号機（SP500 1d・アーカイブ）** | `sp500_1d/` | `NCSISP5002USD-USDT`（`SP500_DIP_EMA100_RSI2` / 9年間 `METH-011/012` 監査で損益分岐 `13bp`・DSR `24%` と判明したため日足枠を 5号機 BTC CTA へ一本化・コード無破壊温存） | 稼働停止（Cron 解除済み） | **無破壊アーカイブ（二重ロック `False`）** |
| **4号機（L/S 12h）** | `ls_basket_12h/bingx_ls_bot.py` | アルトクロスセクション L/S **`T80_H25_A20` + `VT15` ハイブリッド**（月次Top80・Hyst25・S出来高`>=\$20M`・`0.30x〜0.72x`・`\$5.5`自動K縮小・KS `-30%`） | 独立枠（1〜3号機と完全非干渉）/ `\$100` 基準＋`VT15` 動的レバ | **Stage 1 実弾稼働中（4号機単独）** |
| **5号機（BTC 日足 CTA）** | `btc_cta_1d/bingx_btc_bot.py` | `BTC-USDT` 単一 **`BTC_1D_CONVEXITY_V1`**（UTC 01:00 確定日足 EMA50＋20日ドンチャン両建て・初期 SL `1.5 ATR`・RP `3.0%`・連続 DD ブレーキ・`3.0 ATR` 日足トレール・MaxHold 30日） | 完全独立枠（1〜4号機と銘柄重複 0%・Fail-Closed CROSSED） | **VST デモ稼働（二重ロック `False`）** |
| **6号機（S4_V2 週次 L/S・アーカイブ）** | `s4_ls_weekly/bingx_s4_bot.py` | 固定 21 アルト週次 L/S **`S4_V2` (`A9` 4v4 / `A7` 5v5)**（コード・テストのみ無破壊温存、BingX の L/S は 4号機 LIVE へ一本化） | 稼働停止（Cron 解除済み） | **無破壊アーカイブ（二重ロック `False`）** |

### 0.2 二重物理安全ロック ＆ VST デモ実 API 検証規約
全ボット共通で、本番リアル発注（`https://open-api.bingx.com`）への誤切替を物理的に遮断する二重ロックを維持する：
```python
ALLOW_LIVE_TRADING = False  # 本番リアル口座への発注・キャンセル・STOP_MARKET を物理遮断
BINGX_IS_LIVE = False       # False: VSTデモ (open-api-vst.bingx.com) / True: 本番 (open-api.bingx.com)
BINGX_IS_AIR = ("--air" in sys.argv or "--mock" in sys.argv)  # False: 実API発注 / True: 仮想AIR
```
- 本番切替には `ALLOW_LIVE_TRADING = True` かつ `BINGX_IS_LIVE = True`（4号機は加えて起動引数 `--live`）の両立を必須とする。
- デモ運用時は BingX 公式 VST デモ口座（`open-api-vst.bingx.com`）で実 API 発注・キャンセル・ポジション照会・`/openApi/swap/v2/user/income` 損益同期を実行する。
- **本番板単一参照規約**: BingX Web UI の板・約定判定は VST デモ時でも本番リアル板に同期しているため、契約仕様（`/openApi/swap/v2/quote/contracts`）および相場板気配値（`/openApi/swap/v2/quote/bookTicker`）はデモ時であっても**常に本番公開 API（`open-api.bingx.com`）から取得**する。

### 0.3 1号機 全体動作シーケンス ＆ 主要モジュール
```mermaid
flowchart TD
    P0["Phase 0: 起動 (python3 -u) & 二重ロック確認 & Discord起動バナー"] --> PA["Phase A: SQLiteレイク5m同期 + 3窓地合い(23票)/2日振れ幅 + 既存建玉監査 + WS接続(>=4800本)"]
    PA --> PB["Phase B: 30秒常駐監視ループ"]
    PB --> PB1["正時/4h枠: OI・FR蓄積 / 毎時軽量地合い更新(反転時のみ再選定) / 4h定期F7再評価"]
    PB --> PB2["30秒決済監視: avgPrice参照 Soft Exit + ネイティブSTOP_MARKET(0.35%外側)同期 -> 全キャンセル後成行決済"]
    PB --> PB3["30秒新規監視: F7 C7ゲート判定 -> (vol_ratio DESC)競合裁定 -> 本番板参照 PostOnly指値(5m×3回追随)"]
```

| モジュール | 役割 |
|---|---|
| `symbol_universe.py` | 固定21アルト・中堅18アルト・ベンチマーク (`BTC-USDT`)・常時除外大型 (`BTC`/`ETH`)・他ボット専有銘柄 (`EXTERNAL_BOT_SYMBOLS`)・4号機排他判定 (`is_ls_basket_active_symbol`) の唯一定義 |
| `lake_store.py` / `candle_5m_store.py` | SQLite WAL データレイク（`Data/lake/bingx_lake.db` 9テーブル・無制限蓄積）・5m足 SSoT からの確定足リサンプリング（`15m/30m/1h/4h`）・OKX過去補完 |
| `orderflow_store.py` / `bingx_orderflow_collector.py` | 独立 SQLite WAL DB（`Data/lake/orderflow_lake.db`・5mバケット集約・保持120日・Binance 36h初期補完）と超軽量 WS `@trade` 収集プロセス |
| `strategy_f7_two_pillar.py` / `lake_live_bridge.py` | **1号機 F7 C7 SSoT**（`val_poc_30m` + `h3b_squeeze_1h` + 2日振れ幅 + 4約定フローガード + 保険SL算出）およびライブ橋渡し |
| `bingx5_46_1futures_limit.py` / `bingx5_46_2api.py` / `bingx_ws_manager.py` | 1号機 30秒監視ループ・PostOnly追随・REST/WS通信・`avgPrice` 取得・`STOP_MARKET` 同期 |
| `real_trade_tracker.py` / `unified_portfolio_summary.py` | `/user/income` 損益同期・決済軌跡チャート・10日/14日BT比較/月次レポート・全4ボット毎時統合 Discord 通知 |
| `ls_basket_12h/` | **4号機 L/S 12h 独立パッケージ**（`ls_config.py`, `ls_data.py`, `ls_strategy.py`, `ls_order_guard.py`, `bingx_ls_api.py`, `bingx_ls_bot.py`, `audit_bt_vs_live.py`） |
| `live_preflight_check.py` | 本番切替前事前点検 CLI（両建てモード・実残高・他ボットロック確認・デモステート退避） |

---

## §1. 1号機 銘柄ユニバース ＆ ボット間非干渉定義 (`symbol_universe.py`)

- **固定21取引対象アルト (`FIXED_TRADABLE_SYMBOLS`)**:
  `HYPE-USDT`, `SOL-USDT`, `DOGE-USDT`, `XRP-USDT`, `SUI-USDT`, `AVAX-USDT`, `LINK-USDT`, `APT-USDT`, `NEAR-USDT`, `ARB-USDT`, `UNI-USDT`, `OP-USDT`, `TIA-USDT`, `RENDER-USDT`, `INJ-USDT`, `TAO-USDT`, `AAVE-USDT`, `ENA-USDT`, `ZEC-USDT`, `1000PEPE-USDT`, `WIF-USDT`
- **データレイク・ノーマライズ対象 (`LAKE_UNIVERSE_SYMBOLS`)**: 上記 21 アルト ＋ `BTC-USDT`（地合い2票専用・売買完全除外）＝ **計 22 銘柄**。
- **中堅 18 アルト特化 (`TRADABLE_MID_CAP_SYMBOLS`)**: 超大型 3 銘柄（`SOL-USDT`, `DOGE-USDT`, `XRP-USDT`）および `BTC-USDT`, `ETH-USDT` は 1 号機の実売買対象から除外する（データ蓄積・地合い判定は全 22 銘柄）。外部データ取得時は `PEPE ➔ 1000PEPE-USDT`, `RNDR ➔ RENDER-USDT` へ正規化する。
- **ボット間完全非干渉・専有銘柄隔離**:
  - `EXTERNAL_BOT_SYMBOLS`（2号機 `NCCOGOLD2USD-USDT`・3号機 `NCSISP5002USD-USDT`）および 4 号機保有・予約銘柄（`ls_basket_12h/Data/ls_state.json`）は、1 号機の口座監査・Graceful Exit・SL同期・一括決済・損益集計から完全に除外する。
  - **枠共有ルール**: 1・2・3 号機は相互参照により **口座合算で先着最大 2 枠（`MAX_ACTIVE_POSITIONS = 2`）** を共有する。4 号機は独立枠として 1〜3 号機の 2 枠カウントから除外し、代わりに 4 号機側がリバランス直前に 1 号機保有・待機銘柄を動的除外（`DYNAMIC_F7_LOCK = True`）する双方向排他ロックを維持する。

---

## §2. データパイプライン（SQLite WAL レイク ＆ 約定フロー蓄積）

### 2.1 正本データレイク (`Data/lake/bingx_lake.db`)
- **同期プリミティブ**: `PRAGMA foreign_keys=ON; PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;`、データ保持期限なし（無制限追記）。
- **9テーブル構成**: `universe_symbols`, `market_candles`（確定足 `ts_utc + tf_sec <= cutoff_utc` のみ）, `market_oi_fr`（毎時 BingX 自前蓄積 `Data/oi_store/` ＆ OKX補完・`merge_asof(..., direction="backward", tolerance=7200)` 因果結合）, `regime_snapshots`, `backtest_runs`, `backtest_cells`, `backtest_simulated_trades`, `daily_selections`, `live_trades`。
- **5分足 SSoT ＆ ウォームアップ保証**: 確定 `5m` 足のみから決定論的に `15m / 30m / 1h / 4h` をリサンプリング（`drop_unclosed=True`）。`H3b` の 168h 分位＋BB20 を保証するため最低 **`>= 4,800` 本の `5m` 足** を保持する（不足時は OKX REST で自動補完）。

### 2.2 市場約定フロー蓄積 (`Data/lake/orderflow_lake.db`)
- 超軽量常駐プロセス `bingx_orderflow_collector.py` が全 22 銘柄の WS `@trade` を 5 分バケット（`open, close, quote_volume, tb_quote, delta_quote, trades, large_buy_usd, large_sell_usd, source`）へ集約し 10 秒ごとに UPSERT（保持 120 日）。
- 起動時に過去 36h の未収録分を Binance 公開 REST（`source='binance_rest'`）で補完（`bingx_ws` 実測分は上書きしない）。無次元比率（`bar_dr, cvd_2h, absorption_long, btc_bar_dr`）は即時有効化し、`trades_ratio` のみ直近 21h が同一ソース（`>= 90%`）の時だけ評価する。DB 未生成・停止・鮮度切れ時は例外終了せず **安全透過（C4 相当で継続）** とする。

### 2.3 スクリーニング周期 ＆ 検証コスト規約
- **定期再評価 (`ANALYSIS_HOURS = [1, 5, 9, 13, 17, 21] JST`)**: 4 時間間隔で F7/WF 差分更新。チャート・10日レポートの Discord 送信は 8 時間節目（`01:00 / 09:00 / 17:00 JST`）および起動時のみ。非該当正時は `refresh_hourly_regime_for_bot` で軽量更新し、地合い反転時のみオフスケジュール再評価を発動する。
- **2段階 WF OOS (`Opt 90d -> Eval 90d`) ＆ 悲観コスト**: 1号機検証は往復 **`0.08%`**（Maker `0.02%` + Taker `0.06%`）・1枠 `\$15.0` 固定で厳格控除する。

---

## §3. 3窓全体地合いエンジン ＆ 2日ノーマライズ振れ幅指標

- **3窓全体地合い（23票体制）**: `1h` 確定足の直近 **14日（336h）・7日（168h）・2日（48h）** について、`BTC-USDT`（2票）＋固定 21 アルト（各1票）＝ 23 票の過半数（12票）で各窓を判定し、3窓多数決で `overall_regime`（`BUY / SELL / NEUTRAL`）を決定。3窓すべて一致時を `ULTRA_BUY` / `ULTRA_SELL` ティアとする。結果は `Data/market_state.json`・`Data/regime_history.csv`・SQLite へ保存する。
- **2日ノーマライズ振れ幅指標（直近 48h 確定 `1h` 足）**:
  - `norm_amp_2d`: 各銘柄の `(max(norm) - min(norm)) * 100` の全銘柄中央値（通常 `BUY` 相場の押し目利幅確保判定 `>= 11.0%`）。
  - `norm_disp_2d`: 48h 最終正規化値 `final_norm` の銘柄間 `(P90 - P10) * 100`（団子相場 `< 5.0%` 除外）。
- **ノーマライズ前半高安監査**: `BUY` 時に「前半50%以内に高値があり現在値が半値未満」、`SELL` 時に「前半50%以内に安値があり現在値が半値超え」の銘柄を `is_norm_excluded` として除外する。
- **クジラセンチメントフィルター完全廃止**: 後追い・機会損失のため定期取得・除外・表示とも完全廃止済み。

---

## §4. 1号機：F7 Two-Pillar 戦略体系（C7 オーダーフロー拡張 SSoT）

2021〜2026 年全 6 暦年（中堅 18 アルト・単発 `\$15.0`・往復 `0.08%` 手数料・最大 2 枠・日次 CB `-\$1.50`）で **747 取引・勝率 51.3%・PF 1.52・純損益 +\$65.33・最大 DD \$5.65（Ret/DD 11.55）・IS PF 1.38 / OOS PF 1.64・全 6 年黒字** を実証した **C7 仕様（`F7_30mNoEU_Amp2d_S8bNoExhDisp2d_WF90d_OF`）** を単一 SSoT（`strategy_f7_two_pillar.py`）として運用する（旧 6 戦略はテスト後方互換のみ維持）。

| 項目 | Pillar 1: `val_poc_30m` (LONG) | Pillar 2: `h3b_squeeze_1h` (SHORT) |
|---|---|---|
| **時間足 / 地合い解放** | **`30m` 足** / **`ULTRA_BUY` または (`BUY` かつ `norm_amp_2d >= 11.0%`)** | **`1h` 足** / **`overall_regime == "SELL"`** |
| **除外・前提・C7ガード** | `not is_norm_excluded` / **欧州時間 (`16:00〜22:00 JST`) 禁止 (`NoEU`)**<br>**C7 約定フロー**: `cvd_2h >= -0.13` かつ `absorption_long >= -0.05`（※DB未充足時は安全透過） | `not is_norm_excluded` / **`norm_disp_2d >= 5.0%`** / **疲れ切り除外 (`NoExh`: `btc_ret14d >= -10%` かつ `sym_ret14d >= -20%`)**<br>**`WF90d` 因果ゲート**（90日台帳 `n>=10` で `net<-3.0 & pf<0.85` 休止 / `pf>=1.0 or net>=0` 解除・同一1h足キャッシュ）<br>**C7 約定フロー**: `trades_ratio >= 1.8` かつ `btc_bar_dr >= -0.13`（※未充足・ソース混在時は安全透過） |
| **エントリー条件** | `warmup >= 155` / 指数減衰 MP(`120, half_life=60, bins=50, va=0.70`)<br>`VAL * 0.965 <= close <= VAL * 1.002` かつ `vol_ratio >= 1.2` | `warmup >= 170` / `BB(20, ddof=0)` 幅 `<= q25(168h)` on `shift(1)`<br>`vol_ratio >= 1.5` かつ `close < low.rolling(48).min().shift(1)` |
| **TP / SL / トレール** | TP = `max(VAL + (VAH - VAL) * 0.70, epx * 1.006)`<br>SL = `epx - min(2.0 * ATR14, epx * 0.040)` | **S8b 段階トレール**: 初期 `epx + 2.0 * ATR14`、翌足以降 `min(init_sl, trough + 2.0 * prev_atr)`、利益 `>= 1.5 * entry_atr` で **`BE_LOCK_SL = epx * 0.9980`** ロック |
| **反転撤退 (`FlipBE`) / MaxHold** | `SELL` 時のみ `>= epx * 1.0020` / **MaxHold `1440分` (24h)** | `BUY` 時のみ `<= epx * 0.9980` / **MaxHold `7200分` (120h)** |
| **競合裁定 / 執行** | `(vol_ratio DESC, symbol ASC)` 順・Best Bid `PostOnly` 指値（5m×3回追随） | `(vol_ratio DESC, symbol ASC)` 順・Best Ask `PostOnly` 指値（5m×3回追随） |

- **取引所ネイティブ保険逆指値 (`STOP_MARKET` / `MARK_PRICE`)**: 30 秒ソフト SL（`eff_sl`）を第一執行としつつ、`eff_sl` の **`0.35%` 外側**（現在値から最低 `0.20%` 離隔、有利方向 `0.05%` 以上移動時のみラチェット更新・失敗時 120s クールダウン）に取引所側 `STOP_MARKET` を併用する。
- **不採用記録（再探索防止）**: **4号機 `B2` 動的ユニバース（月次・30日日次中央値出来高 Top 18〜80）の 1号機への横展開（2026-12-24 検証・不採用）** — 150 アルト（2021〜2026-12-23）検証で、Pillar 1（`val_poc` 押し目回帰）は新興・仕手銘柄の貫通下落を `vol_ratio` 上位で逆選択して全サイズで悪化（現行固定 18 中堅: PF `1.28` / MaxDD `\$4.43` / 2026 `+\$1.97` vs `B2` Top 18〜80: PF `0.98〜1.10` / MaxDD `\$6.90〜\$15.67` / 2026 全マイナス）、Pillar 2（`h3b_squeeze_1h`）も Top サイズ間でプラトー不在の不安定挙動を確認。1号機は **現行の固定 18 中堅アルト維持**（安定中堅の押し目回帰）とし、4号機（新規高出来高のモメンタム）との自然な棲み分けを維持する。

---

## §5. 1号機 発注執行 ＆ リスク管理規約

- **Maker PostOnly 優先 ＆ 3回ティック退避**: `best_bid`（Long）/ `best_ask`（Short）へ `PostOnly` 配置（参照終値と `0.5%` 超乖離時は参照価格へフォールバック）。交差リジェクト時（`101215 / 109425 / 101209` 等）は最新板から `attempt_idx * tick_size` 外側へ最大 3 回自動退避。シグナル終了・追随上限・ゲート無効化・CB 発動時は即座に `active_order_cancel()` で撤去する。
- **平均取得価格 (`avgPrice`)・決済前全キャンセル・丸め込み**: 建値・損益判定は `avgPrice` を最優先参照。成行決済直前は必ず未約定指値・保護逆指値を全キャンセルする。数量・価格は `contracts` の `quantityPrecision / pricePrecision / tradeMinQuantity` で厳格丸めを行う。
- **サイズ・レバレッジ・CB・Graceful Exit**:
  - `LEVERAGE_FACTOR = 10.0`、`BINGX_TARGET_POSITION_VALUE_USDT = 15.0`、ナンピン完全ゼロ（`MAX_TRADES_COUNT = 1`）、24h SL クールダウン撤廃（`SL_COOLDOWN_HOURS = 0.0`）、日次回数制限撤廃（`DAILY_MAX_TRADES = 0`）。
  - **日次損失 CB (`-\$1.50 USDT`)**: JST 09:00 リセットで `daily_pnl_usdt + min(0, total_unrealized_pnl) <= -1.50` 到達時は新規エントリーを翌朝 09:00 JST まで停止。
  - **Graceful Exit**: 約定直後に `Data/scale_in_state.json` へ戦略メタ・SL/TP・`lake_trade_id` を永続化し、再起動や対象外化後もエントリー時条件で決済監視を完遂する（`EXTERNAL_BOT_SYMBOLS` は除外）。

---

## §6. レポーティング・取引所損益同期 ＆ Discord / Drive 配信規約

- **文字化け・数式誤爆防止**: Discord マルチパート送信は必ず UTF-8 `payload_json` を使用し、全 matplotlib 描画で `plt.rcParams["text.parse_math"] = False`（対数軸には `NullFormatter` / 明示目盛）を適用する。
- **起動バナー ＆ 毎時サマリー**: 起動時のみ `AUTO TRADING SYSTEM START` バナーを `force_send=True` 送信（8h定期バナーなし）。毎時 `:02 JST` に `unified_portfolio_summary.py --hourly --send` が全 4 ボット＋コレクターの統合状況（残高・共有枠・異常検知・含み損益）を配信し、1号機毎時テーブルは 3 カラム（`銘柄 / 現在価格 / ポジション`）＋ `🏛️ F7状態` 行で統一する。
- **チャート集約 ＆ 損益同期**:
  - エントリー時画像出力は廃止（テキストのみ）。決済確定時のみ `plot_exit_chart`（軌跡点線・損益・理由）＋直近 10 日間実損益チャート（Clean/Detail 2枚）を送信。ノーマライズ比較チャート（14d/7d/2d・PMH/PML 重畳）は起動時および `01:00 / 09:00 / 17:00 JST` のみ送信。
  - `/openApi/swap/v2/user/income` をフィルタなし一括取得して `REALIZED_PNL + TRADING_FEE + FUNDING_FEE` の真の純損益を `real_trade_tracker.py` へ同期（他ボット専有銘柄は除外、未紐付けボット決済は時刻差 900s・損益差 ±\$0.50 以内で重複排除）。
  - 毎日 `09:00 JST`（＋起動時）に 14 日間理論 BT vs 実運用比較レポート、毎月 1 日 `09:00 JST` に月次レポートを配信。
- **ウォークスルー・レポート・`PROJECT_RULES.md` 配信規約**:
  - 長文の検証まとめ・ウォークスルー報告は `discord_voice_briefing.py` 経由で `bingx_credentials.json` の `webhooks.test4_backtest` へ **① 日本語音声 MP3（10MB 未満・`payload_json`）＋ ② 整理テキスト（1通 `<=1,900` 文字分割）** を連続送信する（Webhook URL は一切出力しない）。
  - **標準音声仕様**: 第1優先はローカル **AivisSpeech Engine**（CPUモード `--no-use_gpu`）の **「まい（ノーマル）」**（モデル UUID: `e9339137-2ae3-4d41-9394-fb757a7e61e6` / `speedScale=1.16` / `intonationScale=0.95` / 文間 `0.18秒`）。ローカルエンジン未稼働環境のみ **`edge-tts`（`ja-JP-NanamiNeural`, `+5%`）** へ自動フォールバックする。
  - **音声台本「結論ファースト・強調構成」規約**: 解説音声は必ず **冒頭 1〜2 文で最終結論・判定（合格／不採用／不成立／赤字／要警戒など）を明確に言い切って強調** し、一拍おいてから根拠の主要数値・詳細・注意点を述べる構成とする（穏やかな声質でも悪い報告や却下判定がぼやけないよう、冒頭で白黒をはっきり伝える）。
  - **`PROJECT_RULES.md` 更新時**は、**① Google Drive `アンチグラビティ` フォルダ（ID: `1cEJuXaSRu5ZBxI0N4YBPAAXPZBo4kNUV`）へ `.md` をアップロード** し、**② 同時に Discord（`test4_backtest`）へ音声 MP3 ＋ 整理テキストを送信** する。Colab ノートブック・長期保管データも同フォルダへ格納する。

---

## §7. 本番環境 (Oracle Cloud VPS #2)・Git デプロイ ＆ 堅牢化規約

- **接続情報**: ホスト `158.101.157.117` / ユーザー `ubuntu` / SSH 鍵 `C:\Users\user\OneDrive\Desktop\OracleVPS\id_rsa.oracle2` / ディレクトリ `/home/ubuntu/bingx5_46` / Venv `/home/ubuntu/pybot-env`。
- **死活監視 (5分間隔 Cron)**: 各ボットの `check_and_restart.sh` がアンバッファ起動（`python3 -u`）で常駐監視する（1号機＋コレクター、2号機 `gold_1h`、3号機 `sp500_1d`、4号機 `ls_basket_12h`）。ログは追記＋世代退避し、`> "$LOG_FILE"` 白紙上書きを禁止する。
- **標準 Git デプロイ規約（`.py` / `.sh` の SCP 上書き厳禁）**:
  1. ローカル検証（`python -m py_compile` ＆ `python -m unittest` 全テスト PASS）
  2. `git add` ➔ `git commit` ➔ `git push origin main`
  3. VPS で `git pull origin main && chmod +x check_and_restart.sh */check_and_restart.sh`（Git 上も `100755` 維持）➔ 対象プロセスのみ安全再起動 ➔ ログ稼働確認
- **堅牢化標準**: 全ファイル I/O に `encoding="utf-8"` と `pathlib.Path`、`.gitattributes` で `*.sh` を LF 固定。外部通信・WS 送信は例外隔離し、`asyncio.create_task` は `self._bg_tasks` で強参照管理する。重い CPU 計算中は `time.sleep(0.005)` で GIL を協調解放する。

---

## §8. 4号機：次世代非対称アルト・クロスセクション L/S ボット (`ls_basket_12h/`)

BingX 4 号機は、**`05:05 / 17:05 UTC`（`14:05 / 02:05 JST`）** の 12 時間リバランスで動く独立アルトコイン L/S バスケットエンジンである。

### 8.1 旧凍結版 卒業監査完了実績 ➔ PIT674 最終採用本番仕様（VST デモ実 API 検証中）
> **卒業監査完了記録（2026-12-27 02:05 JST）**: `2026-12-13 14:05 JST` 開始の 14 日間（`28/28` スロット）VST デモ卒業監査は、Gate 1〜3 **全 PASS**（欠損 `0`・一部失敗 `0`・強制清算 `0`・平均スリッページ `+0.54 bps`・BT 銘柄一致 `95.3%`・最大単一銘柄比率 `19.2%`・1〜3号機干渉 `0`・実 FR `+\$1.00`）で完了。続いて廃止銘柄 165 件を含む **完全ポイントインタイム 674 銘柄（PIT674）全 12 位相監査** の結果と、12/28 02:05 JST 実 API での `PLAN4+G10` 急変リサイズ（12 件同時調整・スリップ `+6.14 bps`）を踏まえ、実弾投入本体を **低回転・低ボラ・最低注文額保証ハイブリッド仕様（`T80_H25_A20 + VT15(0.30x〜0.72x) + \$5.50自動K縮小 + KS -30%`）** へ一本化し、VST デモ（`ALLOW_LIVE_TRADING = False` 維持）へ反映完了。

| 要素 | 旧デモ凍結仕様（12/13〜12/27 卒業 PASS） | **現行 PIT674 最終採用仕様（VST デモ稼働・Stage 1 実弾候補）** | `ls_config.py` 設定値 |
|---|---|---|---|
| **戦略コア・配分** | `E7-ASYM-EQ`（`6L+6S`・`Hyst 6→9`・完全等金額 `1/K`） | **`E7-ASYM-EQ` ＋ 低回転 `Hyst 6→25` ＋ `\$5.50` 自動 K 縮小（`6→5→4`）** | `WEIGHT_SCHEME = "EQUAL"` / `HYST_EXIT_K = 25` |
| **対象ユニバース** | 固定 59 アルト（古参化） | **`★B2` 月次 Top 80（30日日次中央値出来高・上場 30 日以上）** | `DYNAMIC_UNIVERSE_ENABLED = True` |
| **ショート流動性保護** | なし | **`★A20`（ショートのみ 30 日日次中央値出来高 `>= \$20M` 制限・不足時フォールバック）** | `SHORT_MIN_MED_DAILY_VOL_ENABLED = True` |
| **動的サイジング** | `VT25`（目標 25%・`0.45x〜1.20x`） | **`★VT15`（目標 15%・`0.30x〜0.72x`・初期 `0.54x`・急変リサイズ抑制）** | `SIZING_MODE = "VT15"` |
| **新規上場供給監視** | 読み取り専用監視のみ | **読み取り専用監視継続（実効ゲートは急変回避のため OFF）** | `FRESH_LISTING_GATE_ENABLED = False` |
| **MTM キルスイッチ** | ピーク比 `-25%` | **ピーク比 `-30%`（`\$100` 開始で `-\$30` 上限・8/12/16bps 全 12 位相 `KS30=0/12`）** | `MAX_DD_KILL_SWITCH_PCT = 0.30` |
| **口座・実弾上限** | VST デモ（`\$100` 仮想残高） | **4号機のみ Stage 1 実弾稼働中（2026-12-30〜 / `LIVE_EQUITY_CAP_USDT = 100.0`・1〜3号機は DEMO 物理ロック維持）** | `ALLOW_LIVE_TRADING = True` / `BINGX_IS_LIVE = True`（4号機単独） |

*(注: `PLAN4` / `PLAN3_EDGE` / `PLAN3_E1` / `VT25` / `G10` / `S>=90d` も CLI・設定オプションとして互換実装を保持)*

### 8.2 コアロジック（`E7-ASYM-EQ` ＆ 全成行＋異常スプレッド保護）
- **4 因果因子（確定 `1h` 足 760 本取得 ＋ 確定 FR 履歴・追加 API コールゼロ）**:
  - `ker_168 = sum_168h(ret_1h) / sum_168h(|ret_1h|)`（7 日トレンド効率比）
  - `of_dr_720 = sum_720h(delta_quote) / sum_720h(quote_volume)`（30 日累積オーダーフロー買い比率）
  - `fr_carry_168 = -sum_168h(funding_rate)`（7 日累積 FR 逆順位：過熱回避＆FR キャリー）
  - **【ショート専用第4因子】`vker_720 = sum_720h(qv * ret_1h) / sum_720h(qv * |ret_1h|)`**（30 日出来高加重効率比：薄商い踏み上げ回避）
  - **Long スコア**: `(rk_ker + rk_of + rk_fr) / 3.0` / **Short スコア**: `(rk_ker + rk_of + rk_fr + rk_vker) / 4.0`（FR 欠損時は 2F/3F へ安全フォールバック）。
- **非対称ヒステリシス ＆ 完全等金額配分 (`1/K`)**: 上位 6 銘柄ロング・下位 6 銘柄ショート（9 位圏内維持、ロング/ショート完全排他）。旧 `1/vol_72` 加重の単一銘柄最大 73.8% 偏重を撤廃し、全銘柄均等（`\$100` 基準でも全銘柄均一、最小注文額 `\$5.5` クリア）とする。継続保有の微調整は `max(\$2.5, target * 20%)` 未満をスキップする。
- **全成行執行 (`EXECUTION_MODE = "MARKET"`) ＋ 異常スプレッド保護**: 平常時（スプレッド `<= 0.5%`）は待機 0 秒で即座に成行執行（Phase 1 決済 ➔ Phase 2 新規・調整）。スプレッド `> 0.5%` の異常時のみ最良 `PostOnly` 指値を 3 秒間隔・最大 60 秒待機し、未約定残量のみ実建玉差分確認後に成行執行する。

### 8.3 次期本番 3 モジュール仕様（`PLAN4`・`★B2`・`★G10`・`★S>=90d`）＆ 実証実績
1. **`PLAN4` 動的レバレッジ**: `clip(0.90 × BTC14d[0.45..1.30] × Squeeze[0.50..1.00] × Sh28[0.70..1.25], 0.35, 1.20)`。強い正の歪度（`Skew = +1.17`）を活かし、上昇・好調期に伸ばして下落・スクイーズ時に縮める。
2. **`★B2` 月次動的ユニバース (`ls_data.py: refresh_monthly_dynamic_universe`)**:
   - UTC 月初に Binance ∩ BingX 実上場アルト（BTC/ETH/ステーブル/非ASCII/上場 30 日未満除外）の上位候補から **確定 1d 足 30 本の日次出来高中央値 Top 80** を自動選定し `Data/dynamic_universe_state.json` へキャッシュ（月中リバランスは追加 API ゼロ、API 障害時はキャッシュ/固定 U59 へ安全フォールバック）。
   - 30 日「合計」ではなく「日次中央値」を使うことで 1〜2 日だけの単発仕手スパイクを自動排除しつつ、アルファが古参の **3.4〜4.4 倍** 高い上場 1〜6 ヶ月目の注目銘柄を継続補充する。
3. **`★G10` 新規上場アルファ供給・稼働前提ゲート (`ls_strategy.py: compute_fresh_listing_vitality`)**:
   - **大前提**: 高出来高な新規上場銘柄の浮上自体が本戦略のアルファ源泉である。Top 80 内の「上場 30〜180 日 ＆ 日次中央値出来高 `>= \$10M`」銘柄数 **`HV10_Fr180`** は、`4〜7 銘柄` で年率 **`+168.3%` / Sharpe `2.70`** である一方、**`1 銘柄（SCARCE）` で年率 `-20.2%` / Sharpe `-0.63`** へ転落する。
   - **ゲート動作**: `HV10_Fr180 >= 2` ➔ **`1.00x`（通常）** / `== 1` ➔ **`0.50x`（半減）** / `== 0` ➔ **`0.00x`（待機：既存建玉を全決済し 0L+0S フラット待機、待機スロットは `slot_base_returns` へ混ぜず汚染防止）**。
   - **フェイルセーフ**: ゲート無効時も読み取り専用監視（`FRESH_LISTING_MONITOR_ENABLED = True`）で `HV10_Fr180` / `BN_new90d` をログ・Discord へ記録する。API 通信障害時（`api_ok = False`）は誤決済を防ぐため必ず **`1.00x` 安全透過** とする。
4. **`★S>=90d` 非対称ショート最小上場日数ガード**:
   - 上場 `30〜60日` の 12h `+25%` 急騰頻度は 2 年以上古参の **9.2 倍**（`87.3 bps` vs `9.5 bps`）に達する。ロングは `>= 30日` で新興アルファを取りつつ、ショートのみ `>= 90日` へ限定（成熟銘柄不足時は自動フォールバック）することで単発踏み上げを回避する。

#### PIT674 最終採用ハイブリッド仕様 6 年間実証成績（廃止 165 件含む全 674 アルト・全 12 位相・`T80_H25_A20 + VT15 0.30x + \$5.5自動K縮小`）
| 片道コスト | CAGR (12p中央) | MedDD | WorstDD (12p最悪) | Calmar | Sharpe | OOS Sharpe | 最小1銘柄 | `\$5.5`割れ | **`KS30`到達** |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **8 bps**（デモ実測近傍） | **+46.4%** | **-21.6%** | **-26.5%** | **2.16** | **1.64** | **1.87** | `\$5.50` | **0.0%** | **0/12** |
| **12 bps** | **+44.3%** | **-22.5%** | **-26.6%** | **2.01** | **1.58** | **1.82** | `\$5.50` | **0.0%** | **0/12** |
| **16 bps**（厳格基準） | **+42.2%** | **-23.9%** | **-28.2%** | **1.80** | **1.52** | **1.78** | `\$5.50` | **0.0%** | **0/12** |
| **20 bps**（超厳格） | **+40.1%** | **-25.5%** | **-30.7%** | **1.61** | **1.46** | **1.73** | `\$5.50` | **0.0%** | **1/12** |
| *(対照) 旧 `VT25` @16bps* | *+66.7%* | *-36.9%* | *-43.1%* | *1.84* | *1.51* | *1.77* | *`\$8.18`* | *0.0%* | ***11/12*** |

- **実務知見**: 残高 `\$110` 以上で下限 `0.30x` でも `6L+6S`（`\$5.50/leg`）をフル維持する。`\$100` 開始時は下限付近のみ自動で `5L+5S`（`\$6.00/leg`）へ縮小して発注拒否を防止し、最低 `\$110〜\$120` へ育つまで複利維持する運用を推奨する。全 72 ヶ月どの月初から `\$100` 参入しても最悪ボトムは `\$78.8`（2022-01 参入）、`-\$30` キルスイッチ到達は `0/72 ヶ月`。

#### （参考）旧 180 銘柄パネル実証成績比較（カットオフ撤廃・2021-01〜2026-12-23・PLAN4・片道 8bps 全成行）
| モデル | Phase 05 CAGR | Phase 05 MaxDD | Phase 05 Calmar | 12位相 MedCAGR | 12位相 MedCalmar | 12位相 MedOOS | **Phase 05 2026年** | **12位相 2026年** | **Phase 05 / 12p 2026Q4** | 12bps Clm |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 現行固定 `U59`（VT25参考） | +114.5% | -23.0% | 4.99 | — | — | 2.57 | +76.4% | — | — | (16b Sh 2.18) |
| 現行固定 `U59`（PLAN4参考・先読み含） | +201.3% | -30.1% | 6.68 | 204.5% | 6.96 | 2.67 | +56.7% | +85.4% | -9.4% / -9.4% | 5.24 |
| `B2_180 + G10`（両側 `>=30d`） | +184.4% | -29.2% | 6.32 | 186.6% | 5.44 | 1.87 | +260.8% | +379.0% | +12.1% / +1.5% | 5.04 |
| **`★完成構成: B2_180 + G10 + S>=90d`** | **+192.8%** | **-29.4%** | **6.56** | **193.8%** | **5.95** | **2.03** | **+318.1%** | **+463.3%** | **+13.9% / +1.8%** | **5.04** |

### 8.4 実装済み安全・堅牢化ガード（レッドチーム監査 6 項目・全 57 単体テスト検証済み）
1. **孤児ポジション根絶**: 全注文へ決定的 `clientOrderId` (`LS4-...`) を付与し、**1 銘柄約定ごとに即時 `ls_state.json` 永続化**。起動・再試行時に `pending_symbols` / `orphan_watch_symbols` / `clientOrderId` と取引所実建玉を突合して自動回収する。
2. **台帳ガード・証拠金余力・異常破綻ハードキャップ (`ls_order_guard.py`)**: 1 注文上限 `\$500`・発注前 `availableMargin` 1.25 倍余力検査・クローズ実数量キャップ・減額リサイズ時のダスト残存防止を実装。通常の単銘柄 `-15%` SL はヘッジ崩れ防止のため無効とし、ショート暴騰による破綻のみを防ぐ **単銘柄 `-45%` 異常破綻ハードキャップ** を 5 分監視で有効化。なお本番は **BingX サブアカウントによる 4 号機専用口座（初期 `\$100`）分離を推奨** する。
3. **片張り自動中立化 ＆ MTM キルスイッチ**: リバランス後 `|Long - Short| / target > 25%` 時は重い側を自動縮小して中立化（解消不能なら全決済＋停止）。**MTM（含み損込み）日次 CB `-10%`** および **MTM ピーク比累積 DD `-30%` キルスイッチ（`MAX_DD_KILL_SWITCH_PCT = 0.30`）** 到達時は全建玉を即時成行フラット化＋自動停止する。
4. **監査ログ永続化 ＆ 再起動安全**: `ls_rebalance_audit.jsonl` へ毎スロット構造化記録を追記永続化し、`check_and_restart.sh` のモード連動・追記ログ化を適用する。
5. **執行・コスト精度**: 実効コスト監査は BingX Taker `6.0 bps` ＋ `05:00/17:00 UTC` 終値基準の Implementation Shortfall 込みで計測。成行応答 `avgPrice == 0` 時は注文再照会を実施。`aiohttp` セッション再利用・非同期 `bookTicker`・契約別 `tickSize` 丸めを適用。
6. **データ鮮度 ＆ FR 乖離監視**: 1h 確定足クローズ鮮度（15 分以内）を検証して古いデータ発注を遮断し、Binance vs BingX の 8h 換算 FR 乖離（`>= 5 bps`）を監視記録する。
7. **Fail-Closed クロスマージン強制 ＆ 5 分 `ISOLATED`/消滅監視 (`efb709c`・全 53 テスト検証済み)**: 新規 `OPEN` 前に BingX 側での `marginType == CROSSED` 確定を必須化し、レート制限（`100410`）や不一致で未確定の場合は **分離マージン発注を物理ブロック（`MARGIN_TYPE_CROSSED_UNCONFIRMED`）**。確認済み銘柄は `Data/crossed_margin_live.json` へ永続保存（初回切替間隔 `1.0s`）、ポジション照会時に `isolated` フラグを自動学習・除外し、5 分監視（`check_emergency_stops`）で万一の `ISOLATED` 建玉や消滅建玉を即時 Discord 警告する。

### 8.5 卒業監査 ➔ Stage 1 実弾（`\$100` キャップ固定）合格・撤退基準 ＆ 公式 Colab
- **14 日間（28 スロット）4 ゲート卒業監査 (`ls_basket_12h/audit_bt_vs_live.py --mode demo`)**:
  ①実行漏れ・クラッシュゼロ（28/28）、②理論 BT 一致・実測片道コスト `<= 8.0 bps`・実 FR 収支確認、③VT 遷移・単一銘柄偏重ゼロ（`<= 17%`）・1〜3 号機非干渉、④`python3 live_preflight_check.py --mode live` 合格＋`--archive-demo-state --bot4-only --confirm` 退避後に 4 号機のみ二重ロック解除。
- **Stage 1 実弾検証（`LIVE_EQUITY_CAP_USDT = 100.0` 固定・最低 30 日 / 60 スロット）**:
  - **保守前提**: 生存者・選択バイアスを考慮し、実運用期待 Sharpe は BT の 5〜6 割（`1.0〜1.3`）、平常時年率 `+20〜+40%`・最悪年 `-15%`（ボトム `\$79`）想定で資金管理する。
  - **合格（増額検討）ライン**: ①実効片道総コスト `<= 8.5 bps`（上限 `9.0 bps`）、②理論 BT 銘柄一致率 `>= 95%` かつコスト調整後月次乖離 `±3.0%` 以内、③欠損・二重発注・孤児・片張り放置・強制清算（`INSURANCE_CLEAR`）すべて `0 件`、④期間中 MTM 最大 DD `> -20%` かつ 60 スロット純損益プラス。
  - **即時稼働停止（Kill）ライン**: ①10 スロット移動平均コスト `> 10.5 bps` 定着、②MTM ピーク比 `-30%` 到達または単発 `-10%` 超異常損失、③二重発注・孤児・片張り放置・`INSURANCE_CLEAR` が `1 回` でも発生した時点で即時全決済＆停止。
- **公式 Google Colab 検証ノートブック SSoT（Drive `アンチグラビティ` 格納済み）**:
  1. `notebooks/BingX_Bot4_PIT674_Final_T80_H25_A20_VT15_Hybrid_Colab.ipynb`（**最終採用 `T80_H25_A20 + VT15 0.30x + \$5.5自動K縮小ハイブリッド (KS -30%)` PIT674 674銘柄専用**）
  2. `notebooks/BingX_Bot4_PIT674_Step1to4_Audit_Colab.ipynb`（PIT674 Step 1〜4 統合監査・U59 バイアス分解・低回転化アブレーション）
  3. `notebooks/BingX_Bot4_NextGen_B2_G10_Short90d_Colab.ipynb`（参考：`PLAN4 + B2 + G10 + S>=90d` 180 銘柄比較）

### 8.6 不採用記録（再探索防止ログ）
- **銘柄選定・配分**: 旧 `1/vol_72` 無制限加重（最大 73.8% 偏重）、`E7a/E7b/E7c`、`up_down_vol / idio_ker / sharpe_mom` 置換、BTC β中立化・残差ヘッジ・高/低β除外・短期出来高スパイク回避・24h/48h/72h 短期因子追加（回転率 41〜74% 悪化）。
- **サイジング**: `案3 × DownCap` 単純掛算（V字回復逃しで MDD 悪化）、14 日双方向トレンド上げ（`|Ret14| / aKER336 / SyncBidir`：2022 年マイナス転落）、`PLAN3_E1`（増加分の約 88% は平均レバ上昇由来のため実験枠留め・ETH 依存ゼロの `PLAN4` 優先）。
- **ユニバース・ゲート**: 20 銘柄縮小（分散崩壊で OOS Sharpe `0.51〜1.14`）、120 銘柄無選別拡張（低流動性混入で 2026 年 `-34.8%`）、ボラ上位 5% 除外（`B4`: 大勝ち除外で劣化）、2 層ハイブリッド固定枠（`C1〜C4`: 単純 `B2` に劣後）、`BN_new90d <= 6` 一律 `0x` 停止（`G6`: 年率 `+49%` 帯まで捨てて Calmar 低下）、両側 `min_age >= 45d/60d`（ロング側新興アルファ喪失で CAGR `-20〜-34pt` 低下）。
- **次期検証済み有望候補（未実装・保持メモ）**: PIT674 × Binance Vision 日次 `metrics`（2022–2026 丸 5 年・12 位相事前登録検証）にて、枚数ベース逆張り `-OI28d` は **単独 LS は不採用**（Sharpe `0.69`）だが、**4 号機ショート第 5 因子追加（`QTY_SHORT_-OI28`）は 12/12 位相全勝**（VT15 @16bps: CAGR `+32.7% → +38.6%` / MedDD `-23.5% → -19.4%` / Sharpe `1.26 → 1.45` / 5/5 全年黒字・既存 4 因子と相関 `< 0.08`・VPS から Binance `openInterestHist` HTTP 200 確認済み）。現行版での `$100` 到達・安定確認後の V2 昇格候補として記録する。

### 8.7 実運用インシデント教訓 ＆ 実取引所トラップ知見ログ (Operational Lessons Learned)
本番・実 API 運用で実際に遭遇した想定外トラップと恒久対策を時系列で蓄積する（将来の新規ボット・新規口座移行時に必ず再確認すること）。

| ID | 発生日 (JST) | 対象 | 事象・実測影響 | 根本原因（デモで見えなかった盲点） | 恒久対策 ＆ 再発根絶ルール |
|---|---|---|---|---|---|
| **`INC-001`** | 2026-12-12 | 4号機 (DEMO) | `TRX-USDT` が片側建玉の **51.4%** を占有する極端な銘柄偏重が発生 | `1/vol_72` 逆ボラ加重により低ボラ 1 銘柄へ資金が集中する構造欠陥 | `WEIGHT_SCHEME = "EQUAL"`（完全等金額 `1/K`）へ移行し、単一銘柄偏重を構造的にゼロ化（回帰テスト実装済み）。 |
| **`INC-002`** | 2026-12-28 | 4号機 (DEMO) | `PLAN4+G10` 切替直後のスロットで 12 銘柄同時リサイズが発生し、実測スリッページが **`+6.14 bps`** へ悪化 | 急変する乗数（`0.44x → 0.97x`）と低ヒステリシス（`9`）の組合せにより不要な同時売買が誘発 | 本番本体を低回転ハイブリッド（`T80_H25_A20 + VT15 0.30x–0.72x + \$5.50自動K縮小`）へ一本化し、実測スリップを `+3.4〜+3.6 bps`・売買 0 回スロット頻出へ改善。 |
| **`INC-003`** | **2026-12-30** | **4号機 (LIVE初日)** | **18:41 JST に `ICNT-USDT` LONG（元本 `\$8.1`）が `-10%` 程度で強制決済（`INSURANCE_CLEAR: -\$0.84`）。残り保有中 `PONS / SOL / STRK` も分離マージン 10 倍のまま残存（`PONS` は清算まで `+6.9%` の危険状態）** | ① デモ口座では数週間かけて 1〜2 銘柄ずつクロス化されていたため顕在化しなかったが、**本番初日の 12 銘柄一括切替**で BingX `/openApi/swap/v2/trade/marginType` の厳格レート制限（**`code=100410` / 300 秒ロック**）に抵触。<br>② `ensure_leverage()` が `ensure_margin_type("CROSSED")` の失敗を無視して発注へ進む非 Fail-Closed 構造だった。 | ① 緊急処置: 分離の 3 銘柄（`PONS/SOL/STRK`）を成行決済 ➔ `CROSSED` 確認 ➔ 同サイズ再エントリーで全 11 建玉 `iso=False` 化（総資産 `\$89.32 → \$89.33`）。<br>② 恒久修正（`efb709c`）: 新規 `OPEN` 前の **`CROSSED` 確定を Fail-Closed 必須化**（未確定時は物理遮断）、`Data/crossed_margin_live.json` 永続キャッシュ＋切替間隔 `1.0s` 化、ポジション照会時の `isolated` 自動学習・除外、5 分監視での `ISOLATED` / 消滅建玉即時 Discord 警告、回帰テスト追加。<br>③ **全ボット共通原則**: 新規口座・初日一括起動時は必ず取引所固有のレート制限を踏む前提で、**マージン方式・レバレッジ・両建て等の前提設定は例外なく Fail-Closed（確認不能なら発注遮断）で実装する**こと。 |

---

## §9. 開発・改善の実行姿勢 ＆ 品質基準（勝利への執念 ＆ 100倍思考）
- **勝利への執念**: すべてのタスク（戦略研究・実装・デバッグ・改善）において「とりあえず動く」で妥協せず、**勝利への執念** を持って最高水準の結果を取りにいくこと。
- **100倍よくする基準（高い目標から逆算する）**:
  - 改善・設計の際は小手先の微修正に留まらず、「100倍速く・100倍堅牢に・100倍シンプルにできないか」という水準から発想すること。
  - **無破壊の簡素化**: 既存動作を一切壊さず、不要な複雑さや重複コードを大胆に削減できないか常に検討すること。
  - **再発根絶テスト**: バグや仕様漏れを修正した際は単発修正で終わらせず、同種バグを網羅的に防ぐテスト（境界値・プロパティベース検証等）へ落とし込むこと。
  - **暗黙の不変条件と反例探索**: コードや戦略に潜む暗黙の前提・不変条件をすべて洗い出し、成立を確認するとともに、それを破る反例（ルックアヘッド、欠損、急変、エッジケース）を自ら探して潰すこと。
- **安全・客観性との両立**: 上記の徹底した追求と並行し、既存の安全ロック・稼働中の仕様保護・データドリブンな客観性（過学習の回避・誇張表現の禁止）は絶対に損なわないこと。
