#!/bin/sh
# Daily ingest of every wallet in the local store. Run by launchd: com.hlwalletjudge.ingest
#
# Why daily: Hyperliquid's perpWeek account-value series has ~2h points but only ~7 days of history,
# and perpAllTime is weekly. Month starts are therefore only exact for months we were running during,
# so Impact % coverage grows from the day this job starts. It also extends the 5m candle window
# (Hyperliquid serves ~17 days) used by early edge.
set -u

cd "$(dirname "$0")/.." || exit 1
PY=/usr/bin/python3
DB=wallet_judge.sqlite
LOG_DIR="$HOME/Library/Logs/hl-wallet-judge"
LOG="$LOG_DIR/ingest.log"
mkdir -p "$LOG_DIR"

if [ -f "$LOG" ] && [ "$(wc -l < "$LOG")" -gt 2000 ]; then
    tail -n 2000 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"
fi

stamp() { date -u +%Y-%m-%dT%H:%M:%SZ; }

# The wallet list comes from the store, so `ingest <new wallet>` once is enough to include it here.
WALLETS=$("$PY" -c "from wallet_judge.store import Store; print(' '.join(Store('$DB').wallets()))") || {
    echo "$(stamp) FAILED to read wallets from $DB" >> "$LOG"; exit 1; }
if [ -z "$WALLETS" ]; then
    echo "$(stamp) no wallets in the store, nothing to do" >> "$LOG"; exit 0
fi

echo "$(stamp) ingest start: $(echo "$WALLETS" | wc -w | tr -d ' ') wallet(s)" >> "$LOG"
# Decoupled 2026-12-08 (Harry approved): a light equity pass for EVERY tracked wallet every day (portfolio +
# all-dex snapshot), and a full fills/funding/ledger/marks/candles/report refresh per wallet about weekly,
# spread evenly across the week. `ingest-daily` reads the wallet list from the store, holds the ingest lock so
# the hourly discover-run defers while it runs, and logs measured API weight / runtime / peak RSS to run_log.
"$PY" -m wallet_judge.cli ingest-daily >> "$LOG" 2>&1
echo "$(stamp) ingest exit=$?" >> "$LOG"
