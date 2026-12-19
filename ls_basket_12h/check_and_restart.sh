#!/bin/bash

PROCESS_NAME="bingx_ls_bot.py"
BOT_DIR="$HOME/bingx5_46/ls_basket_12h"
LOG_FILE="$BOT_DIR/Data/bot_output.log"
HEARTBEAT_FILE="$BOT_DIR/Data/bot_heartbeat.json"
PYTHON_BIN="$HOME/pybot-env/bin/python3"
MAX_STALE_SEC=1200

mkdir -p "$BOT_DIR/Data"

resolve_mode_flag() {
    if [ -n "${BOT4_MODE:-}" ]; then
        case "$(echo "$BOT4_MODE" | tr '[:upper:]' '[:lower:]')" in
            live) echo "--live"; return 0 ;;
            air|mock) echo "--air"; return 0 ;;
            *) echo "--demo"; return 0 ;;
        esac
    fi
    if [ -x "$PYTHON_BIN" ]; then
        local cfg_mode
        cfg_mode=$("$PYTHON_BIN" -c "import sys; sys.path.insert(0, '$BOT_DIR'); import ls_config as c; print('--live' if (getattr(c, 'ALLOW_LIVE_TRADING', False) and getattr(c, 'BINGX_IS_LIVE', False)) else '--demo')" 2>/dev/null || echo "--demo")
        if [ "$cfg_mode" = "--live" ] || [ "$cfg_mode" = "--demo" ]; then
            echo "$cfg_mode"
            return 0
        fi
    fi
    echo "--demo"
}

restart_bot() {
    local reason="$1"
    local mode_flag
    mode_flag="$(resolve_mode_flag)"
    echo "$(date '+%Y-%m-%d %H:%M:%S') - [RESTART] $reason (mode=$mode_flag)" | tee -a "$LOG_FILE"
    pkill -9 -f "[b]ingx_ls_bot.py" 2>/dev/null
    sleep 2
    cd "$BOT_DIR" || exit 1
    if [ -f "$LOG_FILE" ] && [ -s "$LOG_FILE" ]; then
        CRASH_LOG="$BOT_DIR/Data/bot_output_prev_$(date '+%Y%m%d_%H%M%S').log"
        cp "$LOG_FILE" "$CRASH_LOG"
        ls -t "$BOT_DIR/Data"/bot_output_prev_*.log 2>/dev/null | tail -n +6 | xargs -r rm --
    fi
    touch "$HEARTBEAT_FILE" "$LOG_FILE" 2>/dev/null
    nohup nice -n 10 "$PYTHON_BIN" -u "$BOT_DIR/$PROCESS_NAME" "$mode_flag" --loop >> "$LOG_FILE" 2>&1 &
    sleep 5
    if pgrep -f "python.*[b]ingx_ls_bot.py" >/dev/null; then
        echo "[OK] $PROCESS_NAME restarted ($mode_flag)."
    else
        echo "[FAIL] $PROCESS_NAME failed to stay running."
        tail -n 20 "$LOG_FILE"
    fi
}

if ! pgrep -f "python.*[b]ingx_ls_bot.py" >/dev/null; then
    restart_bot "process not running"
    exit 0
fi

NOW_TS=$(date +%s)
HB_MOD=$(stat -c %Y "$HEARTBEAT_FILE" 2>/dev/null || echo 0)
if [ "$HB_MOD" -gt 0 ] && [ $((NOW_TS - HB_MOD)) -gt "$MAX_STALE_SEC" ]; then
    restart_bot "heartbeat stale > ${MAX_STALE_SEC}s"
fi
