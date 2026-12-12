# -*- coding: utf-8 -*-
"""Main runtime loop for bingx_sp500_1d (Bot #3: S&P 500 Weekday Daily DipBuy EMA100 RSI2<25 ExitEMA5)."""
from __future__ import annotations

import asyncio
import json
import math
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import sp500_config as cfg
from bingx_sp500_api import BingXSP500API, compute_fixed_notional_qty
from discord_notifier import SP500DiscordNotifier
from sp500_strategy import (
    check_air_maker_fill,
    compute_loss_streak,
    compute_sl_levels,
    compute_sp500_dip_context,
    evaluate_entry_signal,
    evaluate_position_exit,
)

JST = timezone(timedelta(hours=9))


class TeeLogger:
    """Dual logger writing cleanly to stdout, Data/bot_output.log, and daily archive."""

    def __init__(self, log_file: Path, orig_stdout: Any, max_bytes: int = 10 * 1024 * 1024) -> None:
        self.log_file = Path(log_file)
        self.daily_dir = self.log_file.parent / "logs"
        self.daily_dir.mkdir(parents=True, exist_ok=True)
        self.terminal = orig_stdout
        self.max_bytes = max_bytes
        # Prevent dual-FD overlapping writes when shell already redirects stdout to log_file
        self._skip_log_file_write = self._stdout_targets_log_file(orig_stdout, self.log_file)

    @staticmethod
    def _stdout_targets_log_file(orig_stdout: Any, log_file: Path) -> bool:
        if orig_stdout is None or not hasattr(orig_stdout, "fileno"):
            return False
        try:
            fd = orig_stdout.fileno()
            if fd < 0 or not log_file.exists():
                return False
            st_out = os.fstat(fd)
            st_log = os.stat(log_file)
            return bool(st_out.st_ino and st_out.st_dev == st_log.st_dev and st_out.st_ino == st_log.st_ino)
        except Exception:
            return False

    def write(self, msg: str) -> None:
        if self.terminal:
            try:
                self.terminal.write(msg)
            except Exception:
                pass
        try:
            if not self._skip_log_file_write:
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


