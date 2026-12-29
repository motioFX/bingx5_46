#!/bin/bash

PROCESS_NAME="bingx_gold_bot.py"
COLLECTOR_NAME="gold_data_collector.py"
BOT_DIR="$HOME/bingx5_46/gold_1h"
LOG_FILE="$BOT_DIR/Data/bot_output.log"
HEARTBEAT_FILE="$BOT_DIR/Data/bot_heartbeat.json"
PYTHON_BIN="$HOME/pybot-env/bin/python3"
MAX_STALE_SEC=1200

mkdir -p "$BOT_DIR/Data"

# Ensure standalone data-only collector is stopped when demo trading bot runs
if pgrep -f "python.*$COLLECTOR_NAME" >/dev/null; then
    echo "$(date '+%Y-%m-%d %H:%M:%S') - [STOP] standalone $COLLECTOR_NAME"
    pkill -f "python.*$COLLECTOR_NAME" 2>/dev/null
    sleep 1
fi

restart_bot() {
    local reason="$1"
    echo "$(date '+%Y-%m-%d %H:%M:%S') - [RESTART] $reason"
    pkill -9 -f "python.*$PROCESS_NAME" 2>/dev/null
    sleep 2
    cd "$BOT_DIR" || exit 1
    if [ -f "$LOG_FILE" ] && [ -s "$LOG_FILE" ]; then
        CRASH_LOG="$BOT_DIR/Data/bot_output_prev_$(date '+%Y%m%d_%H%M%S').log"
        cp "$LOG_FILE" "$CRASH_LOG"
        ls -t "$BOT_DIR/Data"/bot_output_prev_*.log 2>/dev/null | tail -n +6 | xargs -r rm --
    fi
    touch "$HEARTBEAT_FILE" "$LOG_FILE" 2>/dev/null
    : > "$LOG_FILE"
    nohup nice -n 10 "$PYTHON_BIN" -u "$BOT_DIR/$PROCESS_NAME" --demo --loop >> "$LOG_FILE" 2>&1 &
    sleep 5
    if pgrep -f "python.*$PROCESS_NAME" >/dev/null; then
        echo "[OK] $PROCESS_NAME restarted."
    else
        echo "[FAIL] $PROCESS_NAME failed to stay running."
        tail -n 20 "$LOG_FILE"
    fi
}

if ! pgrep -f "python.*$PROCESS_NAME" >/dev/null; then
    restart_bot "process not running"
    exit 0
fi

NOW_TS=$(date +%s)
HB_MOD=$(stat -c %Y "$HEARTBEAT_FILE" 2>/dev/null || echo 0)
if [ "$HB_MOD" -gt 0 ] && [ $((NOW_TS - HB_MOD)) -gt "$MAX_STALE_SEC" ]; then
    restart_bot "heartbeat stale > ${MAX_STALE_SEC}s"
fi
