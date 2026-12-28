#!/bin/sh
set -eu

device="${MTT_MUSCRIPTOR_DEVICE:-cuda}"
model="medium"
public_port="${PORT:-8222}"
internal_port="${MTT_MUSCRIPTOR_INTERNAL_PORT:-8223}"

case "$device" in
  cuda|auto|cpu) ;;
  *) echo "Dispositivo no admitido para MuScriptor: $device" >&2; exit 2 ;;
esac
muscriptor serve \
  --model "$model" \
  --device "$device" \
  --host 127.0.0.1 \
  --port "$internal_port" &
model_pid=$!
trap 'kill "$model_pid" 2>/dev/null || true; wait "$model_pid" 2>/dev/null || true' EXIT INT TERM
export MTT_MUSCRIPTOR_INTERNAL_URL="http://127.0.0.1:${internal_port}"
exec uvicorn mtt_orchestrator.muscriptor_auth_proxy:app \
  --host 0.0.0.0 \
  --port "$public_port"