class BingXSP500Bot:
    """Autonomous S&P 500 Weekday Daily DipBuy (EMA100 / RSI2<25 / Exit EMA5) controller."""

    def __init__(
        self,
        api: Optional[BingXSP500API] = None,
        notifier: Optional[SP500DiscordNotifier] = None,
        state_file: Path = cfg.STATE_FILE,
        history_file: Path = cfg.TRADES_HISTORY_FILE,
        heartbeat_file: Path = cfg.HEARTBEAT_FILE,
        parent_heartbeat_file: Path = cfg.PARENT_BOT_HEARTBEAT_FILE,
        gold_state_file: Path = cfg.GOLD_BOT_STATE_FILE,
        ls_state_file: Path = cfg.LS_BOT_STATE_FILE,
    ) -> None:
        self.api = api or BingXSP500API()
        self.notifier = notifier or SP500DiscordNotifier(enabled=("--no-discord" not in sys.argv))
        self.state_file = state_file
        self.history_file = history_file
        self.heartbeat_file = heartbeat_file
        self.parent_heartbeat_file = parent_heartbeat_file
        self.gold_state_file = gold_state_file
        self.ls_state_file = ls_state_file

        loaded = _load_json(self.state_file, {})
        if not isinstance(loaded, dict):
            loaded = {}
        self.state: Dict[str, Any] = {
            "strategy": cfg.STRATEGY_NAME,
            "position": loaded.get("position"),
            "pending_order": loaded.get("pending_order"),
            "last_evaluated_bar_ms": int(loaded.get("last_evaluated_bar_ms", 0) or 0),
            "last_traded_bar_ms": int(loaded.get("last_traded_bar_ms", 0) or 0),
            "last_summary_date_jst": str(loaded.get("last_summary_date_jst", "") or ""),
        }
        self.trades_history: List[Dict[str, Any]] = _load_json(self.history_file, [])
        self.latest_context: Dict[str, Any] = {}

    def save_state(self) -> None:
        self.state["strategy"] = cfg.STRATEGY_NAME
        _save_json(self.state_file, self.state)

    def _record_trade(self, trade: Dict[str, Any]) -> int:
        self.trades_history.append(trade)
        _save_json(self.history_file, self.trades_history)
        return compute_loss_streak(self.trades_history)

    def current_loss_streak(self) -> int:
        return compute_loss_streak(self.trades_history)

    def _estimate_net_pnl(
        self,
        qty: float,
        entry_px: float,
        exit_px: float,
        spec: Dict[str, float],
        maker_entry: bool = True,
    ) -> float:
        gross = (exit_px - entry_px) * qty
        in_fee = float(spec.get("maker_fee", cfg.MAKER_FEE_RATE)) if maker_entry else float(spec.get("taker_fee", cfg.TAKER_FEE_RATE))
        out_fee = float(spec.get("taker_fee", cfg.TAKER_FEE_RATE))
        return float(gross - (entry_px * qty * in_fee) - (exit_px * qty * out_fee))

    async def get_other_bot_used_slots(self, now_ts: Optional[float] = None) -> int:
        """口座合算最大2枠共有のため、他ボット(1号機 + 2号機 gold_1h)の使用枠数を読み取り専用で返す."""
        now_val = time.time() if now_ts is None else float(now_ts)
        hb_active = 0
        hb_pending = 0
        hb = _load_json(self.parent_heartbeat_file, None)
        if isinstance(hb, dict):
            hb_ts = float(hb.get("timestamp", 0.0) or 0.0)
            if hb_ts > 0 and (now_val - hb_ts) <= cfg.PARENT_HEARTBEAT_STALE_SEC:
                hb_active = max(0, int(hb.get("active_positions_count", 0) or 0))
                hb_pending = max(0, int(hb.get("pending_entry_count", 0) or 0))

        gold_active = 0
        gold_pending = 0
        gold_state = _load_json(self.gold_state_file, None)
        if isinstance(gold_state, dict):
            if isinstance(gold_state.get("position"), dict) and gold_state.get("position"):
                gold_active = 1
            elif isinstance(gold_state.get("pending_order"), dict) and gold_state.get("pending_order"):
                gold_pending = 1

        api_other: Optional[int] = None
        if not self.api.is_air:
            counter_fn = getattr(self.api, "count_other_account_positions", None)
            if callable(counter_fn):
                try:
                    try:
                        api_other = await counter_fn(ls_state_file=self.ls_state_file)
                    except TypeError:
                        api_other = await counter_fn()
                except Exception:
                    api_other = None

        file_active = hb_active + gold_active
        other_active = max(api_other, file_active) if api_other is not None else file_active
        return other_active + hb_pending + gold_pending

    async def _activate_filled_pending_live(
        self,
        pending: Dict[str, Any],
        live_pos: Dict[str, Any],
        now_jst: datetime,
    ) -> Dict[str, Any]:
        """実APIで Maker 買い指値の約定を検知し、即座に保護 STOP_MARKET を配置する."""
        fill_px = float(live_pos["avg_price"])
        actual_qty = float(live_pos["qty"])
        atr_1d = float(pending.get("atr_1d", 0.0) or 0.0)
        lvls = compute_sl_levels(
            entry_px=fill_px,
            atr_1d=atr_1d,
            sl_atr_mult=cfg.SL_ATR_MULT,
            min_risk_pct=cfg.MIN_RISK_PCT,
        )
        await self.api.cancel_all_orders()
        sl_oid = await self.api.place_stop_market("long", actual_qty, lvls["sl_price"])
        entry_bar_ms = int(pending.get("bar_ms", self.latest_context.get("latest_bar_ms", 0)) or 0)
        loss_streak = self.current_loss_streak()

        self.state["position"] = {
            "side": "long",
            "qty": actual_qty,
            "entry_price": fill_px,
            "sl_price": round(lvls["sl_price"], 4),
            "risk": round(lvls["risk"], 4),
            "atr_1d": round(atr_1d, 4),
            "stop_order_id": sl_oid,
            "opened_at_jst": now_jst.strftime("%Y-%m-%d %H:%M:%S"),
            "entry_bar_ms": entry_bar_ms,
        }
        self.state["pending_order"] = None
        if entry_bar_ms > 0:
            self.state["last_traded_bar_ms"] = entry_bar_ms
        self.save_state()

        streak_tag = f" | 連敗カウント: `{loss_streak}`" + (" ⚠️連敗後サイン" if loss_streak >= 2 else "")
        self.notifier.send(
            f"🚀 **Maker 押し目ロング約定** `{cfg.SYMBOL}`\n"
            f"- 約定平均価格: `${fill_px:.2f}` | 数量: `{actual_qty}` (固定枠 `${cfg.FIXED_NOTIONAL_USDT:.1f} USDT` / {cfg.LEVERAGE}x)\n"
            f"- 保護 SL (`STOP_MARKET`): `${lvls['sl_price']:.2f}` (-1.5 ATR / 最小0.8%)\n"
            f"- 利確条件: 翌平日確定日足 `Close > EMA(5)`{streak_tag}",
            force_send=True,
        )
        return {"status": "entered", "side": "long", "price": fill_px, "qty": actual_qty}

    async def _handle_exchange_closed_position(
        self,
        stored_pos: Dict[str, Any],
        ref_price: float,
        spec: Dict[str, float],
        now_jst: datetime,
    ) -> Dict[str, Any]:
        """取引所側 STOP_MARKET 発動による建玉消滅を検知して記録・通知する."""
        await self.api.cancel_all_orders()
        entry_px = float(stored_pos.get("entry_price", ref_price))
        qty = float(stored_pos.get("qty", 0.0))
        sl_px = float(stored_pos.get("sl_price", 0.0) or 0.0)
        exit_px = sl_px if sl_px > 0 else ref_price
        est_pnl = self._estimate_net_pnl(qty, entry_px, exit_px, spec, maker_entry=True)
        new_streak = self._record_trade({
            "closed_at_jst": now_jst.strftime("%Y-%m-%d %H:%M:%S"),
            "side": "long",
            "qty": qty,
            "entry_price": entry_px,
            "exit_price": exit_px,
            "est_net_pnl_usdt": round(est_pnl, 4),
            "exit_type": "SL",
            "reason": "取引所STOP_MARKET発動",
        })
        self.notifier.send(
            f"🛑 **取引所STOP_MARKET発動** `LONG` `{cfg.SYMBOL}`\n"
            f"- 建値 `${entry_px:.2f}` ➔ 推定決済 `${exit_px:.2f}` | 推定Net `${est_pnl:+.4f} USDT`\n"
            f"- 現在連敗カウント: `{new_streak}`",
            force_send=True,
        )
        self.state["position"] = None
        self.save_state()
        return {"status": "exchange_closed", "exit_type": "SL", "est_net_pnl": est_pnl, "loss_streak": new_streak}

    async def poll_live_status(self, now_jst: Optional[datetime] = None, now_ts: Optional[float] = None) -> Dict[str, Any]:
        """15秒ポーリング: 待機Maker指値の約定/追随/TTL監視および保有ポジションのSL決済検知."""
        now_jst = now_jst or datetime.now(JST)
        now_val = time.time() if now_ts is None else float(now_ts)
        pending = self.state.get("pending_order")
        stored_pos = self.state.get("position")

        if pending is None and stored_pos is None:
            return {"status": "idle"}

        spec = self.api.fetch_contract_spec()
        bid, ask, _ = self.api.fetch_book_ticker()

        if self.api.is_air:
            if pending is not None and stored_pos is None:
                ev = check_air_maker_fill(pending, bid, ask, now_val, strict_penetration=cfg.AIR_STRICT_PENETRATION)
                if ev["status"] == "filled":
                    fill_px = float(ev["fill_price"])
                    lvls = compute_sl_levels(fill_px, float(pending.get("atr_1d", 0.0)), cfg.SL_ATR_MULT, cfg.MIN_RISK_PCT)
                    bar_ms = int(pending.get("bar_ms", 0))
                    self.state["position"] = {
                        "side": "long",
                        "qty": float(pending["qty"]),
                        "entry_price": fill_px,
                        "sl_price": round(lvls["sl_price"], 4),
                        "risk": round(lvls["risk"], 4),
                        "atr_1d": float(pending.get("atr_1d", 0.0)),
                        "stop_order_id": "AIR_STOP",
                        "opened_at_jst": now_jst.strftime("%Y-%m-%d %H:%M:%S"),
                        "entry_bar_ms": bar_ms,
                    }
                    self.state["pending_order"] = None
                    if bar_ms > 0:
                        self.state["last_traded_bar_ms"] = bar_ms
                    self.save_state()
                    return {"status": "entered", "side": "long", "price": fill_px}
                if ev["status"] == "expired":
                    self.state["pending_order"] = None
                    self.save_state()
                    return {"status": "pending_expired"}
                return {"status": "pending_waiting"}
            return {"status": "air_hold"}

        live_pos = await self.api.get_position()

        # 待機指値 -> 約定検知
        if pending is not None and live_pos is not None:
            return await self._activate_filled_pending_live(pending, live_pos, now_jst)

        # 待機指値 -> TTL / 30分追随リフレッシュ
        if pending is not None and live_pos is None:
            expire_ts = float(pending.get("expire_ts", 0.0) or 0.0)
            if expire_ts > 0 and now_val >= expire_ts:
                await self.api.cancel_order_by_id(pending.get("order_id"))
                self.notifier.send(
                    f"🧹 **Maker待機指値キャンセル (TTL満了)** `{cfg.SYMBOL}` `@${float(pending.get('limit_price', 0.0)):.2f}`",
                    force_send=True,
                )
                self.state["pending_order"] = None
                self.save_state()
                return {"status": "pending_expired"}

            next_ref = float(pending.get("next_refresh_ts", 0.0) or 0.0)
            ref_cnt = int(pending.get("refresh_count", 0) or 0)
            if next_ref > 0 and now_val >= next_ref and ref_cnt < cfg.MAKER_LIMIT_MAX_REFRESH and bid:
                ok, new_oid, new_px = await self.api.place_maker_limit_entry("long", float(pending["qty"]), float(bid))
                if ok:
                    pending["order_id"] = new_oid
                    pending["limit_price"] = round(float(new_px), 4)
                    pending["refresh_count"] = ref_cnt + 1
                    pending["next_refresh_ts"] = now_val + cfg.MAKER_LIMIT_REFRESH_SEC
                    self.state["pending_order"] = pending
                    self.save_state()
                    return {"status": "pending_refreshed", "limit_price": new_px, "refresh_count": ref_cnt + 1}
            return {"status": "pending_waiting", "limit_price": pending.get("limit_price")}

        # 保有ポジション -> 取引所側 SL 発動検知
        if stored_pos is not None and live_pos is None:
            ref_px = float(bid or ask or stored_pos.get("entry_price", 0.0))
            return await self._handle_exchange_closed_position(stored_pos, ref_px, spec, now_jst)

        # 実口座にポジションがあるのに保護 SL が未配置の場合は自動補完
        if stored_pos is not None and live_pos is not None and not stored_pos.get("stop_order_id"):
            sl_oid = await self.api.place_stop_market("long", float(live_pos["qty"]), float(stored_pos["sl_price"]))
            stored_pos["stop_order_id"] = sl_oid
            self.state["position"] = stored_pos
            self.save_state()

        return {"status": "live_hold"}

    @staticmethod
    def _expected_latest_closed_bar_ms(now_jst: datetime, skip_weekend: bool = True) -> int:
        """Compute UTC open_ms of the latest closed daily bar (stepping back over Sat/Sun when skip_weekend=True)."""
        now_utc = now_jst.astimezone(timezone.utc)
        closed_day = datetime(now_utc.year, now_utc.month, now_utc.day, tzinfo=timezone.utc) - timedelta(days=1)
        if skip_weekend:
            while closed_day.weekday() >= 5:
                closed_day -= timedelta(days=1)
        return int(closed_day.timestamp() * 1000)

    async def process_daily_cycle(
        self,
        now_jst: Optional[datetime] = None,
        force: bool = False,
        now_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        """確定平日日足評価サイクル（JST 09:00確定後に1回実行、保有中EMA5決済・新規押し目エントリー）."""
        now_jst = now_jst or datetime.now(JST)
        now_val = time.time() if now_ts is None else float(now_ts)

        # ノーポジ・待機指値なし・コンテキスト構築済みかつ最新確定平日足を既に評価済みなら REST 取得を抑止
        expected_bar_ms = self._expected_latest_closed_bar_ms(now_jst, skip_weekend=cfg.SKIP_WEEKEND_BARS)
        if (
            (not force)
            and self.state.get("position") is None
            and self.state.get("pending_order") is None
            and bool(self.latest_context.get("ready"))
            and int(self.state.get("last_evaluated_bar_ms", 0) or 0) >= expected_bar_ms
        ):
            return {"status": "already_evaluated", "bar_ms": int(self.state["last_evaluated_bar_ms"])}

        spec = await asyncio.to_thread(self.api.fetch_contract_spec)
        bid, ask, _ = await asyncio.to_thread(self.api.fetch_book_ticker)
        df_1d = await asyncio.to_thread(self.api.fetch_closed_1d_klines, cfg.CANDLE_FETCH_DAYS)
        if df_1d is None or df_1d.empty:
            return {"status": "no_data", "bars": 0}

        ctx = compute_sp500_dip_context(
            df_1d,
            trend_ema_period=cfg.TREND_EMA_PERIOD,
            exit_ema_period=cfg.EXIT_EMA_PERIOD,
            rsi_period=cfg.RSI_PERIOD,
            rsi_entry_threshold=cfg.RSI_ENTRY_THRESHOLD,
            atr_period=cfg.ATR_PERIOD,
            skip_weekend=cfg.SKIP_WEEKEND_BARS,
        )
        self.latest_context = ctx
        if not ctx.get("ready"):
            return {"status": "not_ready", "reason": ctx.get("reason", "")}

        latest_bar_ms = int(ctx["latest_bar_ms"])

        # 実API状態同期（約定・SL消滅チェック）
        poll_res = await self.poll_live_status(now_jst=now_jst, now_ts=now_val)
        if poll_res.get("status") in ("entered", "exchange_closed"):
            return poll_res

        # 1) ポジション保有中 -> SL または 平日確定日足 Close > EMA(5) 決済判定
        stored_pos = self.state.get("position")
        if stored_pos is not None:
            ev_exit = evaluate_position_exit(
                stored_pos,
                df_1d,
                live_bid=bid,
                exit_ema_period=cfg.EXIT_EMA_PERIOD,
                skip_weekend=cfg.SKIP_WEEKEND_BARS,
            )
            if ev_exit.get("should_exit"):
                qty = float(stored_pos["qty"])
                entry_px = float(stored_pos["entry_price"])
                exit_px = float(ev_exit["exit_price"])
                exit_type = str(ev_exit.get("exit_type", "EMA5"))

                if not self.api.is_air:
                    ok, msg = await self.api.close_position_market("long", qty)
                    if not ok:
                        self.notifier.send(f"⚠️ 決済発注失敗 ({exit_type}): {msg}", force_send=True)
                        return {"status": "exit_failed", "error": msg}

                est_pnl = self._estimate_net_pnl(qty, entry_px, exit_px, spec, maker_entry=True)
                new_streak = self._record_trade({
                    "closed_at_jst": now_jst.strftime("%Y-%m-%d %H:%M:%S"),
                    "side": "long",
                    "qty": qty,
                    "entry_price": entry_px,
                    "exit_price": exit_px,
                    "est_net_pnl_usdt": round(est_pnl, 4),
                    "exit_type": exit_type,
                    "reason": str(ev_exit.get("reason", "")),
                })
                icon = "🎯" if est_pnl > 0 else "🛑"
                self.notifier.send(
                    f"{icon} **{exit_type} 決済完了** `LONG` `{cfg.SYMBOL}`\n"
                    f"- 建値 `${entry_px:.2f}` ➔ 決済 `${exit_px:.2f}` | 推定Net `${est_pnl:+.4f} USDT`\n"
                    f"- 理由: {ev_exit.get('reason', '')} | 現在連敗カウント: `{new_streak}`",
                    force_send=True,
                )
                self.state["position"] = None
                self.state["last_evaluated_bar_ms"] = latest_bar_ms
                self.save_state()
                return {"status": "exited", "exit_type": exit_type, "est_net_pnl": est_pnl, "loss_streak": new_streak}

            self.state["last_evaluated_bar_ms"] = latest_bar_ms
            self.save_state()
            return {"status": "hold", "sl": stored_pos.get("sl_price"), "ema5": ctx.get("ema5")}

        # 待機指値中は新規エントリー抑止
        if self.state.get("pending_order") is not None:
            return {"status": "pending_waiting", "limit_price": self.state["pending_order"].get("limit_price")}

        # 同一確定平日足の重複評価抑止
        if (not force) and int(self.state.get("last_evaluated_bar_ms", 0)) >= latest_bar_ms:
            return {"status": "already_evaluated", "bar_ms": latest_bar_ms}

        # 2) ノーポジ・待機なし -> 押し目ロング判定
        sig = evaluate_entry_signal(
            df_1d,
            last_traded_bar_ms=int(self.state.get("last_traded_bar_ms", 0)),
            trend_ema_period=cfg.TREND_EMA_PERIOD,
            exit_ema_period=cfg.EXIT_EMA_PERIOD,
            rsi_period=cfg.RSI_PERIOD,
            rsi_entry_threshold=cfg.RSI_ENTRY_THRESHOLD,
            atr_period=cfg.ATR_PERIOD,
            sl_atr_mult=cfg.SL_ATR_MULT,
            min_risk_pct=cfg.MIN_RISK_PCT,
            skip_weekend=cfg.SKIP_WEEKEND_BARS,
        )
        self.state["last_evaluated_bar_ms"] = latest_bar_ms
        self.save_state()

        if not sig.get("should_place_limit"):
            return {"status": "flat_skip", "reason": sig.get("reason", "")}

        # 口座合算最大2枠共有ガード (1号機 + 2号機 + 3号機 先着2枠厳守)
        other_slots = await self.get_other_bot_used_slots(now_ts=now_val)
        if other_slots >= cfg.MAX_SHARED_ACCOUNT_POSITIONS:
            self.notifier.send(
                f"⏸️ **口座合算枠上限により押し目エントリー見送り** `{cfg.SYMBOL}` (LONG)\n"
                f"- 他ボット(1・2号機)使用枠: `{other_slots}` / 口座合算上限: `{cfg.MAX_SHARED_ACCOUNT_POSITIONS}`\n"
                f"- サイン: {sig['reason']}",
                force_send=True,
            )
            return {"status": "shared_slot_full", "other_slots": other_slots}

        limit_px = float(bid or sig["ref_close"])
        qty = compute_fixed_notional_qty(limit_px, cfg.FIXED_NOTIONAL_USDT, spec)
        if qty <= 0:
            return {"status": "qty_zero"}

        if not self.api.is_air:
            await self.api.set_leverage(cfg.LEVERAGE)
            ok, ord_id, actual_px = await self.api.place_maker_limit_entry("long", qty, limit_px)
            if not ok:
                self.notifier.send(f"⚠️ Maker 買い指値発注失敗 (`@${limit_px:.2f}`): {ord_id}", force_send=True)
                return {"status": "order_failed", "error": ord_id}
        else:
            ord_id = "AIR_LIMIT"
            actual_px = limit_px

        lvls = compute_sl_levels(actual_px, float(sig["atr_1d"]), cfg.SL_ATR_MULT, cfg.MIN_RISK_PCT)
        loss_streak = self.current_loss_streak()
        self.state["pending_order"] = {
            "order_id": ord_id,
            "side": "long",
            "qty": qty,
            "limit_price": round(actual_px, 4),
            "sl_price": round(lvls["sl_price"], 4),
            "risk": round(lvls["risk"], 4),
            "atr_1d": round(float(sig["atr_1d"]), 4),
            "bar_ms": int(sig["bar_ms"]),
            "placed_ts": now_val,
            "next_refresh_ts": now_val + cfg.MAKER_LIMIT_REFRESH_SEC,
            "expire_ts": now_val + cfg.MAKER_LIMIT_TTL_SEC,
            "refresh_count": 0,
            "placed_at_jst": now_jst.strftime("%Y-%m-%d %H:%M:%S"),
        }
        self.save_state()

        streak_note = f"現在連敗カウント: `{loss_streak}`" + (" ⚠️連敗後サイン" if loss_streak >= 2 else "")
        self.notifier.send(
            f"📌 **Maker 押し目ロング指値配置** `{cfg.SYMBOL}`\n"
            f"- 指値価格 (`best_bid`): `${actual_px:.2f}` | 数量: `{qty}` (固定枠 `${cfg.FIXED_NOTIONAL_USDT:.1f} USDT` / {cfg.LEVERAGE}x)\n"
            f"- 予定 SL: `${lvls['sl_price']:.2f}` (-1.5 ATR) | 利確: 翌平日足 `Close > EMA5`\n"
            f"- {streak_note} | {sig['reason']}",
            force_send=True,
        )
        return {"status": "limit_placed", "limit_price": actual_px, "qty": qty, "loss_streak": loss_streak}

    def maybe_send_daily_summary(self, now_jst: datetime) -> bool:
        """毎日 JST 09:05 頃に1日1回、S&P 500 の状態サマリーを Discord へ通知する."""
        today_str = now_jst.strftime("%Y-%m-%d")
        if self.state.get("last_summary_date_jst") == today_str:
            return False
        if now_jst.hour != cfg.DAILY_SUMMARY_HOUR_JST or now_jst.minute < cfg.DAILY_SUMMARY_MINUTE_JST:
            return False
        ctx = self.latest_context
        if not ctx or not ctx.get("ready"):
            return False
        pos = self.state.get("position")
        pos_str = f"LONG `${pos['entry_price']:.2f}` (SL `${pos['sl_price']:.2f}`)" if pos else "ノーポジ"
        self.notifier.send(
            f"📊 **日次ステータス ({today_str} JST)** `{cfg.DISPLAY_SYMBOL}`\n"
            f"- 確定終値: `${ctx['close']:.2f}` | EMA100: `${ctx['ema100']:.2f}` ({'上↑' if ctx['above_ema100'] else '下↓'}) | EMA5: `${ctx['ema5']:.2f}`\n"
            f"- RSI(2): `{ctx['rsi2']:.1f}` (閾値 `<{cfg.RSI_ENTRY_THRESHOLD:.0f}`) | ATR14: `${ctx['atr14']:.2f}`\n"
            f"- ポジション: {pos_str} | 連敗カウント: `{self.current_loss_streak()}`",
            force_send=True,
        )
        self.state["last_summary_date_jst"] = today_str
        self.save_state()
        return True

    def write_heartbeat(self, now_jst: datetime) -> None:
        ctx = self.latest_context or {}
        _save_json(
            self.heartbeat_file,
            {
                "timestamp": time.time(),
                "datetime_jst": now_jst.strftime("%Y-%m-%d %H:%M:%S"),
                "strategy": cfg.STRATEGY_NAME,
                "symbol": cfg.SYMBOL,
                "mode": "AIR" if self.api.is_air else self.api.mode.upper(),
                "has_position": self.state.get("position") is not None,
                "has_pending_order": self.state.get("pending_order") is not None,
                "loss_streak": self.current_loss_streak(),
                "latest_bar_date_utc": ctx.get("latest_bar_date_utc"),
                "close": round(float(ctx["close"]), 2) if ctx.get("ready") else None,
                "ema100": round(float(ctx["ema100"]), 2) if ctx.get("ready") else None,
                "ema5": round(float(ctx["ema5"]), 2) if ctx.get("ready") else None,
                "rsi2": round(float(ctx["rsi2"]), 2) if ctx.get("ready") else None,
                "atr14": round(float(ctx["atr14"]), 2) if ctx.get("ready") else None,
            },
        )


async def main() -> None:
    cfg.DATA_DIR.mkdir(parents=True, exist_ok=True)
    sys.stdout = TeeLogger(cfg.DATA_DIR / "bot_output.log", sys.stdout)
    sys.stderr = sys.stdout

    bot = BingXSP500Bot()
    if not bot.api.is_air and bot.state.get("position") is None:
        try:
            await bot.api.set_margin_type_crossed()
        except Exception as exc:
            print(f"[SP500 Startup MarginType Warning] {exc}")
    mode_lbl = "AIR Simulation" if bot.api.is_air else ("LIVE" if bot.api.mode == "live" else "VST Demo Real API")
    once_mode = "--once" in sys.argv

    res0 = await bot.process_daily_cycle(force=True)
    ctx = bot.latest_context or {}
    ctx_line = (
        f"終値 `${ctx['close']:.2f}` | EMA100 `${ctx['ema100']:.2f}` | EMA5 `${ctx['ema5']:.2f}` | RSI(2) `{ctx['rsi2']:.1f}` | ATR14 `${ctx['atr14']:.2f}`"
        if ctx.get("ready")
        else f"指標待機中 ({ctx.get('reason', 'no_data')})"
    )
    bot.notifier.send(
        f"==================================================\n"
        f"  BINGX SP500 BOT #3 START ({mode_lbl})\n"
        f"==================================================\n"
        f"- 銘柄: `{cfg.SYMBOL}` | 戦略: `{cfg.STRATEGY_NAME}` (平日1d足)\n"
        f"- ルール: `Close > EMA100` & `RSI(2) < {cfg.RSI_ENTRY_THRESHOLD:.0f}` ➔ Makerロング | 利確 `Close > EMA5` | SL `1.5×ATR14`\n"
        f"- 固定枠: `${cfg.FIXED_NOTIONAL_USDT:.1f} USDT` ({cfg.LEVERAGE}x) | 口座共有上限: 最大 `{cfg.MAX_SHARED_ACCOUNT_POSITIONS}` 枠 (1・2・3号機先着)\n"
        f"- 最新指標: {ctx_line}\n"
        f"- 初回評価: `{res0.get('status')}` | 連敗カウント: `{bot.current_loss_streak()}`",
        force_send=True,
    )
    bot.write_heartbeat(datetime.now(JST))

    if once_mode:
        print(f"[BingX SP500 Bot #3] --once completed: {res0}")
        return

    last_hb = time.time()
    while True:
        try:
            now_jst = datetime.now(JST)
            await bot.poll_live_status(now_jst=now_jst)
            # 毎時00分または未評価の確定日足があれば評価を実行（軽量1d取得）
            if now_jst.minute == 0 and now_jst.second >= cfg.EVAL_DELAY_SEC:
                await bot.process_daily_cycle(now_jst=now_jst)
            elif (
                bot.latest_context.get("latest_bar_ms", 0) == 0
                or (now_jst.hour == 9 and now_jst.minute in (0, 1, 2))
            ):
                await bot.process_daily_cycle(now_jst=now_jst)

            bot.maybe_send_daily_summary(now_jst)

            if time.time() - last_hb >= cfg.HEARTBEAT_INTERVAL_SEC:
                bot.write_heartbeat(now_jst)
                last_hb = time.time()
        except (Exception, BaseException) as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            print(f"[BingX SP500 Bot #3 Error] {exc}")
        await asyncio.sleep(cfg.LOOP_SLEEP_SEC)


if __name__ == "__main__":
    asyncio.run(main())
