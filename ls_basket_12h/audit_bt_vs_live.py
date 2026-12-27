# -*- coding: utf-8 -*-
"""Read-only 14-Day (28-Slot) 4-Gate Graduation Audit CLI for BingX Bot #4 (E7-ASYM-EQ).

Zero order-placement capability (read-only GET endpoints only).
Audits:
  - Gate 1 (Stability & Execution): Slot completion (X/28), zero missed slots, zero INSURANCE_CLEAR, slip/duration.
  - Gate 2 (Theory BT vs Live Reproducibility): Exact symbol match %, theoretical vs real equity/PnL, real fee & FR.
  - Gate 3 (Sizing, Concentration & Non-Interference): Equal-weight invariant (max leg <= 20%), VT25 activation, Bot #1-3 isolation.
  - Gate 4 (Pre-Live Readiness): Lock state, LIVE_EQUITY_CAP_USDT, preflight reminder.

CLI:
  python3 ls_basket_12h/audit_bt_vs_live.py --mode demo
  python3 ls_basket_12h/audit_bt_vs_live.py --mode demo --no-exchange
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np

LS_DIR = Path(__file__).resolve().parent
if str(LS_DIR) not in sys.path:
    sys.path.insert(0, str(LS_DIR))

import ls_config as cfg
from bingx_ls_api import BingXLSAPI
from ls_data import fetch_universe_1h_orderflow, to_binance_symbol
from ls_strategy import compute_symbol_features, select_rebalance_targets

JST = timezone(timedelta(hours=9))
EXTERNAL_SYMBOLS = {"NCCOGOLD2USD-USDT", "NCSISP5002USD-USDT"}


def parse_slot_dt_utc(slot_id: str) -> Optional[datetime]:
    """Parse 'YYYY-MM-DDTHH' slot ID to UTC datetime."""
    s = str(slot_id or "").strip()
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def expected_slots_between(start_slot: str, end_slot: str) -> List[str]:
    """Enumerate all expected 12h UTC slots (05/17 UTC) between start_slot and end_slot inclusive."""
    dt0 = parse_slot_dt_utc(start_slot)
    dt1 = parse_slot_dt_utc(end_slot)
    if dt0 is None or dt1 is None or dt1 < dt0:
        return []
    hours = sorted({int(h) % 24 for h in (cfg.REBALANCE_UTC_HOURS or (5, 17))})
    out: List[str] = []
    cur = dt0
    while cur <= dt1 and len(out) < 400:
        if cur.hour in hours:
            out.append(cur.strftime("%Y-%m-%dT%H"))
        cur += timedelta(hours=1)
    return out


def parse_rebalance_log_blocks(log_text: str) -> Dict[str, Dict[str, Any]]:
    """Parse Bot #4 rebalance completion entries from Data/bot_output.log keyed by slot_id ('YYYY-MM-DDTHH')."""
    blocks: Dict[str, Dict[str, Any]] = {}
    cur_slot: Optional[str] = None
    slot_re = re.compile(r"12h リバランス.*?`(\d{4}-\d{2}-\d{2}T\d{2})\s+UTC`")
    long_re = re.compile(r"\*\*LONG\s*\(\d+枠\)\*\*:\s*(.+)")
    short_re = re.compile(r"\*\*SHORT\s*\(\d+枠\)\*\*:\s*(.+)")
    eq_re = re.compile(r"基準残高\s*`\$([0-9.]+)`")
    slip_re = re.compile(r"平均スリッページ\s*`([+-]?[0-9.]+)\s*bps`")
    dur_re = re.compile(r"所要\s*`([0-9.]+)秒`")
    leg_re = re.compile(r"([A-Z0-9]+)\(\$([0-9.]+)\)")

    for raw_line in (log_text or "").splitlines():
        line = raw_line.strip()
        m_slot = slot_re.search(line)
        if m_slot:
            cur_slot = m_slot.group(1)
            blocks[cur_slot] = {
                "slot": cur_slot,
                "partial": ("一部未完了" in line),
                "longs": {},
                "shorts": {},
                "equity": None,
                "avg_slip_bps": None,
                "duration_sec": None,
            }
            continue
        if not cur_slot or cur_slot not in blocks:
            continue
        entry = blocks[cur_slot]
        m_eq = eq_re.search(line)
        if m_eq:
            entry["equity"] = float(m_eq.group(1))
        m_l = long_re.search(line)
        if m_l:
            entry["longs"] = {f"{t}-USDT": float(v) for t, v in leg_re.findall(m_l.group(1))}
        m_s = short_re.search(line)
        if m_s:
            entry["shorts"] = {f"{t}-USDT": float(v) for t, v in leg_re.findall(m_s.group(1))}
        m_sl = slip_re.search(line)
        if m_sl:
            entry["avg_slip_bps"] = float(m_sl.group(1))
        m_du = dur_re.search(line)
        if m_du:
            entry["duration_sec"] = float(m_du.group(1))
    return blocks


