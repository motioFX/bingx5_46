# -*- coding: utf-8 -*-
"""Main runtime loop for bingx_gold_1h (Bot #2: 15m Tokyo ORB Retest Maker x Fixed TP 2.0R)."""
from __future__ import annotations

import asyncio
import json
import math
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

import gold_config as cfg
from bingx_gold_api import BingXGoldAPI, compute_fixed_notional_qty
from discord_notifier import GoldDiscordNotifier
from gold_strategy import (
    check_retest_limit_fill,
    compute_orb15m_context,
    compute_orb15m_risk_and_levels,
    ensure_position_tp_price,
    evaluate_orb15m_entry,
    evaluate_orb15m_position_exit,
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
    """Autonomous 15m Tokyo ORB Retest Maker + Fixed TP 2.0R / SL 1.0R controller."""

    def __init__(
        self,
        api: Optional[BingXGoldAPI] = None,
        notifier: Optional[GoldDiscordNotifier] = None,
        state_file: Path = cfg.STATE_FILE,
        history_file: Path = cfg.TRADES_HISTORY_FILE,
        heartbeat_file: Path = cfg.HEARTBEAT_FILE,
        parent_heartbeat_file: Path = cfg.PARENT_BOT_HEARTBEAT_FILE,
    ) -> None:
        self.api = api or BingXGoldAPI()
        self.notifier = notifier or GoldDiscordNotifier(enabled=("--no-discord" not in sys.argv))
        self.state_file = state_file
        self.history_file = history_file
        self.heartbeat_file = heartbeat_file
        self.parent_heartbeat_file = parent_heartbeat_file

        loaded = _load_json(self.state_file, {})
        if not isinstance(loaded, dict):
            loaded = {}
        self.state: Dict[str, Any] = {
            "strategy": cfg.STRATEGY_NAME,
            "position": loaded.get("position"),
            "pending_order": loaded.get("pending_order"),
            "last_evaluated_bar_ms": int(loaded.get("last_evaluated_bar_ms", 0) or 0),
            "last_traded_day_id": int(loaded.get("last_traded_day_id", 0) or 0),
        }
        self.trades_history: List[Dict[str, Any]] = _load_json(self.history_file, [])
        self.latest_context: Dict[str, Any] = {}

    def save_state(self) -> None:
        self.state["strategy"] = cfg.STRATEGY_NAME
        _save_json(self.state_file, self.state)

    def _record_trade(self, trade: Dict[str, Any]) -> None:
        self.trades_history.append(trade)
        _save_json(self.history_file, self.trades_history)

    def _estimate_net_pnl(
        self,
        side: str,
        qty: float,
        entry_px: float,
        exit_px: float,
        spec: Dict[str, float],
        maker_entry: bool = True,
    ) -> float:
        mult = 1.0 if str(side).lower() == "long" else -1.0
        gross = (exit_px - entry_px) * qty * mult
        in_fee = float(spec.get("maker_fee", cfg.MAKER_FEE_RATE)) if maker_entry else float(spec.get("taker_fee", cfg.TAKER_FEE_RATE))
        out_fee = float(spec.get("taker_fee", cfg.TAKER_FEE_RATE))
        return float(gross - (entry_px * qty * in_fee) - (exit_px * qty * out_fee))

    async def _attach_exchange_protection(
        self,
        side: str,
        qty: float,
        sl_price: float,
        tp_price: float,
        prev_sl_oid: Optional[str] = None,
        prev_tp_oid: Optional[str] = None,
    ) -> Dict[str, Optional[str]]:
        if self.api.is_air:
            return {"stop_order_id": "AIR_STOP", "tp_order_id": "AIR_TP"}
        sl_oid = await self.api.place_stop_market(side, qty, sl_price, prev_order_id=prev_sl_oid)
        tp_oid = await self.api.place_take_profit_market(side, qty, tp_price, prev_order_id=prev_tp_oid)
        return {"stop_order_id": sl_oid, "tp_order_id": tp_oid}

    async def _handle_exchange_closed_position(
        self,
        stored_pos: Dict[str, Any],
        ref_price: float,
        spec: Dict[str, float],
        now_jst: datetime,
    ) -> Dict[str, Any]:
        """取引所側 SL または TP 発動による建玉消滅を検知し、反対側注文を全キャンセルして記録する."""
        await self.api.cancel_all_orders()
        side = str(stored_pos.get("side", "long")).lower()
        entry_px = float(stored_pos.get("entry_price", ref_price))
        qty = float(stored_pos.get("qty", 0.0))
        sl_px = float(stored_pos.get("sl_price", 0.0) or 0.0)
        tp_px = float(stored_pos.get("tp_price", 0.0) or 0.0)

        # 直近価格が TP / SL のどちらに近いかで決済種別を推定
        dist_sl = abs(ref_price - sl_px) if sl_px > 0 else 1e18
        dist_tp = abs(ref_price - tp_px) if tp_px > 0 else 1e18
        if tp_px > 0 and dist_tp <= dist_sl:
            exit_type = "TP"
            exit_px = tp_px
            reason = "取引所TAKE_PROFIT_MARKET発動"
            icon = "🎯"
        else:
            exit_type = "SL"
            exit_px = sl_px if sl_px > 0 else ref_price
            reason = "取引所STOP_MARKET発動"
            icon = "🛑"

        est_pnl = self._estimate_net_pnl(side, qty, entry_px, exit_px, spec, maker_entry=True)
        self._record_trade({
            "closed_at_jst": now_jst.strftime("%Y-%m-%d %H:%M:%S"),
            "side": side,
            "qty": qty,
            "entry_price": entry_px,
            "exit_price": exit_px,
            "est_net_pnl_usdt": round(est_pnl, 4),
            "exit_type": exit_type,
            "reason": reason,
        })
        self.notifier.send(
            f"{icon} **{reason}** `{side.upper()}`\n"
            f"- 建値 `${entry_px:.2f}` ➔ 推定決済 `${exit_px:.2f}` | 推定Net `${est_pnl:+.2f} USDT`",
            force_send=True,
        )
        self.state["position"] = None
        self.save_state()
        return {"status": "exchange_closed", "exit_type": exit_type, "est_net_pnl": est_pnl}

    async def _activate_filled_pending_live(
        self,
        pending: Dict[str, Any],
        live_pos: Dict[str, Any],
        now_jst: datetime,
    ) -> Dict[str, Any]:
        """実APIでリテスト Maker 指値の約定を検知し、即座に SL / TP 保護注文を配置する."""
        side = str(live_pos["side"]).lower()
        fill_px = float(live_pos["avg_price"])
        actual_qty = float(live_pos["qty"])
        atr_1d = float(pending.get("atr_1d", 0.0) or 0.0)
        lvls = compute_orb15m_risk_and_levels(
            side=side,
            entry_px=fill_px,
            atr_1d=atr_1d,
            sl_atr_1d_mult=cfg.SL_ATR_1D_MULT,
            min_risk_pct=cfg.MIN_RISK_PCT,
            tp_r_mult=cfg.TP_R_MULT,
        )
        # 残存する余剰指値を掃除してから SL / TP を配置
        await self.api.cancel_all_orders()
        oids = await self._attach_exchange_protection(side, actual_qty, lvls["sl_price"], lvls["tp_price"])
        cur_bar_ms = int(self.latest_context.get("latest_bar_ms", pending.get("placed_bar_ms", 0)) or 0)
        self.state["position"] = {
            "side": side,
            "qty": actual_qty,
            "entry_price": fill_px,
            "sl_price": round(lvls["sl_price"], 4),
            "tp_price": round(lvls["tp_price"], 4),
            "risk": round(lvls["risk"], 4),
            "stop_order_id": oids["stop_order_id"],
            "tp_order_id": oids["tp_order_id"],
            "opened_at_jst": now_jst.strftime("%Y-%m-%d %H:%M:%S"),
            "entry_bar_ms": cur_bar_ms,
            "trading_day_id": int(pending.get("trading_day_id", 0)),
        }
        self.state["pending_order"] = None
        if int(pending.get("trading_day_id", 0)) > 0:
            self.state["last_traded_day_id"] = int(pending["trading_day_id"])
        self.save_state()

        self.notifier.send(
            f"🚀 **リテスト Maker {'ロング' if side == 'long' else 'ショート'}約定** `{cfg.SYMBOL}`\n"
            f"- 約定平均価格: `${fill_px:.2f}` | 数量: `{actual_qty}` (固定枠 `${cfg.FIXED_NOTIONAL_USDT:.1f} USDT` / {cfg.LEVERAGE}x)\n"
            f"- 固定 SL (`STOP_MARKET`): `${lvls['sl_price']:.2f}` (-1.0R = `${lvls['risk']:.2f}`)\n"
            f"- 固定 TP (`TAKE_PROFIT_MARKET`): `${lvls['tp_price']:.2f}` (+{cfg.TP_R_MULT:.1f}R)",
            force_send=True,
        )
        return {"status": "entered", "side": side, "price": fill_px, "qty": actual_qty}

    async def poll_live_status(self, now_jst: Optional[datetime] = None) -> Dict[str, Any]:
        """中間サイクル (15秒ごと) で待機指値の約定および保有ポジションのSL/TP決済を高速検知する."""
        if self.api.is_air:
            return {"status": "air_skip"}
        if self.state.get("position") is None and self.state.get("pending_order") is None:
            return {"status": "idle"}

        now_jst = now_jst or datetime.now(JST)
        spec = self.api.fetch_contract_spec()
        live_pos = await self.api.get_position()

        # 待機指値 -> 約定検知
        pending = self.state.get("pending_order")
        if pending is not None and live_pos is not None:
            return await self._activate_filled_pending_live(pending, live_pos, now_jst)

        # 保有ポジション -> 取引所側決済検知
        stored_pos = self.state.get("position")
        if stored_pos is not None and live_pos is None:
            bid, ask, _ = self.api.fetch_book_ticker()
            ref_px = float(bid or ask or stored_pos.get("entry_price", 0.0))
            return await self._handle_exchange_closed_position(stored_pos, ref_px, spec, now_jst)

        return {"status": "active_ok"}

    async def process_15m_cycle(self, now_jst: Optional[datetime] = None, force: bool = False) -> Dict[str, Any]:
        """毎 15 分確定足における案3（東京ORB リテスト Maker × 固定 TP 2.0R）の単一評価サイクル."""
        now_jst = now_jst or datetime.now(JST)
        spec = self.api.fetch_contract_spec()
        bid, ask, _ = self.api.fetch_book_ticker()
        df_15m = self.api.fetch_closed_15m_klines(bars=cfg.CANDLE_FETCH_BARS_15M)
        if df_15m.empty or len(df_15m) < 200:
            return {"status": "no_data", "bars": len(df_15m)}

        ctx = compute_orb15m_context(
            df_15m,
            anchor_hour_jst=cfg.TRADING_DAY_ANCHOR_HOUR_JST,
            tokyo_start_hour_jst=cfg.TOKYO_START_HOUR_JST,
            tokyo_end_hour_jst=cfg.TOKYO_END_HOUR_JST,
            ema_fast_days=cfg.EMA_FAST_DAYS,
            ema_slow_days=cfg.EMA_SLOW_DAYS,
            daily_atr_period=cfg.DAILY_ATR_PERIOD,
        )
        self.latest_context = ctx
        latest_bar_ms = int(ctx["latest_bar_ms"])
        last_close = float(ctx["close"])
        cur_day_id = int(ctx["trading_day_id"])

        # 1) 実ポジション同期（非 AIR）
        live_pos = None if self.api.is_air else await self.api.get_position()
        stored_pos = self.state.get("position")
        pending = self.state.get("pending_order")

        # 1a) 待機指値の約定 / TTL・日替わり失効チェック
        if pending is not None and stored_pos is None:
            if not self.api.is_air:
                if live_pos is not None:
                    res = await self._activate_filled_pending_live(pending, live_pos, now_jst)
                    self.state["last_evaluated_bar_ms"] = latest_bar_ms
                    self.save_state()
                    return res
                # 未約定: TTL または営業日切替でキャンセル
                orig_day = int(pending.get("trading_day_id", 0))
                expire_ms = int(pending.get("expire_bar_ms", 0))
                if (orig_day > 0 and cur_day_id != orig_day) or (expire_ms > 0 and latest_bar_ms >= expire_ms):
                    await self.api.cancel_order_by_id(pending.get("order_id"))
                    reason = "営業日切替キャンセル" if (orig_day > 0 and cur_day_id != orig_day) else "リテスト待機TTL満了 (12本/3h)"
                    self.notifier.send(
                        f"🧹 **リテスト待機指値キャンセル** `{str(pending.get('side', '')).upper()}` "
                        f"(`@${float(pending.get('limit_price', 0.0)):.2f}` / {reason})",
                        force_send=True,
                    )
                    self.state["pending_order"] = None
                    pending = None
                    self.save_state()
                else:
                    self.state["last_evaluated_bar_ms"] = latest_bar_ms
                    self.save_state()
                    return {"status": "pending_waiting", "limit_price": pending.get("limit_price")}
            else:
                fill_ev = check_retest_limit_fill(
                    pending,
                    df_15m,
                    strict_penetration=cfg.RETEST_STRICT_PENETRATION,
                    anchor_hour_jst=cfg.TRADING_DAY_ANCHOR_HOUR_JST,
                )
                if fill_ev["status"] == "filled":
                    fill_px = float(fill_ev["fill_price"])
                    self.state["position"] = {
                        "side": str(pending["side"]).lower(),
                        "qty": float(pending["qty"]),
                        "entry_price": fill_px,
                        "sl_price": float(pending["sl_price"]),
                        "tp_price": float(pending["tp_price"]),
                        "risk": float(pending["risk"]),
                        "stop_order_id": "AIR_STOP",
                        "tp_order_id": "AIR_TP",
                        "opened_at_jst": now_jst.strftime("%Y-%m-%d %H:%M:%S"),
                        "entry_bar_ms": int(fill_ev["fill_bar_ms"]),
                        "trading_day_id": int(pending.get("trading_day_id", 0)),
                    }
                    stored_pos = self.state["position"]
                    self.state["pending_order"] = None
                    pending = None
                    if int(stored_pos.get("trading_day_id", 0)) > 0:
                        self.state["last_traded_day_id"] = int(stored_pos["trading_day_id"])
                    self.save_state()
                    if fill_ev.get("same_bar_sl_hit"):
                        est_pnl = self._estimate_net_pnl(
                            stored_pos["side"], stored_pos["qty"], fill_px, float(stored_pos["sl_price"]), spec, maker_entry=True
                        )
                        self._record_trade({
                            "closed_at_jst": now_jst.strftime("%Y-%m-%d %H:%M:%S"),
                            "side": stored_pos["side"],
                            "qty": stored_pos["qty"],
                            "entry_price": fill_px,
                            "exit_price": float(stored_pos["sl_price"]),
                            "est_net_pnl_usdt": round(est_pnl, 4),
                            "exit_type": "SL",
                            "reason": "AIR同足SL保守決済",
                        })
                        self.state["position"] = None
                        self.state["last_evaluated_bar_ms"] = latest_bar_ms
                        self.save_state()
                        return {"status": "exited", "exit_type": "SL"}
                elif fill_ev["status"] == "expired":
                    self.state["pending_order"] = None
                    pending = None
                    self.save_state()
                else:
                    self.state["last_evaluated_bar_ms"] = latest_bar_ms
                    self.save_state()
                    return {"status": "pending_waiting", "limit_price": pending.get("limit_price")}

        # 1b) 保有ポジション同期（取引所側決済検知 / 再起動引き継ぎ）
        if (not self.api.is_air) and stored_pos is not None and live_pos is None:
            ref_px = float(bid or ask or last_close)
            res = await self._handle_exchange_closed_position(stored_pos, ref_px, spec, now_jst)
            self.state["last_evaluated_bar_ms"] = latest_bar_ms
            self.save_state()
            return res

        if (not self.api.is_air) and live_pos is not None and stored_pos is None:
            atr_1d = float(ctx.get("atr_1d", 0.0) or 0.0)
            lvls = compute_orb15m_risk_and_levels(
                side=live_pos["side"],
                entry_px=float(live_pos["avg_price"]),
                atr_1d=atr_1d,
                sl_atr_1d_mult=cfg.SL_ATR_1D_MULT,
                min_risk_pct=cfg.MIN_RISK_PCT,
                tp_r_mult=cfg.TP_R_MULT,
            )
            oids = await self._attach_exchange_protection(live_pos["side"], float(live_pos["qty"]), lvls["sl_price"], lvls["tp_price"])
            stored_pos = {
                "side": live_pos["side"],
                "qty": float(live_pos["qty"]),
                "entry_price": float(live_pos["avg_price"]),
                "sl_price": round(lvls["sl_price"], 4),
                "tp_price": round(lvls["tp_price"], 4),
                "risk": round(lvls["risk"], 4),
                "stop_order_id": oids["stop_order_id"],
                "tp_order_id": oids["tp_order_id"],
                "opened_at_jst": now_jst.strftime("%Y-%m-%d %H:%M:%S"),
                "entry_bar_ms": latest_bar_ms,
                "trading_day_id": cur_day_id,
            }
            self.state["position"] = stored_pos
            self.save_state()

        # 2) 保有中ポジションの保護補完 ＆ ボット側フェイルセーフ SL/TP 決済
        if stored_pos is not None:
            upgraded = ensure_position_tp_price(stored_pos, tp_r_mult=cfg.TP_R_MULT)
            if upgraded.get("tp_price") != stored_pos.get("tp_price"):
                stored_pos = upgraded
                if not self.api.is_air and not stored_pos.get("tp_order_id"):
                    stored_pos["tp_order_id"] = await self.api.place_take_profit_market(
                        stored_pos["side"], float(stored_pos["qty"]), float(stored_pos["tp_price"])
                    )
                self.state["position"] = stored_pos
                self.save_state()

            ev_exit = evaluate_orb15m_position_exit(stored_pos, df_15m, live_bid=bid, live_ask=ask)
            if ev_exit.get("should_exit"):
                ok, close_msg = (True, "AIR_CLOSE") if self.api.is_air else await self.api.close_position_market(
                    stored_pos["side"], float(stored_pos["qty"])
                )
                if ok:
                    exit_px = float(ev_exit["exit_price"])
                    exit_type = str(ev_exit["exit_type"])
                    est_pnl = self._estimate_net_pnl(
                        stored_pos["side"], float(stored_pos["qty"]), float(stored_pos["entry_price"]), exit_px, spec, maker_entry=True
                    )
                    self._record_trade({
                        "closed_at_jst": now_jst.strftime("%Y-%m-%d %H:%M:%S"),
                        "side": stored_pos["side"],
                        "qty": float(stored_pos["qty"]),
                        "entry_price": float(stored_pos["entry_price"]),
                        "exit_price": exit_px,
                        "est_net_pnl_usdt": round(est_pnl, 4),
                        "exit_type": exit_type,
                        "reason": ev_exit["reason"],
                    })
                    icon = "🎯" if exit_type == "TP" else "🛑"
                    self.notifier.send(
                        f"{icon} **固定{exit_type}決済完了** `{stored_pos['side'].upper()}`\n"
                        f"- 建値 `${float(stored_pos['entry_price']):.2f}` ➔ 決済 `${exit_px:.2f}` | 推定Net `${est_pnl:+.2f} USDT`\n"
                        f"- 理由: {ev_exit['reason']} ({close_msg})",
                        force_send=True,
                    )
                    self.state["position"] = None
                    self.state["last_evaluated_bar_ms"] = latest_bar_ms
                    self.save_state()
                    return {"status": "exited", "exit_type": exit_type, "reason": ev_exit["reason"]}

            self.state["last_evaluated_bar_ms"] = latest_bar_ms
            self.save_state()
            return {"status": "hold", "sl": stored_pos.get("sl_price"), "tp": stored_pos.get("tp_price")}

        # 同一確定足の重複評価抑止
        if (not force) and int(self.state.get("last_evaluated_bar_ms", 0)) >= latest_bar_ms:
            return {"status": "already_evaluated", "bar_ms": latest_bar_ms}

        # 3) ノーポジ・待機指値なし -> 15m 東京レンジ ORB エントリー評価
        sig = evaluate_orb15m_entry(
            df_15m,
            last_traded_day_id=int(self.state.get("last_traded_day_id", 0)),
            anchor_hour_jst=cfg.TRADING_DAY_ANCHOR_HOUR_JST,
            tokyo_start_hour_jst=cfg.TOKYO_START_HOUR_JST,
            tokyo_end_hour_jst=cfg.TOKYO_END_HOUR_JST,
            entry_end_hour_jst=cfg.ENTRY_END_HOUR_JST,
            ema_fast_days=cfg.EMA_FAST_DAYS,
            ema_slow_days=cfg.EMA_SLOW_DAYS,
            daily_atr_period=cfg.DAILY_ATR_PERIOD,
            sl_atr_1d_mult=cfg.SL_ATR_1D_MULT,
            min_risk_pct=cfg.MIN_RISK_PCT,
            tp_r_mult=cfg.TP_R_MULT,
            retest_ttl_bars=cfg.RETEST_TTL_BARS,
            min_tokyo_bars=cfg.MIN_TOKYO_RANGE_BARS,
            skip_weekend=cfg.SKIP_WEEKEND,
        )
        self.state["last_evaluated_bar_ms"] = latest_bar_ms
        self.save_state()

        if not sig.get("should_place_limit"):
            return {"status": "flat_skip", "reason": sig.get("reason", "")}

        # 口座合算最大2枠共有ガード (1号機 + 2号機 合算で MAX_SHARED_ACCOUNT_POSITIONS を超えない)
        other_slots = await self.get_other_bot_used_slots()
        if other_slots >= cfg.MAX_SHARED_ACCOUNT_POSITIONS:
            self.notifier.send(
                f"⏸️ **口座合算枠上限によりリテスト指値見送り** `{cfg.SYMBOL}` ({str(sig['side']).upper()})\n"
                f"- 他ボット(1号機)使用枠: `{other_slots}` / 口座合算上限: `{cfg.MAX_SHARED_ACCOUNT_POSITIONS}`",
                force_send=True,
            )
            return {
                "status": "shared_slot_full",
                "other_slots": other_slots,
                "side": str(sig["side"]),
            }

        side = str(sig["side"])
        limit_px = float(sig["limit_price"])
        qty = compute_fixed_notional_qty(limit_px, cfg.FIXED_NOTIONAL_USDT, spec)
        if qty <= 0:
            return {"status": "qty_zero"}

        if not self.api.is_air:
            await self.api.set_leverage(cfg.LEVERAGE)
            ok, ord_id, actual_limit_px = await self.api.place_maker_limit_entry(side, qty, limit_px)
            if not ok:
                self.notifier.send(f"⚠️ リテスト Maker 指値発注失敗 ({side} @`${limit_px:.2f}`): {ord_id}", force_send=True)
                return {"status": "order_failed", "error": ord_id}
        else:
            ord_id = "AIR_LIMIT"
            actual_limit_px = limit_px

        lvls = compute_orb15m_risk_and_levels(
            side=side,
            entry_px=actual_limit_px,
            atr_1d=float(sig["atr_1d"]),
            sl_atr_1d_mult=cfg.SL_ATR_1D_MULT,
            min_risk_pct=cfg.MIN_RISK_PCT,
            tp_r_mult=cfg.TP_R_MULT,
        )
        self.state["pending_order"] = {
            "order_id": ord_id,
            "side": side,
            "qty": qty,
            "limit_price": round(actual_limit_px, 4),
            "sl_price": round(lvls["sl_price"], 4),
            "tp_price": round(lvls["tp_price"], 4),
            "risk": round(lvls["risk"], 4),
            "atr_1d": round(float(sig["atr_1d"]), 4),
            "trading_day_id": int(sig["trading_day_id"]),
            "placed_bar_ms": int(sig["placed_bar_ms"]),
            "expire_bar_ms": int(sig["expire_bar_ms"]),
            "placed_at_jst": now_jst.strftime("%Y-%m-%d %H:%M:%S"),
        }
        self.save_state()
        self.notifier.send(
            f"📌 **リテスト Maker {'ロング' if side == 'long' else 'ショート'}指値配置** `{cfg.SYMBOL}`\n"
            f"- 指値価格: `${actual_limit_px:.2f}` | 数量: `{qty}` (固定枠 `${cfg.FIXED_NOTIONAL_USDT:.1f} USDT` / {cfg.LEVERAGE}x)\n"
            f"- 予定 SL: `${lvls['sl_price']:.2f}` (-1.0R) | 予定 TP: `${lvls['tp_price']:.2f}` (+{cfg.TP_R_MULT:.1f}R)\n"
            f"- 待機上限: 最大 {cfg.RETEST_TTL_BARS} 本 (3時間) | {sig['reason']}",
            force_send=True,
        )
        return {"status": "limit_placed", "side": side, "limit_price": actual_limit_px, "qty": qty}

    # 後方互換エイリアス
    async def process_hourly_cycle(self, now_jst: Optional[datetime] = None, force: bool = False) -> Dict[str, Any]:
        return await self.process_15m_cycle(now_jst=now_jst, force=force)

    async def get_other_bot_used_slots(self, now_ts: Optional[float] = None) -> int:
        """口座合算枠共有のため、他ボット(1号機 + 3号機 sp500_1d)の使用枠数（保有＋待機指値）を読み取り専用で返す."""
        now_val = time.time() if now_ts is None else float(now_ts)
        hb_active = 0
        hb_pending = 0
        hb = _load_json(self.parent_heartbeat_file, None)
        if isinstance(hb, dict):
            hb_ts = float(hb.get("timestamp", 0.0) or 0.0)
            if hb_ts > 0 and (now_val - hb_ts) <= cfg.PARENT_HEARTBEAT_STALE_SEC:
                hb_active = max(0, int(hb.get("active_positions_count", 0) or 0))
                hb_pending = max(0, int(hb.get("pending_entry_count", 0) or 0))

        # 3号機 (sp500_1d) の保有＋待機指値枠を参照
        sp500_active = 0
        sp500_pending = 0
        sp500_state = _load_json(cfg.BASE_DIR.parent / "sp500_1d" / "Data" / "state_sp500.json", None)
        if isinstance(sp500_state, dict):
            if isinstance(sp500_state.get("position"), dict) and sp500_state.get("position"):
                sp500_active = 1
            elif isinstance(sp500_state.get("pending_order"), dict) and sp500_state.get("pending_order"):
                sp500_pending = 1

        api_other: Optional[int] = None
        if not self.api.is_air:
            counter_fn = getattr(self.api, "count_other_account_positions", None)
            if callable(counter_fn):
                try:
                    api_other = await counter_fn()
                except Exception:
                    api_other = None

        file_active = hb_active + sp500_active
        other_active = max(api_other, file_active) if api_other is not None else file_active
        return other_active + hb_pending + sp500_pending

    def write_heartbeat(self, now_jst: datetime, ws_connected: bool = True) -> None:
        ctx = self.latest_context or {}
        tky_hi = ctx.get("tokyo_hi")
        tky_lo = ctx.get("tokyo_lo")
        atr_1d = ctx.get("atr_1d")
        _save_json(
            self.heartbeat_file,
            {
                "timestamp": time.time(),
                "datetime_jst": now_jst.strftime("%Y-%m-%d %H:%M:%S"),
                "strategy": cfg.STRATEGY_NAME,
                "symbol": cfg.SYMBOL,
                "mode": "AIR" if self.api.is_air else self.api.mode.upper(),
                "ws_connected": bool(ws_connected),
                "has_position": self.state.get("position") is not None,
                "has_pending_order": self.state.get("pending_order") is not None,
                "standby": False,
                "trend_dir": ctx.get("trend_dir", "unknown"),
                "tokyo_hi": round(float(tky_hi), 2) if (tky_hi is not None and math.isfinite(float(tky_hi))) else None,
                "tokyo_lo": round(float(tky_lo), 2) if (tky_lo is not None and math.isfinite(float(tky_lo))) else None,
                "atr_1d": round(float(atr_1d), 2) if (atr_1d is not None and math.isfinite(float(atr_1d))) else None,
            },
        )


async def main() -> None:
    cfg.DATA_DIR.mkdir(parents=True, exist_ok=True)
    sys.stdout = TeeLogger(cfg.DATA_DIR / "bot_output.log", sys.stdout)
    sys.stderr = sys.stdout

    bot = BingXGoldBot()
    if not bot.api.is_air and bot.state.get("position") is None:
        try:
            await bot.api.set_margin_type_crossed()
        except Exception as exc:
            print(f"[Gold Startup MarginType Warning] {exc}")
    mode_lbl = "AIR Simulation" if bot.api.is_air else ("LIVE" if bot.api.mode == "live" else "VST Demo Real API")
    bot.notifier.send(
        f"=====================================\n"
        f"  bingx_gold_1h START ({mode_lbl})\n"
        f"  Strategy: {cfg.STRATEGY_NAME}\n"
        f"  Symbol: {cfg.SYMBOL} | Frame: ${cfg.FIXED_NOTIONAL_USDT:.1f} USDT ({cfg.LEVERAGE}x)\n"
        f"  Rule: 15m Tokyo ORB (09-15->15-24 JST) Retest Maker (TTL {cfg.RETEST_TTL_BARS}bars)\n"
        f"  Filter: EMA({cfg.EMA_FAST_DAYS}d vs {cfg.EMA_SLOW_DAYS}d) | SL: max(1.0*ATR1d, {cfg.MIN_RISK_PCT*100:.1f}%) | TP: +{cfg.TP_R_MULT:.1f}R\n"
        f"=====================================",
        force_send=True,
    )

    if "--loop" not in sys.argv:
        res = await bot.process_15m_cycle(force="--force" in sys.argv)
        bot.write_heartbeat(datetime.now(JST), ws_connected=True)
        print(f"[Once Complete] {res}")
        return

    # 起動直後に初回サイクルを1回評価
    init_res = await bot.process_15m_cycle(force=False)
    print(f"[Init 15m Cycle] {init_res} | ctx={bot.latest_context.get('trend_dir')} ATR1d={bot.latest_context.get('atr_1d')}")
    bot.write_heartbeat(datetime.now(JST), ws_connected=True)

    last_hb = time.time()
    while True:
        now_jst = datetime.now(JST)
        mod15 = now_jst.minute % 15
        if (mod15 == 0 and now_jst.second >= cfg.EVAL_DELAY_SEC) or (1 <= mod15 <= 3):
            try:
                res = await bot.process_15m_cycle(now_jst=now_jst)
                if res.get("status") not in ("already_evaluated", "flat_skip", "hold", "pending_waiting"):
                    print(f"[{now_jst.strftime('%Y-%m-%d %H:%M:%S')} JST] 15m Cycle: {res}")
            except Exception as exc:
                bot.notifier.send(f"⚠️ 15m判定サイクル例外: {exc}", force_send=True)
        else:
            # 待機指値・保有ポジションがある場合は 15秒ごとに約定・決済を高速検知
            try:
                await bot.poll_live_status(now_jst=now_jst)
            except Exception as exc:
                print(f"[Poll Warning] {exc}")

        if time.time() - last_hb >= cfg.HEARTBEAT_INTERVAL_SEC:
            bot.write_heartbeat(now_jst, ws_connected=True)
            last_hb = time.time()
        await asyncio.sleep(cfg.LOOP_SLEEP_SEC)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Stopped by user.")
