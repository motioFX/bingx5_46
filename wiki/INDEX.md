# bingx5_46 共有 Wiki インデックス (`wiki/INDEX.md`)

> **自動生成ファイル**（更新: `2026-12-30 21:07 JST` / ページ数: `9`）  
> **運用鉄則（あいかわひびき氏スタイル）**: 全 AI エージェント（Antigravity / Muse 等）は、戦略検証・取引所 API 改修・本番変更の **着手前に必ず本インデックスを確認** し、完了後に該当トピックページと `journal/YYYY-MM-DD.md` を更新して `python wiki_manager.py rebuild` を実行すること。
> - Muse（あんこ）共有用 1 枚サマリー: [`MUSE_BRIEFING.md`](MUSE_BRIEFING.md)

## ボット現行仕様 (bots/)
| 更新日 | ページ | 状態 | 1行要約 | タグ |
|---|---|---|---|---|
| `2026-12-30` | [4号機 (ls_basket_12h) 現行本番仕様 ＆ 運用ルール](bots/bot4-ls-basket-12h.md) | `live-stage1` | 2026-12-30より4号機のみ単独LIVE稼働中($89.72スタート・上限$100キャップ)。T80_H25_A20 + VT15 + $5.50自動K縮小 + KS-30% + Fail-Closed CROSSED強制。1〜3号機はDEMO物理ロック継続。 | `bot4`, `ls-basket`, `live`, `t80-h25-a20`, `vt15` |

## 実取引所トラップ・インシデント教訓 (exchange-traps/)
| 更新日 | ページ | 状態 | 1行要約 | タグ |
|---|---|---|---|---|
| `2026-12-30` | [BingX /marginType レート制限(100410)と分離マージン強制決済トラップ (INC-003)](exchange-traps/bingx-margin-type-rate-limit.md) | `mitigated` | 本番初日12銘柄一括切替でBingX /marginType の300秒レート制限(code=100410)に抵触し、ICNT等4銘柄がISOLATED 10xのまま約定してICNT強制決済(-$0.84)。Fail-Closed遮断・永続キャッシュ・5分監視で根絶済み。 | `bingx`, `margin-type`, `rate-limit`, `100410`, `liquidation` |
| `2026-12-30` | [BingX 実運用におけるサイジング・最小注文額・板同期トラップ (INC-001/002)](exchange-traps/bingx-sizing-and-execution.md) | `mitigated` | 逆ボラ加重によるTRX 51.4%偏重(INC-001)、急変リサイズによる+6.14bps悪化(INC-002)、デモAPI板乖離、整数数量丸めによる最小注文額割れを体系化。 | `bingx`, `sizing`, `min-notional`, `bookticker`, `slippage` |

## 戦略・因子検証 (factors/)
| 更新日 | ページ | 状態 | 1行要約 | タグ |
|---|---|---|---|---|
| `2026-12-29` | [OI 28日変化率因子（PIT674 × Binance Vision）事前登録検証](factors/oi28d-crowding-short.md) | `candidate-v2` | 単独LSは不採用(Sharpe 0.69)だが、4号機ショート側へ枚数ベース逆張り(-OI28d)を第5因子追加(QTY_SHORT_-OI28)すると12/12位相全勝・Sharpe 1.26→1.45・5/5全年黒字。既存4因子とほぼ無相関(|r|<0.08)。 | `oi28d`, `crowding`, `short-alpha`, `pit674`, `binance-vision` |
| `2026-12-28` | [少額口座($89〜$100)における VT15 最低注文額下限 ＆ 自動 K 縮小検証](factors/vt15-min-order-floor.md) | `deployed` | $100でVT15+6L6Sを行う際の下限0.30x($5/leg)影響をPIT674全12位相で監査。0.30x固定は下限張り付き70%でDD悪化するが、KS-30%＋$5.50自動K縮小(6→5→4)ハイブリッドでCAGR +42.2%・KS30 0/12・注文拒否0%を両立。 | `vt15`, `min-order`, `auto-k`, `pit674`, `bot4` |

## 不採用墓場・再探索防止 (graveyard/)
| 更新日 | ページ | 状態 | 1行要約 | タグ |
|---|---|---|---|---|
| `2026-12-30` | [不採用墓場（再探索防止ログ）](graveyard/rejected-factors-and-sizing.md) | `archived` | 過去に検証して却下した因子・サイジング・ユニバース・ゲートの一覧。同じ袋小路の再探索を防ぎ、エッジの再現性を守る。 | `rejected`, `anti-overfit`, `factors`, `sizing`, `universe` |

## 日次ジャーナル (journal/)
| 更新日 | ページ | 状態 | 1行要約 | タグ |
|---|---|---|---|---|
| `2026-12-30` | [2026-12-30 日次ジャーナル（4号機LIVE開始・ICNT分離強制決済対応・共有Wiki構築）](journal/2026-12-30.md) | `recorded` | 4号機のみ単独LIVE稼働開始($89.72)。初日18:41にICNTがBingX marginTypeレート制限由来の分離マージンで強制決済(-$0.84)。残り3銘柄を安全クロス巻き直し＋4層Fail-Closed恒久対策(efb709c)を完了し、共有Wiki運用を開始。 | `bot4`, `live`, `incident`, `cross-margin`, `wiki` |
| `2026-12-29` | [2026-12-29 日次ジャーナル（OI 28日変化率因子 PIT674 事前登録検証）](journal/2026-12-29.md) | `recorded` | Muse依頼のOI28日変化率因子をPIT674×Binance Vision 191,156ファイルで事前登録検証。単独LSは不採用だが、4号機ショート第5因子追加(QTY_SHORT_-OI28)が12/12位相全勝・Sharpe 1.26→1.45・5/5全年黒字を達成。 | `factors`, `oi28d`, `pit674`, `muse`, `backtest` |
| `2026-12-28` | [2026-12-28 日次ジャーナル（4号機最終ハイブリッド仕様実装・本番口座準備・まい1.16倍音声固定）](journal/2026-12-28.md) | `recorded` | 4号機デモ卒業監査(28/28 PASS)後、PIT674最終ハイブリッド仕様(T80_H25_A20+VT15+$5.5自動K縮小+KS-30%)を実装・デプロイ。本番先物口座$89.72入金ALL GREEN確認、標準解説音声をAivisSpeechまい1.16倍へ固定。 | `bot4`, `vt15`, `preflight`, `voice`, `aivisspeech` |
