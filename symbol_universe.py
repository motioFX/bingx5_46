# -*- coding: utf-8 -*-
"""
bingx5_46 統一銘柄ユニバース定義 (Single Source of Truth)

仕様:
- 実取引対象ユニバース: 21アルト銘柄 (PROJECT_RULES.md 準拠)
- 相場環境判定専用ベンチマーク: BTC-USDT
- データレイク管理ユニバース: 合計 22銘柄 (21アルト + BTC-USDT)
- 完全除外メガキャップ: BTC-USDT, ETH-USDT (売買エントリー対象外)
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set

BENCHMARK_SYMBOL: str = "BTC-USDT"

EXCLUDED_MEGA_CAPS: List[str] = ["BTC-USDT", "ETH-USDT"]
EXCLUDED_TRADE_MEGA_CAPS: List[str] = ["SOL-USDT", "DOGE-USDT", "XRP-USDT"]

# 独立稼働する別ボット（2号機: gold_1h / 3号機: sp500_1d 等）の専有銘柄。
# 同一口座（VSTデモ/本番）共有時の誤介入・決済・損益混入を防ぐため、
# 1号機の口座監査・ポジション一括取得・全決済・API損益同期から完全に除外する。
EXTERNAL_BOT_SYMBOLS: List[str] = ["NCCOGOLD2USD-USDT", "NCSISP5002USD-USDT"]

# 独立枠で稼働する専有銘柄（1号機の口座監査・損益集計からは除外しつつ、1〜3号機共有2枠カウントには混入させない）
INDEPENDENT_BOT_SYMBOLS: List[str] = ["BTC-USDT"]

FIXED_TRADABLE_SYMBOLS: List[str] = [
    "HYPE-USDT",
    "SOL-USDT",
    "DOGE-USDT",
    "XRP-USDT",
    "SUI-USDT",
    "AVAX-USDT",
    "LINK-USDT",
    "APT-USDT",
    "NEAR-USDT",
    "ARB-USDT",
    "UNI-USDT",
    "OP-USDT",
    "TIA-USDT",
    "RENDER-USDT",
    "INJ-USDT",
    "TAO-USDT",
    "AAVE-USDT",
    "ENA-USDT",
    "ZEC-USDT",
    "1000PEPE-USDT",
    "WIF-USDT",
]

# データレイク蓄積対象 (実取引21銘柄 + 地合いベンチマークBTC-USDT = 計22銘柄)
LAKE_UNIVERSE_SYMBOLS: List[str] = list(FIXED_TRADABLE_SYMBOLS) + [BENCHMARK_SYMBOL]

# 超大型除外済みの中堅アルト実取引ユニバース (18銘柄 / PROJECT_RULES.md 準拠)
TRADABLE_MID_CAP_SYMBOLS: List[str] = [
    s for s in FIXED_TRADABLE_SYMBOLS if s not in EXCLUDED_TRADE_MEGA_CAPS
]

# OKX / Binance 等の外部取引所シンボル補完時に、BingX表記へ正規化するためのエイリアス
_CANONICAL_ALIASES: Dict[str, str] = {
    "PEPE": "1000PEPE-USDT",
    "PEPE-USDT": "1000PEPE-USDT",
    "1000PEPE": "1000PEPE-USDT",
    "RNDR": "RENDER-USDT",
    "RNDR-USDT": "RENDER-USDT",
}


def normalize_symbol(symbol: str) -> str:
    """任意の銘柄表記を標準 BingX 先物形式 (`{BASE}-USDT`) に正規化する。"""
    s = str(symbol or "").strip().upper().replace("_", "-").replace("/", "-")
    if not s:
        return ""
    if s in _CANONICAL_ALIASES:
        return _CANONICAL_ALIASES[s]
    if s.endswith("-USDT"):
        base = s[:-5]
        return _CANONICAL_ALIASES.get(base, s)
    if s.endswith("USDT") and "-" not in s and len(s) > 4:
        base = s[:-4]
        return _CANONICAL_ALIASES.get(base, f"{base}-USDT")
    return _CANONICAL_ALIASES.get(s, f"{s}-USDT")


def to_base_ticker(symbol: str) -> str:
    """`{BASE}-USDT` 形式からベース通貨名のみを返す。"""
    norm = normalize_symbol(symbol)
    return norm[:-5] if norm.endswith("-USDT") else norm


def is_external_bot_symbol(symbol: str) -> bool:
    """2号機・3号機・5号機など独立ボットの専有銘柄（1号機非干渉対象）か判定する。"""
    norm = normalize_symbol(symbol)
    if not norm:
        return False
    return (norm in EXTERNAL_BOT_SYMBOLS) or (norm in INDEPENDENT_BOT_SYMBOLS)


def get_ls_basket_active_symbols(
    state_path: Optional[Path] = None,
    pending_ttl_sec: float = 600.0,
) -> Set[str]:
    """4号機 (ls_basket_12h) が現在保有中または新規発注予約中のアルト銘柄集合を読み取り専用で返す（動的排他ロック）。"""
    path = state_path or (Path(__file__).resolve().parent / "ls_basket_12h" / "Data" / "ls_state.json")
    if not path.exists():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return set()
        out: Set[str] = set()
        for s in (data.get("active_symbols") or []):
            ns = normalize_symbol(str(s))
            if ns:
                out.add(ns)
        pos = data.get("positions")
        if isinstance(pos, dict):
            for s in pos.keys():
                ns = normalize_symbol(str(s))
                if ns:
                    out.add(ns)
        # 4号機が新規エントリー発注前に書き込む予約ロック（TOCTOU 防止）。
        # 万一の異常終了による永久ロックを防ぐため、pending_ttl_sec を超えた古い予約は無視する。
        pending_syms = data.get("pending_symbols") or []
        if pending_syms:
            upd_ts = float(data.get("pending_symbols_updated_at") or 0.0)
            if upd_ts <= 0.0 or (time.time() - upd_ts) <= float(pending_ttl_sec):
                for s in pending_syms:
                    ns = normalize_symbol(str(s))
                    if ns:
                        out.add(ns)
        return out
    except Exception:
        return set()


def is_ls_basket_active_symbol(symbol: str, state_path: Optional[Path] = None) -> bool:
    """指定銘柄が 4号機 (ls_basket_12h) で現在保有中であれば True を返す。"""
    norm = normalize_symbol(symbol)
    if not norm:
        return False
    return norm in get_ls_basket_active_symbols(state_path=state_path)


def is_tradable_symbol(symbol: str) -> bool:
    """売買エントリー対象アルト21銘柄に含まれるか判定する。"""
    norm = normalize_symbol(symbol)
    return (
        norm in FIXED_TRADABLE_SYMBOLS
        and norm not in EXCLUDED_MEGA_CAPS
        and not is_external_bot_symbol(norm)
    )


def get_universe_records() -> List[Dict[str, object]]:
    """データレイク `universe_symbols` テーブル投入用レコード群を返す。"""
    rows: List[Dict[str, object]] = []
    for sym in FIXED_TRADABLE_SYMBOLS:
        rows.append({"symbol": sym, "role": "ALT", "is_tradable": 1})
    rows.append({"symbol": BENCHMARK_SYMBOL, "role": "BTC", "is_tradable": 0})
    rows.append({"symbol": "ETH-USDT", "role": "EXCLUDED_MEGA", "is_tradable": 0})
    return rows


def filter_tradable_symbols(symbols: Iterable[str]) -> List[str]:
    """与えられた銘柄列から除外銘柄を除き、重複なく正規化して返す。"""
    seen = set()
    out: List[str] = []
    for raw in symbols:
        norm = normalize_symbol(raw)
        if is_tradable_symbol(norm) and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out
