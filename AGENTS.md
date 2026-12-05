# bitbank5_46 AI Agent Rules & Guidelines

## 1. Deployment & Code Synchronization Rule
- **Never directly overwrite/SCP code files (.py) from Windows to VPS.**
- Always follow the Git-based deployment workflow:
  1. Make and test code changes locally on Windows.
  2. Commit and push to GitHub (`git add`, `git commit`, `git push origin bitbank`).
  3. SSH into the VPS and pull the latest code (`cd /home/ubuntu/bitbank5_46 && git pull origin bitbank`).
  4. Safely verify/restart the bot process on the VPS (`bitbank5_46_1spot_limit.py --loop`).

## 2. Operation Mode (Pure Portfolio Monitor / Overseas 5m Sync Disabled by Default)
- **No Order Placement / No Air Trade**:
  - 発注処理・売買シグナル判定・エアトレード（ペーパートレード）は完全に廃止し、ボットは「実保有ポジション監査（保有銘柄レポート）」に専念する。
  - 海外取引所（Hyperliquid & BingX）5分足データ収集はデフォルトで停止中（手動実行時のみ `--enable-history` で有効化可能）。
  - レバレッジや余計な戦略バックテスト最適化・トレーリング等は行わない。

## 3. Cross-Exchange Portfolio Tracking & Asset Protection
- **Cross-Exchange Portfolio Tracking (毎時ポジション監査)**:
  - `portfolio_tracker.py` と連携し、**Bitbank（現物 RENDER, BTC 等）** および **Binance Japan（現物 NEAR 等）** の購入済み暗号資産を毎時06分サイクルごとに自動監査。
  - 保有数量、移動加重平均建値、現在市場価格、評価額、含み損益、未約定指値注文（拘束JPY）を、ボット起動時・定期スロット・毎時ループにてログおよびDiscordへ自動報告する。
- **Long-Term BTC Asset Protection**:
  - 口座内の長期保有現物BTC（0.1434 BTC等）は、ボットの操作対象外として安全に保護・監査表示される。

## 4. Execution Sequence & Periodic Timing Rule
- **Architecture Characteristic (1H Candle & REST API Only)**:
  - 5分足の監視ループや WebSocket 常時接続は使用せず、完全な **「1時間足（1h）確定足・HTTP REST API方式」** で動作する。
  - 毎時06分00秒に1回だけ数十秒稼働（ポジション監査・古いファイルクリーンアップ）し、残りの時間はスリープ待機するため、常時接続切断トラブルがなくVPSのCPU負荷が極めて低く安定する。
- **Startup Sequence**:
  - 1. Bitbank ASCII Art banner & account settings display (動作モード: ポジション監査 ＆ データ収集配信 (売買発注なし)).
  - 2. 起動時 総合ポジション監査（Bitbank BTC/RENDER ＆ Binance Japan NEAR）.
  - 3. 海外取引所（Hyperliquid & BingX）全銘柄マルチ時間足データ同期（非同期バックグラウンド実行）.
  - 4. 1時間足確定ポジション監査ループ開始.
- **Periodic Sync Slot (Every 8 Hours at 01:06, 09:06, 17:06 JST)**:
  - 8時間に1回の海外取引所全収集データ（直近8時間差分を足し合わせた4年分全期間アーカイブZIP）のバックグラウンド収集・Discord配信、および総合ポジション監査.
  - **Do NOT show the ASCII Art banner during periodic screening cycles** (banner is startup-only).

## 5. Dual-Exchange 120-Day 2-Part ZIP & Rate Limit / CPU Safety
- **Bitbank 47 Symbols Sync (`download_historical_candles.py`)**:
  - 47 JPY pairs × 120 days -> Part 1 (past 60d) & Part 2 (recent 60d) ZIPs uploaded to Discord.
- **Binance Japan 27 Symbols Sync (`download_binance_candles.py`)**:
  - 27 JPY spot pairs × 120 days -> Part 1 (past 60d) & Part 2 (recent 60d) ZIPs uploaded to Discord.
- **BingX Crypto Top 21 Symbols 5m Sync (download_crypto21_5m_history.py)**:
  - 21 selected crypto USDT pairs × 5m candles -> 2-month (60d) accumulation dataset -> Part 1 (past 30d) & Part 2 (recent 30d) or single consolidated (~5MB) ZIP uploaded to Discord.
