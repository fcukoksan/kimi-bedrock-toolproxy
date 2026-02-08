# Current Configuration (kimi-bedrock-toolproxy)

Last updated: 2026-02-08 21:58 JST

## 1) Scope
This document captures the *current effective setup* of the local proxy used for:
- Claude Code -> kimi-bedrock-toolproxy
- kimi-bedrock-toolproxy -> LiteLLM (`http://127.0.0.1:4000`)
- LiteLLM -> Bedrock

Repository path:
- `~/dev/kimi-bedrock-toolproxy`

Primary runtime log:
- `~/.local/state/kimi-tool-proxy/proxy.log`

## 2) Process and Startup
Main script:
- `~/dev/kimi-bedrock-toolproxy/run.sh`

Main service file:
- `~/.config/systemd/user/litellm-kimi-toolproxy.service`

Override file:
- `~/.config/systemd/user/litellm-kimi-toolproxy.service.d/override.conf`

Service startup command:
- `ExecStart=/usr/bin/env bash %h/dev/kimi-bedrock-toolproxy/run.sh`

## 3) Effective Runtime Parameters
### Base service env (from `.service`)
- `LISTEN_HOST=127.0.0.1`
- `LISTEN_PORT=4100`
- `UPSTREAM_BASE_URL=http://127.0.0.1:4000`
- `LOG_LEVEL=INFO`
- `LOG_FILE=%h/.local/state/kimi-tool-proxy/proxy.log`
- `LOG_PAYLOADS=0`
- `LOG_PAYLOAD_MAX_CHARS=6000`
- `LOG_UPSTREAM_ERROR_BODY=1`
- `FALLBACK_MODEL=claude-sonnet-4-5-20250929`
- `ENABLE_INVALID_MODEL_FALLBACK=1`

### Override env (from `override.conf`)
- `LOG_LEVEL=DEBUG`
- `LOG_PAYLOADS=1`
- `LOG_PAYLOAD_MAX_CHARS=20000`

### Effective values in practice
- `LOG_LEVEL=DEBUG`
- `LOG_PAYLOADS=1`
- `LOG_PAYLOAD_MAX_CHARS=20000`
- Other base service values remain in effect.

## 4) Request Flow Behavior
For `POST /v1/messages`:
1. Proxy accepts Anthropic-compatible request.
2. Upstream call is forced to `stream=false`.
3. Proxy transforms text-encoded tool calls into structured `tool_use` blocks.
4. If client requested streaming, proxy emits synthetic Anthropic SSE downstream.

For non-`/v1/messages` paths (e.g. `/v1/messages/count_tokens`):
- proxy forwards raw request/response.

## 5) Bedrock/LiteLLM Compatibility Mitigations (Current)
When upstream returns
`litellm.UnsupportedParamsError: Bedrock doesn't support tool calling without tools=`:

1. Retry with:
   - `litellm_settings.modify_params=true`
   - `litellm.modify_params=true`

2. If still failing, retry in text-tool fallback mode:
   - remove upstream tool control keys (`tools`, `tool_choice`, etc.)
   - downgrade historical message blocks (`tool_use` / `tool_result`) into text markers
   - keep downstream transform so Claude Code still receives structured `tool_use`

Observed in current logs:
- `messages.bedrock_missing_tools_retry`
- `messages.bedrock_text_tool_fallback_retry`
- followed by `request.end status_code=200` for recent requests.

## 6) Current Health Signal
Recent log pattern shows:
- intermittent upstream 400 on first attempts (expected in this setup)
- proxy fallback path activates
- final response completes with status 200 in recent requests

Example recent terminal state (from log observations):
- multiple `request.end` entries with status 200 around 21:55-21:57 JST
- no new terminal `request.end status_code=400` in that recent window

## 7) Useful Operational Commands
### Service control
```bash
systemctl --user daemon-reload
systemctl --user restart litellm-kimi-toolproxy
systemctl --user status litellm-kimi-toolproxy --no-pager -l
```

### Log follow
```bash
tail -f ~/.local/state/kimi-tool-proxy/proxy.log
```

### Key event filter
```bash
rg -n "bedrock_missing_tools_retry|bedrock_text_tool_fallback_retry|messages.upstream_non_2xx|request.end\",\"status_code\":" ~/.local/state/kimi-tool-proxy/proxy.log | tail -n 120
```

### Health check
```bash
curl -s http://127.0.0.1:4100/health
```

## 8) Known Operational Notes
- High-volume payload logging is enabled (`LOG_PAYLOADS=1`, `DEBUG`).
  - Good for debugging
  - Higher log volume and possible sensitive prompt/tool argument exposure
- For normal operations after stabilization, consider:
  - `LOG_LEVEL=INFO`
  - `LOG_PAYLOADS=0`
  - smaller `LOG_PAYLOAD_MAX_CHARS`

## 9) Related Files
- `~/dev/kimi-bedrock-toolproxy/kimi_proxy.py`
- `~/dev/kimi-bedrock-toolproxy/run.sh`
- `~/dev/kimi-bedrock-toolproxy/litellm-kimi-toolproxy.service`
- `~/.config/systemd/user/litellm-kimi-toolproxy.service`
- `~/.config/systemd/user/litellm-kimi-toolproxy.service.d/override.conf`
- `~/.local/state/kimi-tool-proxy/proxy.log`
