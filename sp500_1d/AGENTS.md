# bingx_sp500_1d (Bot #3) AI Agent Guidelines

- 本サブプロジェクトは [`PROJECT_RULES.md`](file:///d:/python_bitcoin/motiobtc/bingx/bingx5_46/sp500_1d/PROJECT_RULES.md) および親の [`AGENTS.md`](file:///d:/python_bitcoin/motiobtc/bingx/bingx5_46/AGENTS.md) に完全準拠すること。
- `ALLOW_LIVE_TRADING = False` / `BINGX_IS_LIVE = False` の二重安全ロックをユーザー明示指示なしに解除しないこと。
- 平日日足フィルタ（UTC 土日足除外）は実市場検証済みの必須仕様のため撤廃しないこと。
- 1・2・3号機合算 `MAX_SHARED_ACCOUNT_POSITIONS = 2`（先着順）と固定枠 `15.0 USDT`（自動ハイレバ禁止）を厳守すること。
- デプロイは必ずローカル単体テスト ➔ Git push ➔ VPS `git pull` で行い、SCP 上書きを厳禁とする。