- **Rate Limit & CPU Safety Guard**:
  - サーバー負荷およびVPSのCPUクレジット消費を徹底抑制するため、各銘柄間に `0.3秒`、ページネーション間に `0.05秒` のウェイトを挿入し、逐次（シングルスレッド）かつ低負荷ZIP圧縮で丁寧に取得する。

## 6. Data Retention & Disk Capacity Management Rule
- **Always keep only the latest data files and auto-cleanup old files.**
- Historical ZIP archives (`Data/bitbank_all_symbols_past_*.zip`, `recent_*.zip`, `Data/binance_japan_all_symbols_past_*.zip`, `recent_*.zip`) and plot charts (`Data/plots/*.png`) must be automatically pruned after 24 hours of retention (max 1 day) while keeping the latest 1 set safe.
- Single master CSVs (`historical_all_symbols_merged.csv`, `binance_japan_all_symbols_merged.csv`) and candle caches must always be cleanly updated in place without accumulating dated redundant CSV files.
- Execution logs (`bot_output.log`) must be rotated with a 15MB cap to permanently prevent VPS disk space exhaustion.

## 7. Cross-Platform Compatibility (Windows & Linux)
- Ensure all Python scripts run cleanly from Windows Command Prompt (`cmd.exe`) and PowerShell without unhandled exceptions, encoding crashes, or OS-specific path issues.
- All file IO operations must explicitly declare `encoding="utf-8"`.
- Use `pathlib.Path` for cross-platform path handling.
- External APIs and background tasks must be wrapped in fail-safe exception blocks (`except (Exception, BaseException):`) so that server downtimes (HTTP 503, timeouts) never terminate the main trading bot process.

## 8. Implementation Plan & Walkthrough Rule
- ALWAYS write the Implementation Plan and Walkthrough artifacts entirely in Japanese.

## 9. Polymarket Top 20 Daily Normalized Chart & Paper Trader
- `polymarket_top20_chart.py` monitors market sentiment by filtering top active non-closed Polymarket events (`fetch_top_active_events(limit=150)`) to 5 categories (`Crypto`, `Econ/Fin`, `Tech/AI`, `Geo`, `Politics` — excluding sports, esports, gaming/entertainment, tweet-count, and math/science markets, plus placeholders, <1d short-lived events, and settled extremes), plots 1-month normalized probability charts with `[Category]` labels (Base = 100%, split into Top 1-10 & Top 11-20) plus 96th-percentile smart Y-axis outlier clipping and `★` markers for causal 1h 3σ shocks (`|Δp| >= 3.0pt` & `>= 3.0σ`), displays a `🚨 【ボラ警戒モード】` banner when `Econ/Fin` or `Geo` 3σ shocks occur within 8h (`🟢 平常` otherwise), includes a Top 5 24-hour probability shock summary (`delta_24h_pt`), and posts to Discord (`real1_bitbank`) 3 times daily at 01:00, 09:00, and 17:00 JST via VPS cron.
- `polymarket_paper_trader.py` runs an independent virtual `Maker Buy No` paper-trading ledger (`$100` initial balance → `$200` target, 5% max per position, max 12 slots, non-geopolitical NegRisk + high-IV BTC/ETH targets) every 2 hours (`15 */2 * * *` via VPS cron) and reports events/scheduled summaries to `real1_bitbank` (zero real order placement).

## 10. 実行姿勢・品質基準（勝利への執念 ＆ 100倍思考）
- **勝利への執念**: すべてのタスク（戦略研究・実装・デバッグ・改善）において「とりあえず動く」で妥協せず、**勝利への執念** を持って最高水準の結果を取りにいくこと。
- **100倍よくする基準（高い目標から逆算する）**:
  - 改善・設計の際は小手先の微修正に留まらず、「100倍速く・100倍堅牢に・100倍シンプルにできないか」という水準から発想すること。
  - **無破壊の簡素化**: 既存動作を一切壊さず、不要な複雑さや重複コードを大胆に削減できないか常に検討すること。
  - **再発根絶テスト**: バグや仕様漏れを修正した際は単発修正で終わらせず、同種バグを網羅的に防ぐテスト（境界値・プロパティベース検証等）へ落とし込むこと。
  - **暗黙の不変条件と反例探索**: コードや戦略に潜む暗黙の前提・不変条件をすべて洗い出し、成立を確認するとともに、それを破る反例（ルックアヘッド、欠損、急変、エッジケース）を自ら探して潰すこと。
- **安全・客観性との両立**: 上記の徹底した追求と並行し、既存の安全ロック・稼働中の仕様保護・データドリブンな客観性（過学習の回避・誇張表現の禁止）は絶対に損なわないこと。
