---
title: 4号機 (ls_basket_12h) 現行本番仕様 ＆ 運用ルール
category: bots
updated: 2026-12-30
status: live-stage1
tags: [bot4, ls-basket, live, t80-h25-a20, vt15, crossed]
summary: 2026-12-30より4号機のみ単独LIVE稼働中($89.72スタート・上限$100キャップ)。T80_H25_A20 + VT15 + $5.50自動K縮小 + KS-30% + Fail-Closed CROSSED強制。1〜3号機はDEMO物理ロック継続。
---

# 4号機 (`ls_basket_12h/`) 現行本番仕様 ＆ 運用ルール

## 稼働ステータス（2026-12-30 時点）
- **稼働モード**: **4号機のみ LIVE 単独稼働中**（`ALLOW_LIVE_TRADING = True`, `BINGX_IS_LIVE = True` / 1〜3号機は DEMO ロック継続）
- **開始口座**: BingX USDT-M 無期限先物 `$89.72 USDT`（`LIVE_EQUITY_CAP_USDT = 100.0`・当面 `$100` 到達まで静観）
- **リバランス時刻**: `05:05 / 17:05 UTC`（`14:05 / 02:05 JST`）

## 現行戦略仕様 (`E7_ASYM_EQ_T80_H25_A20_VT15_Hybrid_12h`)
- **ユニバース (`B2`)**: 月次 30 日日次中央値出来高 Top 80（上場 30 日以上・Binance ∩ BingX）
- **4 因果因子**:
  - Long (3F): `ker_168` + `of_dr_720` + `fr_carry_168`
  - Short (4F): 上記 3F + `vker_720`（出来高加重 30 日効率比）＋ **`A20`（ショートのみ日次出来高中央値 `>= $20M`）**
- **回転抑制・配分**: `6L+6S` 完全等金額 `1/K`・ヒステリシス `25`・リサイズ閾値 `max($2.5, 20%)`
- **サイジング**: `VT15`（目標年率ボラ 15%・片側 `0.30x〜0.72x`・初期 `0.54x`）＋ `$5.50` 自動 K 縮小（`6→5→4`）
- **執行・安全ガード**:
  - 全成行 `MARKET`（異常スプレッド `>0.5%` 時のみ最良 PostOnly 最大 60s 待機）
  - **Fail-Closed `CROSSED` 強制**（`Data/crossed_margin_live.json` 永続キャッシュ・未確定時発注遮断）
  - 単銘柄 `-45%` ハードキャップ・MTM 日次 CB `-10%`・MTM ピーク DD キルスイッチ `-30%`・5 分監視での `ISOLATED` / 消滅建玉即時警告

## Stage 1 合格 / 即時停止基準（30 日 / 60 スロット）
- **増額検討ライン**: 実効片道総コスト `<= 8.5 bps`、BT 一致率 `>= 95%`、事故・清算 0 件、MTM 最大 DD `> -20%`、純損益プラス
- **即時停止ライン**: 10 スロット移動平均コスト `> 10.5 bps` 定着、MTM DD `-30%` 到達、二重発注・孤児・清算の再発
- **次期アップグレード候補**: [`oi28d-crowding-short.md`](../factors/oi28d-crowding-short.md)（`QTY_SHORT_-OI28`）
