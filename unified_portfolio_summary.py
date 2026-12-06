# -*- coding: utf-8 -*-
"""
BingX 1・2・3号機 統合ポートフォリオサマリー通知（読み取り専用・非干渉）
==========================================================================
- 1号機 (アルト F7 Two-Pillar): Data/bot_heartbeat.json + Data/real_trades_history.json
- 2号機 (GOLD ORB15m): gold_1h/Data/bot_heartbeat.json + state_gold.json + trades_history.json
- 3号機 (SP500 押し目): sp500_1d/Data/bot_heartbeat.json + state_sp500.json + trades_history.json
- 取引所残高: VST デモ口座 Read-Only GET /openApi/swap/v2/user/balance

CLI:
  python3 unified_portfolio_summary.py --dry-run
  python3 unified_portfolio_summary.py --send
  python3 unified_portfolio_summary.py --weekly --send
"""
from __future__ import annotations

import hashlib
import hmac
import json
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

BASE_DIR = Path(__file__).resolve().parent
JST = timezone(timedelta(hours=9))
STALE_HEARTBEAT_SEC = 600


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _parse_ts_utc(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    s = str(raw).strip()
    try:
        # ISO8601 (Bot #1)
        if "T" in s:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        # JST "YYYY-MM-DD HH:MM:SS" (Bot #2 / #3)
        dt = datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=JST)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def summarize_trades_window(
    records: List[Dict[str, Any]],
    now_utc: datetime,
    days: Optional[int],
    is_bot1_format: bool = False,
) -> Dict[str, Any]:
    """指定期間（days=Noneで全期間）の決済トレード回数・勝率・純損益を集計する."""
    cutoff = (now_utc - timedelta(days=int(days))) if days is not None else None
    pnls: List[float] = []
    for row in records or []:
        if not isinstance(row, dict):
            continue
        if is_bot1_format:
            act = str(row.get("action", "")).upper()
            if act == "ENTRY":
                continue
            ts_dt = _parse_ts_utc(row.get("timestamp"))
            raw_pnl = row.get("pnl")
        else:
            ts_dt = _parse_ts_utc(row.get("closed_at_jst") or row.get("timestamp"))
            raw_pnl = row.get("est_net_pnl_usdt")
            if raw_pnl is None:
                raw_pnl = row.get("net_pnl_usdt", row.get("pnl"))
        if raw_pnl is None:
            continue
        if cutoff is not None and (ts_dt is None or ts_dt < cutoff):
            continue
        try:
            pnls.append(float(raw_pnl))
        except (TypeError, ValueError):
            continue

    n = len(pnls)
    wins = sum(1 for p in pnls if p > 0.0)
    wr = (wins / n * 100.0) if n > 0 else 0.0
    return {"count": n, "wins": wins, "win_rate": round(wr, 1), "net_pnl": round(sum(pnls), 4)}


def _load_bingx_credentials(base_dir: Path = BASE_DIR, mode: str = "demo") -> Tuple[str, str, str]:
    """Read-only credentials and webhook resolver from bingx_credentials.json."""
    cfg = _load_json(base_dir / "bingx_credentials.json", {})
    if not isinstance(cfg, dict):
        return "", "", ""
    apis_raw = cfg.get("apis", {})
    if isinstance(apis_raw, dict) and any(k in ("win32", "linux", "darwin", "default") for k in apis_raw):
        apis_raw = apis_raw.get(sys.platform) or apis_raw.get("default") or {}
    if isinstance(apis_raw, dict):
        if str(mode).lower() == "live":
            sel_c = apis_raw.get("bingx") or {}
        else:
            sel_c = apis_raw.get("bingx_demo") or apis_raw.get("bingx") or {}
    else:
        sel_c = {}
    api_key = str(sel_c.get("api_key") or cfg.get("api_key") or "")
    secret_key = str(sel_c.get("secret_key") or cfg.get("secret_key") or "")

    wh = cfg.get("webhooks", {})
    webhook_url = ""
    if isinstance(wh, str):
        webhook_url = wh
    elif isinstance(wh, dict):
        for key in ("summary_bingx", "real3_bngx", "gold_bingx", "sp500_bingx", "test4_backtest", "default"):
            val = wh.get(key)
            if isinstance(val, str) and val.startswith("http"):
                webhook_url = val
                break
    return api_key, secret_key, webhook_url


