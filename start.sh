#!/usr/bin/env bash
# Start the OTLP proxy. Kills any previous copy, waits for the port to free, starts one process.
# Fails open: if this is not running, point config.yaml back at the provider (see README).
set -uo pipefail
cd "$(dirname "$0")"
PORT="${PORT:-8110}"
PIDFILE=proxy.pid

# 1. stop the previous copy, by pidfile first because the pattern below misses a relative launch
if [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
  kill "$(cat "$PIDFILE")" 2>/dev/null || true
fi
pkill -f "otel-agent-proxy/proxy.py" 2>/dev/null || true
pkill -f "^python3 proxy.py$" 2>/dev/null || true

# 2. wait for the port to actually free, up to 5 seconds
for _ in $(seq 1 20); do
  if ! python3 -c "import socket,sys; s=socket.socket(); sys.exit(0 if s.connect_ex(('127.0.0.1',$PORT))==0 else 1)"; then
    break
  fi
  sleep 0.25
done

# 3. start and prove it bound
nohup python3 proxy.py >> proxy.log 2>&1 &
echo $! > "$PIDFILE"
sleep 1
if python3 -c "import socket,sys; s=socket.socket(); sys.exit(0 if s.connect_ex(('127.0.0.1',$PORT))==0 else 1)"; then
  echo "proxy running, pid $(cat "$PIDFILE"), port $PORT"
else
  echo "proxy failed to bind port $PORT, see proxy.log" >&2
  tail -5 proxy.log >&2
  exit 1
fi
