from __future__ import annotations
"""
real_trade_tracker.py
BingX USDT無期限先物 実トレード記録・スライディング10日間パフォーマンス（Clean版 / Detail版 2枚）・
月次確定レポート・足種完全統一エントリー＆エグジットチャート生成モジュール
(PROJECT_RULES.md 準拠)
"""
import json
import os
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Dict, Any, Optional, Tuple
from symbol_universe import is_external_bot_symbol, is_ls_basket_active_symbol, normalize_symbol
import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
import matplotlib.font_manager as _fm

def _configure_japanese_font():
    for _font_name in [
        'Noto Sans CJK JP', 'IPAexGothic', 'IPAGothic',
        'TakaoPGothic', 'TakaoGothic', 'VL PGothic', 'VL Gothic',
        'Hiragino Sans', 'Meiryo', 'Yu Gothic', 'Droid Sans Fallback', 'DejaVu Sans'
    ]:
        if any(f.name == _font_name for f in _fm.fontManager.ttflist):
            plt.rcParams['font.family'] = _font_name
            break
    plt.rcParams['axes.unicode_minus'] = False
    plt.rcParams['text.parse_math'] = False

_configure_japanese_font()

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "Data"
TRADES_FILE = DATA_DIR / "real_trades_history.json"
TRADES_CSV = DATA_DIR / "trades_history.csv"
DAILY_PERF_CSV = DATA_DIR / "daily_performance.csv"
CHART_FILE = DATA_DIR / "real_trading_performance.png"
CHART_FILE_CLEAN = DATA_DIR / "real_trading_performance_clean.png"
CHART_FILE_DETAIL = DATA_DIR / "real_trading_performance_detail.png"
MONTHLY_STATE_FILE = DATA_DIR / "last_monthly_report_sent.json"
DAILY_14D_REPORT_STATE_FILE = DATA_DIR / "last_daily_14d_report_sent.json"
DAILY_14D_CHART_FILE = DATA_DIR / "daily_14d_bt_vs_live.png"
CHARTS_DIR = DATA_DIR / "charts"
LS_BASKET_TRADES_FILE = BASE_DIR / "ls_basket_12h" / "Data" / "trades_history.json"
_JST_TZ = timezone(timedelta(hours=9))


def _parse_jst_timestamp_sec(raw: Any) -> Optional[float]:
    """4号機の JST 日時文字列 (例: '2026-12-06 21:05:01') または ISO 文字列を UTC 秒に変換する。"""
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_JST_TZ)
        return dt.astimezone(timezone.utc).timestamp()
    except Exception:
        ts = _parse_utc_timestamp(s)
        return ts.timestamp() if ts is not None else None


def load_ls_basket_trades(ls_trades_file: Optional[Path] = None) -> list:
    """4号機 (ls_basket_12h) の確定決済履歴を読み取り専用で返す（1号機履歴への二重計上防止用）。"""
    path = ls_trades_file or LS_BASKET_TRADES_FILE
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def is_ls_basket_trade_match(
    symbol: str,
    side: str,
    ts_sec: float,
    gross_pnl: float,
    net_pnl: float,
    ls_trades: list,
    max_time_diff_sec: float = 900.0,
    max_pnl_diff_usd: float = 0.50,
) -> bool:
    """取引所 income / API自動同期行が 4号機 (ls_basket_12h) の決済に該当するか判定する。"""
    if not ls_trades:
        return False
    norm_sym = normalize_symbol(symbol)
    side_u = str(side or "").strip().upper()
    if not norm_sym:
        return False
    for rec in ls_trades:
        if not isinstance(rec, dict):
            continue
        if normalize_symbol(str(rec.get("symbol", ""))) != norm_sym:
            continue
        rec_side = str(rec.get("side", "")).strip().upper()
        if side_u and rec_side and rec_side != side_u:
            continue
        closed_sec = _parse_jst_timestamp_sec(rec.get("closed_at_jst"))
        opened_sec = _parse_jst_timestamp_sec(rec.get("opened_at_jst"))
        if closed_sec is None:
            continue
        rec_gross = float(rec.get("gross_pnl_usdt", 0.0) or 0.0)
        rec_net = float(rec.get("est_net_pnl_usdt", rec_gross) or 0.0)
        pnl_diff = min(
            abs(float(gross_pnl) - rec_gross),
            abs(float(net_pnl) - rec_net),
            abs(float(net_pnl) - rec_gross),
            abs(float(gross_pnl) - rec_net),
        )
        if pnl_diff > max_pnl_diff_usd:
            continue
        reason_u = str(rec.get("reason", "")).strip().upper()
        if abs(float(ts_sec) - closed_sec) <= max_time_diff_sec:
            return True
        # 4号機の EXTERNAL_CLOSE は次回の 12h リバランス時に遅延記録されるため、保有区間全体で照合する
        if reason_u == "EXTERNAL_CLOSE" and opened_sec is not None:
            if (opened_sec - 60.0) <= float(ts_sec) <= (closed_sec + max_time_diff_sec):
                return True
    return False


def _is_api_synced_external_close_record(rec: Dict[str, Any]) -> bool:
    """1号機自身の正規決済ではなく、取引所APIから外部決済として自動追記された行か判定する。"""
    if not isinstance(rec, dict):
        return False
    if str(rec.get("action", "")).upper() != "CLOSE":
        return False
    note = str(rec.get("note", ""))
    return ("取引所API直接取得決済" in note) or (
        float(rec.get("price", 0.0) or 0.0) == 0.0 and float(rec.get("qty", 0.0) or 0.0) == 0.0
    )


def load_real_trades(include_external_bots: bool = False):
    if not TRADES_FILE.exists():
        return []
    try:
        with open(TRADES_FILE, "r", encoding="utf-8") as f:
            rows = json.load(f)
        if not isinstance(rows, list):
            return []
        if include_external_bots:
            return rows
        return [r for r in rows if not is_external_bot_symbol(str((r or {}).get("symbol", "")))]
    except Exception:
        return []


def _parse_utc_series(values) -> pd.Series:
    """ISO8601(マイクロ秒あり/なし混在)や各種日時文字列を安全にUTCタイムスタンプ列へ変換する。"""
    series = pd.Series(values) if not isinstance(values, pd.Series) else values
    if series.empty:
        return pd.to_datetime(series, utc=True, errors="coerce")
    if pd.api.types.is_datetime64_any_dtype(series):
        if getattr(series.dt, "tz", None) is None:
            return series.dt.tz_localize("UTC")
        return series.dt.tz_convert("UTC")
    try:
        parsed = pd.to_datetime(series, format="ISO8601", utc=True, errors="coerce")
    except (ValueError, TypeError):
        parsed = pd.to_datetime(series, format="mixed", utc=True, errors="coerce")
    need_fb = parsed.isna() & series.notna() & (series.astype(str).str.strip() != "")
    if need_fb.any():
        try:
            fb = pd.to_datetime(series[need_fb], format="mixed", utc=True, errors="coerce")
        except (ValueError, TypeError):
            fb = pd.to_datetime(series[need_fb], utc=True, errors="coerce")
        parsed = parsed.copy()
        parsed.loc[need_fb] = fb
    return parsed