def detect_bingx_account_mode(
    cli_mode: Optional[str] = None,
    heartbeats: Optional[List[Optional[Dict[str, Any]]]] = None,
) -> str:
    """Resolve 'live' vs 'demo' from explicit CLI flag or running bot heartbeats."""
    if cli_mode in ("live", "demo"):
        return cli_mode
    for hb in (heartbeats or []):
        if isinstance(hb, dict) and str(hb.get("mode", "")).strip().upper() == "LIVE":
            return "live"
    return "demo"


def fetch_bingx_balance(api_key: str, secret_key: str, mode: str = "demo") -> Optional[Dict[str, float]]:
    """Read-only GET /openApi/swap/v2/user/balance against LIVE or VST Demo API."""
    if not api_key or not secret_key:
        return None
    base_url = "https://open-api.bingx.com" if str(mode).lower() == "live" else "https://open-api-vst.bingx.com"
    try:
        ts_ms = int(time.time() * 1000)
        q = urllib.parse.urlencode([("timestamp", ts_ms)])
        sig = hmac.new(secret_key.encode("utf-8"), q.encode("utf-8"), hashlib.sha256).hexdigest()
        url = f"{base_url}/openApi/swap/v2/user/balance?{q}&signature={sig}"
        resp = requests.get(url, headers={"X-BX-APIKEY": api_key}, timeout=10).json()
        if resp.get("code") == 0:
            b = (resp.get("data") or {}).get("balance") or {}
            return {
                "equity": float(b.get("equity") or b.get("balance") or 0.0),
                "available": float(b.get("availableMargin") or 0.0),
            }
    except Exception:
        pass
    return None


def fetch_bingx_demo_balance(api_key: str, secret_key: str) -> Optional[Dict[str, float]]:
    """Backwards-compatible wrapper for VST Demo balance."""
    return fetch_bingx_balance(api_key, secret_key, mode="demo")


def fetch_bingx_positions(
    api_key: str,
    secret_key: str,
    mode: str = "demo",
) -> Optional[Dict[Tuple[str, str], Dict[str, Any]]]:
    """Read-only GET /openApi/swap/v2/user/positions -> {(SYMBOL, SIDE): details}."""
    if not api_key or not secret_key:
        return None
    base_url = "https://open-api.bingx.com" if str(mode).lower() == "live" else "https://open-api-vst.bingx.com"
    try:
        ts_ms = int(time.time() * 1000)
        q = urllib.parse.urlencode([("timestamp", ts_ms)])
        sig = hmac.new(secret_key.encode("utf-8"), q.encode("utf-8"), hashlib.sha256).hexdigest()
        url = f"{base_url}/openApi/swap/v2/user/positions?{q}&signature={sig}"
        resp = requests.get(url, headers={"X-BX-APIKEY": api_key}, timeout=10).json()
        if isinstance(resp, dict) and resp.get("code") == 0:
            out: Dict[Tuple[str, str], Dict[str, Any]] = {}
            for p in resp.get("data") or []:
                amt = float(p.get("positionAmt", 0.0) or 0.0)
                if abs(amt) <= 0.0:
                    continue
                sym = str(p.get("symbol", "")).upper()
                pside = str(p.get("positionSide", "")).upper()
                side = pside if pside in ("LONG", "SHORT") else ("LONG" if amt > 0 else "SHORT")
                iso_raw = p.get("isolated")
                out[(sym, side)] = {
                    "symbol": sym,
                    "side": side,
                    "qty": abs(amt),
                    "entry_price": float(p.get("avgPrice") or p.get("entryPrice") or 0.0),
                    "mark_price": float(p.get("markPrice") or 0.0),
                    "unrealized_pnl": float(p.get("unrealizedProfit", 0.0) or 0.0),
                    "isolated": bool(iso_raw) if iso_raw is not None else None,
                    "liquidation_price": float(p.get("liquidationPrice") or 0.0),
                }
            return out
    except Exception:
        pass
    return None


