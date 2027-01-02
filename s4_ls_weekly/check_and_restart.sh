#!/bin/bash

PROCESS_NAME="bingx_s4_bot.py"
BOT_DIR="$HOME/bingx5_46/s4_ls_weekly"
LOG_FILE="$BOT_DIR/Data/bot_output.log"
HEARTBEAT_FILE="$BOT_DIR/Data/bot_heartbeat.json"
PYTHON_BIN="$HOME/pybot-env/bin/python3"
MAX_STALE_SEC=1200

mkdir -p "$BOT_DIR/Data"

restart_bot() {
    local reason="$1"
    echo "$(date '+%Y-%m-%d %H:%M:%S') - [RESTART] $reason"
    pkill -f "[b]ingx_s4_bot.py" 2>/dev/null
    sleep 3
    cd "$BOT_DIR" || exit 1
    if [ -f "$LOG_FILE" ] && [ -s "$LOG_FILE" ]; then
        CRASH_LOG="$BOT_DIR/Data/bot_output_prev_$(date '+%Y%m%d_%H%M%S').log"
        cp "$LOG_FILE" "$CRASH_LOG"
        ls -t "$BOT_DIR/Data"/bot_output_prev_*.log 2>/dev/null | tail -n +6 | xargs -r rm --
    fi
    touch "$HEARTBEAT_FILE" "$LOG_FILE" 2>/dev/null
    nohup nice -n 10 "$PYTHON_BIN" -u "$BOT_DIR/$PROCESS_NAME" --air --preset A9 --loop >> "$LOG_FILE" 2>&1 &
    sleep 5
    if pgrep -f "python.*[b]ingx_s4_bot.py" >/dev/null; then
        echo "[OK] $PROCESS_NAME restarted."
    else
        echo "[FAIL] $PROCESS_NAME failed to stay running."
        tail -n 20 "$LOG_FILE"
    fi
}

if ! pgrep -f "python.*[b]ingx_s4_bot.py" >/dev/null; then
    restart_bot "process not running"
    exit 0
fi

NOW_TS=$(date +%s)
HB_MOD=$(stat -c %Y "$HEARTBEAT_FILE" 2>/dev/null || echo 0)
if [ "$HB_MOD" -gt 0 ] && [ $((NOW_TS - HB_MOD)) -gt "$MAX_STALE_SEC" ]; then
    restart_bot "heartbeat stale > ${MAX_STALE_SEC}s"
fi
