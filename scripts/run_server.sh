#!/bin/sh
# Wallet Finder web app (browser UI + API). Uses the venv from requirements.txt; the CLI, ingest and the
# launchd job are stdlib-only and never run through this.
#   WJ_DB (wallet_judge.sqlite)  WJ_HOST (127.0.0.1)  WJ_PORT (8060)
#   WJ_ALLOW_LIVE_WRITES=1       allow writes to instances reporting paper_trade=false (default: refuse)
#   WJ_ALLOW_MULTI_INSTANCE=1    allow one wallet on several instances (default: refuse; docs/ISOLATION_TEST.md)
set -eu
cd "$(dirname "$0")/.."
PY=.venv/bin/python
if [ ! -x "$PY" ]; then
    echo "no .venv: run  python3 -m venv .venv && .venv/bin/pip install -r requirements.txt" >&2
    exit 1
fi
exec "$PY" -m wallet_judge.web.app
