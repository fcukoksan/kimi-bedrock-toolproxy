# kimi-bedrock-toolproxy

Transforming proxy for `Claude Code -> LiteLLM -> Bedrock (Kimi)`.

It solves two issues from your investigation:
- Kimi tool calls returned as plain text are rewritten into structured Anthropic `tool_use` blocks.
- Upstream streaming instability is bypassed by forcing upstream non-streaming and re-emitting Anthropic SSE downstream.
- If LiteLLM/Bedrock returns `UnsupportedParamsError` for tools, proxy auto-retries in text-tool mode (drops upstream `tools` and keeps marker-based tool calling).

## Files

- `kimi_proxy.py`: proxy server implementation (stdlib only, no external dependency)
- `test_parser.py`: parser/transform tests (unittest)

## Run

```bash
cd ~/dev/kimi-bedrock-toolproxy
python3 kimi_proxy.py \
  --listen-host 127.0.0.1 \
  --listen-port 4100 \
  --upstream-base-url http://127.0.0.1:4000
```

Optional env vars:

- `UPSTREAM_AUTH_TOKEN`: if LiteLLM requires bearer token and you want proxy to set it.
- `INJECT_TOOL_PROMPT=0`: disable tool-call format instruction injection.
- `LOG_LEVEL=DEBUG`: increase detail.
- `LOG_FILE=/path/to/proxy.log`: enable rotating file output.
- `LOG_PAYLOADS=1`: include redacted request/response payload snippets.
- `LOG_PAYLOAD_MAX_CHARS=12000`: snippet size cap.
- `LOG_UPSTREAM_ERROR_BODY=1`: include upstream error body snippets.
- `FALLBACK_MODEL=claude-sonnet-4-5-20250929`: retry target model when upstream returns invalid model.
- `ENABLE_INVALID_MODEL_FALLBACK=1`: enable automatic retry on invalid model.

## Claude Code wiring

Set Claude Code to this proxy (not LiteLLM directly):

```bash
export ANTHROPIC_BASE_URL="http://127.0.0.1:4100"
export ANTHROPIC_AUTH_TOKEN="<any-token-or-empty-if-not-required>"
claude --model claude-sonnet-4-5-20250929
```

The proxy forwards to LiteLLM at `http://127.0.0.1:4000`.

## Health check

```bash
curl -s http://127.0.0.1:4100/health
```

## systemd (user) example

```bash
cp ~/dev/kimi-bedrock-toolproxy/litellm-kimi-toolproxy.service \
  ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now litellm-kimi-toolproxy
systemctl --user status litellm-kimi-toolproxy
```

## Test

```bash
cd ~/dev/kimi-bedrock-toolproxy
python3 -m unittest -v test_parser.py
```

## Logging

- Every request is logged with `request_id` and lifecycle events:
  - `request.start`
  - `messages.request_summary`
  - `upstream.response` / `upstream.http_error` / `upstream.network_error`
  - `messages.transformed`
  - `messages.invalid_model_retry` (when fallback retry is triggered)
  - `messages.bedrock_missing_tools_retry` (retry with `modify_params`)
  - `messages.bedrock_text_tool_fallback_retry` (retry with tools removed for upstream text mode)
  - `request.end`
- All responses include `X-Proxy-Request-Id` header for cross-correlation.
- Default is safe mode (`LOG_PAYLOADS=0`) to avoid dumping prompts/tool arguments in logs.
- For incident debugging, temporarily set:

```bash
LOG_LEVEL=DEBUG LOG_PAYLOADS=1 LOG_PAYLOAD_MAX_CHARS=12000 ./run.sh
```

## Notes / limitations

- If Kimi emits `functions.toolu_xxx` (ID-like token) instead of an actual tool name, this proxy intentionally does **not** force-convert it, because the name cannot be mapped safely.
- For stream requests, tool output is emitted in a single synthesized chunk per block (not token-by-token).