def _parse_utc_timestamp(value: Any) -> Optional[pd.Timestamp]:
    """単一の日時値(文字列/Timestamp等)を安全にUTC Timestampへ変換する。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, pd.Timestamp):
        return value.tz_localize("UTC") if value.tzinfo is None else value.tz_convert("UTC")
    for kwargs in ({"format": "ISO8601", "utc": True}, {"utc": True, "errors": "coerce"}):
        try:
            ts = pd.to_datetime(value, **kwargs)
            if not pd.isna(ts):
                return ts
        except Exception:
            continue
    return None


def _parse_trade_jst_dt(trade: Optional[Dict[str, Any]]) -> Optional[pd.Timestamp]:
    """トレードレコードからJSTタイムスタンプを安全に復元する（timestamp優先、dt_jstフォールバック）。"""
    if not isinstance(trade, dict):
        return None
    ts_utc = _parse_utc_timestamp(trade.get("timestamp"))
    if ts_utc is not None:
        return ts_utc.tz_convert("Asia/Tokyo")
    dt_jst_raw = trade.get("dt_jst")
    if dt_jst_raw:
        try:
            ts_local = pd.to_datetime(dt_jst_raw, errors="coerce")
            if not pd.isna(ts_local):
                if ts_local.tzinfo is None:
                    return ts_local.tz_localize("Asia/Tokyo")
                return ts_local.tz_convert("Asia/Tokyo")
        except Exception:
            return None
    return None


def sync_trades_to_csv():
    """real_trades_history.json から trades_history.csv および daily_performance.csv を生成/同期する"""
    trades = load_real_trades()
    if not trades:
        return

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        df = pd.DataFrame(trades)
        if "timestamp" in df.columns:
            dt_series = _parse_utc_series(df["timestamp"])
            df["dt_jst"] = dt_series.dt.tz_convert("Asia/Tokyo").dt.strftime("%Y-%m-%d %H:%M:%S")
            df["date_jst"] = dt_series.dt.tz_convert("Asia/Tokyo").dt.strftime("%Y-%m-%d")

        if "price" in df.columns and "qty" in df.columns:
            df["notional_usd"] = (df["price"] * df["qty"]).round(2)

        cols = [
            "timestamp", "dt_jst", "symbol", "action", "side",
            "price", "qty", "notional_usd", "pnl", "gross_pnl", "fee", "note",
        ]
        cols = [c for c in cols if c in df.columns]
        df[cols].to_csv(TRADES_CSV, index=False, encoding="utf-8")

        # 日次パフォーマンス集計 (JST日付ベース)
        close_df = df[df["action"] == "CLOSE"].copy()
        if not close_df.empty and "date_jst" in close_df.columns:
            daily_records = []
            cum_pnl = 0.0
            for date_str, group in close_df.groupby("date_jst", sort=True):
                n_trades = len(group)
                wins = int((group["pnl"] > 0).sum())
                losses = int((group["pnl"] <= 0).sum())
                day_pnl = float(group["pnl"].sum())
                cum_pnl += day_pnl
                win_rate = (wins / n_trades * 100.0) if n_trades > 0 else 0.0
                daily_records.append({
                    "date": date_str,
                    "closed_trades": n_trades,
                    "wins": wins,
                    "losses": losses,
                    "win_rate_pct": round(win_rate, 1),
                    "daily_pnl_usd": round(day_pnl, 4),
                    "cumulative_pnl_usd": round(cum_pnl, 4)
                })
            if daily_records:
                pd.DataFrame(daily_records).to_csv(DAILY_PERF_CSV, index=False, encoding="utf-8")
    except Exception as e:
        print(f"[Real Trade Tracker] CSV同期エラー: {e}")


def record_real_trade(symbol: str, side: str, action: str, price: float, qty: float, pnl: float = 0.0, note: str = ""):
    if is_external_bot_symbol(symbol):
        print(f"[Real Trade Tracker] 別ボット専有銘柄のため記録をスキップ: {symbol}")
        return None
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    trades = load_real_trades()

    trade_entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "symbol": symbol,
        "side": side.upper(),
        "action": action.upper(),  # ENTRY, SCALE_IN, ADD_ENTRY, CLOSE
        "price": float(price),
        "qty": float(qty),
        "pnl": float(pnl),
        "note": note
    }
    trades.append(trade_entry)

    with open(TRADES_FILE, "w", encoding="utf-8") as f:
        json.dump(trades, f, indent=2, ensure_ascii=False)

    print(f"[Real Trade Tracker] 記録完了: {symbol} {action} {side} @ ${price:.4f} (PnL: ${pnl:+.2f} USDT)")
    sync_trades_to_csv()
    plot_real_trading_performance()
    return trade_entry


def get_real_trading_summary(days: Optional[int] = None, current_balance: Optional[float] = None) -> Dict[str, Any]:
    """実トレード履歴の統計サマリーを取得（days指定時は直近days日間スライディング、未指定時は全期間）"""
    trades = load_real_trades()
    closes = [t for t in trades if t.get("action") == "CLOSE"]

    if days is not None and days > 0 and closes:
        cutoff_dt = datetime.now(timezone.utc) - timedelta(days=days)
        filtered_closes = []
        for t in closes:
            ts_val = t.get("timestamp")
            if ts_val:
                t_dt = _parse_utc_timestamp(ts_val)
                if t_dt is None or t_dt >= cutoff_dt:
                    filtered_closes.append(t)
            else:
                filtered_closes.append(t)
        closes = filtered_closes
    pnls = [float(t.get("pnl", 0.0)) for t in closes]
    wins = [x for x in pnls if x > 0]
    losses = [x for x in pnls if x < 0]
    ties = [x for x in pnls if x == 0]
    total_pnl = sum(pnls)
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    pf = (gross_win / gross_loss) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)
    wr = (len(wins) / len(closes) * 100.0) if closes else 0.0

    return {
        "total_trades": len(closes),
        "wins": len(wins),
        "losses": len(losses),
        "ties": len(ties),
        "win_rate": round(wr, 1),
        "gross_win": round(gross_win, 2),
        "gross_loss": round(gross_loss, 2),
        "net_pnl": round(total_pnl, 2),
        "profit_factor": round(pf, 2),
        "current_balance": round(float(current_balance), 2) if current_balance is not None else None,
    }


def plot_real_trading_performance(days: int = 10, current_balance: Optional[float] = None) -> Tuple[Optional[Path], Optional[Path]]:
    """
    直近 days 日間（デフォルト10日間スライディングウィンドウ）の累積損益パフォーマンスチャートを生成。
    Twitter/SNS共有用の「吹き出しなし (Clean版)」と、
    検証用の「吹き出しあり (Detail版: 直近15件千鳥配置)」の2種類を生成して返却する。
    戻り値: (clean_file_path, detail_file_path)
    """
    trades = load_real_trades()
    if not trades:
        return None, None

    df = pd.DataFrame(trades)
    df["timestamp"] = _parse_utc_series(df["timestamp"])
    df = df.dropna(subset=["timestamp"]).sort_values("timestamp").reset_index(drop=True)
    if df.empty:
        return None, None

    df["timestamp_utc"] = df["timestamp"]
    df["dt_jst"] = df["timestamp_utc"].dt.tz_convert("Asia/Tokyo")

    now_utc = datetime.now(timezone.utc)
    if "note" in df.columns:
        df = df[~df["note"].astype(str).str.contains("test_exit", case=False, na=False)].copy()

    if days is not None and days > 0 and len(df) > 1:
        total_days_span = (df["timestamp_utc"].max() - df["timestamp_utc"].min()).total_seconds() / 86400.0
        if total_days_span >= (days - 1):
            cutoff = now_utc - pd.Timedelta(days=days)
            df_sub = df[df["timestamp_utc"] >= cutoff].copy()
            if not df_sub.empty and len(df_sub) >= 2:
                df = df_sub.reset_index(drop=True)

    # 有効なトレード（pnl != 0）のみ抽出して累積PnLを計算
    clean_df = df[df["pnl"] != 0].copy().reset_index(drop=True)
    if clean_df.empty:
        clean_df = df[df["action"] == "CLOSE"].copy().reset_index(drop=True)
    if clean_df.empty:
        clean_df = df.copy().reset_index(drop=True)

    clean_df["cum_pnl"] = clean_df["pnl"].cumsum()
    n_close = len(clean_df)

    min_pnl = float(clean_df["cum_pnl"].min()) if not clean_df.empty else 0.0
    max_pnl = float(clean_df["cum_pnl"].max()) if not clean_df.empty else 0.0
    pnl_range = max(1.0, max_pnl - min_pnl)

    span_sec = (df["timestamp_utc"].max() - df["timestamp_utc"].min()).total_seconds() if len(df) > 1 else 0.0
    period_title = f"Last {days} Days" if span_sec >= (days - 1) * 86400 else "All Time (Accumulating)"

    DATA_DIR.mkdir(parents=True, exist_ok=True)

    # -------------------------------------------------------------
    # 1. 吹き出しなし (Clean版 / Twitter・SNS共有用)
    # -------------------------------------------------------------
    fig_c, ax_c = plt.subplots(figsize=(11, 5.5), dpi=150)
    fig_c.patch.set_facecolor("#131722")
    ax_c.set_facecolor("#1e222d")

    ax_c.plot(clean_df["dt_jst"], clean_df["cum_pnl"], marker='o', markersize=6, color='#29b6f6', linewidth=2.5, label="Cumulative Real PnL (USDT)", zorder=3)
    ax_c.fill_between(clean_df["dt_jst"], clean_df["cum_pnl"], 0, color='#29b6f6', alpha=0.12, zorder=2)
    ax_c.axhline(0, color="#787b86", linestyle="--", alpha=0.5, zorder=2)

    ax_c.set_ylim(min_pnl - pnl_range * 0.15, max_pnl + pnl_range * 0.20)
    ax_c.margins(x=0.06)

    ax_c.set_title(f"BingX VST/Real Trading Performance ({period_title} - Clean)", fontsize=13, color="#ffffff", pad=15, weight="bold")
    ax_c.set_xlabel("Time (JST)", fontsize=10, color="#b2b5be")
    ax_c.set_ylabel("Realized Cumulative PnL (USDT)", fontsize=10, color="#b2b5be")
    ax_c.tick_params(colors="#b2b5be", labelsize=9)
    ax_c.grid(True, linestyle=':', color="#363c4e", alpha=0.7)
    ax_c.legend(loc="upper left", facecolor="#1e222d", edgecolor="#363c4e", fontsize=9, labelcolor="#ffffff")
    plt.tight_layout()

    plt.savefig(CHART_FILE_CLEAN, dpi=150, facecolor=fig_c.get_facecolor(), edgecolor="none")
    plt.savefig(CHART_FILE, dpi=150, facecolor=fig_c.get_facecolor(), edgecolor="none")
    plt.close(fig_c)

    # -------------------------------------------------------------
    # 2. 吹き出しあり (Detail版 / 詳細検証用・千鳥配置)
    # -------------------------------------------------------------
    fig_d, ax_d = plt.subplots(figsize=(11, 5.5), dpi=150)
    fig_d.patch.set_facecolor("#131722")
    ax_d.set_facecolor("#1e222d")

    ax_d.plot(clean_df["dt_jst"], clean_df["cum_pnl"], marker='o', markersize=6, color='#29b6f6', linewidth=2.5, label="Cumulative Real PnL (USDT)", zorder=3)
    ax_d.fill_between(clean_df["dt_jst"], clean_df["cum_pnl"], 0, color='#29b6f6', alpha=0.08, zorder=2)
    ax_d.axhline(0, color="#787b86", linestyle="--", alpha=0.5, zorder=2)

    annot_start_idx = max(0, n_close - 16)
    for i in range(annot_start_idx, n_close):
        row = clean_df.iloc[i]
        color = "#26a69a" if row["pnl"] > 0 else "#ef5350"
        k = i - annot_start_idx
        offset_pattern = [
            (25, 20),
            (25, -22),
            (25, 38),
            (25, -38),
        ]
        ox, oy = offset_pattern[k % 4]
        if i >= n_close - 2:
            ox = -55
            oy = 20 if k % 2 == 0 else -20

        sym_short = str(row["symbol"]).replace("-USDT", "")
        ax_d.annotate(
            f"{sym_short}: {row['pnl']:+.2f}$",
            xy=(row["dt_jst"], row["cum_pnl"]),
            xytext=(ox, oy), textcoords="offset points",
            fontsize=8.5, color=color, weight='bold',
            arrowprops=dict(
                arrowstyle="->",
                color=color,
                lw=0.8,
                alpha=0.7,
                shrinkA=3,
                shrinkB=4,
                connectionstyle="arc3,rad=0.1"
            ),
            bbox=dict(boxstyle="round,pad=0.22", facecolor="#131722", edgecolor=color, alpha=0.9, lw=1.0),
            zorder=6
        )

    ax_d.set_ylim(min_pnl - pnl_range * 0.22, max_pnl + pnl_range * 0.28)
    ax_d.margins(x=0.08)

    ax_d.set_title(f"BingX VST/Real Trading Performance ({period_title} - Detailed)", fontsize=13, color="#ffffff", pad=15, weight="bold")
    ax_d.set_xlabel("Time (JST)", fontsize=10, color="#b2b5be")
    ax_d.set_ylabel("Realized Cumulative PnL (USDT)", fontsize=10, color="#b2b5be")
    ax_d.tick_params(colors="#b2b5be", labelsize=9)
    ax_d.grid(True, linestyle=':', color="#363c4e", alpha=0.7)
    ax_d.legend(loc="upper left", facecolor="#1e222d", edgecolor="#363c4e", fontsize=9, labelcolor="#ffffff")
    plt.tight_layout()

    plt.savefig(CHART_FILE_DETAIL, dpi=150, facecolor=fig_d.get_facecolor(), edgecolor="none")
    plt.close(fig_d)
    plt.close('all')

    import gc
    gc.collect()
    print(f"[Real Trade Tracker] パフォーマンスチャート更新完了:\n  ・Clean版: {CHART_FILE_CLEAN}\n  ・Detail版: {CHART_FILE_DETAIL}")
    return CHART_FILE_CLEAN, CHART_FILE_DETAIL


def get_recent_performance_summary(days: int = 10) -> dict:
    """
    直近 days 日間（デフォルト 10日間）のクローズ済みトレードを集計する。
    有効トレード数（勝敗が決まった取引）ベースで有効勝率を算出。
    """
    trades = load_real_trades()
    if not trades:
        return {
            "status": "empty",
            "message": "トレード履歴がまだ記録されていません。"
        }

    df = pd.DataFrame(trades)
    if "timestamp" not in df.columns or "action" not in df.columns or "pnl" not in df.columns:
        return {
            "status": "empty",
            "message": "トレード履歴に必要なカラムが存在しません。"
        }

    df["timestamp_utc"] = _parse_utc_series(df["timestamp"])
    df = df.dropna(subset=["timestamp_utc"])
    df["dt_jst"] = df["timestamp_utc"].dt.tz_convert("Asia/Tokyo")

    close_df = df[df["action"] == "CLOSE"].copy()
    if close_df.empty:
        return {
            "status": "no_closed_trades",
            "message": "決済済みのトレード履歴はまだありません（ポジション保有中または新規稼働中）。"
        }

    now_utc = datetime.now(timezone.utc)
    cutoff = now_utc - pd.Timedelta(days=days)

    total_span_sec = (close_df["timestamp_utc"].max() - close_df["timestamp_utc"].min()).total_seconds()
    total_span_days = total_span_sec / 86400.0
    is_capped = total_span_days >= (days - 1)

    if is_capped:
        period_df = close_df[close_df["timestamp_utc"] >= cutoff].copy()
        if period_df.empty:
            period_df = close_df.tail(10).copy()
        period_label = f"直近 {days} 日間"
    else:
        period_df = close_df.copy()
        if total_span_days < 1.0:
            hours = max(0.1, total_span_sec / 3600.0)
            period_label = f"全期間 (蓄積: 約{hours:.1f}時間)"
        else:
            period_label = f"全期間 (蓄積: 約{total_span_days:.1f}日)"

    start_jst = period_df["dt_jst"].min().strftime("%m/%d %H:%M")
    end_jst = period_df["dt_jst"].max().strftime("%m/%d %H:%M")

    wins = int((period_df["pnl"] > 0).sum())
    losses = int((period_df["pnl"] < 0).sum())
    evens = int((period_df["pnl"] == 0).sum())
    n_valid = wins + losses
    win_rate = (wins / n_valid * 100.0) if n_valid > 0 else 0.0

    total_pnl = float(period_df["pnl"].sum())
    gross_profit = float(period_df[period_df["pnl"] > 0]["pnl"].sum())
    gross_loss = abs(float(period_df[period_df["pnl"] < 0]["pnl"].sum()))
    pf = (gross_profit / gross_loss) if gross_loss > 0 else (999.0 if gross_profit > 0 else 1.0)

    avg_win = (gross_profit / wins) if wins > 0 else 0.0
    avg_loss = (gross_loss / losses) if losses > 0 else 0.0

    by_symbol = []
    for sym, grp in period_df.groupby("symbol"):
        s_pnl = float(grp["pnl"].sum())
        s_valid = grp[grp["pnl"] != 0]
        s_cnt = len(s_valid) if not s_valid.empty else len(grp)
        s_wins = int((grp["pnl"] > 0).sum())
        s_losses = int((grp["pnl"] < 0).sum())
        by_symbol.append({
            "symbol": str(sym).replace("-USDT", ""),
            "pnl": s_pnl,
            "trades": s_cnt,
            "wins": s_wins,
            "losses": s_losses
        })
    by_symbol.sort(key=lambda x: x["pnl"], reverse=True)

    return {
        "status": "ok",
        "period_label": period_label,
        "start_jst": start_jst,
        "end_jst": end_jst,
        "total_trades": n_valid,
        "raw_trades": len(period_df),
        "wins": wins,
        "losses": losses,
        "evens": evens,
        "win_rate": win_rate,
        "total_pnl": total_pnl,
        "gross_profit": gross_profit,
        "gross_loss": gross_loss,
        "profit_factor": pf,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "by_symbol": by_symbol
    }


def send_periodic_pnl_report_discord(days: int = 10, current_balance: Optional[float] = None) -> None:
    """
    8時間ごと定期銘柄選定時（または起動時）に呼ばれる、
    VST/実トレードPnLサマリーと累積PnLチャート（Clean版・Detail版の2枚）のDiscord送信
    """
    try:
        from bingx5_46_3logic import discord
    except Exception:
        discord = None

    summary = get_recent_performance_summary(days=days)
    bal_line = f"🏦 現在口座残高: ${current_balance:,.2f} USDT\n" if (current_balance is not None and current_balance > 0) else ""
    if summary.get("status") != "ok":
        msg = f"📊 **【BingX VST/実トレード損益レポート】**\n{bal_line}{summary.get('message', 'データなし')}"
        if discord:
            discord.print_log(msg, force_send=True)
        else:
            print(msg)
        return

    pnl_sign = "+" if summary["total_pnl"] >= 0 else ""
    pf_str = f"{summary['profit_factor']:.2f}" if summary["profit_factor"] < 900 else "INF (無敗)"

    lines = [
        f"📊 **【BingX VST/実トレード損益レポート ({summary['period_label']})】**",
        "```text",
    ]
    if current_balance is not None and current_balance > 0:
        lines.append(f"🏦 口座証拠金: ${current_balance:,.2f} USDT")
    lines.extend([
        f"⏱ 集計期間: {summary['start_jst']} 〜 {summary['end_jst']} JST",
        f"🎯 総取引数: {summary['total_trades']} 件 ({summary['wins']}勝 {summary['losses']}敗 / 勝率 {summary['win_rate']:.1f}%)",
        f"💰 確定損益: {pnl_sign}${summary['total_pnl']:.2f} USDT",
        f"📈 損益因子 (PF): {pf_str} (総利益: +${summary['gross_profit']:.2f} / 総損失: -${summary['gross_loss']:.2f})",
        f"⚖ 平均利益: +${summary['avg_win']:.2f} / 平均損失: -${summary['avg_loss']:.2f}",
        "────────────────────────────────────────",
        "📌 銘柄別損益内訳:"
    ])

    for item in summary["by_symbol"][:10]:
        s_sign = "+" if item["pnl"] >= 0 else ""
        lines.append(f"  ・{item['symbol']:<7}: {s_sign}${item['pnl']:>6.2f} ({item['wins']}勝{item['losses']}敗 / 計{item['trades']}回)")

    if len(summary["by_symbol"]) > 10:
        lines.append(f"  ... 他 {len(summary['by_symbol']) - 10} 銘柄")

    lines.append("```")
    report_text = "\n".join(lines)

    print(report_text)
    if discord:
        discord.print_log(report_text, force_send=True)

    # 累積PnLチャート画像生成 & Discord送信（Clean版 ＋ Detail版の2枚）
    try:
        clean_file, detail_file = plot_real_trading_performance(days=days, current_balance=current_balance)
        if discord:
            if clean_file and clean_file.exists():
                discord.send_file(
                    clean_file,
                    f"📈 【BingX 実運用実績】累積損益パフォーマンス (直近{days}日 - Clean版 / SNS共有用)"
                )
            if detail_file and detail_file.exists():
                discord.send_file(
                    detail_file,
                    f"🔍 【BingX 実運用実績】累積損益パフォーマンス (直近{days}日 - Detail版 / 検証用)"
                )
    except Exception as chart_err:
        print(f"[Real Trade Tracker] チャート送信エラー: {chart_err}")


def print_real_trading_table(days: int = 10, current_balance: Optional[float] = None) -> str:
    """
    コンソールログ（bot_output.log）に視認性の高いアスキーテーブル形式で実運用損益表を出力する
    """
    summary = get_recent_performance_summary(days=days)
    if summary.get("status") != "ok":
        msg = f"[実運用損益表] {summary.get('message', 'データなし')}"
        print(msg)
        return msg

    pnl_sign = "+" if summary["total_pnl"] >= 0 else ""
    pf_str = f"{summary['profit_factor']:.2f}" if summary["profit_factor"] < 900 else "INF (無敗)"
    bal_str = f"🏦 口座証拠金  : ${current_balance:,.2f} USDT" if (current_balance is not None and current_balance > 0) else ""

    lines = [
        "================================================================================",
        f"📊 【BingX 実運用トレード損益表 ({summary['period_label']} / API直接同期SSoT)】",
        "================================================================================",
    ]
    if bal_str:
        lines.append(f"  {bal_str}")
    lines.extend([
        f"  ⏱ 集計期間    : {summary['start_jst']} 〜 {summary['end_jst']} JST",
        f"  🎯 総決済回数  : {summary['total_trades']} 回 ({summary['wins']}勝 {summary['losses']}敗 / 勝率 {summary['win_rate']:.1f}%)",
        f"  💰 確定純損益  : {pnl_sign}${summary['total_pnl']:.2f} USDT (総利益: +${summary['gross_profit']:.2f} / 総損失: -${summary['gross_loss']:.2f})",
        f"  📈 損益因子(PF): {pf_str}",
        f"  ⚖ 平均損益    : 平均利益 +${summary['avg_win']:.2f} / 平均損失 -${summary['avg_loss']:.2f}",
        "--------------------------------------------------------------------------------",
        "  [銘柄別 実績内訳]"
    ])

    for item in summary["by_symbol"][:15]:
        s_sign = "+" if item["pnl"] >= 0 else ""
        lines.append(f"    ・{item['symbol']:<7}: {s_sign}${item['pnl']:>6.2f} ({item['wins']}勝 {item['losses']}敗 / 計 {item['trades']}回)")

    if len(summary["by_symbol"]) > 15:
        lines.append(f"    ... 他 {len(summary['by_symbol']) - 15} 銘柄")

    lines.append("================================================================================")
    table_text = "\n".join(lines)
    print(table_text)
    return table_text


def deduplicate_api_synced_closes(
    trades: list,
    max_time_diff_sec: float = 900.0,
    max_pnl_diff_usd: float = 0.50,
) -> Tuple[list, int]:
    """`tranId` 未紐付けのボット決済レコードと、時刻ずれ・手数料差で別登録された API 直接同期決済レコードを統合する。"""
    if not trades:
        return [], 0

    copied = [dict(t) for t in trades if isinstance(t, dict)]
    bot_candidates = []
    api_candidates = []

    for idx, t in enumerate(copied):
        if t.get("action") != "CLOSE":
            continue
        note = str(t.get("note", ""))
        ts_dt = _parse_utc_timestamp(t.get("timestamp"))
        if ts_dt is None:
            continue
        sec = ts_dt.timestamp()
        sym = str(t.get("symbol", "")).strip()
        side = str(t.get("side", "")).upper()
        pnl = float(t.get("pnl", 0.0) or 0.0)
        px = float(t.get("price", 0.0) or 0.0)

        if not t.get("tranId") and "取引所API直接取得決済" not in note:
            bot_candidates.append((idx, sym, side, sec, pnl))
        elif t.get("tranId") and px == 0.0 and "取引所API直接取得決済" in note:
            api_candidates.append((idx, sym, side, sec, pnl))

    paired_bots = set()
    removed_indices = set()

    for api_idx, api_sym, api_side, api_sec, api_pnl in api_candidates:
        best_match: Optional[Tuple[float, int]] = None
        for bot_idx, bot_sym, bot_side, bot_sec, bot_pnl in bot_candidates:
            if bot_idx in paired_bots or bot_sym != api_sym:
                continue
            if api_side and bot_side and api_side != bot_side:
                continue
            dt_sec = abs(bot_sec - api_sec)
            if dt_sec > max_time_diff_sec:
                continue
            if abs(bot_pnl - api_pnl) > max_pnl_diff_usd:
                continue
            if best_match is None or dt_sec < best_match[0]:
                best_match = (dt_sec, bot_idx)

        if best_match is not None:
            _, bot_idx = best_match
            api_t = copied[api_idx]
            copied[bot_idx]["tranId"] = api_t.get("tranId")
            copied[bot_idx]["tradeId"] = api_t.get("tradeId")
            copied[bot_idx]["pnl"] = float(api_t.get("pnl", 0.0) or 0.0)
            for extra_k in ("gross_pnl", "fee", "fee_synced"):
                if extra_k in api_t:
                    copied[bot_idx][extra_k] = api_t[extra_k]
            paired_bots.add(bot_idx)
            removed_indices.add(api_idx)

    deduped = [t for idx, t in enumerate(copied) if idx not in removed_indices]
    return deduped, len(removed_indices)


def attach_bingx_income_fees(income_rows: list) -> list[Dict[str, Any]]:
    """
    BingX `/openApi/swap/v2/user/income` の全レコード群（`REALIZED_PNL` / `TRADING_FEE` / `FUNDING_FEE`）を
    時系列に照合し、各 `REALIZED_PNL` 決済に対応するエントリー手数料・決済手数料・ファンディング料を紐付けた
    純損益（`net_pnl = gross_pnl + fee`）リストを返す。
    """
    if not income_rows:
        return []

    valid_rows = [dict(r) for r in income_rows if isinstance(r, dict)]
    valid_rows.sort(key=lambda r: (int(r.get("time", 0) or 0), str(r.get("tranId", ""))))

    pnl_rows = [r for r in valid_rows if str(r.get("incomeType", "")).upper() == "REALIZED_PNL"]
    fee_rows = [r for r in valid_rows if str(r.get("incomeType", "")).upper() == "TRADING_FEE"]
    funding_rows = [r for r in valid_rows if str(r.get("incomeType", "")).upper() == "FUNDING_FEE"]

    consumed_fee_indices: set[int] = set()
    consumed_fund_indices: set[int] = set()
    last_close_ms_by_sym: Dict[str, int] = {}
    enriched: list[Dict[str, Any]] = []

    max_hold_window_ms = 48 * 3600 * 1000

    for pnl_row in pnl_rows:
        sym = str(pnl_row.get("symbol", "")).strip()
        t_ms = int(pnl_row.get("time", 0) or 0)
        trade_id = pnl_row.get("tradeId")
        gross_pnl = float(pnl_row.get("income", 0.0) or 0.0)
        prev_close_ms = last_close_ms_by_sym.get(sym, 0)

        # 1. 決済手数料: tradeId 完全一致を最優先、未一致時は ±5秒以内の Position closing fee で補完
        close_fee = 0.0
        matched_close_fee = False
        if trade_id:
            for fi, fr in enumerate(fee_rows):
                if fi in consumed_fee_indices:
                    continue
                if fr.get("tradeId") == trade_id:
                    close_fee += float(fr.get("income", 0.0) or 0.0)
                    consumed_fee_indices.add(fi)
                    matched_close_fee = True
        if not matched_close_fee:
            for fi, fr in enumerate(fee_rows):
                if fi in consumed_fee_indices or str(fr.get("symbol", "")).strip() != sym:
                    continue
                f_info = str(fr.get("info", "")).lower()
                f_ms = int(fr.get("time", 0) or 0)
                if "closing" in f_info and abs(f_ms - t_ms) <= 5000:
                    close_fee += float(fr.get("income", 0.0) or 0.0)
                    consumed_fee_indices.add(fi)
                    matched_close_fee = True
                    break

        # 2. エントリー手数料: 前回決済〜今回決済の間（48h以内）に発生した未消費の Position opening fee を合算
        open_fee = 0.0
        earliest_open_ms: Optional[int] = None
        for fi, fr in enumerate(fee_rows):
            if fi in consumed_fee_indices or str(fr.get("symbol", "")).strip() != sym:
                continue
            f_info = str(fr.get("info", "")).lower()
            if "opening" not in f_info:
                continue
            f_ms = int(fr.get("time", 0) or 0)
            if f_ms > t_ms or (t_ms - f_ms) > max_hold_window_ms:
                continue
            if prev_close_ms > 0 and f_ms < (prev_close_ms - 5000):
                continue
            open_fee += float(fr.get("income", 0.0) or 0.0)
            consumed_fee_indices.add(fi)
            if earliest_open_ms is None or f_ms < earliest_open_ms:
                earliest_open_ms = f_ms

        # 3. ファンディング手数料: 保有期間中の FUNDING_FEE を合算
        funding_fee = 0.0
        if earliest_open_ms is not None:
            for fdi, fdr in enumerate(funding_rows):
                if fdi in consumed_fund_indices or str(fdr.get("symbol", "")).strip() != sym:
                    continue
                fd_ms = int(fdr.get("time", 0) or 0)
                if earliest_open_ms <= fd_ms <= t_ms:
                    funding_fee += float(fdr.get("income", 0.0) or 0.0)
                    consumed_fund_indices.add(fdi)

        total_fee = round(open_fee + close_fee + funding_fee, 7)
        net_pnl = round(gross_pnl + total_fee, 7)
        last_close_ms_by_sym[sym] = max(prev_close_ms, t_ms)

        out_row = dict(pnl_row)
        out_row["gross_pnl"] = round(gross_pnl, 7)
        out_row["open_fee"] = round(open_fee, 7)
        out_row["close_fee"] = round(close_fee, 7)
        out_row["funding_fee"] = round(funding_fee, 7)
        out_row["fee"] = total_fee
        out_row["net_pnl"] = net_pnl
        enriched.append(out_row)

    return enriched


async def sync_real_trades_from_bingx_api(mode: str = 'demo') -> int:
    """
    BingX 先物 API (/openApi/swap/v2/user/income) から
    実現損益（REALIZED_PNL）および売買手数料（TRADING_FEE）・ファンディング料（FUNDING_FEE）を直接取得し、
    口座残高増減およびバックテストと一致する純損益（Net PnL）として real_trades_history.json へ自動同期する。
    戻り値: 新規追加・更新・重複統合された件数
    """
    try:
        from bingx5_46_2api import RestAPI_url, apis_bingx, _async_bingx_request, is_air
        cred_key = 'bingx_demo' if mode in ('paper', 'demo', 'testnet') else 'bingx'
        creds = apis_bingx.get(cred_key) or apis_bingx.get('bingx') or {}
        api_key = creds.get("api_key", "")
        secret_key = creds.get("secret_key", "")
        if not api_key or api_key.startswith("YOUR_") or is_air:
            print("[PnL Sync] APIキー未設定またはAIRモードのためスキップします。")
            return 0
        base_url = RestAPI_url.get(cred_key, 'https://open-api-vst.bingx.com' if mode in ('paper', 'demo', 'testnet') else 'https://open-api.bingx.com')

        has_fee_feed = False
        res = await _async_bingx_request(
            "GET", base_url, "/openApi/swap/v2/user/income",
            api_key, secret_key,
            params={"limit": 300},
            timeout=10
        )
        if res and res.get("code") == 0 and isinstance(res.get("data"), list):
            has_fee_feed = True
            raw_data = res.get("data", [])
        else:
            res_fb = await _async_bingx_request(
                "GET", base_url, "/openApi/swap/v2/user/income",
                api_key, secret_key,
                params={"incomeType": "REALIZED_PNL", "limit": 100},
                timeout=10
            )
            if not res_fb or res_fb.get("code") != 0:
                print(f"[PnL Sync] 取引所からの実現損益取得に失敗しました: {res_fb or res}")
                return 0
            raw_data = res_fb.get("data", [])

        if not raw_data:
            return 0

        ls_trades = load_ls_basket_trades()

        enriched_pnls = []
        ls_income_skipped = 0
        for item in attach_bingx_income_fees(raw_data):
            sym_i = str(item.get("symbol", ""))
            if is_external_bot_symbol(sym_i):
                continue
            info_i = str(item.get("info", "")).lower()
            side_i = "SHORT" if "short" in info_i else ("LONG" if "long" in info_i else "")
            t_sec_i = float(item.get("time", 0) or 0) / 1000.0
            g_i = float(item.get("gross_pnl", item.get("income", 0.0)) or 0.0)
            n_i = float(item.get("net_pnl", g_i) or 0.0) if has_fee_feed else g_i
            if is_ls_basket_trade_match(sym_i, side_i, t_sec_i, g_i, n_i, ls_trades):
                ls_income_skipped += 1
                continue
            enriched_pnls.append(item)

        DATA_DIR.mkdir(parents=True, exist_ok=True)
        raw_trades = load_real_trades(include_external_bots=True)
        trades = []
        for t in raw_trades:
            if is_external_bot_symbol(str((t or {}).get("symbol", ""))):
                continue
            if _is_api_synced_external_close_record(t):
                t_dt = _parse_utc_timestamp(t.get("timestamp"))
                t_sec_ex = t_dt.timestamp() if t_dt is not None else 0.0
                g_ex = float(t.get("gross_pnl") if t.get("gross_pnl") is not None else t.get("pnl", 0.0) or 0.0)
                n_ex = float(t.get("pnl", 0.0) or 0.0)
                if t_sec_ex > 0.0 and is_ls_basket_trade_match(
                    str(t.get("symbol", "")),
                    str(t.get("side", "")),
                    t_sec_ex,
                    g_ex,
                    n_ex,
                    ls_trades,
                ):
                    continue
            trades.append(t)
        ext_removed_count = len(raw_trades) - len(trades)
        if not enriched_pnls and ext_removed_count == 0:
            if ls_income_skipped > 0:
                print(f"[PnL Sync] 取引所API同期: 4号機(L/S)由来決済 {ls_income_skipped}件を除外済み。")
            return 0
        trades, dedup_count = deduplicate_api_synced_closes(
            trades, max_time_diff_sec=900.0, max_pnl_diff_usd=0.50
        )

        tran_id_to_idx: Dict[str, int] = {
            str(t["tranId"]): idx
            for idx, t in enumerate(trades)
            if t.get("tranId")
        }

        close_records = []
        for idx, t in enumerate(trades):
            if t.get("action") == "CLOSE":
                ts = t.get("timestamp")
                t_dt = _parse_utc_timestamp(ts)
                sec = t_dt.timestamp() if t_dt is not None else 0.0
                close_records.append((
                    idx,
                    t.get("symbol"),
                    str(t.get("side", "")).upper(),
                    sec,
                    float(t.get("pnl", 0.0)),
                ))

        new_count = 0
        updated_count = 0

        for item in enriched_pnls:
            sym = item.get("symbol")
            gross_inc = float(item.get("gross_pnl", item.get("income", 0.0)) or 0.0)
            fee_val = float(item.get("fee", 0.0) or 0.0)
            net_inc = float(item.get("net_pnl", gross_inc) or 0.0) if has_fee_feed else gross_inc
            t_ms = item.get("time", 0)
            tran_id = item.get("tranId")
            trade_id = item.get("tradeId")
            info = item.get("info", "Close Long")

            t_sec = t_ms / 1000.0
            dt_iso = datetime.fromtimestamp(t_sec, timezone.utc).isoformat()

            if tran_id and str(tran_id) in tran_id_to_idx:
                ex_idx = tran_id_to_idx[str(tran_id)]
                ex_rec = trades[ex_idx]
                if has_fee_feed:
                    cur_pnl = float(ex_rec.get("pnl", 0.0) or 0.0)
                    cur_fee = float(ex_rec.get("fee", 0.0) or 0.0)
                    needs_backfill = (
                        (not ex_rec.get("fee_synced"))
                        or (ex_rec.get("gross_pnl") is None)
                        or abs(cur_pnl - net_inc) > 1e-6
                        or abs(cur_fee - fee_val) > 1e-6
                    )
                    if needs_backfill:
                        ex_rec["gross_pnl"] = gross_inc
                        ex_rec["fee"] = fee_val
                        ex_rec["pnl"] = net_inc
                        ex_rec["fee_synced"] = True
                        updated_count += 1
                continue

            info_low = str(info).lower()
            side_detected = "SHORT" if "short" in info_low else ("LONG" if "long" in info_low else "")

            best_match: Optional[Tuple[float, int]] = None
            for idx, c_sym, c_side, c_sec, c_pnl in close_records:
                if trades[idx].get("tranId"):
                    continue
                if c_sym != sym:
                    continue
                if side_detected and c_side and c_side != side_detected:
                    continue
                dt_sec = abs(c_sec - t_sec)
                if dt_sec <= 900.0 and min(abs(c_pnl - gross_inc), abs(c_pnl - net_inc)) <= 0.50:
                    if best_match is None or dt_sec < best_match[0]:
                        best_match = (dt_sec, idx)

            if best_match is not None:
                matched_idx = best_match[1]
                trades[matched_idx]["tranId"] = tran_id
                trades[matched_idx]["tradeId"] = trade_id
                trades[matched_idx]["pnl"] = net_inc
                if has_fee_feed:
                    trades[matched_idx]["gross_pnl"] = gross_inc
                    trades[matched_idx]["fee"] = fee_val
                    trades[matched_idx]["fee_synced"] = True
                if tran_id:
                    tran_id_to_idx[str(tran_id)] = matched_idx
                updated_count += 1
            else:
                if is_ls_basket_active_symbol(str(sym or "")):
                    ls_income_skipped += 1
                    continue
                new_side = side_detected or "LONG"
                new_entry: Dict[str, Any] = {
                    "timestamp": dt_iso,
                    "symbol": sym,
                    "side": new_side,
                    "action": "CLOSE",
                    "price": 0.0,
                    "qty": 0.0,
                    "pnl": net_inc,
                    "tranId": tran_id,
                    "tradeId": trade_id,
                    "note": f"取引所API直接取得決済 ({info}: 手動損切り/外部決済自動同期)",
                }
                if has_fee_feed:
                    new_entry["gross_pnl"] = gross_inc
                    new_entry["fee"] = fee_val
                    new_entry["fee_synced"] = True
                trades.append(new_entry)
                new_idx = len(trades) - 1
                if tran_id:
                    tran_id_to_idx[str(tran_id)] = new_idx
                new_count += 1
                close_records.append((new_idx, sym, new_side, t_sec, net_inc))

        if new_count > 0 or updated_count > 0 or dedup_count > 0 or ext_removed_count > 0:
            with open(TRADES_FILE, "w", encoding="utf-8") as f:
                json.dump(trades, f, indent=2, ensure_ascii=False)
            sync_trades_to_csv()
            try:
                plot_real_trading_performance(days=10)
            except Exception as pe:
                print(f"[PnL Sync] チャート更新エラー: {pe}")
            print(
                f"[PnL Sync] 取引所API直接同期完了 (Net PnL/手数料控除後): "
                f"新規追加={new_count}件, 更新={updated_count}件, 重複統合={dedup_count}件, 別ボット除外={ext_removed_count}件 (総履歴: {len(trades)}件)"
            )
            return new_count + updated_count + dedup_count + ext_removed_count
        else:
            print(f"[PnL Sync] 取引所API同期: 全{len(enriched_pnls)}件の実現損益レコード(Net PnL)は既に完全同期済みです。")
            return 0
    except Exception as e:
        print(f"[PnL Sync] 取引所API同期例外エラー: {e}")
        return 0


# =====================================================================
# 月次パフォーマンスレポート機能（月初 毎月1日 自動配信）
# =====================================================================

def get_monthly_performance_summary(target_year: int = None, target_month: int = None) -> dict:
    """指定年月（デフォルト: 前月）のJSTベース月次損益を集計する。"""
    trades = load_real_trades()
    if not trades:
        return {"status": "empty", "message": "トレード履歴がありません。"}

    now_utc = datetime.now(timezone.utc)
    now_jst = now_utc.astimezone(timezone(timedelta(hours=9)))
    if target_year is None or target_month is None:
        first_of_this_month = now_jst.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        last_month_end = first_of_this_month - timedelta(days=1)
        target_year = last_month_end.year
        target_month = last_month_end.month

    target_prefix = f"{target_year:04d}-{target_month:02d}"

    df = pd.DataFrame(trades)
    df["timestamp_utc"] = _parse_utc_series(df["timestamp"])
    df = df.dropna(subset=["timestamp_utc"])
    df["dt_jst"] = df["timestamp_utc"].dt.tz_convert("Asia/Tokyo")
    df["month_jst"] = df["dt_jst"].dt.strftime("%Y-%m")

    month_df = df[(df["month_jst"] == target_prefix) & (df["action"] == "CLOSE")].copy()
    if month_df.empty:
        return {
            "status": "empty",
            "year": target_year,
            "month": target_month,
            "month_label": f"{target_year}年{target_month:02d}月度",
            "message": f"{target_year}年{target_month:02d}月度の決済トレードはありません。"
        }

    wins = int((month_df["pnl"] > 0).sum())
    losses = int((month_df["pnl"] < 0).sum())
    evens = int((month_df["pnl"] == 0).sum())
    n_valid = wins + losses
    win_rate = (wins / n_valid * 100.0) if n_valid > 0 else 0.0

    total_pnl = float(month_df["pnl"].sum())
    gross_profit = float(month_df[month_df["pnl"] > 0]["pnl"].sum())
    gross_loss = abs(float(month_df[month_df["pnl"] < 0]["pnl"].sum()))
    pf = (gross_profit / gross_loss) if gross_loss > 0 else (999.0 if gross_profit > 0 else 1.0)

    avg_win = (gross_profit / wins) if wins > 0 else 0.0
    avg_loss = (gross_loss / losses) if losses > 0 else 0.0

    by_symbol = []
    for sym, grp in month_df.groupby("symbol"):
        s_pnl = float(grp["pnl"].sum())
        s_valid = grp[grp["pnl"] != 0]
        s_cnt = len(s_valid) if not s_valid.empty else len(grp)
        s_wins = int((grp["pnl"] > 0).sum())
        s_losses = int((grp["pnl"] < 0).sum())
        by_symbol.append({
            "symbol": str(sym).replace("-USDT", ""),
            "pnl": s_pnl,
            "trades": s_cnt,
            "wins": s_wins,
            "losses": s_losses
        })
    by_symbol.sort(key=lambda x: x["pnl"], reverse=True)

    return {
        "status": "ok",
        "year": target_year,
        "month": target_month,
        "month_label": f"{target_year}年{target_month:02d}月度",
        "total_trades": n_valid,
        "raw_trades": len(month_df),
        "wins": wins,
        "losses": losses,
        "evens": evens,
        "win_rate": win_rate,
        "total_pnl": total_pnl,
        "gross_profit": gross_profit,
        "gross_loss": gross_loss,
        "profit_factor": pf,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "by_symbol": by_symbol
    }


def plot_monthly_performance(target_year: int = None, target_month: int = None) -> Optional[Path]:
    """指定年月（デフォルト: 前月）の月次パフォーマンスチャート（上段: 累積PnL, 下段: 日別損益バー）を生成する。"""
    trades = load_real_trades()
    if not trades:
        return None

    now_utc = datetime.now(timezone.utc)
    now_jst = now_utc.astimezone(timezone(timedelta(hours=9)))
    if target_year is None or target_month is None:
        first_of_this_month = now_jst.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        last_month_end = first_of_this_month - timedelta(days=1)
        target_year = last_month_end.year
        target_month = last_month_end.month

    target_prefix = f"{target_year:04d}-{target_month:02d}"

    df = pd.DataFrame(trades)
    df["timestamp_utc"] = _parse_utc_series(df["timestamp"])
    df = df.dropna(subset=["timestamp_utc"])
    df["dt_jst"] = df["timestamp_utc"].dt.tz_convert("Asia/Tokyo")
    df["date_jst"] = df["dt_jst"].dt.strftime("%Y-%m-%d")
    df["month_jst"] = df["dt_jst"].dt.strftime("%Y-%m")

    m_df = df[(df["month_jst"] == target_prefix) & (df["action"] == "CLOSE") & (df["pnl"] != 0)].copy()
    if m_df.empty:
        return None

    m_df = m_df.sort_values("timestamp_utc").reset_index(drop=True)
    m_df["cum_pnl"] = m_df["pnl"].cumsum()

    daily_pnl = m_df.groupby("date_jst")["pnl"].sum().reset_index()
    daily_pnl["dt"] = pd.to_datetime(daily_pnl["date_jst"])

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(11, 7.0), dpi=150, sharex=True, gridspec_kw={'height_ratios': [1.2, 1.0]})
    fig.patch.set_facecolor("#131722")
    ax1.set_facecolor("#1e222d")
    ax2.set_facecolor("#1e222d")

    ax1.plot(m_df["dt_jst"], m_df["cum_pnl"], marker='o', markersize=5, color='#29b6f6', linewidth=2.2, label='Cumulative Real PnL (USDT)')
    ax1.fill_between(m_df["dt_jst"], m_df["cum_pnl"], 0, color='#29b6f6', alpha=0.15)
    ax1.axhline(0, color="#787b86", linestyle="--", alpha=0.5)
    ax1.set_title(f"BingX Monthly Trading Performance ({target_year:04d}-{target_month:02d})", fontsize=13, color="#ffffff", pad=12, weight="bold")
    ax1.set_ylabel("Cumulative PnL (USDT)", fontsize=10, color="#b2b5be")
    ax1.tick_params(colors="#b2b5be", labelsize=9)
    ax1.grid(True, linestyle=':', color="#363c4e", alpha=0.7)
    ax1.legend(loc="upper left", facecolor="#1e222d", edgecolor="#363c4e", fontsize=9, labelcolor="#ffffff")

    colors = ['#26a69a' if p >= 0 else '#ef5350' for p in daily_pnl["pnl"]]
    bars = ax2.bar(daily_pnl["dt"], daily_pnl["pnl"], width=0.6, color=colors, alpha=0.85, zorder=3)
    ax2.axhline(0, color="#787b86", linestyle="--", alpha=0.5, zorder=2)
    ax2.set_ylabel("Daily PnL (USDT)", fontsize=10, color="#b2b5be")
    ax2.set_xlabel("Date (JST)", fontsize=10, color="#b2b5be")
    ax2.tick_params(colors="#b2b5be", labelsize=9)
    ax2.grid(True, linestyle=':', color="#363c4e", alpha=0.7)
    ax2.xaxis.set_major_formatter(mdates.DateFormatter('%m/%d'))

    for bar, val in zip(bars, daily_pnl["pnl"]):
        y_pos = bar.get_height()
        va = 'bottom' if y_pos >= 0 else 'top'
        c = '#26a69a' if y_pos >= 0 else '#ef5350'
        ax2.annotate(f"{val:+.2f}$",
                     xy=(bar.get_x() + bar.get_width() / 2, y_pos),
                     xytext=(0, 3 if y_pos >= 0 else -10),
                     textcoords="offset points",
                     ha='center', va=va,
                     fontsize=8.0, color=c, weight='bold')

    plt.tight_layout()
    monthly_chart_path = DATA_DIR / f"monthly_performance_{target_year}{target_month:02d}.png"
    plt.savefig(monthly_chart_path, dpi=150, facecolor=fig.get_facecolor(), edgecolor="none")
    plt.close(fig)
    plt.close('all')

    import gc
    gc.collect()
    print(f"[Real Trade Tracker] 月次パフォーマンスチャート生成完了: {monthly_chart_path}")
    return monthly_chart_path


def send_monthly_pnl_report_discord(target_year: int = None, target_month: int = None) -> bool:
    """指定年月（デフォルト: 前月）の月次レポートをDiscordへ送信する。"""
    try:
        from bingx5_46_3logic import discord
    except Exception:
        discord = None

    summary = get_monthly_performance_summary(target_year=target_year, target_month=target_month)
    if summary.get("status") != "ok":
        msg = f"📅 【月次確定トレードレポート】\n{summary.get('message', 'データなし')}"
        if discord:
            discord.print_log(msg)
        else:
            print(msg)
        return False

    pnl_sign = "+" if summary["total_pnl"] >= 0 else ""
    pf_str = f"{summary['profit_factor']:.2f}" if summary["profit_factor"] < 900 else "INF (無敗)"

    lines = [
        f"📅 **【BingX 月次確定トレードレポート ({summary['month_label']})】**",
        "```text",
        f"🗓 集計対象: {summary['month_label']} 全取引確定実績",
        f"🎯 総取引数: {summary['total_trades']} 件 ({summary['wins']}勝 {summary['losses']}敗 / 勝率 {summary['win_rate']:.1f}%)",
        f"💰 月間確定損益: {pnl_sign}${summary['total_pnl']:.2f} USDT",
        f"📈 損益因子 (PF): {pf_str} (総利益: +${summary['gross_profit']:.2f} / 総損失: -${summary['gross_loss']:.2f})",
        f"⚖ 平均利益: +${summary['avg_win']:.2f} / 平均損失: -${summary['avg_loss']:.2f}",
        "────────────────────────────────────────",
        "📌 銘柄別月間損益内訳:"
    ]

    for item in summary["by_symbol"][:10]:
        s_sign = "+" if item["pnl"] >= 0 else ""
        lines.append(f"  ・{item['symbol']:<7}: {s_sign}${item['pnl']:>6.2f} ({item['wins']}勝{item['losses']}敗 / 計{item['trades']}回)")

    if len(summary["by_symbol"]) > 10:
        lines.append(f"  ... 他 {len(summary['by_symbol']) - 10} 銘柄")

    lines.append("```")
    report_text = "\n".join(lines)

    print(report_text)
    if discord:
        discord.print_log(report_text, force_send=True)

    try:
        chart_file = plot_monthly_performance(target_year=summary["year"], target_month=summary["month"])
        if chart_file and chart_file.exists() and discord:
            discord.send_file(
                chart_file,
                f"📅 【月次実績】{summary['month_label']} 確定パフォーマンスチャート ({pnl_sign}${summary['total_pnl']:.2f} USDT / 勝率 {summary['win_rate']:.1f}%)"
            )
    except Exception as chart_err:
        print(f"[Real Trade Tracker] 月次チャート送信エラー: {chart_err}")

    return True


def check_and_send_monthly_report_on_first_day() -> bool:
    """毎月1日（JST）に自動実行される月次レポート判定。"""
    now_utc = datetime.now(timezone.utc)
    now_jst = now_utc.astimezone(timezone(timedelta(hours=9)))

    if now_jst.day != 1:
        return False

    first_of_this_month = now_jst.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last_month_end = first_of_this_month - timedelta(days=1)
    target_year = last_month_end.year
    target_month = last_month_end.month
    sent_key = f"{target_year:04d}-{target_month:02d}"

    sent_data = {}
    if MONTHLY_STATE_FILE.exists():
        try:
            with open(MONTHLY_STATE_FILE, "r", encoding="utf-8") as f:
                sent_data = json.load(f)
        except Exception:
            sent_data = {}

    if sent_data.get(sent_key):
        return False

    print(f"[Real Trade Tracker] 月初検知: {sent_key} の月次レポートを配信します。")
    success = send_monthly_pnl_report_discord(target_year=target_year, target_month=target_month)
    if success:
        sent_data[sent_key] = now_jst.isoformat()
        try:
            with open(MONTHLY_STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(sent_data, f, indent=2)
        except Exception as e:
            print(f"[Real Trade Tracker] 月次送信状態保存エラー: {e}")
        return True
    return False


def _compute_pf(pnls: list[float]) -> float:
    gross_win = sum(x for x in pnls if x > 0)
    gross_loss = abs(sum(x for x in pnls if x < 0))
    if gross_loss > 0:
        return gross_win / gross_loss
    return 99.0 if gross_win > 0 else 0.0


def build_daily_14d_comparison_report(
    days: int = 14,
    current_balance: Optional[float] = None,
    db_path: Optional[Path] = None,
    now_jst: Optional[datetime] = None,
    label: str = "日次 14日間レポート",
) -> Dict[str, Any]:
    """直近 days 日間（デフォルト14日間）の理論バックテスト vs 実運用実績の日別比較レポートを生成する。"""
    jst_tz = timezone(timedelta(hours=9))
    cur_jst = now_jst.astimezone(jst_tz) if now_jst is not None else datetime.now(jst_tz)
    span_days = max(1, int(days))
    end_date = cur_jst.date()
    start_date = end_date - timedelta(days=span_days - 1)
    start_str = start_date.strftime("%Y-%m-%d")
    end_str = end_date.strftime("%Y-%m-%d")

    # 1. 実運用トレード集計 (JST日付別)
    real_daily: Dict[str, Dict[str, Any]] = {}
    real_pnls: list[float] = []
    trades = load_real_trades()
    if trades:
        df_real = pd.DataFrame(trades)
        if not df_real.empty and {"timestamp", "action", "pnl"}.issubset(df_real.columns):
            if "note" in df_real.columns:
                df_real = df_real[~df_real["note"].astype(str).str.contains("test_exit", case=False, na=False)]
            df_real = df_real[df_real["action"] == "CLOSE"].copy()
            if not df_real.empty:
                ts_utc = _parse_utc_series(df_real["timestamp"])
                df_real = df_real.loc[ts_utc.notna()].copy()
                ts_jst = ts_utc.loc[ts_utc.notna()].dt.tz_convert("Asia/Tokyo")
                df_real["date_jst"] = ts_jst.dt.strftime("%Y-%m-%d")
                df_real = df_real[(df_real["date_jst"] >= start_str) & (df_real["date_jst"] <= end_str)]
                for d_str, grp in df_real.groupby("date_jst", sort=True):
                    p_list = [float(x) for x in grp["pnl"].tolist()]
                    real_pnls.extend(p_list)
                    real_daily[d_str] = {
                        "trades": len(p_list),
                        "wins": sum(1 for x in p_list if x > 0),
                        "losses": sum(1 for x in p_list if x <= 0),
                        "pnl": sum(p_list),
                    }

    # 2. バックテスト理論集計 (データレイク最新仕様: 15銘柄以上時は F7 Two-Pillar、小規模DBは旧互換セル再現)
    bt_daily: Dict[str, Dict[str, Any]] = {}
    day_regime_label: Dict[str, str] = {}
    bt_metrics: Optional[Dict[str, Any]] = None
    bt_note = "※BT: F7 Two-Pillar 14日ポートフォリオ再現(2枠/CB-$1.50/0.08%手数料)"
    try:
        from lake_store import LakeStore
        from symbol_universe import LAKE_UNIVERSE_SYMBOLS, BENCHMARK_SYMBOL, normalize_symbol
        from lake_backtest_engine import (
            WalkForwardConfig,
            build_portfolio_params_map_from_cells,
            compute_hourly_regime_series_from_lake,
            simulate_portfolio_on_window,
        )
        lake = LakeStore(db_path=db_path)
        win_start_utc = int(datetime.combine(start_date, datetime.min.time(), tzinfo=jst_tz).timestamp())
        btc_st = lake.get_candle_stats(normalize_symbol(BENCHMARK_SYMBOL), "5m")
        btc_max_ts = int(btc_st.get("max_ts_utc") or 0)
        f7_1h_syms = 0
        for u_sym in LAKE_UNIVERSE_SYMBOLS:
            df_u = lake.load_candles(normalize_symbol(u_sym), "1h", cutoff_utc=int(cur_jst.timestamp()), start_utc=win_start_utc - 20 * 86400, limit=30)
            if not df_u.empty and len(df_u) >= 24:
                f7_1h_syms += 1

        if f7_1h_syms >= 15 and btc_max_ts > win_start_utc:
            from lake_live_bridge import _ensure_30m_candles_in_lake
            from strategy_f7_two_pillar import F7_MODE_NAME, simulate_f7_portfolio_from_lake
            win_end_utc = max(win_start_utc + 300, min(int(cur_jst.timestamp()), btc_max_ts + 300))
            _ensure_30m_candles_in_lake(lake, cutoff_utc=win_end_utc)
            hourly_map, _ = compute_hourly_regime_series_from_lake(
                lake, win_start_utc, win_end_utc, use_point_in_time_regime=True, gil_yield_sec=0.005
            )
            f7_res = simulate_f7_portfolio_from_lake(
                lake=lake,
                start_utc=win_start_utc,
                end_utc=win_end_utc,
                max_pos=2,
                fee_rate=0.0008,
                daily_cb_limit=1.50,
                hourly_regime_map=hourly_map,
                gil_yield_sec=0.005,
            )
            bt_note = f"※BT: {F7_MODE_NAME} 14日ポートフォリオ再現(2枠/CB-$1.50/0.08%手数料)"
            tr_list = f7_res.get("trades") or []
            bt_wins = sum(1 for t in tr_list if float(t.get("net_pnl", 0.0)) > 0.0)
            bt_metrics = {
                "trades": int(f7_res.get("n", len(tr_list))),
                "wins": int(bt_wins),
                "win_rate": float(f7_res.get("wr", 0.0)),
                "net_pnl": float(f7_res.get("net_pnl", 0.0)),
                "pf": float(f7_res.get("pf", 0.0)),
                "max_dd": float(f7_res.get("max_dd", 0.0)),
            }
            for tr in tr_list:
                d_str = datetime.fromtimestamp(int(tr["exit_ts"]), tz=timezone.utc).astimezone(jst_tz).strftime("%Y-%m-%d")
                rec = bt_daily.setdefault(d_str, {"trades": 0, "wins": 0, "losses": 0, "pnl": 0.0})
                pnl_v = float(tr["net_pnl"])
                rec["trades"] += 1
                if pnl_v > 0:
                    rec["wins"] += 1
                else:
                    rec["losses"] += 1
                rec["pnl"] += pnl_v
            for ts_hr in sorted(hourly_map.keys()):
                dt_hr = datetime.fromtimestamp(int(ts_hr), tz=timezone.utc).astimezone(jst_tz)
                d_str = dt_hr.strftime("%Y-%m-%d")
                snap = hourly_map[ts_hr]
                reg_ch = str(snap.get("overall_regime", "?"))[:1]
                pat = str(snap.get("regime_pattern", ""))
                if dt_hr.hour == 12 or d_str not in day_regime_label:
                    day_regime_label[d_str] = f"{reg_ch}{pat}"
        else:
            bt_note = "※BT: 最新OOS適格セル14日ポートフォリオ再現(方向別/NY含/2枠/CB-$1.50/0.08%手数料)"
            latest_run = None
            with lake._conn(write=False) as conn:
                row = conn.execute(
                    "SELECT run_id, data_cutoff_utc FROM backtest_runs ORDER BY rowid DESC LIMIT 1"
                ).fetchone()
                if row is not None:
                    latest_run = {"run_id": row["run_id"], "data_cutoff_utc": int(row["data_cutoff_utc"])}
            if latest_run is not None:
                cells = lake.get_cells_for_run(latest_run["run_id"])
                if cells:
                    ranked_syms, sym_map = build_portfolio_params_map_from_cells(cells)
                    win_end_utc = max(win_start_utc + 300, min(int(cur_jst.timestamp()), latest_run["data_cutoff_utc"]))
                    hourly_map, pit_ok = compute_hourly_regime_series_from_lake(
                        lake, win_start_utc, win_end_utc, use_point_in_time_regime=True, gil_yield_sec=0.005
                    )
                    cfg = WalkForwardConfig(allow_ny_session=True, gil_yield_sec=0.005)
                    bt_res = simulate_portfolio_on_window(
                        lake=lake,
                        symbol_params_map=sym_map,
                        ranked_symbols=ranked_syms,
                        hourly_regime_map=hourly_map if pit_ok else None,
                        win_start_utc=win_start_utc,
                        win_end_utc=win_end_utc,
                        cfg=cfg,
                    )
                    bt_metrics = bt_res["metrics"]
                    for tr in bt_res["sim_trades"]:
                        if tr.get("fill_ts_utc") is None or tr.get("exit_ts_utc") is None:
                            continue
                        d_str = datetime.fromtimestamp(int(tr["exit_ts_utc"]), tz=timezone.utc).astimezone(jst_tz).strftime("%Y-%m-%d")
                        rec = bt_daily.setdefault(d_str, {"trades": 0, "wins": 0, "losses": 0, "pnl": 0.0})
                        pnl_v = float(tr["net_pnl"])
                        rec["trades"] += 1
                        if pnl_v > 0:
                            rec["wins"] += 1
                        else:
                            rec["losses"] += 1
                        rec["pnl"] += pnl_v
                    for ts_hr in sorted(hourly_map.keys()):
                        dt_hr = datetime.fromtimestamp(int(ts_hr), tz=timezone.utc).astimezone(jst_tz)
                        d_str = dt_hr.strftime("%Y-%m-%d")
                        snap = hourly_map[ts_hr]
                        reg_ch = str(snap.get("overall_regime", "?"))[:1]
                        pat = str(snap.get("regime_pattern", ""))
                        if dt_hr.hour == 12 or d_str not in day_regime_label:
                            day_regime_label[d_str] = f"{reg_ch}{pat}"
    except Exception as bt_err:
        bt_note = f"※BT集計スキップ: {bt_err}"

    # 3. テーブル整形
    rows_text: list[str] = []
    bt_cum = 0.0
    real_cum = 0.0
    cur_d = start_date
    daily_rows: list[Dict[str, Any]] = []
    while cur_d <= end_date:
        ds = cur_d.strftime("%Y-%m-%d")
        mmdd = cur_d.strftime("%m/%d")
        b = bt_daily.get(ds, {"trades": 0, "wins": 0, "losses": 0, "pnl": 0.0})
        r = real_daily.get(ds, {"trades": 0, "wins": 0, "losses": 0, "pnl": 0.0})
        bt_cum += float(b["pnl"])
        real_cum += float(r["pnl"])
        reg_lbl = day_regime_label.get(ds, "-")
        daily_rows.append({
            "date": ds,
            "mmdd": mmdd,
            "bt_trades": b["trades"],
            "bt_pnl": round(b["pnl"], 4),
            "bt_cum": round(bt_cum, 4),
            "real_trades": r["trades"],
            "real_pnl": round(r["pnl"], 4),
            "real_cum": round(real_cum, 4),
            "regime": reg_lbl,
        })
        rows_text.append(
            f"{mmdd} | {b['trades']:2d} {b['pnl']:+6.2f} {bt_cum:+6.2f} | "
            f"{r['trades']:2d} {r['pnl']:+6.2f} {real_cum:+6.2f} | {reg_lbl}"
        )
        cur_d += timedelta(days=1)

    r_cnt = len(real_pnls)
    r_wins = sum(1 for x in real_pnls if x > 0)
    r_losses = r_cnt - r_wins
    r_wr = (r_wins / r_cnt * 100.0) if r_cnt > 0 else 0.0
    r_net = sum(real_pnls)
    r_pf = _compute_pf(real_pnls)

    bal_line = f"💰 残高: ${float(current_balance):,.2f} | " if current_balance is not None else ""
    if bt_metrics is not None:
        bt_line = (
            f"📊 理論BT({span_days}日): {bt_metrics['trades']}回 "
            f"({bt_metrics['wins']}勝{bt_metrics['trades'] - bt_metrics['wins']}敗/{bt_metrics['win_rate']:.1f}%) "
            f"| ${bt_metrics['net_pnl']:+.2f} | PF {bt_metrics['pf']:.2f} | DD ${bt_metrics['max_dd']:.2f}"
        )
    else:
        bt_line = f"📊 理論BT({span_days}日): データなし"

    real_line = (
        f"🎯 実運用({span_days}日): {r_cnt}回 ({r_wins}勝{r_losses}敗/{r_wr:.1f}%) "
        f"| ${r_net:+.2f} | PF {r_pf:.2f}"
    )

    divider = "─────────────────────────────────────────────────────────"
    report_lines = [
        f"📅 **【BingX {label} (BT vs 実運用 / {end_str})】**",
        f"{bal_line}対象: {start_date.strftime('%m/%d')}〜{end_date.strftime('%m/%d')} (JST)",
        bt_line,
        real_line,
        "```text",
        "日付  | BT 数   PnL   累計  | 実 数   PnL   累計  | 地合い",
        divider,
        *rows_text,
        divider,
        bt_note,
        "```",
    ]
    return {
        "date_str": end_str,
        "label": label,
        "span_days": span_days,
        "start_date_str": start_str,
        "end_date_str": end_str,
        "start_mmdd": start_date.strftime("%m/%d"),
        "end_mmdd": end_date.strftime("%m/%d"),
        "current_balance": float(current_balance) if current_balance is not None else None,
        "bt_note": bt_note,
        "report_text": "\n".join(report_lines),
        "bt_metrics": bt_metrics,
        "real_summary": {
            "trades": r_cnt,
            "wins": r_wins,
            "losses": r_losses,
            "win_rate": round(r_wr, 1),
            "net_pnl": round(r_net, 4),
            "pf": round(r_pf, 2),
        },
        "daily_rows": daily_rows,
    }


def plot_daily_14d_comparison_chart(
    report: Dict[str, Any],
    output_path: Optional[Path] = None,
) -> Optional[Path]:
    """直近14日間の理論BT vs 実運用 日別・累積PnL比較チャートを白ベース(#ffffff)で生成する。"""
    import gc

    daily_rows = report.get("daily_rows") if isinstance(report, dict) else None
    if not daily_rows:
        return None

    out_path = Path(output_path) if output_path is not None else DAILY_14D_CHART_FILE
    out_path.parent.mkdir(parents=True, exist_ok=True)

    n_days = len(daily_rows)
    x = np.arange(n_days, dtype=float)
    bt_cums = [float(r.get("bt_cum", 0.0)) for r in daily_rows]
    real_cums = [float(r.get("real_cum", 0.0)) for r in daily_rows]
    bt_pnls = [float(r.get("bt_pnl", 0.0)) for r in daily_rows]
    real_pnls = [float(r.get("real_pnl", 0.0)) for r in daily_rows]

    start_mmdd = str(report.get("start_mmdd") or daily_rows[0].get("mmdd") or str(daily_rows[0].get("date", ""))[5:].replace("-", "/"))
    end_mmdd = str(report.get("end_mmdd") or daily_rows[-1].get("mmdd") or str(daily_rows[-1].get("date", ""))[5:].replace("-", "/"))
    label = str(report.get("label") or "日次 14日間レポート")

    bt_metrics = report.get("bt_metrics")
    real_summary = report.get("real_summary") or {}
    cur_bal = report.get("current_balance")
    bt_note = str(report.get("bt_note") or "")

    if isinstance(bt_metrics, dict):
        bt_losses = int(bt_metrics.get("trades", 0)) - int(bt_metrics.get("wins", 0))
        bt_sub = (
            f"理論BT: {bt_metrics['trades']}回 ({bt_metrics['wins']}勝{bt_losses}敗/{bt_metrics['win_rate']:.1f}%) "
            f"{bt_metrics['net_pnl']:+.2f} USDT (PF {bt_metrics['pf']:.2f} / DD {bt_metrics['max_dd']:.2f})"
        )
    else:
        bt_sub = "理論BT: データなし"

    real_sub = (
        f"実運用: {real_summary.get('trades', 0)}回 "
        f"({real_summary.get('wins', 0)}勝{real_summary.get('losses', 0)}敗/{real_summary.get('win_rate', 0.0):.1f}%) "
        f"{real_summary.get('net_pnl', 0.0):+.2f} USDT (PF {real_summary.get('pf', 0.0):.2f})"
    )
    bal_sub = f"   |   残高: ${float(cur_bal):,.2f} USDT" if (cur_bal is not None and float(cur_bal) > 0) else ""
    subtitle_str = f"{bt_sub}   |   {real_sub}{bal_sub}"

    fig, (ax1, ax2) = plt.subplots(
        2, 1, figsize=(12.5, 7.8),
        gridspec_kw={"height_ratios": [1.35, 1.0]},
        sharex=True,
    )
    try:
        fig.patch.set_facecolor("#ffffff")
        for ax in (ax1, ax2):
            ax.set_facecolor("#ffffff")
            ax.grid(True, axis="y", color="#e5e7eb", linestyle="--", linewidth=0.8, alpha=0.95)
            ax.set_axisbelow(True)
            ax.spines["top"].set_visible(False)
            ax.spines["right"].set_visible(False)
            ax.spines["left"].set_color("#cbd5e1")
            ax.spines["bottom"].set_color("#cbd5e1")
            ax.tick_params(colors="#374151", labelsize=9.0)
            ax.axhline(0.0, color="#94a3b8", linewidth=1.0, linestyle="-", zorder=2)

        fig.suptitle(
            f"BingX {label} : 理論バックテスト vs 実運用 ({start_mmdd}〜{end_mmdd} JST)",
            fontsize=13.5, fontweight="bold", color="#111827", y=0.975,
        )
        fig.text(0.5, 0.928, subtitle_str, ha="center", va="top", fontsize=9.6, color="#374151")

        # 上段: 累積PnL推移
        ax1.plot(
            x, bt_cums, color="#2563eb", linewidth=2.4, marker="o", markersize=5.5,
            markerfacecolor="#ffffff", markeredgewidth=1.8, label="理論BT 累計PnL (USDT)", zorder=4,
        )
        ax1.fill_between(x, 0.0, bt_cums, color="#3b82f6", alpha=0.08, zorder=1)
        ax1.plot(
            x, real_cums, color="#059669", linewidth=2.4, marker="s", markersize=5.2,
            markerfacecolor="#ffffff", markeredgewidth=1.8, label="実運用 累計PnL (USDT)", zorder=5,
        )
        ax1.fill_between(x, 0.0, real_cums, color="#10b981", alpha=0.08, zorder=1)

        cum_all = bt_cums + real_cums + [0.0]
        cum_min, cum_max = min(cum_all), max(cum_all)
        cum_span = max(0.2, cum_max - cum_min)
        cum_pad = max(0.12, cum_span * 0.22)
        ax1.set_ylim(cum_min - cum_pad * 0.6, cum_max + cum_pad)
        ax1.set_xlim(-0.6, (n_days - 1) + 1.25)

        bt_last = bt_cums[-1]
        real_last = real_cums[-1]
        if abs(bt_last - real_last) < cum_span * 0.14:
            bt_dy, real_dy = (9, -9) if bt_last >= real_last else (-9, 9)
        else:
            bt_dy, real_dy = (0, 0)

        ax1.annotate(
            f"BT {bt_last:+.2f}", xy=(x[-1], bt_last), xytext=(8, bt_dy),
            textcoords="offset points", ha="left", va="center", fontsize=8.8, fontweight="bold",
            color="#1d4ed8",
            bbox=dict(boxstyle="round,pad=0.22", facecolor="#eff6ff", edgecolor="#93c5fd", alpha=0.95),
            zorder=6,
        )
        ax1.annotate(
            f"実 {real_last:+.2f}", xy=(x[-1], real_last), xytext=(8, real_dy),
            textcoords="offset points", ha="left", va="center", fontsize=8.8, fontweight="bold",
            color="#047857",
            bbox=dict(boxstyle="round,pad=0.22", facecolor="#ecfdf5", edgecolor="#6ee7b7", alpha=0.95),
            zorder=6,
        )
        ax1.set_ylabel("累積損益 (USDT)", fontsize=10.0, color="#1f2937", fontweight="bold")
        ax1.legend(loc="upper left", facecolor="#ffffff", edgecolor="#d1d5db", framealpha=0.95, fontsize=9.2)

        # 下段: 日別PnL並列棒グラフ + 地合いラベル
        bar_w = 0.35
        bar_offset = 0.19
        ax2.bar(
            x - bar_offset, bt_pnls, width=bar_w, color="#2563eb", edgecolor="#1d4ed8",
            linewidth=0.6, alpha=0.86, label="理論BT 日別PnL", zorder=3,
        )
        ax2.bar(
            x + bar_offset, real_pnls, width=bar_w, color="#10b981", edgecolor="#047857",
            linewidth=0.6, alpha=0.86, label="実運用 日別PnL", zorder=3,
        )

        bar_all = bt_pnls + real_pnls + [0.0]
        b_min, b_max = min(bar_all), max(bar_all)
        b_pad = max(0.08, (b_max - b_min) * 0.28)
        y2_min = min(0.0, b_min) - b_pad
        y2_max = max(0.0, b_max) + b_pad
        ax2.set_ylim(y2_min, y2_max)
        if y2_min < 0.0:
            ax2.axhspan(y2_min, 0.0, color="#fef2f2", alpha=0.55, zorder=0)

        for xi, bv, rv in zip(x, bt_pnls, real_pnls):
            if abs(bv) >= 0.005:
                ax2.annotate(
                    f"{bv:+.2f}",
                    xy=(xi - bar_offset, bv),
                    xytext=(0, 3 if bv >= 0 else -3),
                    textcoords="offset points",
                    ha="center",
                    va="bottom" if bv >= 0 else "top",
                    fontsize=7.2,
                    color="#1e40af",
                    zorder=5,
                )
            if abs(rv) >= 0.005:
                ax2.annotate(
                    f"{rv:+.2f}",
                    xy=(xi + bar_offset, rv),
                    xytext=(0, 3 if rv >= 0 else -3),
                    textcoords="offset points",
                    ha="center",
                    va="bottom" if rv >= 0 else "top",
                    fontsize=7.2,
                    color="#065f46",
                    zorder=5,
                )

        tick_labels = []
        for r in daily_rows:
            mmdd_lbl = r.get("mmdd") or str(r.get("date", ""))[5:].replace("-", "/")
            reg_lbl = str(r.get("regime", "-"))
            tick_labels.append(f"{mmdd_lbl}\n{reg_lbl}")
        ax2.set_xticks(x)
        ax2.set_xticklabels(tick_labels, fontsize=8.0, color="#374151")
        ax2.set_ylabel("日別損益 (USDT)", fontsize=10.0, color="#1f2937", fontweight="bold")
        ax2.legend(loc="upper left", ncol=2, facecolor="#ffffff", edgecolor="#d1d5db", framealpha=0.95, fontsize=8.8)

        fig.text(0.015, 0.012, bt_note, fontsize=8.0, color="#6b7280")
        fig.subplots_adjust(left=0.075, right=0.975, top=0.875, bottom=0.115, hspace=0.14)
        fig.savefig(str(out_path), dpi=150, facecolor="#ffffff", edgecolor="none")
    finally:
        plt.close(fig)
        plt.close("all")
        gc.collect()

    return out_path if out_path.exists() else None


def check_and_send_daily_14d_report(
    current_balance: Optional[float] = None,
    db_path: Optional[Path] = None,
    force: bool = False,
    send_hour_jst: int = 9,
    exact_hour: bool = True,
    mark_daily_sent: bool = True,
    label: str = "日次 14日間レポート",
    now_jst: Optional[datetime] = None,
    chart_output_path: Optional[Path] = None,
) -> bool:
    """直近14日間のBT vs 実運用比較レポート＆白ベースグラフをDiscord＆ログへ送信する（日次09:00 JST 1日1回＋起動時単発対応）。"""
    jst_tz = timezone(timedelta(hours=9))
    cur_jst = now_jst.astimezone(jst_tz) if now_jst is not None else datetime.now(jst_tz)
    if not force:
        if exact_hour:
            if cur_jst.hour != int(send_hour_jst):
                return False
        elif cur_jst.hour < int(send_hour_jst):
            return False

    sent_key = cur_jst.strftime("%Y-%m-%d")
    sent_data: Dict[str, str] = {}
    if DAILY_14D_REPORT_STATE_FILE.exists():
        try:
            with open(DAILY_14D_REPORT_STATE_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    sent_data = loaded
        except Exception:
            sent_data = {}

    if not force and sent_data.get(sent_key):
        return False

    report = build_daily_14d_comparison_report(
        days=14, current_balance=current_balance, db_path=db_path, now_jst=cur_jst, label=label
    )
    report_text = report["report_text"]

    chart_path: Optional[Path] = None
    try:
        chart_path = plot_daily_14d_comparison_chart(report, output_path=chart_output_path)
    except Exception as chart_err:
        print(f"[Real Trade Tracker] 14日比較グラフ生成エラー: {chart_err}")

    try:
        from bingx5_46_3logic import discord
    except Exception:
        discord = None

    if discord:
        discord.print_log(report_text, force_send=True)
        if chart_path and chart_path.exists():
            try:
                caption = (
                    f"📈 【BingX {label}】理論BT vs 実運用 14日間比較グラフ "
                    f"({report['start_mmdd']}〜{report['end_mmdd']} JST)"
                )
                discord.send_file(chart_path, caption)
            except Exception as send_err:
                print(f"[Real Trade Tracker] 14日比較グラフ送信エラー: {send_err}")
    else:
        print(report_text)

    if mark_daily_sent:
        sent_data[sent_key] = cur_jst.isoformat()
        if len(sent_data) > 30:
            for old_k in sorted(sent_data.keys())[:-30]:
                sent_data.pop(old_k, None)
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            with open(DAILY_14D_REPORT_STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(sent_data, f, indent=2, ensure_ascii=False)
        except Exception as e:
            print(f"[Real Trade Tracker] 日次14日レポート状態保存エラー: {e}")

    return True


def compute_volume_profile_bands(df: pd.DataFrame, period: int = 48, value_area_pct: float = 0.70, num_bins: int = 80) -> pd.DataFrame:
    """ローソク足データに時系列の VAH, VAL, POC (Volume Profile履歴バンド) を計算・付与する"""
    df = df.copy()
    n = len(df)
    if n == 0:
        return df

    poc_arr = np.full(n, np.nan)
    vah_arr = np.full(n, np.nan)
    val_arr = np.full(n, np.nan)

    highs = df['high'].astype(float).values
    lows = df['low'].astype(float).values
    closes = df['close'].astype(float).values
    opens = df['open'].astype(float).values if 'open' in df.columns else closes
    volumes = df['volume'].astype(float).values if 'volume' in df.columns else np.ones(n)

    min_required = min(5, period)

    for i in range(min_required, n):
        start_idx = max(0, i - period + 1)
        w_highs = highs[start_idx:i+1]
        w_lows = lows[start_idx:i+1]
        w_closes = closes[start_idx:i+1]
        w_opens = opens[start_idx:i+1]
        w_volumes = volumes[start_idx:i+1]

        if len(w_highs) == 0 or len(w_lows) == 0:
            poc_arr[i] = closes[i]
            vah_arr[i] = closes[i]
            val_arr[i] = closes[i]
            continue

        p_max = w_highs.max()
        p_min = w_lows.min()

        if p_max <= p_min or np.isnan(p_max) or np.isnan(p_min):
            poc_arr[i] = closes[i]
            vah_arr[i] = closes[i]
            val_arr[i] = closes[i]
            continue

        price_bins = np.linspace(p_min, p_max, num_bins + 1)
        bin_centers = (price_bins[:-1] + price_bins[1:]) / 2

        body_lows = np.minimum(w_opens, w_closes)
        body_highs = np.maximum(w_opens, w_closes)

        w_h_2d = w_highs[:, np.newaxis]
        w_l_2d = w_lows[:, np.newaxis]
        w_bh_2d = body_highs[:, np.newaxis]
        w_bl_2d = body_lows[:, np.newaxis]
        w_v_2d = w_volumes[:, np.newaxis]

        bin_lows_2d = price_bins[:-1][np.newaxis, :]
        bin_highs_2d = price_bins[1:][np.newaxis, :]

        full_overlap = np.maximum(0.0, np.minimum(w_h_2d, bin_highs_2d) - np.maximum(w_l_2d, bin_lows_2d))
        full_range = np.maximum(w_h_2d - w_l_2d, 1e-12)
        full_ratio = full_overlap / full_range

        body_overlap = np.maximum(0.0, np.minimum(w_bh_2d, bin_highs_2d) - np.maximum(w_bl_2d, bin_lows_2d))
        body_range = np.maximum(w_bh_2d - w_bl_2d, 1e-12)
        body_ratio = body_overlap / body_range

        has_body = (body_highs - body_lows) > 1e-12
        has_body_2d = has_body[:, np.newaxis]

        eff_ratio = np.where(has_body_2d, 0.60 * body_ratio + 0.40 * full_ratio, full_ratio)
        vol_profile = (w_v_2d * eff_ratio).sum(axis=0)

        total_vol = vol_profile.sum()
        if total_vol <= 0:
            poc_arr[i] = closes[i]
            vah_arr[i] = closes[i]
            val_arr[i] = closes[i]
            continue

        poc_idx = int(np.argmax(vol_profile))
        poc_price = bin_centers[poc_idx]

        target_vol = total_vol * value_area_pct
        accum_vol = vol_profile[poc_idx]

        up_idx = poc_idx + 1
        down_idx = poc_idx - 1

        while accum_vol < target_vol and (up_idx < num_bins or down_idx >= 0):
            up_vol = vol_profile[up_idx] if up_idx < num_bins else 0.0
            down_vol = vol_profile[down_idx] if down_idx >= 0 else 0.0

            if up_vol >= down_vol and up_idx < num_bins:
                accum_vol += up_vol
                up_idx += 1
            elif down_idx >= 0:
                accum_vol += down_vol
                down_idx -= 1
            elif up_idx < num_bins:
                accum_vol += up_vol
                up_idx += 1
            else:
                break

        vah_idx = min(num_bins - 1, max(0, up_idx - 1))
        val_idx = max(0, min(num_bins - 1, down_idx + 1))

        poc_arr[i] = poc_price
        vah_arr[i] = bin_centers[vah_idx]
        val_arr[i] = bin_centers[val_idx]

    df['POC'] = pd.Series(poc_arr, index=df.index).ffill().bfill()
    df['VAH'] = pd.Series(vah_arr, index=df.index).ffill().bfill()
    df['VAL'] = pd.Series(val_arr, index=df.index).ffill().bfill()
    return df


def _draw_candles_and_vp(ax, plot_df: pd.DataFrame):
    """ローソク足と VAH/VAL/POC 履歴バンドを描画する共通描画ロジック"""
    x_indices = np.arange(len(plot_df))
    width = 0.6

    has_vp = all(col in plot_df.columns for col in ['VAH', 'VAL', 'POC'])
    if has_vp:
        vah_s = plot_df['VAH'].values
        val_s = plot_df['VAL'].values
        poc_s = plot_df['POC'].values

        ax.fill_between(x_indices, val_s, vah_s, color="#ff9800", alpha=0.10, label="Value Area (VAH-VAL)", zorder=1)
        ax.plot(x_indices, vah_s, color="#ff9800", linestyle="--", linewidth=1.4, alpha=0.85, label="VAH Band (Resistance)", zorder=2)
        ax.plot(x_indices, poc_s, color="#29b6f6", linestyle="-.", linewidth=1.3, alpha=0.85, label="POC Band (Value Center)", zorder=2)
        ax.plot(x_indices, val_s, color="#ab47bc", linestyle="--", linewidth=1.4, alpha=0.85, label="VAL Band (Support/SL)", zorder=2)

    for i, row in plot_df.iterrows():
        op = float(row["open"])
        hi = float(row["high"])
        lo = float(row["low"])
        cl = float(row["close"])

        color = "#26a69a" if cl >= op else "#ef5350"
        ax.plot([i, i], [lo, hi], color=color, linewidth=1.2, zorder=3)
        body_bottom = min(op, cl)
        body_height = abs(cl - op)
        if body_height == 0:
            body_height = (hi - lo) * 0.01 if hi != lo else 0.0001
        rect = plt.Rectangle((i - width / 2, body_bottom), width, body_height,
                             facecolor=color, edgecolor=color, zorder=4)
        ax.add_patch(rect)

    return x_indices


def _setup_time_axis(ax, plot_df: pd.DataFrame, x_indices, right_margin_bars: int = 7):
    """X軸の目盛りと日時フォーマット設定（右側余白対応）"""
    n_bars = len(plot_df)
    step = max(1, n_bars // 8)
    tick_indices = list(range(0, n_bars, step))
    last_idx = n_bars - 1
    if last_idx not in tick_indices:
        tick_indices.append(last_idx)

    tick_labels = [plot_df.iloc[idx]["dt"].strftime("%m/%d %H:%M") for idx in tick_indices]
    ax.set_xticks(tick_indices)
    ax.set_xticklabels(tick_labels, rotation=20, ha="right", color="#b2b5be", fontsize=8)
    ax.tick_params(axis="y", colors="#b2b5be", labelsize=8)
    ax.grid(True, linestyle=":", color="#363c4e", alpha=0.6)
    ax.set_xlim(-0.8, n_bars - 1 + right_margin_bars)


def plot_entry_chart(
    symbol: str,
    df: pd.DataFrame,
    entry_price: float,
    vah: float = None,
    val: float = None,
    poc: float = None,
    strategy_name: str = "",
    whale_signal: str = "",
    whale_flow: float = 0.0,
    lookback_bars: int = 48,
    interval_label: str = "",
    side: str = "LONG",
) -> Optional[Path]:
    """新規エントリー時点のローソク足とVolume Profile(VAH/VAL/POC)履歴バンド、エントリーポイントを描画して保存する"""
    if df is None or df.empty:
        return None

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    out_file = DATA_DIR / f"entry_chart_{symbol}.png"

    work_df = df.copy()
    if not all(col in work_df.columns for col in ['VAH', 'VAL', 'POC']):
        work_df = compute_volume_profile_bands(work_df, period=lookback_bars)

    plot_df = work_df.tail(lookback_bars).reset_index(drop=True)
    if len(plot_df) == 0:
        return None

    if "timestamp" in plot_df.columns:
        plot_df["dt"] = _parse_utc_series(plot_df["timestamp"])
    elif "date" in plot_df.columns:
        plot_df["dt"] = _parse_utc_series(plot_df["date"])
    else:
        plot_df["dt"] = pd.date_range(end=pd.Timestamp.now(tz="UTC"), periods=len(plot_df), freq="5min")

    plot_df["dt"] = plot_df["dt"].dt.tz_convert("Asia/Tokyo")

    if not interval_label and len(plot_df) >= 2:
        try:
            diff_sec = (plot_df["dt"].iloc[-1] - plot_df["dt"].iloc[-2]).total_seconds()
            diff_min = int(round(diff_sec / 60))
            if diff_min in (5, 15, 30):
                interval_label = f"{diff_min}m"
            elif diff_min == 60:
                interval_label = "1h"
            elif diff_min > 0:
                interval_label = f"{diff_min}m"
        except Exception:
            pass

    fig, ax = plt.subplots(figsize=(12, 6.5), dpi=150)
    fig.patch.set_facecolor("#131722")
    ax.set_facecolor("#1e222d")

    x_indices = _draw_candles_and_vp(ax, plot_df)

    is_short = (str(side).upper() == "SHORT")
    marker_color = "#ff5252" if is_short else "#00e676"
    marker_sym = "v" if is_short else "^"
    annot_tag = "▼ SHORT ENTRY" if is_short else "▲ LONG ENTRY"
    box_bg = "#b71c1c" if is_short else "#1b5e20"
    side_label_str = "SHORT" if is_short else "LONG"

    last_idx = len(plot_df) - 1
    ax.scatter([last_idx], [entry_price], color=marker_color, s=180, marker=marker_sym, edgecolors="#ffffff", linewidths=1.5, zorder=6, label=f"{side_label_str} Entry Point @ ${entry_price:.4f}")

    price_str = f"${entry_price:.6f}" if entry_price < 1 else f"${entry_price:.4f}"
    ax.annotate(
        f" {annot_tag}\n {price_str}",
        xy=(last_idx, entry_price),
        xytext=(last_idx + 1.2, entry_price),
        arrowprops=dict(
            arrowstyle="->",
            facecolor=marker_color,
            edgecolor=marker_color,
            lw=1.5,
            shrinkA=3,
            shrinkB=5
        ),
        bbox=dict(boxstyle="round,pad=0.5", facecolor=box_bg, edgecolor=marker_color, alpha=0.95),
        fontsize=9,
        color="#ffffff",
        weight="bold",
        verticalalignment="center",
        zorder=7
    )

    _setup_time_axis(ax, plot_df, x_indices, right_margin_bars=8)

    inv_str = f" [{interval_label}]" if interval_label else ""
    whale_str = f" | Whale: {whale_signal} ({whale_flow:+,.0f} USD)" if whale_signal else ""
    strat_str = f" | Strat: {strategy_name}" if strategy_name else ""
    title_price_str = f"{entry_price:.6f} USDT" if entry_price < 1 else f"{entry_price:.4f} USDT"

    ax.set_title(
        f"[NEW ENTRY] {symbol} ({side_label_str}){inv_str} - Execution & Volume Profile Bands\nEntry Price: {title_price_str}{strat_str}{whale_str}",
        fontsize=11,
        color="#ffffff",
        weight="bold",
        pad=15
    )

    ax.margins(y=0.08)
    ax.legend(loc="upper left", facecolor="#1e222d", edgecolor="#363c4e", fontsize=8, labelcolor="#ffffff", framealpha=0.75)
    plt.tight_layout()

    plt.savefig(out_file, dpi=150, facecolor=fig.get_facecolor(), edgecolor="none")

    try:
        CHARTS_DIR.mkdir(parents=True, exist_ok=True)
        now_str = datetime.now(timezone.utc).astimezone().strftime("%Y%m%d_%H%M%S")
        archive_file = CHARTS_DIR / f"{now_str}_ENTRY_{symbol}.png"
        plt.savefig(archive_file, dpi=150, facecolor=fig.get_facecolor(), edgecolor="none", bbox_inches="tight")
    except Exception:
        pass

    plt.close(fig)
    plt.close('all')
    import gc
    gc.collect()

    print(f"[Real Trade Tracker] エントリーチャート（履歴バンド付き）生成完了: {out_file}")
    return out_file


def plot_exit_chart(
    symbol: str,
    df: pd.DataFrame,
    exit_price: float,
    entry_price: float = None,
    pnl: float = 0.0,
    pnl_pct: float = None,
    exit_reason: str = "",
    side: str = "LONG",
    whale_signal: str = "",
    lookback_bars: int = 48,
    interval_label: str = "",
    mp_period: int = None,
) -> Optional[Path]:
    """決済(Exit/Close)時点のローソク足、高精度Volume Profile履歴バンド、RSI/RSIMAサブプロット、トレード軌跡を描画して保存する"""
    if df is None or df.empty:
        return None

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    out_file = DATA_DIR / f"exit_chart_{symbol}.png"

    work_df = df.copy()
    # 既存の古い VAH/VAL/POC カラムは破棄（チャート表示期間に合わせて高精度再計算するため）
    for col in ['VAH', 'VAL', 'POC']:
        if col in work_df.columns:
            work_df = work_df.drop(columns=[col])

    # タイムスタンプの正規化（Asia/Tokyo）
    if "timestamp" in work_df.columns:
        work_df["dt"] = _parse_utc_series(work_df["timestamp"]).dt.tz_convert("Asia/Tokyo")
    elif "date" in work_df.columns:
        work_df["dt"] = _parse_utc_series(work_df["date"]).dt.tz_convert("Asia/Tokyo")
    else:
        work_df["dt"] = pd.date_range(end=pd.Timestamp.now(tz="Asia/Tokyo"), periods=len(work_df), freq="5min")

    # 足間隔（分）の特定
    gran_min = 5
    if len(work_df) >= 2:
        try:
            diff_sec = (work_df["dt"].iloc[-1] - work_df["dt"].iloc[-2]).total_seconds()
            diff_m = int(round(diff_sec / 60))
            if diff_m in (5, 15, 30, 60):
                gran_min = diff_m
            elif diff_m > 0:
                gran_min = diff_m
        except Exception:
            pass

    if not interval_label:
        interval_label = f"{gran_min}m" if gran_min < 60 else f"{gran_min // 60}h"

    # トレード履歴から直近のエントリーおよび決済情報を取得
    trades = load_real_trades()
    entry_trade = None
    exit_trade = None
    for t in reversed(trades):
        if t.get("symbol") == symbol:
            if not exit_trade and t.get("action") == "CLOSE":
                exit_trade = t
            elif not entry_trade and t.get("action") == "ENTRY":
                entry_trade = t
            if entry_trade and exit_trade:
                break

    if entry_trade:
        rec_px = float(entry_trade.get("price", 0))
        if rec_px > 0:
            if (entry_price is None or entry_price <= 0) or (abs(entry_price - rec_px) / max(entry_price, rec_px) > 0.15):
                entry_price = rec_px

    last_close = float(work_df["close"].iloc[-1])
    if entry_price is None or entry_price <= 0:
        entry_price = float(work_df["open"].iloc[max(0, len(work_df) - 5)])

    if last_close > 0 and (exit_price is None or exit_price <= 0 or abs(exit_price - last_close) / last_close > 0.20):
        exit_price = last_close

    # 決済時刻（Exit dt）の特定と未確定足の補完
    now_jst = pd.Timestamp.now(tz="Asia/Tokyo")
    exit_dt = _parse_trade_jst_dt(exit_trade) or now_jst

    last_candle_start = work_df["dt"].iloc[-1]
    last_candle_end = last_candle_start + pd.Timedelta(minutes=gran_min)

    # 決済時刻が最終確定足より後の場合、決済足（未確定足）を末尾に正しく追加
    if exit_dt >= last_candle_end:
        new_row = {
            "dt": last_candle_end,
            "open": float(work_df["close"].iloc[-1]),
            "high": max(float(work_df["close"].iloc[-1]), exit_price),
            "low": min(float(work_df["close"].iloc[-1]), exit_price),
            "close": exit_price,
            "volume": float(work_df["volume"].iloc[-1]) * 0.5 if "volume" in work_df.columns else 1.0,
        }
        work_df = pd.concat([work_df, pd.DataFrame([new_row])], ignore_index=True)
    elif exit_dt >= last_candle_start:
        work_df.loc[work_df.index[-1], "close"] = exit_price
        work_df.loc[work_df.index[-1], "high"] = max(float(work_df["high"].iloc[-1]), exit_price)
        work_df.loc[work_df.index[-1], "low"] = min(float(work_df["low"].iloc[-1]), exit_price)

    # RSI (期間9) および RSI-EMA (期間7) の計算（十分な母数を持つ work_df 全体から高精度計算）
    delta = work_df["close"].diff()
    gain = (delta.where(delta > 0, 0.0)).ewm(alpha=1.0 / 9.0, adjust=False).mean()
    loss = (-delta.where(delta < 0, 0.0)).ewm(alpha=1.0 / 9.0, adjust=False).mean()
    rs = gain / (loss + 1e-12)
    work_df["rsi"] = 100.0 - (100.0 / (1.0 + rs))
    work_df["rsi_ema"] = work_df["rsi"].ewm(span=7, adjust=False).mean()

    # エントリー足と表示バー数の動的決定（エントリーが見切れないように自動拡張）
    entry_dt = _parse_trade_jst_dt(entry_trade)

    bars_needed = lookback_bars
    if entry_dt:
        elapsed_min = max(0, (exit_dt - entry_dt).total_seconds() / 60)
        e_bars = int(elapsed_min // gran_min) + 12
        bars_needed = max(lookback_bars, min(len(work_df), e_bars))

    plot_df = work_df.tail(bars_needed).reset_index(drop=True)

    # 戦略本来の Market Profile 期間（mp_period）と完全同期してボリュームプロファイルを描画
    eff_mp = mp_period if (mp_period is not None and mp_period > 0) else min(len(work_df), max(100, lookback_bars))
    work_df_vp = compute_volume_profile_bands(work_df, period=eff_mp, value_area_pct=0.70, num_bins=80)
    plot_df = work_df_vp.tail(bars_needed).reset_index(drop=True)

    # エントリー足・エグジット足のインデックス厳密特定
    exit_idx = len(plot_df) - 1
    entry_idx = max(0, exit_idx - 4)
    if entry_dt:
        matched = False
        for idx, row in plot_df.iterrows():
            b_start = row["dt"]
            b_end = b_start + pd.Timedelta(minutes=gran_min)
            if b_start <= entry_dt < b_end:
                entry_idx = idx
                matched = True
                break
        if not matched:
            time_diffs = (plot_df["dt"] - entry_dt).abs()
            nearest_idx = int(time_diffs.argmin())
            if nearest_idx < exit_idx:
                entry_idx = nearest_idx

    if pnl_pct is None and entry_price > 0:
        if side.upper() == "LONG":
            pnl_pct = ((exit_price - entry_price) / entry_price) * 100.0
        else:
            pnl_pct = ((entry_price - exit_price) / entry_price) * 100.0

    # 戦略タイプ判定: RSIMAかVPか
    is_rsima = ("RSIMA" in exit_reason.upper() or "rsima" in symbol.lower() or "rsima" in interval_label.lower())

    # 日本語フォント設定（文字化け・警告防止）
    _configure_japanese_font()

    # 2段構成プロット (メイン: ローソク足+VP、サブ: RSI/RSIMA または Volume)
    fig, (ax_main, ax_sub) = plt.subplots(
        2, 1, figsize=(12, 7.8), dpi=150,
        gridspec_kw={"height_ratios": [3.2, 1.2], "hspace": 0.08},
        sharex=True
    )
    fig.patch.set_facecolor("#131722")
    ax_main.set_facecolor("#1e222d")
    ax_sub.set_facecolor("#1e222d")

    x_indices = _draw_candles_and_vp(ax_main, plot_df)

    entry_marker_color = "#ff5252" if side.upper() == "SHORT" else "#00e676"
    entry_marker_shape = "v" if side.upper() == "SHORT" else "^"
    ax_main.scatter([entry_idx], [entry_price], color=entry_marker_color, s=160, marker=entry_marker_shape,
                    edgecolors="#ffffff", linewidths=1.5, zorder=6, label=f"Entry ({side.upper()}) @ ${entry_price:.4f}")
    exit_marker_color = "#26a69a" if pnl >= 0 else "#ef5350"
    ax_main.scatter([exit_idx], [exit_price], color=exit_marker_color, s=160, marker="v",
                    edgecolors="#ffffff", linewidths=1.5, zorder=6, label=f"Exit @ ${exit_price:.4f}")

    line_color = "#26a69a" if pnl >= 0 else "#ef5350"
    ax_main.plot([entry_idx, exit_idx], [entry_price, exit_price], color=line_color, linestyle=":", linewidth=2.0, alpha=0.9, zorder=5)

    pnl_sign = "+" if pnl > 0 else ""
    pnl_str = f"PnL: {pnl_sign}${pnl:.2f} ({pnl_pct:+.2f}%)" if pnl_pct is not None else f"PnL: {pnl_sign}${pnl:.2f}"
    clean_exit_reason = str(exit_reason).replace("➔", "->").replace("➡", "->") if exit_reason else ""
    reason_str = f"\nReason: {clean_exit_reason}" if clean_exit_reason else ""
    bg_color = "#1b5e20" if pnl >= 0 else "#b71c1c"

    ax_main.annotate(
        f" ▼ {side} EXIT\n {pnl_str}{reason_str}",
        xy=(exit_idx, exit_price),
        xytext=(exit_idx + 1.2, exit_price),
        arrowprops=dict(arrowstyle="->", facecolor=exit_marker_color, edgecolor=exit_marker_color, lw=1.5, shrinkA=3, shrinkB=5),
        bbox=dict(boxstyle="round,pad=0.5", facecolor=bg_color, edgecolor=exit_marker_color, alpha=0.95),
        fontsize=9, color="#ffffff", weight="bold", verticalalignment="center", zorder=7
    )

    title_exit_str = f"${exit_price:.6f}" if exit_price < 1 else f"${exit_price:.4f}"
    title_entry_str = f"${entry_price:.6f}" if entry_price < 1 else f"${entry_price:.4f}"
    result_tag = "PROFIT" if pnl >= 0 else "LOSS CUT"
    inv_str = f" [{interval_label}]" if interval_label else ""
    ax_main.set_title(
        f"[{result_tag}] {symbol} ({side} CLOSE){inv_str} - Trade Execution Chart\nEntry: {title_entry_str} -> Exit: {title_exit_str} | Realized PnL: {pnl_sign}${pnl:.2f} USDT ({pnl_pct:+.2f}%)",
        fontsize=11, color="#ffffff", weight="bold", pad=12
    )
    ax_main.margins(y=0.08)
    ax_main.legend(loc="upper left", facecolor="#1e222d", edgecolor="#363c4e", fontsize=8, labelcolor="#ffffff", framealpha=0.75)

    # --- サブプロット描画 ---
    if is_rsima:
        rsi_vals = plot_df["rsi"].values
        rsi_ema_vals = plot_df["rsi_ema"].values
        ax_sub.plot(x_indices, rsi_vals, color="#ffeb3b", linewidth=1.5, label="RSI(9)", zorder=3)
        ax_sub.plot(x_indices, rsi_ema_vals, color="#00e5ff", linewidth=1.3, linestyle="--", label="RSI-EMA(7)", zorder=3)

        if side.upper() == "SHORT":
            ax_sub.axhline(60.0, color="#ef5350", linestyle=":", linewidth=1.2, alpha=0.8, label="Short Entry Threshold (60)")
            ax_sub.axhline(40.0, color="#26a69a", linestyle=":", linewidth=1.2, alpha=0.8, label="Short TP Threshold (40)")
        else:
            ax_sub.axhline(40.0, color="#26a69a", linestyle=":", linewidth=1.2, alpha=0.8, label="Long Entry Threshold (40)")
            ax_sub.axhline(60.0, color="#ef5350", linestyle=":", linewidth=1.2, alpha=0.8, label="Long TP Threshold (60)")

        ax_sub.axhline(70, color="#555555", linestyle="--", linewidth=0.8, alpha=0.6)
        ax_sub.axhline(30, color="#555555", linestyle="--", linewidth=0.8, alpha=0.6)

        ax_sub.scatter([entry_idx], [rsi_vals[entry_idx]], color=entry_marker_color, s=60, zorder=5)
        ax_sub.scatter([exit_idx], [rsi_vals[exit_idx]], color=exit_marker_color, s=60, zorder=5)

        ax_sub.set_ylim(15, 85)
        ax_sub.set_yticks([20, 40, 60, 80])
        ax_sub.set_ylabel("RSI", color="#b2b5be", fontsize=8)
        ax_sub.legend(loc="upper left", facecolor="#1e222d", edgecolor="#363c4e", fontsize=7.5, labelcolor="#ffffff", framealpha=0.75, ncol=2)
    else:
        vols = plot_df["volume"].values if "volume" in plot_df.columns else np.ones(len(plot_df))
        closes = plot_df["close"].values
        opens = plot_df["open"].values
        vol_colors = ["#26a69a" if c >= o else "#ef5350" for c, o in zip(closes, opens)]
        ax_sub.bar(x_indices, vols, color=vol_colors, alpha=0.65, width=0.6, label="Volume")
        if len(vols) >= 10:
            vol_ma = pd.Series(vols).rolling(min(20, len(vols)), min_periods=3).mean().values
            ax_sub.plot(x_indices, vol_ma, color="#ff9800", linewidth=1.2, label="Vol MA(20)")
        ax_sub.set_ylabel("Volume", color="#b2b5be", fontsize=8)
        ax_sub.legend(loc="upper left", facecolor="#1e222d", edgecolor="#363c4e", fontsize=7.5, labelcolor="#ffffff", framealpha=0.75)

    _setup_time_axis(ax_sub, plot_df, x_indices, right_margin_bars=8)

    plt.savefig(out_file, dpi=150, facecolor=fig.get_facecolor(), edgecolor="none", bbox_inches="tight")

    try:
        CHARTS_DIR.mkdir(parents=True, exist_ok=True)
        now_str = datetime.now(timezone.utc).astimezone().strftime("%Y%m%d_%H%M%S")
        archive_file = CHARTS_DIR / f"{now_str}_EXIT_{symbol}.png"
        plt.savefig(archive_file, dpi=150, facecolor=fig.get_facecolor(), edgecolor="none", bbox_inches="tight")
    except Exception:
        pass

    plt.close(fig)
    plt.close('all')
    import gc
    gc.collect()

    print(f"[Real Trade Tracker] エグジットチャート（同期VP＆サブプロット付き）生成完了: {out_file}")
    return out_file