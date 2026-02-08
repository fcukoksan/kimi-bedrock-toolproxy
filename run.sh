#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

: "${LISTEN_HOST:=127.0.0.1}"
: "${LISTEN_PORT:=4100}"
: "${UPSTREAM_BASE_URL:=http://127.0.0.1:4000}"
: "${REQUEST_TIMEOUT_SEC:=300}"
: "${LOG_LEVEL:=INFO}"
: "${LOG_FILE:=}"
: "${LOG_PAYLOADS:=0}"
: "${LOG_PAYLOAD_MAX_CHARS:=6000}"
: "${LOG_UPSTREAM_ERROR_BODY:=1}"
: "${FALLBACK_MODEL:=claude-sonnet-4-5-20250929}"
: "${ENABLE_INVALID_MODEL_FALLBACK:=1}"

ARGS=(
  --listen-host "$LISTEN_HOST"
  --listen-port "$LISTEN_PORT"
  --upstream-base-url "$UPSTREAM_BASE_URL"
  --request-timeout-sec "$REQUEST_TIMEOUT_SEC"
  --log-level "$LOG_LEVEL"
  --log-payload-max-chars "$LOG_PAYLOAD_MAX_CHARS"
  --fallback-model "$FALLBACK_MODEL"
)

if [[ -n "$LOG_FILE" ]]; then
  ARGS+=(--log-file "$LOG_FILE")
fi

if [[ "$LOG_PAYLOADS" == "1" || "$LOG_PAYLOADS" == "true" || "$LOG_PAYLOADS" == "True" ]]; then
  ARGS+=(--log-payloads)
else
  ARGS+=(--no-log-payloads)
fi

if [[ "$LOG_UPSTREAM_ERROR_BODY" == "1" || "$LOG_UPSTREAM_ERROR_BODY" == "true" || "$LOG_UPSTREAM_ERROR_BODY" == "True" ]]; then
  ARGS+=(--log-upstream-error-body)
else
  ARGS+=(--no-log-upstream-error-body)
fi

if [[ "$ENABLE_INVALID_MODEL_FALLBACK" == "1" || "$ENABLE_INVALID_MODEL_FALLBACK" == "true" || "$ENABLE_INVALID_MODEL_FALLBACK" == "True" ]]; then
  ARGS+=(--enable-invalid-model-fallback)
else
  ARGS+=(--disable-invalid-model-fallback)
fi

exec python3 kimi_proxy.py "${ARGS[@]}"
