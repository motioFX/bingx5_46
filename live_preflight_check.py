# -*- coding: utf-8 -*-
"""BingX Live Transition Pre-Flight Check & Safe Demo State Archiver (Read-Only Default).

Zero order-placement capability (read-only GET endpoints only).
Verifies before switching any bot from VST Demo (--demo) to Live (--live):
  1. API Key authentication & live USDT equity (>= $100 recommended)
  2. Account Position Mode == Hedge Mode / Dual-Side (`GET /openApi/swap/v1/positionSide/dual`)
  3. Clean account check (0 live positions, 0 open orders)
  4. All 23 target symbols live contract specs & effective min notional
  5. Current lock flags (`ALLOW_LIVE_TRADING`, `BINGX_IS_LIVE`) and `check_and_restart.sh` flags

CLI:
  python3 live_preflight_check.py --mode live          # Read-only check against BingX LIVE API
  python3 live_preflight_check.py --mode demo          # Read-only check against BingX VST Demo API
  python3 live_preflight_check.py --archive-demo-state # Dry-run preview of demo JSON files to archive
  python3 live_preflight_check.py --archive-demo-state --confirm  # Move demo JSONs to Data/archive_demo_*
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

RECOMMENDED_MIN_EQUITY_USDT = 100.0
ALL_TARGET_SYMBOLS: List[str] = [
    "HYPE-USDT", "SOL-USDT", "DOGE-USDT", "XRP-USDT", "SUI-USDT", "AVAX-USDT", "LINK-USDT",
    "APT-USDT", "NEAR-USDT", "ARB-USDT", "UNI-USDT", "OP-USDT", "TIA-USDT", "RENDER-USDT",
    "INJ-USDT", "TAO-USDT", "AAVE-USDT", "ENA-USDT", "ZEC-USDT", "1000PEPE-USDT", "WIF-USDT",
    "NCCOGOLD2USD-USDT", "NCSISP5002USD-USDT",
]

DEMO_STATE_REL_PATHS: List[str] = [
    "Data/bot_state.json",
    "Data/real_trades_history.json",
    "gold_1h/Data/state_gold.json",
    "gold_1h/Data/trades_history.json",
    "sp500_1d/Data/state_sp500.json",
    "sp500_1d/Data/trades_history.json",
    "ls_basket_12h/Data/ls_state.json",
    "ls_basket_12h/Data/trades_history.json",
]

BOT_LOCK_FILES: List[Tuple[str, str, str]] = [
    ("1号機 (F7)", "bingx5_46_1futures_limit.py", "check_and_restart.sh"),
    ("2号機 (GOLD)", "gold_1h/gold_config.py", "gold_1h/check_and_restart.sh"),
    ("3号機 (SP500)", "sp500_1d/sp500_config.py", "sp500_1d/check_and_restart.sh"),
    ("4号機 (LS3)", "ls_basket_12h/ls_config.py", "ls_basket_12h/check_and_restart.sh"),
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
    """Inspect ALLOW_LIVE_TRADING, BINGX_IS_LIVE, and check_and_restart.sh CLI flags across all 4 bots."""
    rows: List[Dict[str, Any]] = []
    for label, cfg_rel, sh_rel in BOT_LOCK_FILES:
        cfg_p = base_dir / cfg_rel
        sh_p = base_dir / sh_rel
        allow_live: Optional[bool] = None
        is_live: Optional[bool] = None
        sh_flag = "MISSING"
        if cfg_p.exists():
            txt = cfg_p.read_text(encoding="utf-8", errors="ignore")
            m1 = re.search(r"^\s*ALLOW_LIVE_TRADING(?:\s*:\s*bool)?\s*=\s*(True|False)", txt, flags=re.MULTILINE)
            m2 = re.search(r"^\s*BINGX_IS_LIVE(?:\s*:\s*bool)?\s*=\s*(True|False)", txt, flags=re.MULTILINE)
            allow_live = (m1.group(1) == "True") if m1 else None
            is_live = (m2.group(1) == "True") if m2 else None
        if sh_p.exists():
            sh_txt = sh_p.read_text(encoding="utf-8", errors="ignore")
            if "--live" in sh_txt:
                sh_flag = "--live"
            elif "--demo" in sh_txt:
                sh_flag = "--demo"
            else:
                sh_flag = "NO_MODE_FLAG"
        rows.append({
            "bot": label,
            "config_file": cfg_rel,
            "allow_live_trading": allow_live,
            "bingx_is_live": is_live,
            "restart_script": sh_rel,
            "restart_flag": sh_flag,
        })
    return rows


def archive_demo_state_files(base_dir: Path = BASE_DIR, confirm: bool = False) -> Dict[str, Any]:
    """Safely move demo state/history JSONs into Data/archive_demo_<ts>/ before live cutover."""
    existing = [rel for rel in DEMO_STATE_REL_PATHS if (base_dir / rel).exists()]
    ts_tag = datetime.now(JST).strftime("%Y%m%d_%H%M%S")
    archive_dir = base_dir / "Data" / f"archive_demo_{ts_tag}"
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
        "archive_dir": str(archive_dir),
        "found": existing,
        "moved": moved,
    }


def run_preflight(base_dir: Path = BASE_DIR, mode: str = "live") -> Dict[str, Any]:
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

    # 4. Contract Specs (Production Public SSoT)
    missing_syms: List[str] = []
    above_floor_syms: List[str] = []
    try:
        c_resp = requests.get(f"{PUBLIC_BASE_URL}/openApi/swap/v2/quote/contracts", timeout=10).json()
        t_resp = requests.get(f"{PUBLIC_BASE_URL}/openApi/swap/v2/quote/ticker", timeout=10).json()
        c_map = {x["symbol"]: x for x in (c_resp.get("data") or [])}
        p_map = {x["symbol"]: float(x.get("lastPrice") or 0.0) for x in (t_resp.get("data") or [])}
        for s in ALL_TARGET_SYMBOLS:
            if s not in c_map:
                missing_syms.append(s)
            else:
                c = c_map[s]
                eff_min = max(float(c.get("tradeMinUSDT") or 0.0), float(c.get("tradeMinQuantity") or 0.0) * p_map.get(s, 0.0))
                if eff_min > 5.5:
                    above_floor_syms.append(f"{s}(${eff_min:.2f})")
    except Exception as exc:
        missing_syms.append(f"CONTRACT_FETCH_ERR({exc})")

    locks = inspect_bot_locks(base_dir)
    return {
        "mode": eff_mode.upper(),
        "balance_ok": bal_ok,
        "balance_msg": "" if bal_ok else str(bal_resp.get("msg", "")),
        "equity_usdt": round(equity, 2),
        "available_usdt": round(avail, 2),
        "equity_sufficient": equity >= RECOMMENDED_MIN_EQUITY_USDT,
        "dual_ok": dual_ok,
        "is_hedge_mode": is_hedge,
        "dual_msg": dual_msg,
        "active_positions": active_pos,
        "open_orders_count": open_orders_cnt,
        "missing_symbols": missing_syms,
        "above_5_5_min_symbols": above_floor_syms,
        "locks": locks,
    }


def format_preflight_report(res: Dict[str, Any]) -> str:
    lines = [f"=== BingX Live Pre-Flight Check (Target: {res['mode']}) ==="]
    if res["balance_ok"]:
        eq_tag = "OK" if res["equity_sufficient"] else f"WARN (< ${RECOMMENDED_MIN_EQUITY_USDT:.0f} recommended)"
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
    lines.append(
        f"[4] 23 Contract Specs  : {'OK (23/23)' if not res['missing_symbols'] else 'MISSING: ' + ', '.join(res['missing_symbols'])} "
        f"| EffMin > $5.5: {', '.join(res['above_5_5_min_symbols']) or 'none'}"
    )
    lines.append("[5] Safety Locks & Restart Scripts:")
    for row in res["locks"]:
        lines.append(
            f"    - {row['bot']:13s} | ALLOW_LIVE={row['allow_live_trading']} | BINGX_IS_LIVE={row['bingx_is_live']} | {row['restart_script']}={row['restart_flag']}"
        )
    return "\n".join(lines)


def main() -> None:
    if "--archive-demo-state" in sys.argv:
        confirm = "--confirm" in sys.argv
        out = archive_demo_state_files(BASE_DIR, confirm=confirm)
        if out["dry_run"]:
            print(f"[DRY-RUN] Archive target dir: {out['archive_dir']}")
            print(f"  Files found ({len(out['found'])}): {', '.join(out['found']) or 'none'}")
            print("  Re-run with '--archive-demo-state --confirm' right before live cutover to move them.")
        else:
            print(f"[ARCHIVED] Moved {len(out['moved'])} files -> {out['archive_dir']}")
            for f in out["moved"]:
                print(f"  - {f}")
        return

    mode = "demo" if "--mode" in sys.argv and "demo" in sys.argv else ("demo" if "--demo" in sys.argv else "live")
    res = run_preflight(BASE_DIR, mode=mode)
    print(format_preflight_report(res))


if __name__ == "__main__":
    main()
