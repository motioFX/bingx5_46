# bingx_gold_1h AI Agent Rules & Guidelines

本プロジェクト `bingx_gold_1h`（BingX ゴールド 1時間足ブレイクアウト2号機）の作業時は [`PROJECT_RULES.md`](./PROJECT_RULES.md) を唯一の仕様原本（SSoT）として遵守すること。

## 必須遵守事項
1. **1号機への絶対非干渉**: 親リポジトリ `D:\python_bitcoin\motiobtc\bingx\bingx5_46` および `/home/ubuntu/bingx5_46` の既存1号機コード・設定・状態・プロセスに一切触れないこと（認証 JSON のみ読み取り参照）。
2. **二重安全ロック厳守**: `ALLOW_LIVE_TRADING = False` および `BINGX_IS_LIVE = False`（VST デモ実 API 検証）を維持すること。本番公開 API は相場データ（`bookTicker` / `contracts` / `klines`）取得専用とする。
3. **固定資金枠厳守**: 口座全体残高ベースの発注サイズ計算を禁止し、`FIXED_NOTIONAL_USDT = 15.0`（レバレッジ 10倍）のみを用いること。
4. **Git デプロイ厳守**: Oracle Cloud VPS #2（`158.101.157.117` / `/home/ubuntu/bingx5_46/gold_1h`）への `.py` ファイル SCP 直接上書きを禁止し、ローカル検証 ➔ `git push origin main` ➔ VPS `git pull` のみ許可する。
5. **機密保護**: `bingx_credentials.json` は `.gitignore` で除外し、Git 管理・ログ出力へ絶対に含めないこと。
