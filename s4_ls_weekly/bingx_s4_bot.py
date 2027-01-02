# -*- coding: utf-8 -*-
"""Main runner for BingX Bot #6 (s4_ls_weekly: S4_V2 Low-DD Weekly L/S Basket).

Runs in `--air --loop` on Oracle VPS #2 by default (real BingX production 1h klines,
live settled FR, live bookTicker, conservative 0.22% RT cost) so it has ZERO symbol
collision with Bot #1 DEMO and ZERO interference with LIVE Bot #4.
"""
from __future__ import annotations

import argparse
import datetime
import json
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import s4_config as cfg
import s4_strategy as strat
from bingx_s4_api import BingXS4API
from discord_notifier import send_discord


class BingXS4WeeklyBot:
    def __init__(
        self,
        *,
        mode: Optional[str] = None,
        is_air: Optional[bool] = None,
        preset: str = cfg.STRATEGY_PRESET,
    ) -> None:
        cfg.DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.preset = str(preset).upper()
        self.api = BingXS4API(mode=mode, is_air=is_air)
        self.state: Dict[str, Any] = self._load_state()
        self._last_hb_ts: float = 0.0
        self._last_emg_ts: float = 0.0

    def _default_state(self) -> Dict[str, Any]:
        return {
            "strategy": f"S4_V2_{self.preset}_WEEKLY_VT25",
            "preset": self.preset,
            "mode": "AIR" if self.api.is_air else self.api.mode.upper(),
            "equity_usdt": cfg.BASE_EQUITY_USDT,
            "peak_equity_usdt": cfg.BASE_EQUITY_USDT,
            "last_rebalance_slot": "",
            "kill_switch_tripped": False,
            "yellow_alert_sent": False,
            "weekly_base_returns": [],
            "positions": {},  # symbol -> {side, entry_px, qty, notional_usdt, opened_ts}
            "stats": {"rebalances": 0, "wins": 0, "losses": 0, "realized_pnl_usdt": 0.0},
        }

    def _load_state(self) -> Dict[str, Any]:
        st = self._default_state()
        if cfg.STATE_FILE.exists():
            try:
                loaded = json.loads(cfg.STATE_FILE.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    st.update(loaded)
            except Exception as exc:
                print(f"[s4_ls] state load fallback: {exc}")
        st["mode"] = "AIR" if self.api.is_air else self.api.mode.upper()
        st["preset"] = self.preset
        return st

    def _save_state(self) -> None:
        cfg.DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = cfg.STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(cfg.STATE_FILE)

    def _append_history(self, rec: Dict[str, Any]) -> None:
        rows: List[Dict[str, Any]] = []
        if cfg.TRADES_HISTORY_FILE.exists():
            try:
                loaded = json.loads(cfg.TRADES_HISTORY_FILE.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    rows = loaded
            except Exception:
                pass
        rows.append(rec)
        cfg.TRADES_HISTORY_FILE.write_text(json.dumps(rows[-300:], ensure_ascii=False, indent=2), encoding="utf-8")

    def _mark_portfolio_equity(self) -> float:
        base_eq = float(self.state.get("equity_usdt", cfg.BASE_EQUITY_USDT))
        upnl = 0.0
        for sym, pos in (self.state.get("positions") or {}).items():
            bid, ask, _ = self.api.fetch_book_ticker(sym)
            mark = float(bid if pos["side"] == "LONG" else ask or pos["entry_px"])
            epx = float(pos["entry_px"])
            qty = float(pos["qty"])
            if pos["side"] == "LONG":
                upnl += (mark - epx) * qty
            else:
                upnl += (epx - mark) * qty
        mtm_eq = max(1.0, base_eq + upnl)
        if mtm_eq > float(self.state.get("peak_equity_usdt", mtm_eq)):
            self.state["peak_equity_usdt"] = mtm_eq
        return mtm_eq

    def _check_emergency_stops(self) -> None:
        now = time.time()
        if (now - self._last_emg_ts) < cfg.EMERGENCY_CHECK_INTERVAL_SEC:
            return
        self._last_emg_ts = now

        positions = dict(self.state.get("positions") or {})
        if not positions:
            return

        # 1) Single-leg catastrophe hard cap (-45% ONLY; no tight SL!)
        for sym, pos in list(positions.items()):
            bid, ask, _ = self.api.fetch_book_ticker(sym)
            mark = float(bid if pos["side"] == "LONG" else ask or 0.0)
            if mark <= 0.0:
                continue
            epx = float(pos["entry_px"])
            leg_ret = ((mark - epx) / epx) if pos["side"] == "LONG" else ((epx - mark) / epx)
            if leg_ret <= -cfg.EMERGENCY_SINGLE_LEG_SL_PCT:
                ok, _, fill_px = self.api.market_close(sym, str(pos["side"]), float(pos["qty"]))
                if ok:
                    ex = fill_px if fill_px > 0 else mark
                    net_r = (((ex - epx) / epx) if pos["side"] == "LONG" else ((epx - ex) / epx)) - cfg.ASSUMED_RT_COST_RATE
                    pnl = float(pos["notional_usdt"]) * net_r
                    self.state["equity_usdt"] = max(1.0, float(self.state["equity_usdt"]) + pnl)
                    self.state["positions"].pop(sym, None)
                    self._save_state()
                    send_discord(
                        f"🚨 [BingX Bot #6 S4_V2 | {self.state['mode']}] 単銘柄異常破綻カット (-45%): "
                        f"`{sym}` `{pos['side']}` ({leg_ret*100:.1f}% / {pnl:+.2f} USDT)"
                    )

        # 2) Portfolio MTM Yellow / Red Kill-Switch (METH-013)
        mtm_eq = self._mark_portfolio_equity()
        pk = max(mtm_eq, float(self.state.get("peak_equity_usdt", mtm_eq)))
        dd = (pk - mtm_eq) / pk if pk > 0 else 0.0
        if dd >= cfg.YELLOW_ALERT_DD_PCT and not self.state.get("yellow_alert_sent"):
            self.state["yellow_alert_sent"] = True
            self._save_state()
            send_discord(
                f"🟡 [BingX Bot #6 S4_V2 | {self.state['mode']}] 事前固定 Yellow 警告到達 "
                f"(MTM DD={dd*100:.1f}% >= {cfg.YELLOW_ALERT_DD_PCT*100:.0f}%)"
            )
        if dd >= cfg.RED_KILL_DD_PCT and not self.state.get("kill_switch_tripped"):
            self._flatten_all("MTM_RED_KILL_SWITCH")
            self.state["kill_switch_tripped"] = True
            self._save_state()
            send_discord(
                f"🔴 [BingX Bot #6 S4_V2 | {self.state['mode']}] 事前固定 Red キルスイッチ発動 "
                f"(MTM DD={dd*100:.1f}% >= {cfg.RED_KILL_DD_PCT*100:.0f}%) 全決済＆新規停止"
            )

    def _flatten_all(self, reason: str) -> float:
        positions = dict(self.state.get("positions") or {})
        total_pnl = 0.0
        total_notional = 0.0
        for sym, pos in positions.items():
            ok, _, fill_px = self.api.market_close(sym, str(pos["side"]), float(pos["qty"]))
            epx = float(pos["entry_px"])
            ex = fill_px if (ok and fill_px > 0.0) else epx
            gross_r = ((ex - epx) / epx) if pos["side"] == "LONG" else ((epx - ex) / epx)
            net_r = gross_r - cfg.ASSUMED_RT_COST_RATE
            notional = float(pos["notional_usdt"])
            total_pnl += notional * net_r
            total_notional += notional
            time.sleep(0.15)
        self.state["positions"] = {}
        eq_before = max(1.0, float(self.state["equity_usdt"]))
        self.state["equity_usdt"] = max(1.0, eq_before + total_pnl)
        self.state["peak_equity_usdt"] = max(float(self.state["peak_equity_usdt"]), self.state["equity_usdt"])
        if total_notional > 0.0:
            # Record unleveraged 1.0x-per-side base weekly return for causal VT25
            base_ret = total_pnl / max(total_notional * 0.5, 1.0)
            hist = list(self.state.get("weekly_base_returns") or [])
            hist.append(round(base_ret, 6))
            self.state["weekly_base_returns"] = hist[-52:]
            st = self.state["stats"]
            st["realized_pnl_usdt"] = float(st.get("realized_pnl_usdt", 0.0)) + total_pnl
            if total_pnl >= 0:
                st["wins"] = int(st.get("wins", 0)) + 1
            else:
                st["losses"] = int(st.get("losses", 0)) + 1
        self._save_state()
        print(f"[s4_ls FLATTEN] reason={reason} legs={len(positions)} pnl={total_pnl:+.3f} eq={self.state['equity_usdt']:.2f}")
        return total_pnl

    def scan_universe(self) -> List[strat.CoinMetrics]:
        metrics: List[strat.CoinMetrics] = []
        for sym in cfg.UNIVERSE_SYMBOLS:
            bars = self.api.fetch_closed_1h_klines(sym, limit=cfg.CANDLE_FETCH_1H_BARS)
            if len(bars) < 721:
                continue
            frs = self.api.fetch_1h_equiv_funding_rates(sym, limit=30)
            cm = strat.compute_coin_metrics(sym, bars, frs, preset=self.preset)
            if cm is not None:
                metrics.append(cm)
            time.sleep(0.12)
        return metrics

    def execute_weekly_rebalance(self, slot_key: str) -> Dict[str, Any]:
        if self.state.get("kill_switch_tripped"):
            return {"status": "kill_switch_halted"}

        prev_pnl = 0.0
        if self.state.get("positions"):
            prev_pnl = self._flatten_all(f"WEEKLY_REBAL_{slot_key}")

        metrics = self.scan_universe()
        eq = float(self.state.get("equity_usdt", cfg.BASE_EQUITY_USDT))
        pk = max(eq, float(self.state.get("peak_equity_usdt", eq)))
        target = strat.build_weekly_basket_targets(
            metrics,
            eq,
            pk,
            self.state.get("weekly_base_returns") or [],
            preset=self.preset,
        )
        if target is None:
            print(f"[s4_ls] Rebalance skipped for {slot_key}: insufficient valid universe ({len(metrics)})")
            return {"status": "insufficient_universe", "pool": len(metrics)}

        opened: Dict[str, Any] = {}
        failed: List[str] = []
        for side, legs in (("LONG", target.long_targets), ("SHORT", target.short_targets)):
            for sym, notional in legs.items():
                coid = f"S4-{side[0]}-{sym.split('-')[0]}-{slot_key[:10].replace('-', '')}"
                ok, oid, fill_px, qty = self.api.market_open(sym, side, notional, coid)
                if ok and qty > 0.0 and fill_px > 0.0:
                    opened[sym] = {
                        "side": side,
                        "entry_px": fill_px,
                        "qty": qty,
                        "notional_usdt": round(qty * fill_px, 2),
                        "order_id": oid,
                        "opened_ts": time.time(),
                    }
                    # Persist immediately after every single leg (INC-003 / orphan prevention)
                    self.state["positions"] = opened
                    self._save_state()
                else:
                    failed.append(f"{sym}:{oid}")
                time.sleep(0.2)

        self.state["last_rebalance_slot"] = slot_key
        self.state["stats"]["rebalances"] = int(self.state["stats"].get("rebalances", 0)) + 1
        self._save_state()

        long_list = [s.replace("-USDT", "") for s, p in opened.items() if p["side"] == "LONG"]
        short_list = [s.replace("-USDT", "") for s, p in opened.items() if p["side"] == "SHORT"]
        rec = {
            "ts": time.time(),
            "slot": slot_key,
            "preset": self.preset,
            "prev_week_pnl_usdt": round(prev_pnl, 4),
            "equity_usdt": round(self.state["equity_usdt"], 4),
            "side_leverage": round(target.side_leverage, 3),
            "dd_brake_mult": round(target.dd_brake_mult, 3),
            "longs": long_list,
            "shorts": short_list,
            "short_fr_banned": [s.replace("-USDT", "") for s in target.short_fr_banned],
            "failed": failed,
        }
        self._append_history(rec)
        print(f"[s4_ls REBAL] {slot_key} L={long_list} S={short_list} lev={target.side_leverage:.2f}x/side eq={self.state['equity_usdt']:.2f}")
        send_discord(
            f"🔄 **[BingX Bot #6 S4_V2 ({self.preset}) | {self.state['mode']}] 週次リバランス完了 (`{slot_key}`)**\n"
            f"- 前週決済損益: `{prev_pnl:+.2f} USDT` | 現在残高: `${self.state['equity_usdt']:.2f}` | 片側レバ: `{target.side_leverage:.2f}x` (DDブレーキ `{target.dd_brake_mult:.2f}x`)\n"
            f"- **LONG ({len(long_list)})**: `{', '.join(long_list)}`\n"
            f"- **SHORT ({len(short_list)})**: `{', '.join(short_list)}`\n"
            f"- マイナス FR ショート禁止除外: `{', '.join(rec['short_fr_banned']) or 'なし'}`"
        )
        return rec

    def _write_heartbeat(self) -> None:
        now = time.time()
        if (now - self._last_hb_ts) < cfg.HEARTBEAT_INTERVAL_SEC:
            return
        eq = float(self.state.get("equity_usdt", cfg.BASE_EQUITY_USDT))
        pk = max(eq, float(self.state.get("peak_equity_usdt", eq)))
        dd_pct = ((pk - eq) / pk * 100.0) if pk > 0 else 0.0
        hb = {
            "ts": now,
            "utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "bot": "bingx_s4_ls_weekly",
            "strategy": self.state["strategy"],
            "mode": self.state["mode"],
            "equity_usdt": round(eq, 4),
            "peak_equity_usdt": round(pk, 4),
            "dd_pct": round(dd_pct, 2),
            "active_legs": len(self.state.get("positions") or {}),
            "last_rebalance_slot": self.state.get("last_rebalance_slot", ""),
            "kill_switch_tripped": bool(self.state.get("kill_switch_tripped")),
        }
        tmp = cfg.HEARTBEAT_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(hb, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(cfg.HEARTBEAT_FILE)
        self._last_hb_ts = now

    def run_once(self) -> Dict[str, Any]:
        self._check_emergency_stops()
        slot_key = strat.current_weekly_slot_key()
        rebalanced = False
        if slot_key != self.state.get("last_rebalance_slot"):
            self.execute_weekly_rebalance(slot_key)
            rebalanced = True
        self._write_heartbeat()
        return {
            "mode": self.state["mode"],
            "slot": slot_key,
            "rebalanced": rebalanced,
            "active_legs": len(self.state.get("positions") or {}),
            "equity_usdt": self.state["equity_usdt"],
        }

    def run_loop(self) -> None:
        print(f"=== BingX Bot #6 ({self.state['strategy']}) START | mode={self.state['mode']} ===", flush=True)
        send_discord(
            f"🚀 **[BingX Bot #6 S4_V2 ({self.preset}) | {self.state['mode']}] 起動完了**\n"
            f"- 21 アルト週次 L/S バスケット（月曜 UTC 01:00 / マイナス FR ショート禁止 / VT25 / DDブレーキ / 4号機LIVE完全非干渉）\n"
            f"- 残高: `${self.state['equity_usdt']:.2f}` | 事前撤退基準: Yellow `-{cfg.YELLOW_ALERT_DD_PCT*100:.0f}%` / Red `-{cfg.RED_KILL_DD_PCT*100:.0f}%`"
        )
        while True:
            try:
                self.run_once()
            except KeyboardInterrupt:
                print("[s4_ls] Stopped by KeyboardInterrupt.", flush=True)
                break
            except Exception:
                print(f"[s4_ls] Loop exception isolated:\n{traceback.format_exc()}", flush=True)
            time.sleep(cfg.LOOP_SLEEP_SEC)


def main() -> None:
    parser = argparse.ArgumentParser(description="BingX Bot #6: S4_V2 Weekly Low-DD L/S Basket")
    parser.add_argument("--demo", action="store_true", help="Run on BingX VST Demo API")
    parser.add_argument("--live", action="store_true", help="Request Live API (requires ALLOW_LIVE_TRADING & BINGX_IS_LIVE)")
    parser.add_argument("--air", "--mock", dest="air", action="store_true", help="Run in virtual AIR simulation mode (zero VST collision)")
    parser.add_argument("--preset", default=cfg.STRATEGY_PRESET, choices=["A9", "A7"], help="Strategy preset (A9=4v4, A7=5v5)")
    parser.add_argument("--loop", action="store_true", help="Run continuous 60s daemon loop")
    parser.add_argument("--preflight", action="store_true", help="Run live read-only 21-alt scan preflight and exit")
    args = parser.parse_args()

    mode = "live" if args.live else ("demo" if args.demo else None)
    bot = BingXS4WeeklyBot(mode=mode, is_air=args.air, preset=args.preset)
    if args.preflight:
        metrics = bot.scan_universe()
        target = strat.build_weekly_basket_targets(metrics, cfg.BASE_EQUITY_USDT, cfg.BASE_EQUITY_USDT, [], preset=args.preset)
        print(
            json.dumps(
                {
                    "mode": bot.state["mode"],
                    "preset": args.preset,
                    "slot": strat.current_weekly_slot_key(),
                    "valid_coins": len(metrics),
                    "longs": None if target is None else {k: round(v, 2) for k, v in target.long_targets.items()},
                    "shorts": None if target is None else {k: round(v, 2) for k, v in target.short_targets.items()},
                    "short_fr_banned": None if target is None else target.short_fr_banned,
                    "side_leverage": None if target is None else round(target.side_leverage, 3),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    if args.loop:
        bot.run_loop()
    else:
        print(json.dumps(bot.run_once(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
