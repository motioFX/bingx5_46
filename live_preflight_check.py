# -*- coding: utf-8 -*-
"""BingX Live Transition Pre-Flight Check & Safe Demo State Archiver (Read-Only Default).

Zero order-placement capability (read-only GET endpoints only).
Verifies before switching any bot from VST Demo (--demo) to Live (--live):
  1. API Key authentication & live USDT equity (operational >= $65 / recommended >= $100) + margin simulation
  2. Account Position Mode == Hedge Mode / Dual-Side (`GET /openApi/swap/v1/positionSide/dual`)
  3. Clean account check (0 live positions, 0 open orders)
  4. Full 61 target symbols (Bot #4 59 alts + GOLD + SP500) live contract specs & effective min notional
  5. Current lock flags (`ALLOW_LIVE_TRADING` incl. Bot #1 dual-file sync check, `BINGX_IS_LIVE`) and `check_and_restart.sh`

CLI:
  python3 live_preflight_check.py --mode live                       # Read-only check against BingX LIVE API
  python3 live_preflight_check.py --mode live --simulate-equity 89  # Include $89 capacity/margin simulation
  python3 live_preflight_check.py --mode demo                       # Read-only check against BingX VST Demo API
  python3 live_preflight_check.py --archive-demo-state              # Dry-run preview of demo JSON/CSV files to archive
  python3 live_preflight_check.py --archive-demo-state --confirm    # Move demo state files to Data/archive_demo_*
"""
from __future__ import annotations

import hashlib
import hmac
import re
import shutil
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from unified_portfolio_summary import _load_bingx_credentials

BASE_DIR = Path(__file__).resolve().parent
JST = timezone(timedelta(hours=9))
PUBLIC_BASE_URL = "https://open-api.bingx.com"
LIVE_BASE_URL = "https://open-api.bingx.com"
DEMO_BASE_URL = "https://open-api-vst.bingx.com"

MIN_OPERATIONAL_EQUITY_USDT = 65.0
RECOMMENDED_MIN_EQUITY_USDT = 100.0


def _load_full_target_symbols() -> List[str]:
    """Build SSoT target universe: Bot #4 59 altcoins + Bot #2 GOLD + Bot #3 SP500 (61 symbols)."""
    ls_dir = str(BASE_DIR / "ls_basket_12h")
    added = False
    if ls_dir not in sys.path:
        sys.path.append(ls_dir)
        added = True
    alts: List[str] = []
    try:
        import ls_config as ls_cfg
        alts = [str(s).strip().upper() for s in getattr(ls_cfg, "UNIVERSE_SYMBOLS", []) if str(s).strip()]
    except Exception:
        alts = [
            "HYPE-USDT", "SOL-USDT", "DOGE-USDT", "XRP-USDT", "SUI-USDT", "AVAX-USDT", "LINK-USDT",
            "APT-USDT", "NEAR-USDT", "ARB-USDT", "UNI-USDT", "OP-USDT", "TIA-USDT", "RENDER-USDT",
            "INJ-USDT", "TAO-USDT", "AAVE-USDT", "ENA-USDT", "ZEC-USDT", "1000PEPE-USDT", "WIF-USDT",
        ]
    finally:
        if added and ls_dir in sys.path:
            sys.path.remove(ls_dir)
    ordered = list(dict.fromkeys(alts + ["NCCOGOLD2USD-USDT", "NCSISP5002USD-USDT"]))
    return ordered


ALL_TARGET_SYMBOLS: List[str] = _load_full_target_symbols()

# Complete demo state/history files to archive before live cutover (market DBs/caches are intentionally preserved)
DEMO_STATE_REL_PATHS: List[str] = [
    "Data/bot_state.json",
    "Data/scale_in_state.json",
    "Data/active_positions_meta.json",
    "Data/daily_trade_state.json",
    "Data/real_trades_history.json",
    "Data/trades_history.csv",
    "Data/last_daily_14d_report_sent.json",
    "Data/bot_heartbeat.json",
    "gold_1h/Data/state_gold.json",
    "gold_1h/Data/trades_history.json",
    "gold_1h/Data/bot_heartbeat.json",
    "sp500_1d/Data/state_sp500.json",
    "sp500_1d/Data/trades_history.json",
    "sp500_1d/Data/bot_heartbeat.json",
    "ls_basket_12h/Data/ls_state.json",
    "ls_basket_12h/Data/trades_history.json",
    "ls_basket_12h/Data/bot_heartbeat.json",
    "ls_basket_12h/Data/ls_rebalance_audit.jsonl",
]

