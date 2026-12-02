# -*- coding: utf-8 -*-
"""Main runtime loop for bingx_gold_1h (BingX Gold 1h Breakout Bot #2)."""
from __future__ import annotations

import asyncio
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import gold_config as cfg
from bingx_gold_api import BingXGoldAPI, compute_fixed_notional_qty
from bingx_gold_ws import BingXGoldWS
from discord_notifier import GoldDiscordNotifier
from gold_orderflow_store import GoldOrderflowStore
from gold_strategy import (
    compute_cost_volatility_metrics,
    evaluate_live_entry,
    evaluate_live_trailing,
    run_daily_optimization,
)

JST = timezone(timedelta(hours=9))


class TeeLogger:
    """Dual logger writing cleanly to stdout, Data/bot_output.log, and daily archive."""

    def __init__(self, log_file: Path, orig_stdout: Any, max_bytes: int = 10 * 1024 * 1024) -> None:
        self.log_file = log_file
        self.daily_dir = log_file.parent / "logs"
        self.daily_dir.mkdir(parents=True, exist_ok=True)
        self.terminal = orig_stdout
        self.max_bytes = max_bytes

    def write(self, msg: str) -> None:
        if self.terminal:
            try:
                self.terminal.write(msg)
            except Exception:
                pass
        try:
            if self.log_file.exists() and self.log_file.stat().st_size > self.max_bytes:
                tail = self.log_file.read_text(encoding="utf-8", errors="ignore")[-self.max_bytes // 2 :]
                self.log_file.write_text(tail, encoding="utf-8")
            with self.log_file.open("a", encoding="utf-8") as fp:
                fp.write(msg)
            day_str = datetime.now(JST).strftime("%Y-%m-%d")
            with (self.daily_dir / f"bot_{day_str}.log").open("a", encoding="utf-8") as dp:
                dp.write(msg)
        except Exception:
            pass

    def flush(self) -> None:
        if self.terminal:
            try:
                self.terminal.flush()
            except Exception:
                pass


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _save_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


class BingXGoldBot:
    """Autonomous 1h breakout + MA trailing controller with daily optimization."""

    def __init__(
        self,
        api: Optional[BingXGoldAPI] = None,
        notifier: Optional[GoldDiscordNotifier] = None,
        state_file: Path = cfg.STATE_FILE,
        opt_file: Path = cfg.OPTIMIZED_PARAMS_FILE,
        history_file: Path = cfg.TRADES_HISTORY_FILE,
        heartbeat_file: Path = cfg.HEARTBEAT_FILE,
        parent_heartbeat_file: Path = cfg.PARENT_BOT_HEARTBEAT_FILE,
        orderflow_store: Optional[GoldOrderflowStore] = None,
    ) -> None:
        self.api = api or BingXGoldAPI()
        self.notifier = notifier or GoldDiscordNotifier(enabled=("--no-discord" not in sys.argv))
        self.state_file = state_file
        self.opt_file = opt_file
        self.history_file = history_file
        self.heartbeat_file = heartbeat_file
        self.parent_heartbeat_file = parent_heartbeat_file
        self.orderflow_store: GoldOrderflowStore = orderflow_store or GoldOrderflowStore(cfg.ORDERFLOW_DB_PATH)
        self.ws_client: Optional[BingXGoldWS] = None

        self.state: Dict[str, Any] = _load_json(
            self.state_file,
            {
                "position": None,
                "last_evaluated_bar_ms": 0,
                "last_opt_date_jst": "",
                "pending_optimization": False,
            },
        )
        self.opt_params: Dict[str, Any] = _load_json(self.opt_file, {})
        self.trades_history: List[Dict[str, Any]] = _load_json(self.history_file, [])

    def set_ws_client(self, ws: Optional[BingXGoldWS]) -> None:
        self.ws_client = ws

    def sync_orderflow_backfill(self) -> Tuple[int, str]:
        """未収録の過去 1h 約定フローを安全補完する（既存 WS 実測は上書きしない）."""
        try:
            cnt, src = self.orderflow_store.backfill_1h_history(
                symbol=cfg.SYMBOL,
                hours=cfg.ORDERFLOW_BACKFILL_HOURS,
            )
            if cnt > 0:
                print(f"[GoldOrderflow] ウォームアップ補完完了: +{cnt}行 (source={src})")
            return cnt, src
        except Exception as exc:
            print(f"[GoldOrderflow] backfill warning: {exc}")
            return 0, "error"

    def save_state(self) -> None:
        _save_json(self.state_file, self.state)

    def _record_trade(self, trade: Dict[str, Any]) -> None:
        self.trades_history.append(trade)
        _save_json(self.history_file, self.trades_history)

    def run_optimization_now(self, df_1h, spread_abs: float, spec: Dict[str, float], now_jst: datetime) -> Dict[str, Any]:
        """Execute 30-day 60-combo grid optimization and persist result."""
        self.sync_orderflow_backfill()
        df_opt = self.orderflow_store.attach_orderflow_to_df(df_1h, cfg.SYMBOL)
        res = run_daily_optimization(
            df_1h=df_opt,
            spread_abs=spread_abs,
            entry_fee_rate=float(spec.get("taker_fee", cfg.TAKER_FEE_RATE)),
            exit_fee_rate=float(spec.get("taker_fee", cfg.TAKER_FEE_RATE)),
            slippage_rate=cfg.ASSUMED_SLIPPAGE_RATE,
            donchian_periods=cfg.DONCHIAN_PERIODS,
            ma_periods=cfg.MA_PERIODS,
            ma_types=cfg.MA_TYPES,
            notional_usdt=cfg.FIXED_NOTIONAL_USDT,
            lookback_bars=cfg.OPT_LOOKBACK_HOURS,
            min_pf=cfg.MIN_PF,
            min_trades=cfg.MIN_TRADES_OPT,
            min_vol_cost_ratio_1h=cfg.MIN_VOL_COST_RATIO_1H,
            min_dir_delta_ratio=cfg.MIN_DIR_DELTA_RATIO,
        )
        res["optimized_at_jst"] = now_jst.strftime("%Y-%m-%d %H:%M:%S")
        res["symbol"] = cfg.SYMBOL
        self.opt_params = res
        _save_json(self.opt_file, res)

        self.state["last_opt_date_jst"] = now_jst.strftime("%Y-%m-%d")
        self.state["pending_optimization"] = False
        self.save_state()

        vm = res["vol_metrics"]
        status_tag = f"⏸️ 待機モード ({res['standby_reason']})" if res["standby"] else "🟢 稼働可能"
        self.notifier.send(
            f"📊 **日次最適化完了 ({now_jst.strftime('%Y-%m-%d %H:%M')} JST)**\n"
            f"- 銘柄: `{cfg.SYMBOL}` (`{cfg.DISPLAY_SYMBOL}`) | 枠: `${cfg.FIXED_NOTIONAL_USDT:.1f} USDT` ({cfg.LEVERAGE}x)\n"
            f"- 採用パラメータ: Donchian=`{res['donchian_period']}` / MA=`{res['ma_type']}({res['ma_period']})` / OF:`dir_dr>={cfg.MIN_DIR_DELTA_RATIO:+.2f}` (`{res.get('of_covered_bars', 0)}/{res.get('lookback_bars', 720)}h`)\n"
            f"- 30日OOS指標: `PF={res['pf']:.2f}` / `Net=${res['net_pnl_usdt']:+.2f}` / 勝率=`{res['win_rate']:.1f}%` (`{res['trade_count']}回`)\n"
            f"- コスト対ボラ比: `1h={vm['vol_cost_ratio_1h']:.2f}` / `1d={vm['vol_cost_ratio_1d']:.2f}` (往復コスト=`${vm['round_trip_cost']:.2f}`)\n"
            f"- 判定: {status_tag}",
            force_send=True,
        )
        return res

    async def process_hourly_cycle(self, now_jst: Optional[datetime] = None, force: bool = False) -> Dict[str, Any]:
        """Run one deterministic hourly closed-bar evaluation cycle."""
        now_jst = now_jst or datetime.now(JST)
        if self.ws_client is not None:
            try:
                self.ws_client.flush_orderflow()
            except Exception:
                pass
        spec = self.api.fetch_contract_spec()
        _, _, spread_abs = self.api.fetch_book_ticker()
        df_1h = self.api.fetch_closed_1h_klines(limit=cfg.CANDLE_FETCH_LIMIT)
        if df_1h.empty or len(df_1h) < 120:
            return {"status": "no_data"}
        df_1h = self.orderflow_store.attach_orderflow_to_df(df_1h, cfg.SYMBOL)

        latest_bar_ms = int(df_1h["time_ms"].iloc[-1])
        last_close = float(df_1h["close"].iloc[-1])

        # 1) 実ポジション同期（取引所 STOP_MARKET 約定検知）
        live_pos = None if self.api.is_air else await self.api.get_position()
        stored_pos = self.state.get("position")

        if (not self.api.is_air) and stored_pos and not live_pos:
            # 取引所側 STOP_MARKET で決済された場合の後処理
            await self.api.cancel_all_orders()
            entry_px = float(stored_pos.get("entry_price", last_close))
            qty = float(stored_pos.get("qty", 0.0))
            exit_px = float(stored_pos.get("sl_price", last_close))
            mult = 1.0 if stored_pos.get("side") == "long" else -1.0
            est_pnl = (exit_px - entry_px) * qty * mult - (entry_px + exit_px) * qty * float(spec.get("taker_fee", cfg.TAKER_FEE_RATE))
            self._record_trade({
                "closed_at_jst": now_jst.strftime("%Y-%m-%d %H:%M:%S"),
                "side": stored_pos.get("side"),
                "qty": qty,
                "entry_price": entry_px,
                "exit_price": exit_px,
                "est_net_pnl_usdt": round(est_pnl, 4),
                "reason": "取引所STOP_MARKET発動",
            })
            self.notifier.send(
                f"🛑 **STOP_MARKET 約定検知決済** `{stored_pos.get('side', '').upper()}`\n"
                f"建値 `${entry_px:.2f}` ➔ 推定決済 `${exit_px:.2f}` | 推定Net `${est_pnl:+.2f}`",
                force_send=True,
            )
            self.state["position"] = None
            stored_pos = None
            self.save_state()

        elif (not self.api.is_air) and live_pos and not stored_pos:
            # 再起動等からの実ポジション引き継ぎ
            atr_s = compute_cost_volatility_metrics(
                df_1h, spread_abs, cfg.TAKER_FEE_RATE, cfg.TAKER_FEE_RATE, cfg.ASSUMED_SLIPPAGE_RATE
            )
            est_atr = atr_s["atr_1h"] or (live_pos["avg_price"] * 0.005)
            init_sl = (
                live_pos["avg_price"] - est_atr * cfg.INIT_SL_ATR_MULT
                if live_pos["side"] == "long"
                else live_pos["avg_price"] + est_atr * cfg.INIT_SL_ATR_MULT
            )
            stored_pos = {
                "side": live_pos["side"],
                "qty": live_pos["qty"],
                "entry_price": live_pos["avg_price"],
                "sl_price": init_sl,
                "stop_order_id": None,
                "opened_at_jst": now_jst.strftime("%Y-%m-%d %H:%M:%S"),
            }
            self.state["position"] = stored_pos
            self.save_state()

        # 2) 日次最適化スケジュール / 保留中の最適化処理
        today_jst = now_jst.strftime("%Y-%m-%d")
        need_daily_opt = (
            not self.opt_params
            or self.opt_params.get("min_dir_delta_ratio") != cfg.MIN_DIR_DELTA_RATIO
            or self.state.get("pending_optimization", False)
            or (now_jst.hour == cfg.DAILY_OPTIMIZE_HOUR_JST and self.state.get("last_opt_date_jst") != today_jst)
        )
        if need_daily_opt:
            if stored_pos is None:
                self.run_optimization_now(df_1h, spread_abs, spec, now_jst)
            elif not self.state.get("pending_optimization", False):
                self.state["pending_optimization"] = True
                self.save_state()
                self.notifier.send("⏳ 日次最適化時刻に到達しましたがポジション保有中のため決済後へ延期しました。", force_send=True)

        # 同一確定足の重複判定を抑止
        if (not force) and int(self.state.get("last_evaluated_bar_ms", 0)) >= latest_bar_ms:
            return {"status": "already_evaluated", "bar_ms": latest_bar_ms}

        # 3) 保有中ポジションの MA トレーリング判定
        if stored_pos is not None:
            tr = evaluate_live_trailing(df_1h, stored_pos["side"], float(stored_pos["sl_price"]), self.opt_params)
            if tr["should_exit"]:
                ok, close_msg = (True, "AIR_CLOSE") if self.api.is_air else await self.api.close_position_market(stored_pos["side"], float(stored_pos["qty"]))
                if ok:
                    entry_px = float(stored_pos["entry_price"])
                    qty = float(stored_pos["qty"])
                    mult = 1.0 if stored_pos["side"] == "long" else -1.0
                    est_pnl = (last_close - entry_px) * qty * mult - (entry_px + last_close) * qty * float(spec.get("taker_fee", cfg.TAKER_FEE_RATE))
                    self._record_trade({
                        "closed_at_jst": now_jst.strftime("%Y-%m-%d %H:%M:%S"),
                        "side": stored_pos["side"],
                        "qty": qty,
                        "entry_price": entry_px,
                        "exit_price": last_close,
                        "est_net_pnl_usdt": round(est_pnl, 4),
                        "reason": tr["reason"],
                    })
                    self.notifier.send(
                        f"🏁 **MAトレーリング決済完了** `{stored_pos['side'].upper()}`\n"
                        f"- 建値 `${entry_px:.2f}` ➔ 決済 `${last_close:.2f}` | 推定Net `${est_pnl:+.2f} USDT`\n"
                        f"- 理由: {tr['reason']} ({close_msg})",
                        force_send=True,
                    )
                    self.state["position"] = None
                    self.state["last_evaluated_bar_ms"] = latest_bar_ms
                    self.save_state()
                    if self.state.get("pending_optimization", False):
                        self.run_optimization_now(df_1h, spread_abs, spec, now_jst)
                    return {"status": "exited", "reason": tr["reason"]}
            elif tr["sl_updated"]:
                new_sl = float(tr["new_sl"])
                oid = stored_pos.get("stop_order_id")
                if not self.api.is_air:
                    oid = await self.api.place_stop_market(stored_pos["side"], float(stored_pos["qty"]), new_sl, prev_order_id=oid)
                stored_pos["sl_price"] = new_sl
                if oid:
                    stored_pos["stop_order_id"] = oid
                self.state["position"] = stored_pos
                self.state["last_evaluated_bar_ms"] = latest_bar_ms
                self.save_state()
                self.notifier.send(f"🛡️ **SLトレーリング更新** `{stored_pos['side'].upper()}`: {tr['reason']}", force_send=True)
                return {"status": "trailing_updated", "new_sl": new_sl}
            else:
                self.state["last_evaluated_bar_ms"] = latest_bar_ms
                self.save_state()
                return {"status": "hold", "reason": tr["reason"]}

        # 4) ノーポジ時のエントリー判定（固定 $15.0 USDT 枠 ＋ 順方向約定フローガード）
        sig = evaluate_live_entry(
            df_closed_1h=df_1h,
            opt_params=self.opt_params,
            spread_abs=spread_abs,
            entry_fee_rate=float(spec.get("taker_fee", cfg.TAKER_FEE_RATE)),
            exit_fee_rate=float(spec.get("taker_fee", cfg.TAKER_FEE_RATE)),
            slippage_rate=cfg.ASSUMED_SLIPPAGE_RATE,
            atr_period=cfg.ATR_PERIOD,
            spike_atr_mult=cfg.SPIKE_ATR_MULT,
            spread_atr_max_ratio=cfg.SPREAD_ATR_MAX_RATIO,
            init_sl_atr_mult=cfg.INIT_SL_ATR_MULT,
            min_vol_cost_ratio_1h=cfg.MIN_VOL_COST_RATIO_1H,
            min_dir_delta_ratio=cfg.MIN_DIR_DELTA_RATIO,
        )
        self.state["last_evaluated_bar_ms"] = latest_bar_ms
        self.save_state()

        if not sig.get("should_enter"):
            if sig.get("orderflow_blocked"):
                self.notifier.send(f"🛡️ {sig.get('reason', '')}", force_send=True)
            return {"status": "flat_skip", "reason": sig.get("reason", ""), "orderflow_blocked": bool(sig.get("orderflow_blocked", False))}

        # 口座合算最大2枠共有ガード (1号機 + 2号機 合算で MAX_SHARED_ACCOUNT_POSITIONS を超えない)
        other_slots = await self.get_other_bot_used_slots()
        if other_slots >= cfg.MAX_SHARED_ACCOUNT_POSITIONS:
            self.notifier.send(
                f"⏸️ **口座合算枠上限によりエントリー見送り** `{cfg.SYMBOL}` ({str(sig['side']).upper()})\n"
                f"- 他ボット(1号機)使用枠: `{other_slots}` / 口座合算上限: `{cfg.MAX_SHARED_ACCOUNT_POSITIONS}`",
                force_send=True,
            )
            return {
                "status": "shared_slot_full",
                "other_slots": other_slots,
                "side": str(sig["side"]),
            }

        side = str(sig["side"])
        qty = compute_fixed_notional_qty(last_close, cfg.FIXED_NOTIONAL_USDT, spec)
        if qty <= 0:
            return {"status": "qty_zero"}

        if not self.api.is_air:
            await self.api.set_leverage(cfg.LEVERAGE)
            ok, ord_msg = await self.api.place_market_entry(side, qty)
            if not ok:
                self.notifier.send(f"⚠️ エントリー発注失敗 ({side}): {ord_msg}", force_send=True)
                return {"status": "order_failed", "error": ord_msg}
            await asyncio.sleep(1.0)
            pos_after = await self.api.get_position()
            fill_px = float(pos_after["avg_price"]) if pos_after else last_close
            actual_qty = float(pos_after["qty"]) if pos_after else qty
            sl_oid = await self.api.place_stop_market(side, actual_qty, float(sig["init_sl"]))
        else:
            fill_px = last_close
            actual_qty = qty
            sl_oid = "AIR_STOP"

        self.state["position"] = {
            "side": side,
            "qty": actual_qty,
            "entry_price": fill_px,
            "sl_price": float(sig["init_sl"]),
            "stop_order_id": sl_oid,
            "opened_at_jst": now_jst.strftime("%Y-%m-%d %H:%M:%S"),
        }
        self.save_state()
        self.notifier.send(
            f"🚀 **新規{ 'ロング' if side == 'long' else 'ショート' }約定** `{cfg.SYMBOL}`\n"
            f"- 約定価格: `${fill_px:.2f}` | 数量: `{actual_qty}` (固定枠 `${cfg.FIXED_NOTIONAL_USDT:.1f} USDT` / {cfg.LEVERAGE}x)\n"
            f"- 初期SL (`STOP_MARKET`): `${float(sig['init_sl']):.2f}` | {sig['reason']}",
            force_send=True,
        )
        return {"status": "entered", "side": side, "price": fill_px, "qty": actual_qty}

    async def get_other_bot_used_slots(self, now_ts: Optional[float] = None) -> int:
        """口座合算枠共有のため、他ボット(1号機)の使用枠数（保有＋待機指値）を読み取り専用で返す。"""
        now_val = time.time() if now_ts is None else float(now_ts)
        hb_active = 0
        hb_pending = 0
        hb = _load_json(self.parent_heartbeat_file, None)
        if isinstance(hb, dict):
            hb_ts = float(hb.get("timestamp", 0.0) or 0.0)
            if hb_ts > 0 and (now_val - hb_ts) <= cfg.PARENT_HEARTBEAT_STALE_SEC:
                hb_active = max(0, int(hb.get("active_positions_count", 0) or 0))
                hb_pending = max(0, int(hb.get("pending_entry_count", 0) or 0))

        api_other: Optional[int] = None
        if not self.api.is_air:
            counter_fn = getattr(self.api, "count_other_account_positions", None)
            if callable(counter_fn):
                try:
                    api_other = await counter_fn()
                except Exception:
                    api_other = None

        other_active = max(api_other, hb_active) if api_other is not None else hb_active
        return other_active + hb_pending

    def write_heartbeat(self, now_jst: datetime, ws_connected: bool) -> None:
        _save_json(
            self.heartbeat_file,
            {
                "timestamp": time.time(),
                "datetime_jst": now_jst.strftime("%Y-%m-%d %H:%M:%S"),
                "symbol": cfg.SYMBOL,
                "mode": "AIR" if self.api.is_air else self.api.mode.upper(),
                "ws_connected": bool(ws_connected),
                "has_position": self.state.get("position") is not None,
                "standby": bool(self.opt_params.get("standby", False)),
                "orderflow_rows": self.orderflow_store.count_rows(),
            },
        )


async def main() -> None:
    cfg.DATA_DIR.mkdir(parents=True, exist_ok=True)
    sys.stdout = TeeLogger(cfg.DATA_DIR / "bot_output.log", sys.stdout)
    sys.stderr = sys.stdout

    bot = BingXGoldBot()
    bot.sync_orderflow_backfill()
    mode_lbl = "AIR Simulation" if bot.api.is_air else ("LIVE" if bot.api.mode == "live" else "VST Demo Real API")
    bot.notifier.send(
        f"=====================================\n"
        f"  bingx_gold_1h START ({mode_lbl})\n"
        f"  Symbol: {cfg.SYMBOL} | Frame: ${cfg.FIXED_NOTIONAL_USDT:.1f} USDT ({cfg.LEVERAGE}x)\n"
        f"  Orderflow Guard: dir_dr >= {cfg.MIN_DIR_DELTA_RATIO:+.2f} (Opt+Live SSoT)\n"
        f"=====================================",
        force_send="--optimize-only" not in sys.argv,
    )

    if "--optimize-only" in sys.argv:
        spec = bot.api.fetch_contract_spec()
        _, _, spread = bot.api.fetch_book_ticker()
        df_1h = bot.api.fetch_closed_1h_klines(limit=cfg.CANDLE_FETCH_LIMIT)
        if df_1h.empty:
            raise RuntimeError("Failed to fetch closed 1h klines for gold optimization")
        bot.run_optimization_now(df_1h, spread, spec, datetime.now(JST))
        return

    if "--loop" not in sys.argv:
        res = await bot.process_hourly_cycle(force="--force" in sys.argv)
        bot.write_heartbeat(datetime.now(JST), ws_connected=False)
        print(f"[Once Complete] {res}")
        return

    ws = BingXGoldWS(orderflow_store=bot.orderflow_store)
    bot.set_ws_client(ws)
    await ws.start()
    try:
        # 起動直後に初回サイクルを1回評価
        await bot.process_hourly_cycle(force=False)
        last_hb = 0.0
        while True:
            now_jst = datetime.now(JST)
            if now_jst.minute == 0 and now_jst.second >= cfg.EVAL_DELAY_SEC:
                try:
                    await bot.process_hourly_cycle(now_jst=now_jst)
                except Exception as exc:
                    bot.notifier.send(f"⚠️ 毎時判定サイクル例外: {exc}", force_send=True)
            elif now_jst.minute >= 1 and now_jst.minute <= 5:
                # 00分05秒を跨いだ起動・回復時も未評価ならキャッチアップ
                try:
                    await bot.process_hourly_cycle(now_jst=now_jst)
                except Exception as exc:
                    print(f"[Catchup Error] {exc}")

            if time.time() - last_hb >= cfg.HEARTBEAT_INTERVAL_SEC:
                bot.write_heartbeat(now_jst, ws_connected=ws.connected)
                last_hb = time.time()
            await asyncio.sleep(cfg.LOOP_SLEEP_SEC)
    finally:
        await ws.stop()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Stopped by user.")
