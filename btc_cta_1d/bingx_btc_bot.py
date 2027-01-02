# -*- coding: utf-8 -*-
"""Main runner for BingX Bot #5 (btc_cta_1d: BTC_1D_CONVEXITY_V1).

Pure-Python lightweight daemon (~20 MiB RAM). Runs in VST DEMO (`--demo --loop`)
or AIR (`--air --loop`) by default; LIVE requires ALLOW_LIVE_TRADING=True & BINGX_IS_LIVE=True & --live.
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

import btc_config as cfg
import btc_strategy as strat
from bingx_btc_api import BingXBTCCTAAPI
from discord_notifier import send_discord


class BingXBTCCTABot:
    def __init__(self, *, mode: Optional[str] = None, is_air: Optional[bool] = None) -> None:
        cfg.DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.api = BingXBTCCTAAPI(symbol=cfg.SYMBOL, mode=mode, is_air=is_air)
        self.state: Dict[str, Any] = self._load_state()
        self._last_hb_ts: float = 0.0
        self._last_1h_refresh_ts: float = 0.0
        self._daily_bars: List[Dict[str, float]] = []
        self._atr14_latest: float = 0.0

    def _default_state(self) -> Dict[str, Any]:
        return {
            "strategy": cfg.STRATEGY_NAME,
            "symbol": cfg.SYMBOL,
            "mode": "AIR" if self.api.is_air else self.api.mode.upper(),
            "equity_usdt": cfg.BASE_EQUITY_USDT,
            "peak_equity_usdt": cfg.BASE_EQUITY_USDT,
            "day_key_jst": strat.jst_trading_day_str(),
            "day_start_equity_usdt": cfg.BASE_EQUITY_USDT,
            "daily_cb_tripped": False,
            "kill_switch_tripped": False,
            "yellow_alert_sent": False,
            "last_eval_bar_close_ms": 0,
            "last_sl_ts": 0.0,
            "last_daily_summary_day": "",
            "position": None,
            "stats": {"trades": 0, "wins": 0, "losses": 0, "realized_pnl_usdt": 0.0},
        }

    def _load_state(self) -> Dict[str, Any]:
        st = self._default_state()
        if cfg.STATE_FILE.exists():
            try:
                loaded = json.loads(cfg.STATE_FILE.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    st.update(loaded)
            except Exception as exc:
                print(f"[btc_cta] state load fallback: {exc}")
        st["mode"] = "AIR" if self.api.is_air else self.api.mode.upper()
        return st

    def _save_state(self) -> None:
        cfg.DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = cfg.STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(cfg.STATE_FILE)

    def _append_trade_history(self, rec: Dict[str, Any]) -> None:
        rows: List[Dict[str, Any]] = []
        if cfg.TRADES_HISTORY_FILE.exists():
            try:
                loaded = json.loads(cfg.TRADES_HISTORY_FILE.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    rows = loaded
            except Exception:
                pass
        rows.append(rec)
        cfg.TRADES_HISTORY_FILE.write_text(json.dumps(rows[-500:], ensure_ascii=False, indent=2), encoding="utf-8")

    def _sync_equity(self) -> float:
        eq = float(self.state.get("equity_usdt", cfg.BASE_EQUITY_USDT))
        if (not self.api.is_air) and self.api.mode == "live":
            live_eq = self.api.get_account_equity_usdt()
            if live_eq is not None and live_eq > 0.0:
                eq = min(live_eq, cfg.LIVE_EQUITY_CAP_USDT) if cfg.LIVE_EQUITY_CAP_USDT > 0 else live_eq
                self.state["equity_usdt"] = eq
        if eq > float(self.state.get("peak_equity_usdt", eq)):
            self.state["peak_equity_usdt"] = eq
        return eq

    def _check_daily_reset_and_guards(self) -> None:
        today = strat.jst_trading_day_str()
        if self.state.get("day_key_jst") != today:
            self.state["day_key_jst"] = today
            self.state["day_start_equity_usdt"] = float(self.state.get("equity_usdt", cfg.BASE_EQUITY_USDT))
            self.state["daily_cb_tripped"] = False
            self._save_state()

        eq = self._sync_equity()
        pk = max(eq, float(self.state.get("peak_equity_usdt", eq)))
        dd = (pk - eq) / pk if pk > 0 else 0.0
        day_start = max(float(self.state.get("day_start_equity_usdt", eq)), 1e-9)
        day_dd = (day_start - eq) / day_start

        if day_dd >= cfg.DAILY_LOSS_CB_PCT and not self.state.get("daily_cb_tripped"):
            self.state["daily_cb_tripped"] = True
            send_discord(f"⚠️ [BingX Bot #5 BTC CTA | {self.state['mode']}] 日次損失 CB 発動 (day_dd={day_dd*100:.1f}%)")
            self._save_state()

        if dd >= cfg.YELLOW_ALERT_DD_PCT and not self.state.get("yellow_alert_sent"):
            self.state["yellow_alert_sent"] = True
            send_discord(
                f"🟡 [BingX Bot #5 BTC CTA | {self.state['mode']}] 事前固定 Yellow 警告到達 "
                f"(DD={dd*100:.1f}% >= {cfg.YELLOW_ALERT_DD_PCT*100:.0f}% / METH-013)"
            )
            self._save_state()

        if dd >= cfg.RED_KILL_DD_PCT and not self.state.get("kill_switch_tripped"):
            self.state["kill_switch_tripped"] = True
            send_discord(
                f"🔴 [BingX Bot #5 BTC CTA | {self.state['mode']}] 事前固定 Red キルスイッチ発動 "
                f"(DD={dd*100:.1f}% >= {cfg.RED_KILL_DD_PCT*100:.0f}% / METH-013) 新規停止"
            )
            self._save_state()

    def _refresh_market_bars(self, force: bool = False) -> bool:
        now = time.time()
        if not force and self._daily_bars and (now - self._last_1h_refresh_ts) < 300:
            return True
        bars_1h = self.api.fetch_closed_1h_klines(cfg.FETCH_1H_BARS)
        if not strat.has_contiguous_1h_bars(bars_1h, cfg.MIN_CONTIGUOUS_1H_BARS):
            print(f"[btc_cta] Warning: non-contiguous or short 1h bars ({len(bars_1h)})")
            return False
        dbars = strat.aggregate_1h_to_daily_bars(bars_1h, eval_hour_utc=cfg.EVAL_HOUR_UTC)
        if len(dbars) < cfg.MIN_DAILY_BARS:
            print(f"[btc_cta] Warning: insufficient daily bars ({len(dbars)})")
            return False
        atr_arr = strat.compute_wilder_atr(dbars, cfg.ATR_PERIOD_1D)
        if atr_arr[-1] is None:
            return False
        self._daily_bars = dbars
        self._atr14_latest = float(atr_arr[-1])
        self._last_1h_refresh_ts = now
        return True

    def _record_exit(self, pos: Dict[str, Any], exit_px: float, reason: str) -> None:
        side = str(pos["side"]).upper()
        epx = float(pos["entry_px"])
        qty = float(pos["qty"])
        gross_ret = ((exit_px - epx) / epx) if side == "LONG" else ((epx - exit_px) / epx)
        net_ret = gross_ret - cfg.ASSUMED_RT_COST_RATE
        notional = epx * qty
        pnl_usdt = notional * net_ret

        self.state["equity_usdt"] = max(1.0, float(self.state["equity_usdt"]) + pnl_usdt)
        self.state["peak_equity_usdt"] = max(float(self.state["peak_equity_usdt"]), self.state["equity_usdt"])
        st = self.state["stats"]
        st["trades"] = int(st.get("trades", 0)) + 1
        if pnl_usdt >= 0:
            st["wins"] = int(st.get("wins", 0)) + 1
        else:
            st["losses"] = int(st.get("losses", 0)) + 1
            if "SL" in reason.upper():
                self.state["last_sl_ts"] = time.time()
        st["realized_pnl_usdt"] = float(st.get("realized_pnl_usdt", 0.0)) + pnl_usdt
        self.state["position"] = None
        self._save_state()

        rec = {
            "ts": time.time(),
            "symbol": cfg.SYMBOL,
            "side": side,
            "entry_px": epx,
            "exit_px": exit_px,
            "qty": qty,
            "notional_usdt": round(notional, 2),
            "net_ret_pct": round(net_ret * 100.0, 3),
            "pnl_usdt": round(pnl_usdt, 4),
            "reason": reason,
            "equity_after": round(self.state["equity_usdt"], 4),
        }
        self._append_trade_history(rec)
        print(f"[btc_cta EXIT] {side} {reason} epx={epx:.1f} ex={exit_px:.1f} pnl={pnl_usdt:+.3f} eq={self.state['equity_usdt']:.2f}")
        send_discord(
            f"📤 **[BingX Bot #5 BTC CTA | {self.state['mode']}] 決済 ({reason})**\n"
            f"- {cfg.SYMBOL} `{side}` | Entry `{epx:.1f}` ➔ Exit `{exit_px:.1f}` (`{net_ret*100:+.2f}%` / `{pnl_usdt:+.2f} USDT`)\n"
            f"- 残高: `${self.state['equity_usdt']:.2f}` ({st['wins']}W/{st['losses']}L)"
        )

    def _sync_exchange_position(self) -> None:
        if self.api.is_air:
            return
        pos = self.state.get("position")
        ex_pos = self.api.get_position()
        if ex_pos and ex_pos.get("isolated"):
            send_discord(f"🚨 [BingX Bot #5 BTC CTA | {self.state['mode']}] ISOLATED 建玉検知！即時確認してください ({ex_pos})")
        if pos is not None and ex_pos is None:
            # Exchange native STOP_MARKET triggered externally -> reconcile cleanly
            self.api.cancel_all_orders()
            bid, ask, _ = self.api.fetch_book_ticker()
            est_px = float(pos.get("insurance_sl") or pos.get("soft_sl") or (bid if pos["side"] == "LONG" else ask) or pos["entry_px"])
            self._record_exit(pos, est_px, "EXCHANGE_STOP_FILLED")

    def _manage_open_position(self, new_daily_bar: Optional[Dict[str, float]]) -> None:
        pos = self.state.get("position")
        if pos is None:
            return
        bid, ask, _ = self.api.fetch_book_ticker()
        mark_px = float(bid if pos["side"] == "LONG" else ask or 0.0)
        if mark_px <= 0.0:
            return

        # 1) Intrabar soft SL check (every 15s)
        if strat.check_soft_sl_hit(pos, mark_px):
            ok, msg, fill_px = self.api.close_position_market(str(pos["side"]), float(pos["qty"]))
            if ok:
                self._record_exit(pos, fill_px if fill_px > 0 else mark_px, "SOFT_SL")
            else:
                print(f"[btc_cta] Close failed on SOFT_SL: {msg}")
            return

        # 2) Daily bar update: BE lock, 3.0 ATR trail, and MaxHold 30d
        if new_daily_bar is not None and int(new_daily_bar["t_close"]) > int(pos.get("last_trail_bar_ms", 0)):
            spec = self.api.fetch_contract_spec()
            px_prec = int(spec["price_precision"])
            new_sl, moved = strat.update_daily_trailing_sl(pos, new_daily_bar, self._atr14_latest, price_precision=px_prec)
            pos["held_days"] = int(pos.get("held_days", 0)) + 1
            pos["last_trail_bar_ms"] = int(new_daily_bar["t_close"])

            if pos["held_days"] >= cfg.MAX_HOLD_DAYS:
                ok, msg, fill_px = self.api.close_position_market(str(pos["side"]), float(pos["qty"]))
                if ok:
                    self._record_exit(pos, fill_px if fill_px > 0 else mark_px, "MAX_HOLD_30D")
                else:
                    print(f"[btc_cta] Close failed on MAX_HOLD: {msg}")
                return

            if moved:
                ins_sl = strat.compute_insurance_stop_px(new_sl, str(pos["side"]), price_precision=px_prec)
                oid = self.api.place_stop_market(str(pos["side"]), float(pos["qty"]), ins_sl, prev_order_id=pos.get("stop_order_id"))
                if oid:
                    pos["stop_order_id"] = oid
                    pos["insurance_sl"] = ins_sl
                print(f"[btc_cta TRAIL] {pos['side']} soft_sl={new_sl:.1f} ins_sl={ins_sl:.1f} held={pos['held_days']}d")
            self._save_state()

    def _evaluate_entry(self, latest_bar: Dict[str, float]) -> None:
        if self.state.get("position") is not None:
            return
        if self.state.get("daily_cb_tripped") or self.state.get("kill_switch_tripped"):
            return
        if (time.time() - float(self.state.get("last_sl_ts", 0.0))) < cfg.SL_COOLDOWN_HOURS * 3600.0:
            return

        spec = self.api.fetch_contract_spec()
        sig = strat.evaluate_daily_convexity_signal(
            self._daily_bars,
            symbol=cfg.SYMBOL,
            price_precision=int(spec["price_precision"]),
        )
        if sig is None:
            return

        bid, ask, spread_bps = self.api.fetch_book_ticker()
        if bid is None or ask is None or spread_bps > cfg.MAX_SPREAD_BPS:
            print(f"[btc_cta] Entry skipped due to spread ({spread_bps:.2f}bps > {cfg.MAX_SPREAD_BPS}bps)")
            return

        est_px = ask if sig.side == "LONG" else bid
        eq = self._sync_equity()
        sizing = strat.compute_order_sizing(
            eq,
            float(self.state.get("peak_equity_usdt", eq)),
            est_px,
            sig.sl_pct,
            qty_precision=int(spec["qty_precision"]),
            min_qty=float(spec["min_qty"]),
            min_notional_usdt=max(cfg.MIN_NOTIONAL_USDT, float(spec.get("min_usdt", 5.0))),
        )
        if sizing is None:
            print(f"[btc_cta] Entry skipped: sizing returned None (eq={eq:.2f})")
            return

        coid = f"B5-{sig.side[0]}-{int(sig.bar_close_ms // 1000)}"
        ok, oid, fill_px = self.api.place_market_entry(sig.side, sizing.qty, coid)
        if not ok:
            print(f"[btc_cta] Entry blocked/failed: {oid}")
            send_discord(f"⚠️ [BingX Bot #5 BTC CTA | {self.state['mode']}] 新規発注遮断: `{oid}`")
            return

        epx = fill_px if fill_px > 0.0 else est_px
        px_prec = int(spec["price_precision"])
        soft_sl, sl_pct = strat.compute_initial_sl(epx, sig.atr14, sig.side, price_precision=px_prec)
        ins_sl = strat.compute_insurance_stop_px(soft_sl, sig.side, price_precision=px_prec)
        stop_oid = self.api.place_stop_market(sig.side, sizing.qty, ins_sl)

        self.state["position"] = {
            "symbol": cfg.SYMBOL,
            "side": sig.side,
            "entry_px": epx,
            "qty": sizing.qty,
            "notional_usdt": round(sizing.qty * epx, 2),
            "entry_atr": sig.atr14,
            "soft_sl": soft_sl,
            "insurance_sl": ins_sl,
            "sl_pct": sl_pct,
            "stop_order_id": stop_oid,
            "peak_px": epx,
            "trough_px": epx,
            "held_days": 0,
            "entry_bar_close_ms": sig.bar_close_ms,
            "last_trail_bar_ms": sig.bar_close_ms,
            "opened_ts": time.time(),
            "order_id": oid,
        }
        self._save_state()
        print(f"[btc_cta ENTRY] {sig.side} px={epx:.1f} qty={sizing.qty} sl={soft_sl:.1f} ({sl_pct*100:.2f}%) lev={sizing.eff_leverage:.2f}x")
        send_discord(
            f"📥 **[BingX Bot #5 BTC CTA | {self.state['mode']}] 新規参入 `{sig.side}`**\n"
            f"- {cfg.SYMBOL} | 約定 `{epx:.1f}` | 数量 `{sizing.qty}` (`${sizing.qty*epx:.2f}`, 実効 `{sizing.eff_leverage:.2f}x`)\n"
            f"- Soft SL `{soft_sl:.1f}` (`{sl_pct*100:.2f}%`) / 保険 `STOP_MARKET` `{ins_sl:.1f}` | DDブレーキ `{sizing.dd_brake_mult:.2f}x`"
        )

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
            "bot": "bingx_btc_cta_1d",
            "strategy": cfg.STRATEGY_NAME,
            "mode": self.state["mode"],
            "symbol": cfg.SYMBOL,
            "daily_bars": len(self._daily_bars),
            "equity_usdt": round(eq, 4),
            "peak_equity_usdt": round(pk, 4),
            "dd_pct": round(dd_pct, 2),
            "position": self.state.get("position"),
            "kill_switch_tripped": bool(self.state.get("kill_switch_tripped")),
        }
        tmp = cfg.HEARTBEAT_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(hb, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(cfg.HEARTBEAT_FILE)
        self._last_hb_ts = now

    def run_once(self) -> Dict[str, Any]:
        self._check_daily_reset_and_guards()
        self._sync_exchange_position()
        ok_bars = self._refresh_market_bars(force=not bool(self._daily_bars))
        new_bar: Optional[Dict[str, float]] = None
        if ok_bars and self._daily_bars:
            latest = self._daily_bars[-1]
            if int(latest["t_close"]) > int(self.state.get("last_eval_bar_close_ms", 0)):
                new_bar = latest
                self._manage_open_position(new_bar)
                self._evaluate_entry(new_bar)
                self.state["last_eval_bar_close_ms"] = int(latest["t_close"])
                self._save_state()
            else:
                self._manage_open_position(None)
        else:
            self._manage_open_position(None)
        self._write_heartbeat()
        return {
            "mode": self.state["mode"],
            "daily_bars": len(self._daily_bars),
            "equity_usdt": self.state["equity_usdt"],
            "position": self.state["position"],
            "new_bar_evaluated": new_bar is not None,
        }

    def run_loop(self) -> None:
        print(f"=== BingX Bot #5 ({cfg.STRATEGY_NAME}) START | mode={self.state['mode']} | symbol={cfg.SYMBOL} ===", flush=True)
        send_discord(
            f"🚀 **[BingX Bot #5 BTC CTA | {self.state['mode']}] 起動完了**\n"
            f"- 戦略: `{cfg.STRATEGY_NAME}` (`{cfg.SYMBOL}` / UTC 01:00 日足 / 1〜4号機と銘柄重複ゼロ)\n"
            f"- 残高: `${self.state['equity_usdt']:.2f}` | 事前撤退基準: Yellow `-{cfg.YELLOW_ALERT_DD_PCT*100:.0f}%` / Red `-{cfg.RED_KILL_DD_PCT*100:.0f}%`"
        )
        while True:
            try:
                self.run_once()
            except KeyboardInterrupt:
                print("[btc_cta] Stopped by KeyboardInterrupt.", flush=True)
                break
            except Exception:
                print(f"[btc_cta] Loop exception isolated:\n{traceback.format_exc()}", flush=True)
            time.sleep(cfg.LOOP_SLEEP_SEC)


def main() -> None:
    parser = argparse.ArgumentParser(description="BingX Bot #5: BTC_1D_CONVEXITY_V1")
    parser.add_argument("--demo", action="store_true", help="Run on BingX VST Demo API")
    parser.add_argument("--live", action="store_true", help="Request Live API (requires ALLOW_LIVE_TRADING & BINGX_IS_LIVE)")
    parser.add_argument("--air", "--mock", dest="air", action="store_true", help="Run in virtual AIR simulation mode")
    parser.add_argument("--loop", action="store_true", help="Run continuous 15s daemon loop")
    parser.add_argument("--preflight", action="store_true", help="Run single read-only preflight check and exit")
    args = parser.parse_args()

    mode = "live" if args.live else ("demo" if args.demo else None)
    bot = BingXBTCCTABot(mode=mode, is_air=args.air)
    if args.preflight:
        bars_1h = bot.api.fetch_closed_1h_klines(cfg.FETCH_1H_BARS)
        contig = strat.has_contiguous_1h_bars(bars_1h, cfg.MIN_CONTIGUOUS_1H_BARS)
        dbars = strat.aggregate_1h_to_daily_bars(bars_1h, eval_hour_utc=cfg.EVAL_HOUR_UTC)
        spec = bot.api.fetch_contract_spec(force=True)
        bid, ask, sp_bps = bot.api.fetch_book_ticker()
        sig = strat.evaluate_daily_convexity_signal(dbars, price_precision=int(spec["price_precision"]))
        print(
            json.dumps(
                {
                    "mode": bot.state["mode"],
                    "symbol": cfg.SYMBOL,
                    "bars_1h": len(bars_1h),
                    "contiguous_1320h": contig,
                    "daily_bars": len(dbars),
                    "bid": bid,
                    "ask": ask,
                    "spread_bps": round(sp_bps, 3),
                    "spec": spec,
                    "latest_signal": None if sig is None else {"side": sig.side, "close": sig.close_px, "sl": sig.sl_px},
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
