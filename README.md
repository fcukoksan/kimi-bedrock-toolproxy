[English](README.md) | [日本語](README.ja.md)

# kimi-bedrock-toolproxy

A transforming middleware that sits on top of [LiteLLM Proxy](https://docs.litellm.ai/).
It bridges the incompatibilities in tool calling and streaming that arise when using
Kimi K2.5 on AWS Bedrock as a backend for Claude Code via LiteLLM.

## Architecture

```
Claude Code
    |  Anthropic Messages API (HTTP)
    v
kimi_proxy.py  (:4100)          <-- this repository
    |  Anthropic Messages API (HTTP)
    v
LiteLLM Proxy  (:4000)          <-- set up separately
    |  Bedrock Converse API
    v
AWS Bedrock  (moonshotai.kimi-k2.5, us-west-2)
```

**LiteLLM Proxy is outside the scope of this repository and must be installed, configured, and started separately.**
LiteLLM handles routing and authentication to Bedrock models; this proxy transforms
the responses into the format Claude Code expects.

## What this proxy does

| Problem | Solution |
|---------|----------|
| Kimi returns tool calls as plain text (`<tool>...</tool>`) | Transforms into structured Anthropic `tool_use` blocks |
| LiteLLM + Bedrock streaming is unstable | Always calls upstream non-streaming; emits synthetic Anthropic SSE downstream |
| Bedrock rejects tool calls without `tools=` param | Staged retry: `modify_params` retry → text-tool fallback |
| Invalid model name passed to LiteLLM | Automatic retry with fallback model |

## Prerequisites

1. **LiteLLM Proxy** running on port 4000

   ```bash
   pip install litellm
   litellm --config ~/.config/litellm/config.yaml --port 4000
   ```

   Example `config.yaml`:

   ```yaml
   model_list:
     - model_name: claude-sonnet-4-5-20250929
       litellm_params:
         model: bedrock/converse/moonshotai.kimi-k2.5
         aws_region_name: us-west-2
         drop_params: true
         supported_openai_params:
           - tools
           - tool_choice
   ```

   > Setting `model_name` to a Claude model name lets it pass Claude Code's model name checks.

2. **AWS credentials** configured in `~/.aws/credentials` (us-west-2 region)

3. **Python 3.10+** (no external dependencies, stdlib only)

## Files

| File | Description |
|------|-------------|
| `kimi_proxy.py` | Proxy server (stdlib only) |
| `test_parser.py` | Parser/transform unit tests |
| `run.sh` | Launcher that maps env vars to CLI arguments |
| `claude-kimi.sh` | Example Claude Code startup script (with health checks for both services) |
| `litellm-kimi-toolproxy.service` | systemd user service unit |

## Run

```bash
cd ~/dev/kimi-bedrock-toolproxy
python3 kimi_proxy.py \
  --listen-host 127.0.0.1 \
  --listen-port 4100 \
  --upstream-base-url http://127.0.0.1:4000
```

Or via `run.sh` (configured through env vars):

```bash
LISTEN_PORT=4100 UPSTREAM_BASE_URL=http://127.0.0.1:4000 ./run.sh
```

### Environment variables

| Variable | Default | Description |
|----------|---------|-------------|
| `LISTEN_HOST` | `127.0.0.1` | Listen address |
| `LISTEN_PORT` | `4100` | Listen port |
| `UPSTREAM_BASE_URL` | `http://127.0.0.1:4000` | LiteLLM Proxy URL |
| `UPSTREAM_AUTH_TOKEN` | (none) | Bearer token for LiteLLM authentication |
| `INJECT_TOOL_PROMPT` | `1` | Inject tool format instructions into system prompt |
| `FALLBACK_MODEL` | `claude-sonnet-4-5-20250929` | Retry target on invalid model errors |
| `ENABLE_INVALID_MODEL_FALLBACK` | `1` | Enable invalid model fallback retry |
| `LOG_LEVEL` | `INFO` | Log level (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |
| `LOG_FILE` | (none) | Rotating log file path |
| `LOG_PAYLOADS` | `0` | Log redacted request/response payload snippets |
| `LOG_PAYLOAD_MAX_CHARS` | `6000` | Max characters for payload snippets |
| `LOG_UPSTREAM_ERROR_BODY` | `1` | Log upstream error response body snippets |

## Claude Code wiring

Point Claude Code at this proxy (4100), **not** LiteLLM (4000) directly.

```bash
export ANTHROPIC_BASE_URL="http://127.0.0.1:4100"
export ANTHROPIC_AUTH_TOKEN="<any-token-or-empty>"
claude --model claude-sonnet-4-5-20250929
```

A ready-to-use launcher script `claude-kimi.sh` is included.
It health-checks and auto-starts both services before launching Claude Code:

```bash
./claude-kimi.sh                        # default model
./claude-kimi.sh claude-sonnet-4-5-20250929  # explicit model
```

## Health check

```bash
curl -s http://127.0.0.1:4100/health
```

## systemd (user) setup

```bash
cp litellm-kimi-toolproxy.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now litellm-kimi-toolproxy
systemctl --user status litellm-kimi-toolproxy
```

## Test

```bash
python3 -m unittest -v test_parser.py
```

## Logging

- Every request is tagged with a `request_id` and lifecycle events are logged:
  - `request.start` / `request.end`
  - `messages.request_summary` / `messages.transformed`
  - `upstream.response` / `upstream.http_error` / `upstream.network_error`
  - `messages.invalid_model_retry`
  - `messages.bedrock_missing_tools_retry`
  - `messages.bedrock_text_tool_fallback_retry`
- All responses include an `X-Proxy-Request-Id` header for correlation.
- Default is safe mode (`LOG_PAYLOADS=0`). Enable for debugging:

```bash
LOG_LEVEL=DEBUG LOG_PAYLOADS=1 LOG_PAYLOAD_MAX_CHARS=12000 ./run.sh
```

## Notes / limitations

- When Kimi emits `functions.toolu_xxx` (an ID-like token) as a tool name, the proxy intentionally does **not** convert it, because the name cannot be mapped safely.
- For stream requests, tool output is emitted as a single synthesized chunk per block (not token-by-token).