def _fmt_px(px: float) -> str:
    v = float(px or 0.0)
    if v <= 0.0:
        return "-"
    if v >= 100.0:
        return f"{v:.2f}"
    if v >= 10.0:
        return f"{v:.3f}"
    if v >= 0.5:
        return f"{v:.4f}"
    return f"{v:.5f}"


def _check_orderflow_collector_health(base_dir: Path, now_ts: float) -> Optional[Dict[str, Any]]:
    """Inspect orderflow_lake.db / -wal mtime to report collector liveness (None if not present)."""
    db_path = base_dir / "Data" / "lake" / "orderflow_lake.db"
    wal_path = base_dir / "Data" / "lake" / "orderflow_lake.db-wal"
    mtimes = []
    for p in (db_path, wal_path):
        try:
            if p.exists():
                mtimes.append(p.stat().st_mtime)
        except OSError:
            pass
    if not mtimes:
        return None
    latest_mtime = max(mtimes)
    age_sec = max(0.0, now_ts - latest_mtime)
    ok = age_sec <= STALE_HEARTBEAT_SEC
    if ok:
        lbl = f"🟢 稼働中 ({int(age_sec)}秒前更新)" if age_sec < 120 else f"🟢 稼働中 ({int(age_sec // 60)}分前更新)"
    else:
        lbl = f"🔴 停滞({int(age_sec // 60)}分前)"
    return {"ok": ok, "status": lbl, "age_sec": round(age_sec, 1)}


def _reconcile_bot4_live(
    pos_map: Dict[str, Any],
    live_legs: Optional[Dict[Tuple[str, str], Dict[str, Any]]],
) -> Tuple[Dict[str, float], List[Dict[str, Any]], List[str], List[str], List[str], bool]:
    """Reconcile Bot #4 owned positions with live exchange positions when available."""
    use_live = live_legs is not None
    rows: List[Dict[str, Any]] = []
    missing_legs: List[str] = []
    l_syms: List[str] = []
    s_syms: List[str] = []
    l_not, s_not, l_upnl, s_upnl = 0.0, 0.0, 0.0, 0.0

    for sym, p in sorted((pos_map or {}).items()):
        if not isinstance(p, dict):
            continue
        su = str(sym).upper()
        ticker = su.replace("-USDT", "")
        side = str(p.get("side", "LONG")).upper()
        if use_live:
            ex = (live_legs or {}).get((su, side))
            if not ex:
                missing_legs.append(f"{ticker}({side[0]})")
                continue
            qty = float(ex.get("qty", 0.0) or 0.0)
            epx = float(ex.get("entry_price") or p.get("entry_price") or 0.0)
            mpx = float(ex.get("mark_price") or p.get("last_price") or epx or 0.0)
            upnl = float(ex.get("unrealized_pnl", 0.0) or 0.0)
            notional = (qty * mpx) if (qty > 0.0 and mpx > 0.0) else float(p.get("notional_usdt", 0.0) or 0.0)
            iso = ex.get("isolated")
            margin_lbl = "ISO" if iso is True else ("CROSS" if iso is False else "-")
        else:
            qty = float(p.get("qty", 0.0) or 0.0)
            epx = float(p.get("entry_price", 0.0) or 0.0)
            mpx = float(p.get("last_price") or epx or 0.0)
            notional = float(p.get("notional_usdt") or (qty * mpx))
            upnl_raw = p.get("unrealized_pnl_usdt")
            if upnl_raw is not None:
                upnl = float(upnl_raw)
            elif qty > 0.0 and epx > 0.0 and mpx > 0.0:
                upnl = ((mpx - epx) * qty) if side == "LONG" else ((epx - mpx) * qty)
            else:
                upnl = 0.0
            margin_lbl = "-"

        if side == "LONG":
            l_syms.append(ticker)
            l_not += notional
            l_upnl += upnl
        else:
            s_syms.append(ticker)
            s_not += notional
            s_upnl += upnl
        rows.append({
            "ticker": ticker,
            "side": side,
            "entry": epx,
            "mark": mpx,
            "notional": round(notional, 2),
            "upnl": round(upnl, 4),
            "margin": margin_lbl,
        })

    rows.sort(key=lambda r: (0 if r["side"] == "LONG" else 1, r["ticker"]))
    exp = {
        "long_notional": round(l_not, 2),
        "short_notional": round(s_not, 2),
        "net_exposure": round(l_not - s_not, 2),
        "long_upnl": round(l_upnl, 4),
        "short_upnl": round(s_upnl, 4),
        "total_upnl": round(l_upnl + s_upnl, 4),
    }
    return exp, rows, sorted(l_syms), sorted(s_syms), missing_legs, use_live


