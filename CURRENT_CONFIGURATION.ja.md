# 現在の構成（kimi-bedrock-toolproxy）

最終更新: 2026-02-08 22:00 JST

## 1) 対象範囲
このドキュメントは、現在の実運用構成（有効状態）をまとめたものです。

- Claude Code -> kimi-bedrock-toolproxy
- kimi-bedrock-toolproxy -> LiteLLM (`http://127.0.0.1:4000`)
- LiteLLM -> Bedrock

リポジトリパス:
- `~/dev/kimi-bedrock-toolproxy`

主要ログ:
- `~/.local/state/kimi-tool-proxy/proxy.log`

## 2) 起動・プロセス構成
メインスクリプト:
- `~/dev/kimi-bedrock-toolproxy/run.sh`

systemd ユーザーサービス:
- `~/.config/systemd/user/litellm-kimi-toolproxy.service`

override:
- `~/.config/systemd/user/litellm-kimi-toolproxy.service.d/override.conf`

起動コマンド:
- `ExecStart=/usr/bin/env bash %h/dev/kimi-bedrock-toolproxy/run.sh`

## 3) 実効パラメータ
### ベース設定（`.service`）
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

### override（`override.conf`）
- `LOG_LEVEL=DEBUG`
- `LOG_PAYLOADS=1`
- `LOG_PAYLOAD_MAX_CHARS=20000`

### 現在の実効値
- `LOG_LEVEL=DEBUG`
- `LOG_PAYLOADS=1`
- `LOG_PAYLOAD_MAX_CHARS=20000`
- その他はベース設定が有効

## 4) リクエスト処理フロー
`POST /v1/messages` の場合:
1. Anthropic 互換のリクエストを受ける
2. upstream には `stream=false` で送る
3. テキスト埋め込みのツール呼び出しを `tool_use` 構造に変換する
4. クライアントが stream を要求した場合、下流へ擬似 Anthropic SSE を返す

`/v1/messages` 以外（例: `/v1/messages/count_tokens`）:
- raw で透過転送

## 5) Bedrock/LiteLLM 互換対策（現状）
upstream が次のエラーを返した場合:
`litellm.UnsupportedParamsError: Bedrock doesn't support tool calling without tools=`

以下の順でリトライします。

1. `modify_params` リトライ
- `litellm_settings.modify_params=true`
- `litellm.modify_params=true`

2. まだ失敗する場合は text-tool フォールバック
- upstream 向けの `tools` / `tool_choice` 等を除去
- 履歴中の `tool_use` / `tool_result` ブロックをテキスト化
- 下流側の変換は維持し、Claude Code には `tool_use` を返せるようにする

ログ上の確認イベント:
- `messages.bedrock_missing_tools_retry`
- `messages.bedrock_text_tool_fallback_retry`
- その後 `request.end status_code=200`

## 6) 現在の健全性
最近のログでは次の傾向です。
- 初回・中間で upstream 400 は発生しうる
- Proxy 側フォールバックが発火
- 最終応答は 200 で復帰

直近観測（21:55-21:57 JST）:
- `request.end status_code=200` が継続
- 新しい最終 400 は未発生

## 7) 運用コマンド
### サービス操作
```bash
systemctl --user daemon-reload
systemctl --user restart litellm-kimi-toolproxy
systemctl --user status litellm-kimi-toolproxy --no-pager -l
```

### ログ監視
```bash
tail -f ~/.local/state/kimi-tool-proxy/proxy.log
```

### 重要イベント抽出
```bash
rg -n "bedrock_missing_tools_retry|bedrock_text_tool_fallback_retry|messages.upstream_non_2xx|request.end\",\"status_code\":" ~/.local/state/kimi-tool-proxy/proxy.log | tail -n 120
```

### ヘルスチェック
```bash
curl -s http://127.0.0.1:4100/health
```

## 8) 運用メモ
- 現在はデバッグ優先設定（`DEBUG` + `LOG_PAYLOADS=1`）
  - 調査には有効
  - ログ量増加、ペイロード情報露出に注意
- 安定運用へ戻す場合の推奨:
  - `LOG_LEVEL=INFO`
  - `LOG_PAYLOADS=0`
  - `LOG_PAYLOAD_MAX_CHARS` を縮小

## 9) 関連ファイル
- `~/dev/kimi-bedrock-toolproxy/kimi_proxy.py`
- `~/dev/kimi-bedrock-toolproxy/run.sh`
- `~/dev/kimi-bedrock-toolproxy/litellm-kimi-toolproxy.service`
- `~/.config/systemd/user/litellm-kimi-toolproxy.service`
- `~/.config/systemd/user/litellm-kimi-toolproxy.service.d/override.conf`
- `~/.local/state/kimi-tool-proxy/proxy.log`