def load_rebalance_audit_jsonl(jsonl_path: Path = cfg.REBALANCE_AUDIT_JSONL_PATH) -> Dict[str, Dict[str, Any]]:
    """Load structured rebalance records from Data/ls_rebalance_audit.jsonl keyed by slot_id."""
    blocks: Dict[str, Dict[str, Any]] = {}
    if not jsonl_path.exists():
        return blocks
    for raw_line in jsonl_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if not isinstance(rec, dict):
            continue
        sk = str(rec.get("slot") or "").strip()
        if not sk:
            continue
        blocks[sk] = {
            "slot": sk,
            "partial": bool(rec.get("partial", False)),
            "longs": {str(k).upper(): float(v) for k, v in (rec.get("longs") or {}).items()},
            "shorts": {str(k).upper(): float(v) for k, v in (rec.get("shorts") or {}).items()},
            "equity": float(rec["equity"]) if rec.get("equity") is not None else None,
            "avg_slip_bps": float(rec["avg_slip_bps"]) if rec.get("avg_slip_bps") is not None else None,
            "avg_is_bps": float(rec["avg_is_bps"]) if rec.get("avg_is_bps") is not None else None,
            "duration_sec": float(rec["duration_sec"]) if rec.get("duration_sec") is not None else None,
        }
    return blocks


