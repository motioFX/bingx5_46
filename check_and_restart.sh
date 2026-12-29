#!/bin/bash

BOT_DIR="$HOME/bingx5_46"
PYTHON_BIN="$HOME/pybot-env/bin/python3"

# ------------------------------------------------------------------
# 1. メイン売買ボット (bingx5_46_1futures_limit.py) 死活監視
# ------------------------------------------------------------------
PROCESS_NAME="bingx5_46_1futures_limit.py"
LOG_FILE="$BOT_DIR/bot_output.log"

if ! pgrep -f "python.*$PROCESS_NAME" >/dev/null; then
    echo "$(date '+%Y-%m-%d %H:%M:%S') - $PROCESS_NAME が停止していたため再起動します..."

    if [ -f "$LOG_FILE" ] && [ -s "$LOG_FILE" ]; then
        CRASH_LOG="$BOT_DIR/bot_output_prev_$(date '+%Y%m%d_%H%M%S').log"
        cp "$LOG_FILE" "$CRASH_LOG"
        ls -t "$BOT_DIR"/bot_output_prev_*.log 2>/dev/null | tail -n +6 | xargs -r rm --
    fi

    nohup nice -n 10 "$PYTHON_BIN" -u "$BOT_DIR/$PROCESS_NAME" --demo --loop --skip-history > "$LOG_FILE" 2>&1 &

    sleep 5
    if pgrep -f "python.*$PROCESS_NAME" >/dev/null; then
        echo "✅ [起動成功] $PROCESS_NAME が正常に起動しました。"
    else
        echo "❌ [起動直後クラッシュ] $PROCESS_NAME が起動直後に停止しました。ログ末尾:"
        tail -n 25 "$LOG_FILE"
    fi
else
    echo "🟢 [稼働中] $PROCESS_NAME は正常に実行されています。"
fi

# ------------------------------------------------------------------
# 2. 市場約定フロー独立コレクター (bingx_orderflow_collector.py) 死活監視
# ------------------------------------------------------------------
OF_PROCESS="bingx_orderflow_collector.py"
OF_LOG="$BOT_DIR/orderflow_collector.log"

if ! pgrep -f "python.*$OF_PROCESS" >/dev/null; then
    echo "$(date '+%Y-%m-%d %H:%M:%S') - $OF_PROCESS が停止していたため再起動します..."

    if [ -f "$OF_LOG" ] && [ -s "$OF_LOG" ]; then
        OF_CRASH_LOG="$BOT_DIR/orderflow_collector_prev_$(date '+%Y%m%d_%H%M%S').log"
        cp "$OF_LOG" "$OF_CRASH_LOG"
        ls -t "$BOT_DIR"/orderflow_collector_prev_*.log 2>/dev/null | tail -n +6 | xargs -r rm --
    fi

    nohup nice -n 12 "$PYTHON_BIN" -u "$BOT_DIR/$OF_PROCESS" > "$OF_LOG" 2>&1 &

    sleep 5
    if pgrep -f "python.*$OF_PROCESS" >/dev/null; then
        echo "✅ [起動成功] $OF_PROCESS が正常に起動しました。"
    else
        echo "❌ [起動直後クラッシュ] $OF_PROCESS が起動直後に停止しました。ログ末尾:"
        tail -n 25 "$OF_LOG"
    fi
else
    echo "🟢 [稼働中] $OF_PROCESS は正常に実行されています。"
fi
