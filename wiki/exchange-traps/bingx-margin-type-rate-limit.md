---
title: BingX /marginType レート制限(100410)と分離マージン強制決済トラップ (INC-003)
category: exchange-traps
updated: 2026-12-30
status: mitigated
tags: [bingx, margin-type, rate-limit, 100410, liquidation, fail-closed, inc-003]
summary: 本番初日12銘柄一括切替でBingX /marginType の300秒レート制限(code=100410)に抵触し、ICNT等4銘柄がISOLATED 10xのまま約定してICNT強制決済(-$0.84)。Fail-Closed遮断・永続キャッシュ・5分監視で根絶済み。
---

# BingX `/marginType` レート制限 (`100410`) と分離マージン強制決済トラップ (`INC-003`)

## 1. 事象と実測影響（2026-12-30・4号機 LIVE 初日）
- `13:00 JST` の初回 12 銘柄一括エントリー時、先頭 5 銘柄（`AKE, ASTER, AT, DOGE, FET`）は `CROSSED` へ切替成功したが、後続の **`ICNT, PONS, SOL, STRK` の 4 銘柄が分離マージン（`ISOLATED 10x`）のまま約定**。
- `18:41:32 JST` に `ICNT-USDT` LONG（元本 `$8.1` / 分離証拠金わずか `$0.81`）が約 `-10%` 下落しただけで強制決済（`INSURANCE_CLEAR: -$0.8358 USDT` + 手数料 `-$0.0036`）。
- 残存 3 銘柄（特に `PONS-USDT` SHORT は清算価格まで `+6.9%`）を即座に成行決済 ➔ `CROSSED` 確定 ➔ 同サイズ再エントリーで全 11 建玉 `iso=False` 化（総資産 `$89.32 → $89.38`）。

## 2. なぜデモ 14 日間で見えなかったか（盲点）
1. **デモでは数週間かけて 1〜2 銘柄ずつ自然にクロス化されていた**ため、本番初日のような「未設定 12 銘柄を 30 秒以内に一括切替」するバーストが起きなかった。
2. BingX の `/openApi/swap/v2/trade/marginType`（GET/POST）は **極めて厳しいアカウントレート制限（`code=100410`・300 秒ロック）** がある。
3. 旧 `bingx_ls_api.py` の `ensure_leverage()` が `ensure_margin_type("CROSSED")` の返り値を無視し、失敗してもそのまま発注へ進む **非 Fail-Closed 構造** だった。

## 3. 実装済み 4 層恒久対策（コミット `efb709c`）
1. **Fail-Closed 発注遮断**: `ensure_leverage()` が `CROSSED` 確定時のみ `True` を返し、未確定（`100410` や応答不一致）時は新規 `OPEN` を物理ブロック（`MARGIN_TYPE_CROSSED_UNCONFIRMED`）。
2. **永続キャッシュ**: 確認済み `CROSSED` 銘柄を `ls_basket_12h/Data/crossed_margin_live.json` へ保存し、再起動や次スロットでの無駄な `/marginType` 連打を防止（新規切替間隔も `1.0s` へ緩和）。
3. **実建玉からの自己修復**: `get_all_positions_by_leg()` で `isolated=False` を自動登録、`isolated=True` を自動除外。
4. **5 分監視アラート**: `check_emergency_stops()` が実口座と照合し、`ISOLATED` 建玉や消滅（強制決済）建玉を検知したら即座に Discord 緊急警告を送信。

## 4. 全ボット・新規口座展開時の鉄則
- **新規口座・新規ボット初回起動時は必ず取引所の前提設定 API でレート制限を踏む前提**で設計すること。
- マージン方式（`CROSSED`）・レバレッジ・両建てモード等の前提設定は、例外なく **Fail-Closed（確認不能なら発注遮断）** で実装する。
- BingX は建玉保有中に `ISOLATED → CROSSED` へ直接変更できないため、必ず **エントリー前** に確定させる必要がある。