def _hb_status(hb: Optional[Dict[str, Any]], now_ts: float) -> Tuple[bool, str]:
    if not isinstance(hb, dict):
        return False, "🔴 停止/未検出"
    raw_ts = hb.get("timestamp", 0.0)
    ts = 0.0
    if isinstance(raw_ts, (int, float)):
        ts = float(raw_ts)
    elif isinstance(raw_ts, str) and raw_ts.strip():
        try:
            ts = float(raw_ts)
        except ValueError:
            dt = _parse_ts_utc(raw_ts)
            ts = dt.timestamp() if dt is not None else 0.0
    age = now_ts - ts if ts > 0 else 1e9
    if age <= STALE_HEARTBEAT_SEC:
        return True, "🟢 稼働中"
    return False, f"🔴 停止({int(age // 60)}分前)"


def _calc_bot4_exposure(pos_map: Dict[str, Any]) -> Dict[str, float]:
    l_not, s_not, l_upnl, s_upnl = 0.0, 0.0, 0.0, 0.0
    for p in (pos_map or {}).values():
        if not isinstance(p, dict):
            continue
        side = str(p.get("side", "LONG")).upper()
        qty = float(p.get("qty", 0.0) or 0.0)
        epx = float(p.get("entry_price", 0.0) or 0.0)
        lpx = float(p.get("last_price") or epx or 0.0)
        notional = float(p.get("notional_usdt") or (qty * lpx))
        upnl_raw = p.get("unrealized_pnl_usdt")
        if upnl_raw is not None:
            upnl = float(upnl_raw)
        elif qty > 0.0 and epx > 0.0 and lpx > 0.0:
            upnl = ((lpx - epx) * qty) if side == "LONG" else ((epx - lpx) * qty)
        else:
            upnl = 0.0
        if side == "LONG":
            l_not += notional
            l_upnl += upnl
        else:
            s_not += notional
            s_upnl += upnl
    return {
        "long_notional": round(l_not, 2),
        "short_notional": round(s_not, 2),
        "net_exposure": round(l_not - s_not, 2),
        "long_upnl": round(l_upnl, 4),
        "short_upnl": round(s_upnl, 4),
        "total_upnl": round(l_upnl + s_upnl, 4),
    }


