#!/usr/bin/env bash
# ============================================================================
# claude-kimi.sh — Launch Claude Code via Kimi Tool Proxy + LiteLLM
# ============================================================================
#
# Overview:
#   Launches Claude Code backed by Moonshot AI Kimi K2.5 on AWS Bedrock,
#   routed through kimi-bedrock-toolproxy and LiteLLM Proxy.
#
# Architecture:
#   Claude Code -> kimi_proxy.py (:4100) -> LiteLLM (:4000) -> Bedrock (Kimi K2.5)
#
#   kimi_proxy.py responsibilities:
#   - Transforms Kimi's plain-text tool calls into Anthropic tool_use blocks
#   - Forces upstream non-streaming and emits synthetic Anthropic SSE
#   - Auto-retries on Bedrock tool-calling errors (text-tool fallback)
#   - Auto-retries with fallback model on invalid model name errors
#
# Prerequisites:
#   - Claude Code installed
#   - LiteLLM Proxy running as systemd user service (port 4000)
#   - Kimi Tool Proxy running as systemd user service (port 4100)
#   - AWS credentials in ~/.aws/credentials (us-west-2)
#
# ----------------------------------------------------------------------------
# Service management:
#
#   LiteLLM Proxy (port 4000):
#     systemctl --user status litellm-proxy
#     systemctl --user start litellm-proxy
#     systemctl --user stop litellm-proxy
#     systemctl --user restart litellm-proxy
#     journalctl --user -u litellm-proxy -f
#
#   Kimi Tool Proxy (port 4100):
#     systemctl --user status litellm-kimi-toolproxy
#     systemctl --user start litellm-kimi-toolproxy
#     systemctl --user stop litellm-kimi-toolproxy
#     systemctl --user restart litellm-kimi-toolproxy
#     tail -f ~/.local/state/kimi-tool-proxy/proxy.log
#
# Config files:
#   ~/.config/litellm/config.yaml                   # LiteLLM model definitions
#   ~/.config/litellm/env                           # LiteLLM env vars (master key etc.)
#   ~/.config/litellm/master_key                    # LiteLLM auth key
#   ~/.config/systemd/user/litellm-proxy.service    # LiteLLM service unit
#   ~/.config/systemd/user/litellm-kimi-toolproxy.service  # Tool Proxy service unit
#   ~/dev/kimi-bedrock-toolproxy/run.sh             # Tool Proxy launcher
#   ~/dev/kimi-bedrock-toolproxy/kimi_proxy.py      # Tool Proxy server
#
# ----------------------------------------------------------------------------
# LiteLLM model config (config.yaml):
#
#   model_name                    Backend (Bedrock)                 Input
#   ────────────────────────────  ────────────────────────────────  ──────────
#   claude-sonnet-4-5-20250929    bedrock/converse/moonshotai.kimi-k2.5  TEXT,IMAGE
#
# Model name spoofing:
#   LiteLLM's model_name is set to "claude-sonnet-4-5-20250929".
#   Claude Code gates system prompts and features by model name,
#   so returning a Claude model name enables all capabilities
#   (tool calling, extended thinking, etc.).
#   The actual backend is Kimi K2.5 on Bedrock.
#
# Usage:
#   ./claude-kimi.sh                  # default: claude-sonnet-4-5-20250929
#   ./claude-kimi.sh <model-name>     # specify any model name
#
# Kimi K2.5 model specs:
#   - Architecture: Mixture-of-Experts (1T total / 32B active)
#   - Context: 256K tokens
#   - Input: text + images (multimodal)
#   - Output: text
#   - Streaming: supported (proxy converts to synthetic SSE)
#
# ============================================================================

set -euo pipefail

LITELLM_PORT=4000
TOOLPROXY_PORT=4100
TOOLPROXY_URL="http://127.0.0.1:${TOOLPROXY_PORT}"
MASTER_KEY_FILE="$HOME/.config/litellm/master_key"

# --- Model selection ---
MODEL="${1:-claude-sonnet-4-5-20250929}"

# --- Service health check helpers ---
check_health() {
  local port="$1"
  curl -s -o /dev/null -w '%{http_code}' --max-time 3 "http://127.0.0.1:${port}/health" 2>/dev/null || echo "000"
}

wait_for_service() {
  local name="$1"
  local service="$2"
  local port="$3"
  local max_wait="${4:-60}"

  local http_code
  http_code=$(check_health "$port")
  if [[ "$http_code" != "000" ]]; then
    return 0
  fi

  echo "  ${name} is not running. Starting..."
  systemctl --user start "$service"
  echo -n "  Waiting for startup..."
  for i in $(seq 1 "$max_wait"); do
    sleep 3
    http_code=$(check_health "$port")
    if [[ "$http_code" != "000" ]]; then
      echo " ready (${i}x3s)"
      return 0
    fi
    echo -n "."
    if [[ "$i" -eq "$max_wait" ]]; then
      echo ""
      echo "  ${name} failed to start ($((max_wait * 3))s timeout)"
      echo "  -> systemctl --user status ${service}"
      echo "  -> journalctl --user -u ${service} -n 20"
      return 1
    fi
  done
}

# --- Check LiteLLM Proxy (port 4000) ---
echo "Checking LiteLLM Proxy..."
if ! wait_for_service "LiteLLM Proxy" "litellm-proxy" "$LITELLM_PORT" 60; then
  exit 1
fi

# --- Check Kimi Tool Proxy (port 4100) ---
echo "Checking Kimi Tool Proxy..."
if ! wait_for_service "Kimi Tool Proxy" "litellm-kimi-toolproxy" "$TOOLPROXY_PORT" 30; then
  exit 1
fi

# --- Read auth key (for Tool Proxy -> LiteLLM) ---
UPSTREAM_AUTH=""
if [[ -f "$MASTER_KEY_FILE" ]]; then
  UPSTREAM_AUTH=$(cat "$MASTER_KEY_FILE")
fi

# --- Launch Claude Code ---
echo "Launching Claude Code (model: ${MODEL}, proxy: ${TOOLPROXY_URL})"
export ANTHROPIC_BASE_URL="$TOOLPROXY_URL"
# Tool Proxy handles LiteLLM auth internally; Claude Code token can be anything
export ANTHROPIC_AUTH_TOKEN="${UPSTREAM_AUTH:-dummy}"
exec claude --model "$MODEL"