BOT4_DEMO_STATE_REL_PATHS: List[str] = [
    "ls_basket_12h/Data/ls_state.json",
    "ls_basket_12h/Data/trades_history.json",
    "ls_basket_12h/Data/bot_heartbeat.json",
    "ls_basket_12h/Data/ls_rebalance_audit.jsonl",
]

BOT_LOCK_FILES: List[Tuple[str, str, str, Optional[str]]] = [
    ("1号機 (F7)", "bingx5_46_1futures_limit.py", "check_and_restart.sh", "bingx5_46_2api.py"),
    ("2号機 (GOLD)", "gold_1h/gold_config.py", "gold_1h/check_and_restart.sh", None),
    ("3号機 (SP500)", "sp500_1d/sp500_config.py", "sp500_1d/check_and_restart.sh", None),
    ("4号機 (T80)", "ls_basket_12h/ls_config.py", "ls_basket_12h/check_and_restart.sh", None),
]


def _signed_get(base_url: str, endpoint: str, api_key: str, secret_key: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if not api_key or not secret_key:
        return {"code": -1, "msg": "API_CREDENTIALS_MISSING"}
    q = dict(params or {})
    q["timestamp"] = int(time.time() * 1000)
    qs = urllib.parse.urlencode(sorted(q.items()))
    sig = hmac.new(secret_key.encode("utf-8"), qs.encode("utf-8"), hashlib.sha256).hexdigest()
    url = f"{base_url}{endpoint}?{qs}&signature={sig}"
    try:
        return requests.get(url, headers={"X-BX-APIKEY": api_key}, timeout=10).json()
    except Exception as exc:
        return {"code": -1, "msg": str(exc)}


def parse_dual_side_flag(resp: Dict[str, Any]) -> Tuple[bool, Optional[bool], str]:
    """Parse GET /openApi/swap/v1/positionSide/dual response cleanly (handles bool or string)."""
    if not isinstance(resp, dict) or resp.get("code") != 0:
        return False, None, str((resp or {}).get("msg", "QUERY_FAILED"))
    data = resp.get("data")
    raw = data.get("dualSidePosition") if isinstance(data, dict) else data
    if isinstance(raw, bool):
        return True, raw, "OK"
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low == "true":
            return True, True, "OK"
        if low == "false":
            return True, False, "OK"
    return False, None, f"UNEXPECTED_VALUE({raw})"


def inspect_bot_locks(base_dir: Path = BASE_DIR) -> List[Dict[str, Any]]:
    """Inspect ALLOW_LIVE_TRADING (incl. Bot #1 API mirror), BINGX_IS_LIVE, and check_and_restart.sh across all 4 bots."""
    rows: List[Dict[str, Any]] = []
    for label, cfg_rel, sh_rel, extra_lock_rel in BOT_LOCK_FILES:
        cfg_p = base_dir / cfg_rel
        sh_p = base_dir / sh_rel
        allow_live: Optional[bool] = None
        is_live: Optional[bool] = None
        extra_allow_live: Optional[bool] = None
        sh_flag = "MISSING"
        if cfg_p.exists():
            txt = cfg_p.read_text(encoding="utf-8", errors="ignore")
            m1 = re.search(r"^\s*ALLOW_LIVE_TRADING(?:\s*:\s*bool)?\s*=\s*(True|False)", txt, flags=re.MULTILINE)
            m2 = re.search(r"^\s*BINGX_IS_LIVE(?:\s*:\s*bool)?\s*=\s*(True|False)", txt, flags=re.MULTILINE)
            allow_live = (m1.group(1) == "True") if m1 else None
            is_live = (m2.group(1) == "True") if m2 else None
        if extra_lock_rel:
            ex_p = base_dir / extra_lock_rel
            if ex_p.exists():
                ex_txt = ex_p.read_text(encoding="utf-8", errors="ignore")
                mx = re.search(r"^\s*ALLOW_LIVE_TRADING(?:\s*:\s*bool)?\s*=\s*(True|False)", ex_txt, flags=re.MULTILINE)
                extra_allow_live = (mx.group(1) == "True") if mx else None
        if sh_p.exists():
            sh_txt = sh_p.read_text(encoding="utf-8", errors="ignore")
            if "resolve_mode_flag" in sh_txt:
                sh_flag = "AUTO(config)"
            elif "--live" in sh_txt:
                sh_flag = "--live"
            elif "--demo" in sh_txt:
                sh_flag = "--demo"
            else:
                sh_flag = "NO_MODE_FLAG"
        lock_mismatch = (extra_lock_rel is not None) and (allow_live != extra_allow_live)
        rows.append({
            "bot": label,
            "config_file": cfg_rel,
            "allow_live_trading": allow_live,
            "extra_lock_file": extra_lock_rel,
            "extra_allow_live_trading": extra_allow_live,
            "lock_mismatch": lock_mismatch,
            "bingx_is_live": is_live,
            "restart_script": sh_rel,
            "restart_flag": sh_flag,
        })
    return rows


def simulate_equity_capacity(equity_usdt: float) -> Dict[str, Any]:
    """Compute exact 4-bot margin/sizing projection for a given live USDT equity."""
    eq = max(0.0, float(equity_usdt))
    ls_dir = str(BASE_DIR / "ls_basket_12h")
    added = False
    if ls_dir not in sys.path:
        sys.path.append(ls_dir)
        added = True
    try:
        import ls_strategy as ls_strat
    finally:
        if added and ls_dir in sys.path:
            sys.path.remove(ls_dir)

    scenarios: Dict[str, Dict[str, Any]] = {}
    for tag, lev in (
        ("vt15_min_0.30x", 0.30),
        ("vt15_init_0.54x", 0.54),
        ("vt15_max_0.72x", 0.72),
        ("vt_min_0.45x", 0.45),
        ("vt_init_0.90x", 0.90),
        ("vt_max_1.20x", 1.20),
    ):
        sz = ls_strat.compute_effective_basket_sizing(eq, lev)
        ls_gross = round(sz["side_notional_usdt"] * 2.0, 2)
        dir_gross = 30.0  # Bots #1-#3 shared max 2 slots x $15
        total_gross = round(ls_gross + dir_gross, 2)
        req_margin_10x = round(total_gross / 10.0, 2)
        bot4_only_margin_10x = round(ls_gross / 10.0, 2)
        margin_usage_pct = round((req_margin_10x / eq) * 100.0, 1) if eq > 0.0 else 0.0
        scenarios[tag] = {
            "side_notional_usdt": sz["side_notional_usdt"],
            "top_k": sz["top_k"],
            "hyst_exit_k": sz["hyst_exit_k"],
            "per_leg_usdt": round(sz["side_notional_usdt"] / max(1, int(sz["top_k"])), 2),
            "ls_gross_usdt": ls_gross,
            "bot4_only_margin_10x_usdt": bot4_only_margin_10x,
            "all4_gross_usdt": total_gross,
            "all4_margin_10x_usdt": req_margin_10x,
            "all4_margin_usage_pct": margin_usage_pct,
        }
    return {
        "equity_usdt": round(eq, 2),
        "operational_ok": eq >= MIN_OPERATIONAL_EQUITY_USDT,
        "recommended_ok": eq >= RECOMMENDED_MIN_EQUITY_USDT,
        "daily_cb_bot4_usdt": round(max(1.0, eq * 0.10), 2),
        "ks30_bot4_usdt": round(max(1.0, eq * 0.30), 2),
        "scenarios": scenarios,
    }


def archive_demo_state_files(
    base_dir: Path = BASE_DIR,
    confirm: bool = False,
    bot4_only: bool = False,
) -> Dict[str, Any]:
    """Safely move demo state/history JSON/CSV files into Data/archive_demo_<ts>/ before live cutover."""
    targets = BOT4_DEMO_STATE_REL_PATHS if bot4_only else DEMO_STATE_REL_PATHS
    existing = [rel for rel in targets if (base_dir / rel).exists()]
    ts_tag = datetime.now(JST).strftime("%Y%m%d_%H%M%S")
    prefix = "archive_demo_bot4_" if bot4_only else "archive_demo_"
    archive_dir = base_dir / "Data" / f"{prefix}{ts_tag}"
    moved: List[str] = []
    if confirm and existing:
        for rel in existing:
            src = base_dir / rel
            dst = archive_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            moved.append(rel)
    return {
        "dry_run": not confirm,
        "bot4_only": bool(bot4_only),
        "archive_dir": str(archive_dir),
        "found": existing,
        "moved": moved,
    }


def run_preflight(
    base_dir: Path = BASE_DIR,
    mode: str = "live",
    simulate_equity: Optional[float] = None,
) -> Dict[str, Any]:
    """Run all read-only BingX pre-flight checks against LIVE or DEMO account."""
    eff_mode = "demo" if str(mode).lower() == "demo" else "live"
    base_url = DEMO_BASE_URL if eff_mode == "demo" else LIVE_BASE_URL
    api_key, secret_key, _ = _load_bingx_credentials(base_dir, mode=eff_mode)

    # 1. Balance
    bal_resp = _signed_get(base_url, "/openApi/swap/v2/user/balance", api_key, secret_key)
    bal_ok = bal_resp.get("code") == 0
    b_obj = ((bal_resp.get("data") or {}).get("balance") or {}) if bal_ok else {}
    equity = float(b_obj.get("equity") or b_obj.get("balance") or 0.0) if bal_ok else 0.0
    avail = float(b_obj.get("availableMargin") or 0.0) if bal_ok else 0.0

    # 2. Hedge Mode (Dual-Side)
    dual_resp = _signed_get(base_url, "/openApi/swap/v1/positionSide/dual", api_key, secret_key)
    dual_ok, is_hedge, dual_msg = parse_dual_side_flag(dual_resp)

    # 3. Positions & Open Orders
    pos_resp = _signed_get(base_url, "/openApi/swap/v2/user/positions", api_key, secret_key)
    active_pos = [
        f"{p.get('symbol')}({p.get('positionSide')}:{p.get('positionAmt')})"
        for p in (pos_resp.get("data") or [])
        if abs(float(p.get("positionAmt", 0.0) or 0.0)) > 0.0
    ] if pos_resp.get("code") == 0 else []

    ord_resp = _signed_get(base_url, "/openApi/swap/v2/trade/openOrders", api_key, secret_key)
    orders_raw = (ord_resp.get("data") or {}).get("orders", []) if isinstance(ord_resp.get("data"), dict) else (ord_resp.get("data") or [])
    open_orders_cnt = len(orders_raw) if ord_resp.get("code") == 0 else -1

    # 4. Contract Specs (Production Public SSoT - all 61 symbols)
    missing_syms: List[str] = []
    above_floor_syms: List[str] = []
    try:
        c_resp = requests.get(f"{PUBLIC_BASE_URL}/openApi/swap/v2/quote/contracts", timeout=10).json()
        t_resp = requests.get(f"{PUBLIC_BASE_URL}/openApi/swap/v2/quote/ticker", timeout=10).json()
        c_map = {x["symbol"]: x for x in (c_resp.get("data") or [])}
        p_map = {x["symbol"]: float(x.get("lastPrice") or 0.0) for x in (t_resp.get("data") or [])}
        for s in ALL_TARGET_SYMBOLS:
            if s not in c_map or int(c_map[s].get("status", 1)) != 1:
                missing_syms.append(s)
            else:
                c = c_map[s]
                eff_min = max(float(c.get("tradeMinUSDT") or 0.0), float(c.get("tradeMinQuantity") or 0.0) * p_map.get(s, 0.0))
                if eff_min > 5.5:
                    above_floor_syms.append(f"{s}(${eff_min:.2f})")
    except Exception as exc:
        missing_syms.append(f"CONTRACT_FETCH_ERR({exc})")

    locks = inspect_bot_locks(base_dir)
    sim_eq = float(simulate_equity) if (simulate_equity is not None and simulate_equity > 0.0) else (equity if equity > 0.0 else None)
    capacity = simulate_equity_capacity(sim_eq) if sim_eq is not None else None
    demo_state_preview = archive_demo_state_files(base_dir, confirm=False)

    return {
        "mode": eff_mode.upper(),
        "balance_ok": bal_ok,
        "balance_msg": "" if bal_ok else str(bal_resp.get("msg", "")),
        "equity_usdt": round(equity, 2),
        "available_usdt": round(avail, 2),
        "equity_operational": equity >= MIN_OPERATIONAL_EQUITY_USDT,
        "equity_sufficient": equity >= RECOMMENDED_MIN_EQUITY_USDT,
        "dual_ok": dual_ok,
        "is_hedge_mode": is_hedge,
        "dual_msg": dual_msg,
        "active_positions": active_pos,
        "open_orders_count": open_orders_cnt,
        "total_target_symbols": len(ALL_TARGET_SYMBOLS),
        "missing_symbols": missing_syms,
        "above_5_5_min_symbols": above_floor_syms,
        "locks": locks,
        "capacity_sim": capacity,
        "demo_state_files_count": len(demo_state_preview["found"]),
    }


def format_preflight_report(res: Dict[str, Any]) -> str:
    lines = [f"=== BingX Live Pre-Flight Check (Target: {res['mode']}) ==="]
    if res["balance_ok"]:
        if res["equity_sufficient"]:
            eq_tag = "OK (>= $100 recommended)"
        elif res.get("equity_operational"):
            eq_tag = f"OK_SMALL (>= ${MIN_OPERATIONAL_EQUITY_USDT:.0f} operational; Bot #4 auto-syncs live equity)"
        else:
            eq_tag = f"NG (< ${MIN_OPERATIONAL_EQUITY_USDT:.0f} min; transfer USDT to Perpetual Futures)"
        lines.append(f"[1] API Auth & Balance : OK | Equity=${res['equity_usdt']:.2f}, Avail=${res['available_usdt']:.2f} USDT [{eq_tag}]")
    else:
        lines.append(f"[1] API Auth & Balance : NG | {res['balance_msg']}")

    if res["dual_ok"] and res["is_hedge_mode"] is True:
        lines.append("[2] Position Mode      : OK | Hedge Mode (Dual-Side = True)")
    elif res["dual_ok"] and res["is_hedge_mode"] is False:
        lines.append("[2] Position Mode      : NG | One-Way Mode detected! Must enable Hedge Mode before live trading.")
    else:
        lines.append(f"[2] Position Mode      : WARN | Could not verify ({res['dual_msg']})")

    pos_cnt = len(res["active_positions"])
    lines.append(
        f"[3] Account Flatness   : {'OK (FLAT)' if (pos_cnt == 0 and res['open_orders_count'] == 0) else 'NON-FLAT'} "
        f"| Positions={pos_cnt} ({', '.join(res['active_positions']) or 'none'}), OpenOrders={res['open_orders_count']}"
    )
    tot_syms = int(res.get("total_target_symbols", len(ALL_TARGET_SYMBOLS)))
    lines.append(
        f"[4] {tot_syms} Contract Specs  : {'OK (' + str(tot_syms) + '/' + str(tot_syms) + ')' if not res['missing_symbols'] else 'MISSING: ' + ', '.join(res['missing_symbols'])} "
        f"| EffMin > $5.5: {', '.join(res['above_5_5_min_symbols']) or 'none'}"
    )
    lines.append("[5] Safety Locks & Restart Scripts:")
    for row in res["locks"]:
        extra_str = ""
        if row.get("extra_lock_file"):
            extra_str = f" | {row['extra_lock_file']}={row['extra_allow_live_trading']}"
            if row.get("lock_mismatch"):
                extra_str += " [MISMATCH!]"
        lines.append(
            f"    - {row['bot']:13s} | ALLOW_LIVE={row['allow_live_trading']}{extra_str} | BINGX_IS_LIVE={row['bingx_is_live']} | {row['restart_script']}={row['restart_flag']}"
        )
    lines.append(f"[6] Demo State Cleanup : {res.get('demo_state_files_count', 0)} demo state/history files pending archive (--archive-demo-state --confirm)")

    cap = res.get("capacity_sim")
    if isinstance(cap, dict):
        s_min = cap["scenarios"].get("vt15_min_0.30x") or cap["scenarios"]["vt_min_0.45x"]
        s_init = cap["scenarios"].get("vt15_init_0.54x") or cap["scenarios"]["vt_init_0.90x"]
        s_max = cap["scenarios"].get("vt15_max_0.72x") or cap["scenarios"]["vt_max_1.20x"]
        ks30 = cap.get("ks30_bot4_usdt", round(cap["equity_usdt"] * 0.30, 2))
        lines.append(f"[7] Capacity Sim (${cap['equity_usdt']:.2f} USDT | Bot #4 Daily CB: -${cap['daily_cb_bot4_usdt']:.2f} | KS -30%: -${ks30:.2f}):")
        lines.append(
            f"    - VT15 Init 0.54x : Bot#4 Side=${s_init['side_notional_usdt']:.1f} ({s_init['top_k']}L+{s_init['top_k']}S, ${s_init.get('per_leg_usdt', 0):.2f}/leg) "
            f"| Bot#4 Margin(10x)=${s_init.get('bot4_only_margin_10x_usdt', 0):.2f} | All-4=${s_init['all4_margin_10x_usdt']:.2f} ({s_init['all4_margin_usage_pct']:.1f}%)"
        )
        lines.append(
            f"    - VT15 Max  0.72x : Bot#4 Side=${s_max['side_notional_usdt']:.1f} ({s_max['top_k']}L+{s_max['top_k']}S, ${s_max.get('per_leg_usdt', 0):.2f}/leg) "
            f"| Bot#4 Margin(10x)=${s_max.get('bot4_only_margin_10x_usdt', 0):.2f} | All-4=${s_max['all4_margin_10x_usdt']:.2f} ({s_max['all4_margin_usage_pct']:.1f}%)"
        )
        lines.append(
            f"    - VT15 Min  0.30x : Bot#4 Side=${s_min['side_notional_usdt']:.1f} ({s_min['top_k']}L+{s_min['top_k']}S, ${s_min.get('per_leg_usdt', 0):.2f}/leg) "
            f"| Bot#4 Margin(10x)=${s_min.get('bot4_only_margin_10x_usdt', 0):.2f} | All-4=${s_min['all4_margin_10x_usdt']:.2f} ({s_min['all4_margin_usage_pct']:.1f}%)"
        )
    return "\n".join(lines)


def _parse_simulate_equity(argv: List[str]) -> Optional[float]:
    for i, a in enumerate(argv):
        if a == "--simulate-equity" and (i + 1) < len(argv):
            try:
                return float(argv[i + 1])
            except ValueError:
                return None
        if a.startswith("--simulate-equity="):
            try:
                return float(a.split("=", 1)[1])
            except ValueError:
                return None
    return None


def main() -> None:
    if "--archive-demo-state" in sys.argv:
        confirm = "--confirm" in sys.argv
        bot4_only = "--bot4-only" in sys.argv
        out = archive_demo_state_files(BASE_DIR, confirm=confirm, bot4_only=bot4_only)
        scope_lbl = "Bot #4 only" if bot4_only else "All 4 bots"
        if out["dry_run"]:
            print(f"[DRY-RUN / {scope_lbl}] Archive target dir: {out['archive_dir']}")
            print(f"  Files found ({len(out['found'])}): {', '.join(out['found']) or 'none'}")
            print("  Re-run with '--archive-demo-state --confirm' (or add '--bot4-only') right before live cutover.")
        else:
            print(f"[ARCHIVED / {scope_lbl}] Moved {len(out['moved'])} files -> {out['archive_dir']}")
            for f in out["moved"]:
                print(f"  - {f}")
        return

    mode = "demo" if "--mode" in sys.argv and "demo" in sys.argv else ("demo" if "--demo" in sys.argv else "live")
    sim_eq = _parse_simulate_equity(sys.argv)
    res = run_preflight(BASE_DIR, mode=mode, simulate_equity=sim_eq)
    print(format_preflight_report(res))


if __name__ == "__main__":
    main()
