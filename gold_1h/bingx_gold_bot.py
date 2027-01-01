# -*- coding: utf-8 -*-
"""Main runtime loop for bingx_gold_1h (Bot #2: 15m Tokyo ORB Retest Maker x Fixed TP 2.0R)."""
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

import gold_config as cfg
from bingx_gold_api import BingXGoldAPI, compute_fixed_notional_qty, resolve_data_only_mode
from bingx_gold_ws import BingXGoldWS
from discord_notifier import GoldDiscordNotifier
from gold_market_store import GoldMarketStore
from gold_ml_sizer import compute_ml_sized_notional
from gold_orderflow_store import GoldOrderflowStore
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
        sp500_state_file: Path = cfg.SP500_BOT_STATE_FILE,
        ls_state_file: Path = cfg.LS_BOT_STATE_FILE,
        data_only: Optional[bool] = None,
        market_store: Optional[GoldMarketStore] = None,
        orderflow_store: Optional[GoldOrderflowStore] = None,
    ) -> None:
        self.data_only: bool = resolve_data_only_mode() if data_only is None else bool(data_only)
        self.api = api or BingXGoldAPI(data_only=self.data_only)
        self.notifier = notifier or GoldDiscordNotifier(enabled=("--no-discord" not in sys.argv))
        self.state_file = state_file
        self.history_file = history_file
        self.heartbeat_file = heartbeat_file
        self.parent_heartbeat_file = parent_heartbeat_file
        self.sp500_state_file = sp500_state_file
        self.ls_state_file = ls_state_file
        self.market_store: Optional[GoldMarketStore] = (
            market_store if market_store is not None else (GoldMarketStore(cfg.MARKET_DATA_DB_PATH) if self.data_only else None)
        )
        self.orderflow_store: Optional[GoldOrderflowStore] = (
            orderflow_store if orderflow_store is not None else (GoldOrderflowStore(cfg.ORDERFLOW_DB_PATH) if self.data_only else None)
        )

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
        self.latest_market_stats: Dict[str, Any] = {}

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
        risk_val = float(stored_pos.get("risk", 0.0) or 0.0)
        risk_pct = round(risk_val / entry_px, 6) if (entry_px > 0 and risk_val > 0) else None
        ml_info = stored_pos.get("ml_sizing") if isinstance(stored_pos.get("ml_sizing"), dict) else {}
        self._record_trade({
            "closed_at_jst": now_jst.strftime("%Y-%m-%d %H:%M:%S"),
            "closed_ts_ms": int(now_jst.timestamp() * 1000),
            "placed_bar_ms": int(stored_pos.get("placed_bar_ms", stored_pos.get("entry_bar_ms", 0)) or 0),
            "side": side,
            "qty": qty,
            "entry_price": entry_px,
            "exit_price": exit_px,
            "risk": round(risk_val, 4) if risk_val > 0 else None,
            "risk_pct": risk_pct,
            "target_notional_usdt": stored_pos.get("target_notional_usdt"),
            "ml_final_mult": ml_info.get("final_mult"),
            "ml_features": ml_info.get("features"),
            "win": 1 if est_pnl > 0.0 else 0,
            "est_net_pnl_usdt": round(est_pnl, 4),
            "exit_type": exit_type,
            "reason": reason,
        })
        lot_tag = f" | ロット `{ml_info.get('final_mult', 1.0):.2f}x`" if ml_info else ""
        self.notifier.send(
            f"{icon} **{reason}** `{side.upper()}`\n"
            f"- 建値 `${entry_px:.2f}` ➔ 推定決済 `${exit_px:.2f}` | 推定Net `${est_pnl:+.2f} USDT`{lot_tag}",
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
        ml_info = pending.get("ml_sizing") if isinstance(pending.get("ml_sizing"), dict) else None
        target_notional = float(pending.get("target_notional_usdt") or cfg.FIXED_NOTIONAL_USDT)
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
            "placed_bar_ms": int(pending.get("placed_bar_ms", cur_bar_ms) or cur_bar_ms),
            "trading_day_id": int(pending.get("trading_day_id", 0)),
            "target_notional_usdt": round(target_notional, 2),
            "ml_sizing": ml_info,
        }
        self.state["pending_order"] = None
        if int(pending.get("trading_day_id", 0)) > 0:
            self.state["last_traded_day_id"] = int(pending["trading_day_id"])
        self.save_state()

        ml_line = ""
        if isinstance(ml_info, dict) and ml_info.get("applied"):
            ml_line = (
                f"\n- 🧠 MLロット: `p={ml_info['pred_prob']*100:.1f}%` (順位 `{ml_info['rank_pct']*100:.0f}%`) | "
                f"ML `{ml_info['ml_mult']:.2f}x` × RP `{ml_info['rp_mult']:.2f}x` = **`{ml_info['final_mult']:.2f}x`** (`${target_notional:.2f}`)"
            )
        self.notifier.send(
            f"🚀 **リテスト Maker {'ロング' if side == 'long' else 'ショート'}約定** `{cfg.SYMBOL}`\n"
            f"- 約定平均価格: `${fill_px:.2f}` | 数量: `{actual_qty}` (想定枠 `${target_notional:.2f} USDT` / {cfg.LEVERAGE}x)\n"
            f"- 固定 SL (`STOP_MARKET`): `${lvls['sl_price']:.2f}` (-1.0R = `${lvls['risk']:.2f}`)\n"
            f"- 固定 TP (`TAKE_PROFIT_MARKET`): `${lvls['tp_price']:.2f}` (+{cfg.TP_R_MULT:.1f}R){ml_line}",
            force_send=True,
        )
        return {"status": "entered", "side": side, "price": fill_px, "qty": actual_qty}

    async def poll_live_status(self, now_jst: Optional[datetime] = None) -> Dict[str, Any]:
        """中間サイクル (15秒ごと) で待機指値の約定および保有ポジションのSL/TP決済を高速検知する."""
        if self.data_only:
            return {"status": "data_only_skip"}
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

    async def process_data_only_cycle(self, now_jst: Optional[datetime] = None, force: bool = False) -> Dict[str, Any]:
        """発注・口座操作を一切行わず、15m 確定足 OHLCV および板気配/FR/OI スナップショットのみを永続蓄積する."""
        now_jst = now_jst or datetime.now(JST)
        if self.market_store is None:
            self.market_store = GoldMarketStore(cfg.MARKET_DATA_DB_PATH)

        bar_ms_unit = 900_000
        now_ms = int(now_jst.timestamp() * 1000)
        expected_closed_open_ms = ((now_ms // bar_ms_unit) - 1) * bar_ms_unit
        stats = self.market_store.get_stats(cfg.SYMBOL)
        last_stored_ms = int(stats.get("latest_bar_ms", 0) or 0)
        stored_rows = int(stats.get("candles_15m_rows", 0) or 0)

        if (not force) and stored_rows >= 200 and last_stored_ms >= expected_closed_open_ms:
            self.latest_market_stats = stats
            return {
                "status": "already_collected",
                "bar_ms": last_stored_ms,
                "candles_15m_rows": stored_rows,
            }

        inc_bars = max(16, int(getattr(cfg, "DATA_ONLY_INCREMENTAL_BARS", 64)))
        gap_bars = ((expected_closed_open_ms - last_stored_ms) // bar_ms_unit) if last_stored_ms > 0 else cfg.CANDLE_FETCH_BARS_15M
        need_backfill = (stored_rows < 200) or (gap_bars > (inc_bars - 4))
        fetch_bars = cfg.CANDLE_FETCH_BARS_15M if need_backfill else inc_bars

        df_new = await asyncio.to_thread(self.api.fetch_closed_15m_klines, fetch_bars)
        if df_new is None or df_new.empty:
            self.latest_market_stats = stats
            return {"status": "no_data", "bars": 0}

        saved_bars = self.market_store.upsert_candles_15m(cfg.SYMBOL, df_new)

        snap_saved = False
        snap_fn = getattr(self.api, "fetch_market_snapshot", None)
        if callable(snap_fn):
            try:
                snap = await asyncio.to_thread(snap_fn)
                if isinstance(snap, dict) and any(v is not None for v in snap.values()):
                    snap_saved = self.market_store.insert_snapshot(cfg.SYMBOL, snap, ts_utc=int(now_jst.timestamp()))
            except Exception as exc:
                print(f"[Gold DataOnly Snapshot Warning] {exc}")

        df_recent = self.market_store.load_recent_candles_15m(cfg.SYMBOL, limit=cfg.CANDLE_FETCH_BARS_15M)
        if len(df_recent) >= 200:
            try:
                self.latest_context = compute_orb15m_context(
                    df_recent,
                    anchor_hour_jst=cfg.TRADING_DAY_ANCHOR_HOUR_JST,
                    tokyo_start_hour_jst=cfg.TOKYO_START_HOUR_JST,
                    tokyo_end_hour_jst=cfg.TOKYO_END_HOUR_JST,
                    ema_fast_days=cfg.EMA_FAST_DAYS,
                    ema_slow_days=cfg.EMA_SLOW_DAYS,
                    daily_atr_period=cfg.DAILY_ATR_PERIOD,
                )
            except Exception as exc:
                print(f"[Gold DataOnly Context Warning] {exc}")
        elif not df_recent.empty:
            self.latest_context = {
                "latest_bar_ms": int(df_recent["time_ms"].iloc[-1]),
                "close": float(df_recent["close"].iloc[-1]),
            }

        new_stats = self.market_store.get_stats(cfg.SYMBOL)
        self.latest_market_stats = new_stats
        latest_bar_ms = int(new_stats.get("latest_bar_ms", 0) or 0)
        if latest_bar_ms > int(self.state.get("last_evaluated_bar_ms", 0) or 0):
            self.state["last_evaluated_bar_ms"] = latest_bar_ms
            self.save_state()

        return {
            "status": "collected",
            "saved_bars": saved_bars,
            "candles_15m_rows": new_stats.get("candles_15m_rows", 0),
            "snapshots_rows": new_stats.get("snapshots_rows", 0),
            "snapshot_saved": snap_saved,
            "latest_bar_ms": latest_bar_ms,
            "backfill": need_backfill,
        }

    def _fetch_15m_candles_for_trade(self, now_jst: datetime) -> Any:
        """Fetch closed 15m candles, using SQLite WAL incremental cache when market_store is attached."""
        if self.market_store is None:
            return self.api.fetch_closed_15m_klines(bars=cfg.CANDLE_FETCH_BARS_15M)

        bar_ms_unit = 900_000
        now_ms = int(now_jst.timestamp() * 1000)
        expected_closed_open_ms = ((now_ms // bar_ms_unit) - 1) * bar_ms_unit
        stats = self.market_store.get_stats(cfg.SYMBOL)
        last_stored_ms = int(stats.get("latest_bar_ms", 0) or 0)
        stored_rows = int(stats.get("candles_15m_rows", 0) or 0)

        inc_bars = max(16, int(getattr(cfg, "DATA_ONLY_INCREMENTAL_BARS", 64)))
        gap_bars = ((expected_closed_open_ms - last_stored_ms) // bar_ms_unit) if last_stored_ms > 0 else cfg.CANDLE_FETCH_BARS_15M
        need_backfill = (stored_rows < 200) or (gap_bars > (inc_bars - 4))
        fetch_bars = cfg.CANDLE_FETCH_BARS_15M if need_backfill else inc_bars

        df_new = self.api.fetch_closed_15m_klines(bars=fetch_bars)
        if df_new is None or df_new.empty:
            return df_new
        self.market_store.upsert_candles_15m(cfg.SYMBOL, df_new)

        snap_fn = getattr(self.api, "fetch_market_snapshot", None)
        if callable(snap_fn):
            try:
                snap = snap_fn()
                if isinstance(snap, dict) and any(v is not None for v in snap.values()):
                    self.market_store.insert_snapshot(cfg.SYMBOL, snap, ts_utc=int(now_jst.timestamp()))
            except Exception as exc:
                print(f"[Gold Snapshot Warning] {exc}")

        self.latest_market_stats = self.market_store.get_stats(cfg.SYMBOL)
        return self.market_store.load_recent_candles_15m(cfg.SYMBOL, limit=cfg.CANDLE_FETCH_BARS_15M)

    async def process_15m_cycle(self, now_jst: Optional[datetime] = None, force: bool = False) -> Dict[str, Any]:
        """毎 15 分確定足における案3（東京ORB リテスト Maker × 固定 TP 2.0R）の単一評価サイクル."""
        if self.data_only:
            return await self.process_data_only_cycle(now_jst=now_jst, force=force)
        now_jst = now_jst or datetime.now(JST)

        # 当該15m確定足を既に評価済みなら REST klines/snapshot 再取得を抑止（保有/待機中は軽量ライブ監視へ委譲）
        bar_ms_unit = 900_000
        expected_closed_open_ms = ((int(now_jst.timestamp() * 1000) // bar_ms_unit) - 1) * bar_ms_unit
        already_eval_bar = (
            (not force)
            and bool(self.latest_context)
            and int(self.state.get("last_evaluated_bar_ms", 0) or 0) >= expected_closed_open_ms
        )
        if already_eval_bar:
            if (self.state.get("position") is None and self.state.get("pending_order") is None) or self.api.is_air:
                return {"status": "already_evaluated", "bar_ms": int(self.state["last_evaluated_bar_ms"])}
            return await self.poll_live_status(now_jst=now_jst)

        spec = await asyncio.to_thread(self.api.fetch_contract_spec)
        bid, ask, _ = await asyncio.to_thread(self.api.fetch_book_ticker)
        df_15m = await asyncio.to_thread(self._fetch_15m_candles_for_trade, now_jst)
        if df_15m is None or df_15m.empty or len(df_15m) < 200:
            # klines一時欠損時でも保有/待機指値のライブ約定・SL/TP監視を絶対に止めない
            if (not self.api.is_air) and (
                self.state.get("position") is not None or self.state.get("pending_order") is not None
            ):
                try:
                    poll_res = await self.poll_live_status(now_jst=now_jst)
                    if poll_res.get("status") in ("entered", "exchange_closed"):
                        return poll_res
                except Exception as exc:
                    print(f"[Gold Fallback Poll Warning] {exc}")
            return {"status": "no_data", "bars": 0 if df_15m is None else len(df_15m)}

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
                        "placed_bar_ms": int(pending.get("placed_bar_ms", fill_ev["fill_bar_ms"]) or fill_ev["fill_bar_ms"]),
                        "trading_day_id": int(pending.get("trading_day_id", 0)),
                        "target_notional_usdt": pending.get("target_notional_usdt", cfg.FIXED_NOTIONAL_USDT),
                        "ml_sizing": pending.get("ml_sizing"),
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
                        ml_info = stored_pos.get("ml_sizing") if isinstance(stored_pos.get("ml_sizing"), dict) else {}
                        self._record_trade({
                            "closed_at_jst": now_jst.strftime("%Y-%m-%d %H:%M:%S"),
                            "closed_ts_ms": int(now_jst.timestamp() * 1000),
                            "placed_bar_ms": int(stored_pos.get("placed_bar_ms", 0) or 0),
                            "side": stored_pos["side"],
                            "qty": stored_pos["qty"],
                            "entry_price": fill_px,
                            "exit_price": float(stored_pos["sl_price"]),
                            "risk": float(stored_pos.get("risk", 0.0) or 0.0),
                            "risk_pct": round(float(stored_pos.get("risk", 0.0) or 0.0) / max(fill_px, 1e-9), 6),
                            "target_notional_usdt": stored_pos.get("target_notional_usdt"),
                            "ml_final_mult": ml_info.get("final_mult"),
                            "ml_features": ml_info.get("features"),
                            "win": 1 if est_pnl > 0.0 else 0,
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
                    ml_info = stored_pos.get("ml_sizing") if isinstance(stored_pos.get("ml_sizing"), dict) else {}
                    epx_f = float(stored_pos["entry_price"])
                    rk_f = float(stored_pos.get("risk", 0.0) or 0.0)
                    self._record_trade({
                        "closed_at_jst": now_jst.strftime("%Y-%m-%d %H:%M:%S"),
                        "closed_ts_ms": int(now_jst.timestamp() * 1000),
                        "placed_bar_ms": int(stored_pos.get("placed_bar_ms", stored_pos.get("entry_bar_ms", 0)) or 0),
                        "side": stored_pos["side"],
                        "qty": float(stored_pos["qty"]),
                        "entry_price": epx_f,
                        "exit_price": exit_px,
                        "risk": round(rk_f, 4) if rk_f > 0 else None,
                        "risk_pct": round(rk_f / epx_f, 6) if (epx_f > 0 and rk_f > 0) else None,
                        "target_notional_usdt": stored_pos.get("target_notional_usdt"),
                        "ml_final_mult": ml_info.get("final_mult"),
                        "ml_features": ml_info.get("features"),
                        "win": 1 if est_pnl > 0.0 else 0,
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

        # 口座合算最大2枠共有ガード (1号機 + 2号機 + 3号機 合算で MAX_SHARED_ACCOUNT_POSITIONS を超えない / 4号機除外)
        other_slots = await self.get_other_bot_used_slots()
        if other_slots >= cfg.MAX_SHARED_ACCOUNT_POSITIONS:
            self.notifier.send(
                f"⏸️ **口座合算枠上限によりリテスト指値見送り** `{cfg.SYMBOL}` ({str(sig['side']).upper()})\n"
                f"- 他ボット(1・3号機)使用枠: `{other_slots}` / 口座合算上限: `{cfg.MAX_SHARED_ACCOUNT_POSITIONS}`",
                force_send=True,
            )
            return {
                "status": "shared_slot_full",
                "other_slots": other_slots,
                "side": str(sig["side"]),
            }

        side = str(sig["side"])
        limit_px = float(sig["limit_price"])
        ml_sizing = compute_ml_sized_notional(
            df_closed_15m=df_15m,
            sig=sig,
            base_notional_usdt=cfg.FIXED_NOTIONAL_USDT,
            live_history=self.trades_history,
            prior_file=cfg.ML_PRIOR_TRADES_FILE,
            enabled=cfg.ML_SIZING_ENABLED,
        )
        target_notional = float(ml_sizing["target_notional_usdt"])
        qty = compute_fixed_notional_qty(limit_px, target_notional, spec)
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
            "target_notional_usdt": round(target_notional, 2),
            "ml_sizing": ml_sizing,
        }
        self.save_state()
        if ml_sizing.get("applied"):
            sizing_txt = (
                f"ML動的枠 `${target_notional:.2f} USDT` (`{ml_sizing['final_mult']:.2f}x` = "
                f"ML `{ml_sizing['ml_mult']:.2f}x` × RP `{ml_sizing['rp_mult']:.2f}x` | "
                f"p=`{ml_sizing['pred_prob']*100:.1f}%` 順位`{ml_sizing['rank_pct']*100:.0f}%` N={ml_sizing['train_n']})"
            )
        else:
            sizing_txt = f"基準枠 `${target_notional:.2f} USDT` (ML fallback: {ml_sizing.get('fallback_reason')})"
        self.notifier.send(
            f"📌 **リテスト Maker {'ロング' if side == 'long' else 'ショート'}指値配置** `{cfg.SYMBOL}`\n"
            f"- 指値価格: `${actual_limit_px:.2f}` | 数量: `{qty}` ({sizing_txt} / {cfg.LEVERAGE}x)\n"
            f"- 予定 SL: `${lvls['sl_price']:.2f}` (-1.0R) | 予定 TP: `${lvls['tp_price']:.2f}` (+{cfg.TP_R_MULT:.1f}R)\n"
            f"- 待機上限: 最大 {cfg.RETEST_TTL_BARS} 本 (3時間) | {sig['reason']}",
            force_send=True,
        )
        return {
            "status": "limit_placed",
            "side": side,
            "limit_price": actual_limit_px,
            "qty": qty,
            "target_notional_usdt": target_notional,
            "ml_sizing": ml_sizing,
        }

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
        sp500_state = _load_json(self.sp500_state_file, None)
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
                    try:
                        api_other = await counter_fn(ls_state_file=self.ls_state_file)
                    except TypeError:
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
        close_px = ctx.get("close")
        stats = self.latest_market_stats or {}
        if self.data_only and self.market_store is not None and not stats:
            try:
                stats = self.market_store.get_stats(cfg.SYMBOL)
                self.latest_market_stats = stats
            except Exception:
                stats = {}
        of_rows = 0
        if self.orderflow_store is not None:
            try:
                of_rows = int(self.orderflow_store.count_buckets(cfg.SYMBOL))
            except Exception:
                of_rows = 0
        latest_bar_ms = int(stats.get("latest_bar_ms") or ctx.get("latest_bar_ms") or 0)
        latest_bar_jst = (
            datetime.fromtimestamp(latest_bar_ms / 1000.0, tz=JST).strftime("%Y-%m-%d %H:%M")
            if latest_bar_ms > 0
            else None
        )
        mode_str = "DATA_ONLY" if self.data_only else ("AIR" if self.api.is_air else self.api.mode.upper())
        _save_json(
            self.heartbeat_file,
            {
                "timestamp": time.time(),
                "datetime_jst": now_jst.strftime("%Y-%m-%d %H:%M:%S"),
                "strategy": "GOLD_DATA_COLLECTOR" if self.data_only else cfg.STRATEGY_NAME,
                "symbol": cfg.SYMBOL,
                "mode": mode_str,
                "data_only": bool(self.data_only),
                "ws_connected": bool(ws_connected),
                "has_position": False if self.data_only else (self.state.get("position") is not None),
                "has_pending_order": False if self.data_only else (self.state.get("pending_order") is not None),
                "standby": bool(self.data_only),
                "trend_dir": ctx.get("trend_dir", "unknown"),
                "last_close": round(float(close_px), 2) if (close_px is not None and math.isfinite(float(close_px))) else None,
                "tokyo_hi": round(float(tky_hi), 2) if (tky_hi is not None and math.isfinite(float(tky_hi))) else None,
                "tokyo_lo": round(float(tky_lo), 2) if (tky_lo is not None and math.isfinite(float(tky_lo))) else None,
                "atr_1d": round(float(atr_1d), 2) if (atr_1d is not None and math.isfinite(float(atr_1d))) else None,
                "candles_15m_rows": int(stats.get("candles_15m_rows", 0) or 0),
                "snapshots_rows": int(stats.get("snapshots_rows", 0) or 0),
                "orderflow_rows": of_rows,
                "latest_bar_jst": latest_bar_jst,
                "ml_sizing_enabled": bool(cfg.ML_SIZING_ENABLED),
                "ml_sizing_model": cfg.ML_SIZING_MODEL_NAME if cfg.ML_SIZING_ENABLED else None,
            },
        )


async def main() -> None:
    cfg.DATA_DIR.mkdir(parents=True, exist_ok=True)
    sys.stdout = TeeLogger(cfg.DATA_DIR / "bot_output.log", sys.stdout)
    sys.stderr = sys.stdout

    bot = BingXGoldBot(market_store=GoldMarketStore(cfg.MARKET_DATA_DB_PATH))
    ws_client: Optional[BingXGoldWS] = None

    if bot.data_only:
        bot.notifier.send(
            f"=====================================\n"
            f"  bingx_gold_1h START (DATA_ONLY / 発注完全停止)\n"
            f"  Symbol: {cfg.SYMBOL} ({cfg.DISPLAY_SYMBOL})\n"
            f"  Collect: 15m確定足OHLCV + 板気配/FR/OI -> gold_market_data.db\n"
            f"  Stream : BingX WS 1h約定フロー (@trade) -> gold_orderflow.db\n"
            f"=====================================",
            force_send=True,
        )
        if "--loop" not in sys.argv:
            res = await bot.process_data_only_cycle(force="--force" in sys.argv)
            bot.write_heartbeat(datetime.now(JST), ws_connected=False)
            print(f"[DataOnly Once Complete] {res}")
            return

        # リアルタイム 1h 約定フロー WS 起動 & 欠損分バックグラウンド補完
        ws_client = BingXGoldWS(symbol=cfg.SYMBOL, orderflow_store=bot.orderflow_store)
        await ws_client.start()
        bg_tasks: set[asyncio.Task] = set()
        if bot.orderflow_store is not None:
            async def _bg_of_backfill() -> None:
                try:
                    cnt, src = await asyncio.to_thread(
                        bot.orderflow_store.backfill_1h_history,
                        cfg.SYMBOL,
                        cfg.ORDERFLOW_BACKFILL_HOURS,
                    )
                    print(f"[Gold DataOnly OF Backfill] inserted={cnt} source={src}")
                except Exception as exc:
                    print(f"[Gold DataOnly OF Backfill Warning] {exc}")

            bf_task = asyncio.create_task(_bg_of_backfill())
            bg_tasks.add(bf_task)
            bf_task.add_done_callback(bg_tasks.discard)

        init_res = await bot.process_data_only_cycle(force=False)
        print(f"[Init DataOnly 15m Cycle] {init_res}")
        bot.write_heartbeat(datetime.now(JST), ws_connected=bool(ws_client.connected))

        last_hb = time.time()
        try:
            while True:
                now_jst = datetime.now(JST)
                mod15 = now_jst.minute % 15
                if (mod15 == 0 and now_jst.second >= cfg.EVAL_DELAY_SEC) or (1 <= mod15 <= 3):
                    try:
                        res = await bot.process_data_only_cycle(now_jst=now_jst)
                        if res.get("status") not in ("already_collected",):
                            print(f"[{now_jst.strftime('%Y-%m-%d %H:%M:%S')} JST] DataOnly 15m: {res}")
                    except Exception as exc:
                        print(f"[Gold DataOnly Cycle Warning] {exc}")

                if time.time() - last_hb >= cfg.HEARTBEAT_INTERVAL_SEC:
                    bot.write_heartbeat(now_jst, ws_connected=bool(ws_client.connected))
                    last_hb = time.time()
                await asyncio.sleep(cfg.LOOP_SLEEP_SEC)
        finally:
            if ws_client is not None:
                await ws_client.stop()
        return

    if not bot.api.is_air and bot.state.get("position") is None:
        try:
            await bot.api.set_margin_type_crossed()
        except Exception as exc:
            print(f"[Gold Startup MarginType Warning] {exc}")
    mode_lbl = "AIR Simulation" if bot.api.is_air else ("LIVE" if bot.api.mode == "live" else "VST Demo Real API")
    ml_banner = (
        f"  Sizing : ML {cfg.ML_SIZING_MODEL_NAME} (${cfg.FIXED_NOTIONAL_USDT * cfg.ML_FINAL_MULT_MIN:.1f}..${cfg.FIXED_NOTIONAL_USDT * cfg.ML_FINAL_MULT_MAX:.1f} / base ${cfg.FIXED_NOTIONAL_USDT:.1f} x {cfg.LEVERAGE}x)\n"
        if cfg.ML_SIZING_ENABLED
        else f"  Sizing : Fixed ${cfg.FIXED_NOTIONAL_USDT:.1f} USDT ({cfg.LEVERAGE}x)\n"
    )
    bot.notifier.send(
        f"=====================================\n"
        f"  bingx_gold_1h START ({mode_lbl})\n"
        f"  Strategy: {cfg.STRATEGY_NAME}\n"
        f"  Symbol: {cfg.SYMBOL}\n"
        f"{ml_banner}"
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
                if res.get("status") not in ("already_evaluated", "flat_skip", "hold", "pending_waiting", "active_ok"):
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