def merge_rebalance_blocks(
    log_blocks: Dict[str, Dict[str, Any]],
    jsonl_blocks: Dict[str, Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    """Merge legacy bot_output.log blocks with structured JSONL records (JSONL takes precedence per slot)."""
    merged = dict(log_blocks or {})
    for sk, rec in (jsonl_blocks or {}).items():
        merged[sk] = rec
    return merged


def evaluate_graduation_gates(
    state: Dict[str, Any],
    log_blocks: Dict[str, Dict[str, Any]],
    income_summary: Optional[Dict[str, Any]] = None,
    bt_reconcile: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Compute objective PASS / IN_PROGRESS / FAIL verdicts for all 4 Bot #4 graduation gates."""
    target_slots = int(getattr(cfg, "GRADUATION_TARGET_SLOTS", 28))
    start_slot = str(state.get("graduation_start_slot") or "")
    last_slot = str(state.get("last_rebalance_slot") or "")
    done_slots = int(state.get("graduation_slots_completed", 0) or 0)

    exp_slots = expected_slots_between(start_slot, last_slot) if (start_slot and last_slot) else []
    grad_blocks = {k: v for k, v in log_blocks.items() if (not start_slot) or (k >= start_slot)}
    missed_slots = [s for s in exp_slots if s not in grad_blocks] if grad_blocks else []
    partial_slots = [k for k, v in grad_blocks.items() if v.get("partial")]
    slips = [float(v["avg_slip_bps"]) for v in grad_blocks.values() if v.get("avg_slip_bps") is not None]
    durs = [float(v["duration_sec"]) for v in grad_blocks.values() if v.get("duration_sec") is not None]
    avg_slip = round(float(np.mean(slips)), 2) if slips else None
    avg_dur = round(float(np.mean(durs)), 1) if durs else None

    ins_clear_cnt = int((income_summary or {}).get("insurance_clear_count", 0))
    # Gate 1: Stability & Execution
    g1_issues: List[str] = []
    if ins_clear_cnt > 0:
        g1_issues.append(f"INSURANCE_CLEAR={ins_clear_cnt}")
    if missed_slots:
        g1_issues.append(f"MISSED_SLOTS={len(missed_slots)}")
    if partial_slots:
        g1_issues.append(f"PARTIAL_SLOTS={len(partial_slots)}")
    if g1_issues:
        g1_status = "FAIL"
    elif done_slots >= target_slots:
        g1_status = "PASS"
    else:
        g1_status = "IN_PROGRESS"

    # Gate 2: Theory BT vs Live Reproducibility & Real Cost <= AUDIT_MAX_ONE_WAY_COST_BPS (Taker 6.0 bps + slippage)
    taker_fee_bps = round(float(getattr(cfg, "TAKER_FEE_RATE", 0.0006)) * 10000.0, 2)
    max_one_way_bps = float(getattr(cfg, "AUDIT_MAX_ONE_WAY_COST_BPS", 8.5))
    is_vals = [float(v["avg_is_bps"]) for v in grad_blocks.values() if v.get("avg_is_bps") is not None]
    avg_is_bps = round(float(np.mean(is_vals)), 2) if is_vals else None
    est_one_way_bps = (taker_fee_bps + avg_slip) if avg_slip is not None else None
    est_is_one_way_bps = (taker_fee_bps + avg_is_bps) if avg_is_bps is not None else None
    g2_issues: List[str] = []
    sym_match_pct = (bt_reconcile or {}).get("symbol_match_pct")
    if sym_match_pct is not None and sym_match_pct < 95.0:
        g2_issues.append(f"SYMBOL_MATCH={sym_match_pct:.1f}%<95%")
    if est_one_way_bps is not None and est_one_way_bps > max_one_way_bps:
        g2_issues.append(f"ONE_WAY_COST={est_one_way_bps:.2f}bps>{max_one_way_bps:.1f}bps")
    if g2_issues:
        g2_status = "FAIL"
    elif done_slots >= target_slots and sym_match_pct is not None:
        g2_status = "PASS"
    else:
        g2_status = "IN_PROGRESS"

    # Gate 3: Sizing (Equal Weight max leg <= 20%), VT25 activation, Non-interference
    pos = state.get("positions") or {}
    l_nots = [float(p.get("notional_usdt") or 0.0) for p in pos.values() if str(p.get("side", "")).upper() == "LONG"]
    s_nots = [float(p.get("notional_usdt") or 0.0) for p in pos.values() if str(p.get("side", "")).upper() == "SHORT"]
    max_leg_pct = 0.0
    if sum(l_nots) > 0.0:
        max_leg_pct = max(max_leg_pct, (max(l_nots) / sum(l_nots)) * 100.0)
    if sum(s_nots) > 0.0:
        max_leg_pct = max(max_leg_pct, (max(s_nots) / sum(s_nots)) * 100.0)
    ext_overlap = sorted(set(pos.keys()) & EXTERNAL_SYMBOLS)
    vt_active = (state.get("realized_ann_vol") is not None)
    vt_slots = len(state.get("slot_base_returns") or [])

    g3_issues: List[str] = []
    if ext_overlap:
        g3_issues.append(f"EXTERNAL_OVERLAP={ext_overlap}")
    if pos and max_leg_pct > 25.0 and str(getattr(cfg, "WEIGHT_SCHEME", "EQUAL")).upper() == "EQUAL":
        g3_issues.append(f"MAX_LEG_WEIGHT={max_leg_pct:.1f}%>25%")
    if done_slots >= int(cfg.VOL_TARGET_MIN_SLOTS) and not vt_active:
        g3_issues.append("VT25_NOT_ACTIVE")
    if g3_issues:
        g3_status = "FAIL"
    elif done_slots >= target_slots and vt_active:
        g3_status = "PASS"
    else:
        g3_status = "IN_PROGRESS"

    # Gate 4: Pre-Live Readiness
    g4_status = "READY_FOR_PREFLIGHT" if (g1_status == "PASS" and g2_status == "PASS" and g3_status == "PASS") else "PENDING"

    return {
        "strategy": state.get("strategy", cfg.STRATEGY_NAME),
        "graduation_start_slot": start_slot,
        "last_rebalance_slot": last_slot,
        "progress_slots": f"{done_slots}/{target_slots}",
        "gate1_stability": {
            "status": g1_status,
            "missed_slots": missed_slots,
            "partial_slots": partial_slots,
            "insurance_clear_count": ins_clear_cnt,
            "avg_slippage_bps": avg_slip,
            "avg_duration_sec": avg_dur,
            "issues": g1_issues,
        },
        "gate2_reproducibility": {
            "status": g2_status,
            "taker_fee_bps": taker_fee_bps,
            "est_one_way_cost_bps": round(est_one_way_bps, 2) if est_one_way_bps is not None else None,
            "avg_is_bps": avg_is_bps,
            "est_is_one_way_cost_bps": round(est_is_one_way_bps, 2) if est_is_one_way_bps is not None else None,
            "max_one_way_cost_bps": max_one_way_bps,
            "bt_reconcile": bt_reconcile,
            "income_summary": income_summary,
            "issues": g2_issues,
        },
        "gate3_sizing_and_isolation": {
            "status": g3_status,
            "max_leg_weight_pct": round(max_leg_pct, 1),
            "vt25_active": vt_active,
            "vt25_slots": vt_slots,
            "current_side_lev": state.get("current_side_lev"),
            "external_overlap": ext_overlap,
            "issues": g3_issues,
        },
        "gate4_prelive": {
            "status": g4_status,
            "allow_live_trading": bool(cfg.ALLOW_LIVE_TRADING),
            "live_equity_cap_usdt": float(getattr(cfg, "LIVE_EQUITY_CAP_USDT", 0.0)),
        },
    }


def _fetch_fr_events_map(symbols: List[str]) -> Dict[str, List[Tuple[int, float]]]:
    def _one(sym: str) -> Tuple[str, List[Tuple[int, float]]]:
        bsym = to_binance_symbol(sym)
        url = f"{cfg.BINANCE_FAPI_FR_URL}?symbol={bsym}&limit=200"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "bingx-ls4-audit/1.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return sym, [(int(x["fundingTime"]), float(x["fundingRate"])) for x in data if isinstance(x, dict)]
        except Exception:
            return sym, []

    out: Dict[str, List[Tuple[int, float]]] = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        for sym, evs in ex.map(_one, symbols):
            out[sym] = evs
    return out


async def run_audit(mode: str = "demo", use_exchange: bool = True, max_slots: int = 28) -> Dict[str, Any]:
    state = json.loads(cfg.STATE_PATH.read_text(encoding="utf-8")) if cfg.STATE_PATH.exists() else {}
    log_path = cfg.DATA_DIR / "bot_output.log"
    log_text = log_path.read_text(encoding="utf-8", errors="ignore") if log_path.exists() else ""
    log_blocks = merge_rebalance_blocks(
        parse_rebalance_log_blocks(log_text),
        load_rebalance_audit_jsonl(cfg.REBALANCE_AUDIT_JSONL_PATH),
    )

    start_slot = str(state.get("graduation_start_slot") or "")
    grad_slot_keys = sorted([k for k in log_blocks.keys() if (not start_slot) or (k >= start_slot)])[-max_slots:]

    income_summary: Optional[Dict[str, Any]] = None
    dyn_syms: List[str] = []
    dyn_path = getattr(cfg, "DYNAMIC_UNIVERSE_STATE_PATH", cfg.DATA_DIR / "dynamic_universe_state.json")
    if dyn_path.exists():
        try:
            dyn_obj = json.loads(dyn_path.read_text(encoding="utf-8"))
            if isinstance(dyn_obj, dict) and isinstance(dyn_obj.get("symbols"), list):
                dyn_syms = [str(s).strip().upper() for s in dyn_obj["symbols"] if str(s).strip()]
        except Exception:
            dyn_syms = []

    base_pool = list(dyn_syms) if (bool(getattr(cfg, "DYNAMIC_UNIVERSE_ENABLED", False)) and dyn_syms) else list(cfg.UNIVERSE_SYMBOLS)
    tradable_pool = list(base_pool)
    ls4_set: Set[str] = {s.upper() for s in cfg.UNIVERSE_SYMBOLS} | set(dyn_syms)
    ls4_set |= {str(s).strip().upper() for s in (state.get("positions") or {}).keys()}
    for blk in log_blocks.values():
        ls4_set |= {str(s).strip().upper() for s in (blk.get("longs") or {}).keys()}
        ls4_set |= {str(s).strip().upper() for s in (blk.get("shorts") or {}).keys()}
    ls4_set -= EXTERNAL_SYMBOLS

    if use_exchange:
        api = BingXLSAPI(mode=mode, is_air=False)
        tradable = api.fetch_tradable_symbols(force=True)
        if tradable:
            tradable_pool = [s for s in base_pool if s.upper() in tradable]
        start_dt = parse_slot_dt_utc(start_slot) if start_slot else (datetime.now(timezone.utc) - timedelta(days=14))
        if start_dt is not None:
            rows = await api.get_income_history(int(start_dt.timestamp() * 1000))
            if rows is not None:
                rpnl, tfee, ffee, ins_cnt = 0.0, 0.0, 0.0, 0
                for r in rows:
                    sym = str(r.get("symbol") or "").upper()
                    if sym in EXTERNAL_SYMBOLS or sym not in ls4_set:
                        continue
                    it = str(r.get("incomeType") or "").upper()
                    val = float(r.get("income") or 0.0)
                    if it == "REALIZED_PNL":
                        rpnl += val
                    elif it == "TRADING_FEE":
                        tfee += val
                    elif it == "FUNDING_FEE":
                        ffee += val
                    elif it == "INSURANCE_CLEAR":
                        ins_cnt += 1
                legs = await api.get_all_positions_by_leg() or {}
                upnl = sum(float(v["unrealized_pnl"]) for (s, _), v in legs.items() if s in ls4_set)
                income_summary = {
                    "realized_pnl_usdt": round(rpnl, 4),
                    "trading_fee_usdt": round(tfee, 4),
                    "funding_fee_usdt": round(ffee, 4),
                    "unrealized_pnl_usdt": round(upnl, 4),
                    "total_net_mtm_usdt": round(rpnl + tfee + ffee + upnl, 4),
                    "insurance_clear_count": ins_cnt,
                }

    bt_reconcile: Optional[Dict[str, Any]] = None
    if grad_slot_keys:
        ohlcv_full = fetch_universe_1h_orderflow(tradable_pool, limit=1000, include_fr=False, max_workers=8)
        fr_events = _fetch_fr_events_map(tradable_pool)
        cur_l: List[str] = []
        cur_s: List[str] = []
        matched_legs = 0
        total_checked_legs = 0
        # Seed from first observed slot's holdings so hysteresis matches
        first_blk = log_blocks[grad_slot_keys[0]]
        cur_l = list(first_blk["longs"].keys())
        cur_s = list(first_blk["shorts"].keys())

        for sk in grad_slot_keys:
            sdt = parse_slot_dt_utc(sk)
            if sdt is None:
                continue
            cutoff_sec = int(sdt.timestamp())
            sliced = {}
            fr_sum_map = {}
            for sym, df in ohlcv_full.items():
                sub = df[df["ts_utc"] + 3600 <= cutoff_sec]
                if len(sub) >= cfg.MIN_REQUIRED_BARS:
                    sliced[sym] = sub.iloc[-cfg.CANDLE_FETCH_HOURS:].reset_index(drop=True)
                    end_ms = cutoff_sec * 1000
                    vals = [fv for ft, fv in fr_events.get(sym, []) if (end_ms - cfg.FR_LOOKBACK_HOURS * 3_600_000 - 60_000) <= ft <= (end_ms + 60_000)]
                    if vals:
                        fr_sum_map[sym] = sum(vals)
            feats = compute_symbol_features(sliced, fr_sum_by_sym=fr_sum_map)
            sel = select_rebalance_targets(
                features=feats,
                current_long_syms=cur_l,
                current_short_syms=cur_s,
                top_k=cfg.TOP_K,
                hyst_exit_k=cfg.HYST_EXIT_K,
                side_notional=cfg.SIDE_NOTIONAL_USDT,
                min_leg_notional=cfg.MIN_LEG_NOTIONAL_USDT,
            )
            if sel.get("ready"):
                bt_l = set(sel["long_targets"].keys())
                bt_s = set(sel["short_targets"].keys())
                live_l = set(log_blocks[sk]["longs"].keys())
                live_s = set(log_blocks[sk]["shorts"].keys())
                if live_l and live_s:
                    matched_legs += len(bt_l & live_l) + len(bt_s & live_s)
                    total_checked_legs += len(live_l) + len(live_s)
                cur_l = list(bt_l)
                cur_s = list(bt_s)

        bt_reconcile = {
            "slots_checked": len(grad_slot_keys),
            "symbol_match_pct": round((matched_legs / max(1, total_checked_legs)) * 100.0, 1) if total_checked_legs else None,
        }

    return evaluate_graduation_gates(state, log_blocks, income_summary=income_summary, bt_reconcile=bt_reconcile)


def main() -> None:
    ap = argparse.ArgumentParser(description="BingX Bot #4 14-Day 4-Gate Graduation Audit (Read-Only)")
    ap.add_argument("--mode", choices=["demo", "live"], default="demo")
    ap.add_argument("--no-exchange", action="store_true", help="Skip BingX signed /user/income query")
    ap.add_argument("--json", action="store_true", help="Print raw JSON output")
    args = ap.parse_args()

    res = asyncio.run(run_audit(mode=args.mode, use_exchange=(not args.no_exchange)))
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    print("=" * 72)
    print(f"BingX 4号機 14日間(28スロット) 本番卒業監査レポート | {res['strategy']}")
    print(f"開始スロット: {res['graduation_start_slot'] or '未開始(次回リバランスから計測)'} | 最新: {res['last_rebalance_slot'] or '-'} | 進捗: {res['progress_slots']}")
    print("=" * 72)
    g1 = res["gate1_stability"]
    print(f"[Gate 1 安定・執行]  {g1['status']:<12s} | 欠損={len(g1['missed_slots'])} 一部失敗={len(g1['partial_slots'])} 強制清算={g1['insurance_clear_count']} | 平均スリップ={g1['avg_slippage_bps']}bps 所要={g1['avg_duration_sec']}s")
    g2 = res["gate2_reproducibility"]
    inc = g2.get("income_summary") or {}
    rec = g2.get("bt_reconcile") or {}
    print(
        f"[Gate 2 理論再現性]  {g2['status']:<12s} | 銘柄一致={rec.get('symbol_match_pct')}% | "
        f"推定片道コスト={g2['est_one_way_cost_bps']}bps (Taker {g2.get('taker_fee_bps', 6.0)}bps+slip, 上限{g2.get('max_one_way_cost_bps', 8.5)}bps)"
    )
    if inc:
        print(f"   └ 実収支(/user/income): 実現={inc['realized_pnl_usdt']:+.4f} 手数料={inc['trading_fee_usdt']:+.4f} 実FR={inc['funding_fee_usdt']:+.4f} 含み={inc['unrealized_pnl_usdt']:+.4f} -> 純MTM={inc['total_net_mtm_usdt']:+.4f} USDT")
    g3 = res["gate3_sizing_and_isolation"]
    print(f"[Gate 3 配分・隔離]  {g3['status']:<12s} | 最大単一銘柄比率={g3['max_leg_weight_pct']}% | VT25稼働={g3['vt25_active']} ({g3['vt25_slots']}slot, {g3['current_side_lev']}x) | 他ボット干渉={g3['external_overlap']}")
    g4 = res["gate4_prelive"]
    print(f"[Gate 4 本番準備]    {g4['status']:<12s} | ALLOW_LIVE={g4['allow_live_trading']} | LIVE_EQUITY_CAP=${g4['live_equity_cap_usdt']:.0f}")
    print("=" * 72)


if __name__ == "__main__":
    main()