def collect_bingx_portfolio_snapshot(
    base_dir: Path = BASE_DIR,
    now_utc: Optional[datetime] = None,
    balance_override: Optional[Dict[str, float]] = None,
    account_mode: Optional[str] = None,
    positions_override: Optional[Dict[Tuple[str, str], Dict[str, Any]]] = None,
    fetch_live_positions: bool = False,
) -> Dict[str, Any]:
    """全ボット (1〜4号機 + Orderflow コレクター) の Heartbeat・State・履歴・実ポジションを読み取り専用で統合集計する."""
    now_dt = now_utc or datetime.now(timezone.utc)
    now_ts = now_dt.timestamp()

    hb1 = _load_json(base_dir / "Data" / "bot_heartbeat.json", None)
    hb2 = _load_json(base_dir / "gold_1h" / "Data" / "bot_heartbeat.json", None)
    hb3 = _load_json(base_dir / "sp500_1d" / "Data" / "bot_heartbeat.json", None)
    ls4_dir = base_dir / "ls_basket_12h" / "Data"
    has_bot4 = ls4_dir.exists()
    hb4 = _load_json(ls4_dir / "bot_heartbeat.json", None) if has_bot4 else None

    ms1 = _load_json(base_dir / "Data" / "market_state.json", {})
    st2 = _load_json(base_dir / "gold_1h" / "Data" / "state_gold.json", {})
    st3 = _load_json(base_dir / "sp500_1d" / "Data" / "state_sp500.json", {})
    st4 = _load_json(ls4_dir / "ls_state.json", {}) if has_bot4 else {}

    tr1 = _load_json(base_dir / "Data" / "real_trades_history.json", [])
    tr2 = _load_json(base_dir / "gold_1h" / "Data" / "trades_history.json", [])
    tr3 = _load_json(base_dir / "sp500_1d" / "Data" / "trades_history.json", [])
    tr4 = _load_json(ls4_dir / "trades_history.json", []) if has_bot4 else []

    ok1, lbl1 = _hb_status(hb1, now_ts)
    ok2, lbl2 = _hb_status(hb2, now_ts)
    ok3, lbl3 = _hb_status(hb3, now_ts)
    ok4, lbl4 = _hb_status(hb4, now_ts) if has_bot4 else (True, "未導入")
    of_health = _check_orderflow_collector_health(base_dir, now_ts)

    b1_active = int((hb1 or {}).get("active_positions_count", 0) or 0) if ok1 else 0
    b1_pend = int((hb1 or {}).get("pending_entry_count", 0) or 0) if ok1 else 0
    b1_syms = list((hb1 or {}).get("active_symbols") or [])

    b2_mode = str((hb2 or {}).get("mode", "DEMO")).upper()
    b2_data_only = bool((hb2 or {}).get("data_only", False)) or (b2_mode == "DATA_ONLY")
    b2_pos = None if b2_data_only else (st2.get("position") if isinstance(st2, dict) else None)
    b2_pend = None if b2_data_only else (st2.get("pending_order") if isinstance(st2, dict) else None)
    b2_slots = 0 if b2_data_only else (1 if (b2_pos or b2_pend) else 0)

    b3_pos = st3.get("position") if isinstance(st3, dict) else None
    b3_pend = st3.get("pending_order") if isinstance(st3, dict) else None
    b3_slots = 1 if (b3_pos or b3_pend) else 0

    total_slots = b1_active + b1_pend + b2_slots + b3_slots

    eff_mode = detect_bingx_account_mode(cli_mode=account_mode, heartbeats=[hb1, hb2, hb3, hb4])
    api_key, secret_key, _ = _load_bingx_credentials(base_dir, mode=eff_mode)
    bal = balance_override if balance_override is not None else fetch_bingx_balance(api_key, secret_key, mode=eff_mode)
    live_legs = (
        positions_override
        if positions_override is not None
        else (fetch_bingx_positions(api_key, secret_key, mode=eff_mode) if fetch_live_positions else None)
    )

    b1_7d = summarize_trades_window(tr1, now_dt, 7, is_bot1_format=True)
    b1_30d = summarize_trades_window(tr1, now_dt, 30, is_bot1_format=True)
    b2_7d = summarize_trades_window(tr2, now_dt, 7, is_bot1_format=False)
    b2_30d = summarize_trades_window(tr2, now_dt, 30, is_bot1_format=False)
    b3_7d = summarize_trades_window(tr3, now_dt, 7, is_bot1_format=False)
    b3_30d = summarize_trades_window(tr3, now_dt, 30, is_bot1_format=False)
    b4_7d = summarize_trades_window(tr4, now_dt, 7, is_bot1_format=False) if has_bot4 else {"count": 0, "wins": 0, "win_rate": 0.0, "net_pnl": 0.0}
    b4_30d = summarize_trades_window(tr4, now_dt, 30, is_bot1_format=False) if has_bot4 else {"count": 0, "wins": 0, "win_rate": 0.0, "net_pnl": 0.0}

    def _combine(items: List[Dict[str, Any]]) -> Dict[str, Any]:
        c = sum(x["count"] for x in items)
        w = sum(x["wins"] for x in items)
        p = round(sum(x["net_pnl"] for x in items), 4)
        return {"count": c, "wins": w, "win_rate": round((w / c * 100.0) if c > 0 else 0.0, 1), "net_pnl": p}

    alerts = []
    if not ok1:
        alerts.append("1号機(アルト)")
    if not ok2:
        alerts.append("2号機(GOLD)")
    if not ok3:
        alerts.append("3号機(SP500)")
    if has_bot4 and not ok4:
        alerts.append("4号機(L/S)")
    if of_health is not None and not of_health["ok"]:
        alerts.append("Orderflowコレクター")

    # 1号機コンテキスト要約 (地合い / 強度)
    b1_ctx_note = ""
    if isinstance(ms1, dict) and ms1.get("overall_regime"):
        reg = str(ms1.get("overall_regime", ""))
        rs = ms1.get("regime_strength") or {}
        spct = str(rs.get("score_pct", "")) if isinstance(rs, dict) else ""
        b1_ctx_note = f"地合い:{reg}" + (f"({spct})" if spct else "")

    # 2号機コンテキスト要約 (trend / close / ATR1d)
    b2_ctx_parts: List[str] = []
    if isinstance(hb2, dict):
        if hb2.get("trend_dir") and str(hb2.get("trend_dir")) != "unknown":
            b2_ctx_parts.append(f"傾向:{hb2.get('trend_dir')}")
        if hb2.get("last_close") is not None:
            b2_ctx_parts.append(f"終値:${float(hb2['last_close']):.2f}")
        if hb2.get("atr_1d") is not None:
            b2_ctx_parts.append(f"ATR1d:${float(hb2['atr_1d']):.1f}")
    b2_ctx_note = " | ".join(b2_ctx_parts)

    # 3号機コンテキスト要約 (close / EMA100 / RSI2)
    b3_ctx_parts: List[str] = []
    if isinstance(hb3, dict):
        if hb3.get("close") is not None:
            b3_ctx_parts.append(f"終値:${float(hb3['close']):.1f}")
        if hb3.get("ema100") is not None:
            b3_ctx_parts.append(f"EMA100:${float(hb3['ema100']):.1f}")
        if hb3.get("rsi2") is not None:
            b3_ctx_parts.append(f"RSI2:{float(hb3['rsi2']):.1f}")
    b3_ctx_note = " | ".join(b3_ctx_parts)

    b4_pos_map = (st4.get("positions") or {}) if isinstance(st4, dict) else {}
    b4_exp, b4_rows, b4_l, b4_s, b4_missing, b4_live_synced = _reconcile_bot4_live(b4_pos_map, live_legs)
    b4_pos_text = f"L:{len(b4_l)}({','.join(b4_l)}) / S:{len(b4_s)}({','.join(b4_s)})" if (b4_l or b4_s) else "ノーポジ"

    comb_list_7d = [b1_7d, b2_7d, b3_7d] + ([b4_7d] if has_bot4 else [])
    comb_list_30d = [b1_30d, b2_30d, b3_30d] + ([b4_30d] if has_bot4 else [])

    out_snap = {
        "generated_at_jst": now_dt.astimezone(JST).strftime("%Y-%m-%d %H:%M JST"),
        "account_mode": eff_mode.upper(),
        "balance": bal,
        "total_slots_used": total_slots,
        "max_shared_slots": 2,
        "alerts": alerts,
        "has_bot4": has_bot4,
        "orderflow_collector": of_health,
        "bot1": {
            "ok": ok1, "status": lbl1, "slots": b1_active + b1_pend,
            "ctx_note": b1_ctx_note,
            "pos_text": (f"保有 {b1_active}({','.join(b1_syms)})" if b1_active else "ノーポジ") + (f" / 待機 {b1_pend}" if b1_pend else ""),
            "d7": b1_7d, "d30": b1_30d,
        },
        "bot2": {
            "ok": ok2,
            "status": lbl2,
            "mode": b2_mode,
            "data_only": b2_data_only,
            "slots": b2_slots,
            "ctx_note": b2_ctx_note,
            "pos_text": (
                f"📊 データ収集専用 (15m:{int((hb2 or {}).get('candles_15m_rows', 0) or 0)}本 / OF:{int((hb2 or {}).get('orderflow_rows', 0) or 0)}h)"
                if b2_data_only
                else (
                    f"{str(b2_pos.get('side','')).upper()} `${float(b2_pos.get('entry_price',0)):.2f}`"
                    if b2_pos
                    else ("Maker待機中" if b2_pend else "ノーポジ")
                )
            ),
            "d7": b2_7d,
            "d30": b2_30d,
        },
        "bot3": {
            "ok": ok3, "status": lbl3, "mode": str((hb3 or {}).get("mode", "DEMO")), "slots": b3_slots,
            "loss_streak": int((hb3 or {}).get("loss_streak", 0) or 0),
            "ctx_note": b3_ctx_note,
            "pos_text": (f"LONG `${float(b3_pos.get('entry_price',0)):.2f}`" if b3_pos else ("Maker待機中" if b3_pend else "ノーポジ")),
            "d7": b3_7d, "d30": b3_30d,
        },
        "combined_7d": _combine(comb_list_7d),
        "combined_30d": _combine(comb_list_30d),
    }
    if has_bot4:
        out_snap["bot4"] = {
            "ok": ok4, "status": lbl4, "mode": str((hb4 or {}).get("mode", "DEMO")),
            "pos_text": b4_pos_text, "exposure": b4_exp,
            "rows": b4_rows, "missing_legs": b4_missing, "live_synced": b4_live_synced,
            "d7": b4_7d, "d30": b4_30d,
        }
    return out_snap


