#!/usr/bin/env bash
# Worked example: a long, quiet setup step with a background heartbeat ticker.
#
# A real "quiet" setup step prints nothing to stdout for minutes at a time: `python -m venv .venv && pip
# install -r requirements.txt --quiet`, a multi-GB `huggingface-cli download`, or `aria2c -q model.bin`.
# colab-runner only ends a run `setup_stall` when `$CR_OUT_DIR/setup.log` stops *growing* for
# `--setup-stall-s` (default 600s) while `phase.txt` reads `setup`. A quiet command alone never grows that
# file, so this script wraps it with a background ticker that appends one timestamped heartbeat line to
# `setup.log` every `QUIET_SETUP_HEARTBEAT_S` seconds, and a `trap ... EXIT` that stops the ticker the moment
# the quiet command returns -- so it never leaks past setup and never outlives this script.
set -uo pipefail

out="$CR_OUT_DIR/setup.log"
pidfile="$CR_OUT_DIR/ticker.pid"

# Small by default so this example runs in seconds under test; a real quiet step would set
# QUIET_SETUP_SECONDS to however long the download/sync actually takes (minutes), unchanged otherwise.
quiet_seconds="${QUIET_SETUP_SECONDS:-1}"
heartbeat_s="${QUIET_SETUP_HEARTBEAT_S:-0.2}"

_now() { date -u +%Y-%m-%dT%H:%M:%S.%NZ; }

_tick() {
    while true; do
        printf '%s heartbeat: quiet setup still running\n' "$(_now)" >> "$out"
        sleep "$heartbeat_s"
    done
}

_tick &
ticker_pid=$!
echo "$ticker_pid" > "$pidfile"

_stop_ticker() {
    kill "$ticker_pid" >/dev/null 2>&1 || true
    wait "$ticker_pid" 2>/dev/null || true
}
trap _stop_ticker EXIT

printf '%s quiet dependency sync starting (stands in for a venv sync or model download)\n' "$(_now)" >> "$out"

# The quiet command itself: stands in for a step that writes nothing to stdout/stderr for a long time.
# Swap this one line for the real quiet command (`pip install -r requirements.txt`, `huggingface-cli
# download ...`); the ticker above and the trap below do not change.
sleep "$quiet_seconds"

printf '%s quiet dependency sync finished\n' "$(_now)" >> "$out"
# `trap _stop_ticker EXIT` fires here: the ticker is killed and reaped before this script returns, so it
# never keeps appending to setup.log once the run phase starts.
