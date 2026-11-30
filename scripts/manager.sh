#!/usr/bin/env bash
# Manager 后台运行脚本
#
# 用法:
#   scripts/manager.sh start   # 后台启动 run_manager.py（自动带起各Trader）
#   scripts/manager.sh stop    # 停止Manager及其全部Trader子进程
#   scripts/manager.sh status  # 查看运行状态（未运行退出码为1）
#
# PID与stdout日志放在 data/ 下（loguru业务日志仍在 config.paths.logs 配置的目录）

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="$ROOT/.venv/bin/python"
PID_FILE="$ROOT/data/manager.pid"
LOG_FILE="$ROOT/data/manager.out"

is_running() {
    [[ -f "$PID_FILE" ]] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null
}

start() {
    if is_running; then
        echo "Manager 已在运行 (pid $(cat "$PID_FILE"))"
        return 0
    fi
    if [[ ! -x "$PYTHON" ]]; then
        echo "错误: 未找到 $PYTHON，请先执行 uv sync" >&2
        return 1
    fi
    mkdir -p "$ROOT/data"
    cd "$ROOT"
    # set -m 使后台作业独立进程组(PGID=PID)，stop 按组终止可连带全部Trader
    # (替代Linux setsid，macOS无此命令)；nohup+重定向脱离终端
    set -m
    nohup "$PYTHON" run_manager.py >>"$LOG_FILE" 2>&1 </dev/null &
    echo $! >"$PID_FILE"
    sleep 2
    if is_running; then
        echo "Manager 已启动 (pid $(cat "$PID_FILE"))，日志: $LOG_FILE"
    else
        echo "Manager 启动失败，最近日志:" >&2
        tail -20 "$LOG_FILE" >&2
        rm -f "$PID_FILE"
        return 1
    fi
}

stop() {
    if ! is_running; then
        echo "Manager 未在运行"
        rm -f "$PID_FILE"
        return 0
    fi
    local pid
    pid="$(cat "$PID_FILE")"
    # 先按进程组发SIGTERM优雅停止（Manager清理并带停Trader）
    kill -TERM -- -"$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
    for _ in $(seq 1 15); do
        kill -0 "$pid" 2>/dev/null || break
        sleep 1
    done
    if kill -0 "$pid" 2>/dev/null; then
        echo "优雅停止超时，强制终止进程组 $pid"
        kill -KILL -- -"$pid" 2>/dev/null || kill -KILL "$pid" 2>/dev/null || true
    fi
    rm -f "$PID_FILE"
    echo "Manager 已停止"
}

status() {
    if ! is_running; then
        echo "Manager 未在运行"
        return 1
    fi
    local pid child
    pid="$(cat "$PID_FILE")"
    echo "Manager 运行中: pid=$pid 启动于$(ps -o lstart= -p "$pid")"
    for child in $(pgrep -P "$pid"); do
        echo "  Trader子进程: pid=$child $(ps -o command= -p "$child" | cut -c1-80)"
    done
    echo "stdout日志: $LOG_FILE"
}

case "${1:-}" in
    start) start ;;
    stop) stop ;;
    status) status ;;
    *)
        echo "用法: $0 {start|stop|status}" >&2
        exit 1
        ;;
esac