def format_summary_message(snap: Dict[str, Any], weekly: bool = False, hourly: bool = False) -> str:
    n_bots = 4 if snap.get("has_bot4") else 3
    if hourly:
        title = f"⏰ **BingX 毎時 全{n_bots}ボット統合ステータス**"
    elif weekly:
        title = f"📅 **BingX 週次 {n_bots}ボット統合サマリー**"
    else:
        title = f"📋 **BingX 日次 {n_bots}ボット統合サマリー**"
    lines = [f"{title} ({snap['generated_at_jst']})"]
    if snap["alerts"]:
        lines.append(f"⚠️ **稼働異常検知**: {', '.join(snap['alerts'])} の Heartbeat が停止しています")

    bal = snap.get("balance")
    if isinstance(bal, dict):
        bal_str = f"残高 `${bal['equity']:.2f}` (余力 `${bal['available']:.2f}` USDT)"
    else:
        bal_str = "残高取得スキップ"
    acc_tag = str(snap.get("account_mode", "DEMO")).upper()
    lines.append(f"- **口座({acc_tag})**: {bal_str} | **方向性共有枠**: `{snap['total_slots_used']} / {snap['max_shared_slots']} 枠`")
    lines.append("")

    b1, b2, b3 = snap["bot1"], snap["bot2"], snap["bot3"]
    b1_ctx = f" | {b1['ctx_note']}" if (hourly and b1.get("ctx_note")) else ""
    lines.append(f"1️⃣ **1号機 (アルト F7)**: {b1['status']} | {b1['pos_text']}{b1_ctx}")
    lines.append(f"   └ 7日: `{b1['d7']['net_pnl']:+.2f}` ({b1['d7']['count']}回) | 30日: `{b1['d30']['net_pnl']:+.2f}` ({b1['d30']['count']}回)")
    b2_ctx = f" | {b2['ctx_note']}" if (hourly and b2.get("ctx_note")) else ""
    lines.append(f"2️⃣ **2号機 (GOLD/{b2['mode']})**: {b2['status']} | {b2['pos_text']}{b2_ctx}")
    lines.append(f"   └ 7日: `{b2['d7']['net_pnl']:+.2f}` ({b2['d7']['count']}回) | 30日: `{b2['d30']['net_pnl']:+.2f}` ({b2['d30']['count']}回)")
    b3_ctx = f" | {b3['ctx_note']}" if (hourly and b3.get("ctx_note")) else ""
    lines.append(f"3️⃣ **3号機 (SP500/{b3['mode']})**: {b3['status']} | {b3['pos_text']} | 連敗 `{b3['loss_streak']}`{b3_ctx}")
    lines.append(f"   └ 7日: `{b3['d7']['net_pnl']:+.2f}` ({b3['d7']['count']}回) | 30日: `{b3['d30']['net_pnl']:+.2f}` ({b3['d30']['count']}回)")
    if snap.get("has_bot4") and "bot4" in snap:
        b4 = snap["bot4"]
        lines.append(f"4️⃣ **4号機 (アルトL/S/{b4['mode']})**: {b4['status']} | {b4['pos_text']}")
        exp = b4.get("exposure") or {}
        if (exp.get("long_notional", 0.0) > 0.0) or (exp.get("short_notional", 0.0) > 0.0):
            lines.append(
                f"   └ 建玉: L `${exp['long_notional']:.1f}` / S `${exp['short_notional']:.1f}` "
                f"(純差 `{exp['net_exposure']:+.1f}`) | 含み: `{exp['total_upnl']:+.2f}` "
                f"(L `{exp['long_upnl']:+.2f}` / S `{exp['short_upnl']:+.2f}`)"
            )
        if b4.get("missing_legs"):
            lines.append(f"   └ ⚠️ 取引所側消滅検知: `{', '.join(b4['missing_legs'])}` (次回リバランスで同期)")
        lines.append(f"   └ 7日: `{b4['d7']['net_pnl']:+.2f}` ({b4['d7']['count']}回) | 30日: `{b4['d30']['net_pnl']:+.2f}` ({b4['d30']['count']}回)")
        if hourly and b4.get("rows"):
            lines.append("```text")
            lines.append(f"{'4号機銘柄':<8} {'方向':<5} {'建値':>8} {'現在値':>8} {'元本':>6} {'含み':>7} {'方式':<5}")
            lines.append("─" * 54)
            for r in b4["rows"]:
                lines.append(
                    f"{r['ticker']:<8} {r['side']:<5} {_fmt_px(r['entry']):>8} {_fmt_px(r['mark']):>8} "
                    f"${r['notional']:>5.1f} {r['upnl']:>+7.3f} {r['margin']:<5}"
                )
            lines.append("```")

    of_h = snap.get("orderflow_collector")
    if isinstance(of_h, dict):
        lines.append(f"📡 **Orderflow コレクター**: {of_h['status']}")
    lines.append("")

    c7, c30 = snap["combined_7d"], snap["combined_30d"]
    lines.append(
        f"🧾 **{n_bots}ボット合算**: "
        f"7日間 **`{c7['net_pnl']:+.2f} USDT`** ({c7['count']}回 / 勝率 {c7['win_rate']:.1f}%) | "
        f"30日間 **`{c30['net_pnl']:+.2f} USDT`** ({c30['count']}回 / 勝率 {c30['win_rate']:.1f}%)"
    )
    return "\n".join(lines)


def send_discord(text: str, webhook_url: str) -> bool:
    if not webhook_url:
        return False
    try:
        content = text if len(text) <= 1950 else (text[:1940] + "\n...(truncated)")
        resp = requests.post(webhook_url, json={"content": content}, timeout=10)
        return 200 <= resp.status_code < 300
    except Exception as exc:
        print(f"[Unified Summary Discord Error] {exc}")
        return False


def main() -> None:
    weekly = "--weekly" in sys.argv
    hourly = "--hourly" in sys.argv
    do_send = "--send" in sys.argv and ("--dry-run" not in sys.argv)
    cli_mode = "live" if "--live" in sys.argv else ("demo" if "--demo" in sys.argv else None)
    snap = collect_bingx_portfolio_snapshot(BASE_DIR, account_mode=cli_mode, fetch_live_positions=True)
    msg = format_summary_message(snap, weekly=weekly, hourly=hourly)
    print(msg)
    if do_send:
        _, _, wh = _load_bingx_credentials(BASE_DIR, mode=str(snap.get("account_mode", "demo")).lower())
        ok = send_discord(msg, wh)
        print(f"[Unified Summary] Discord send={ok}")


if __name__ == "__main__":
    main()
