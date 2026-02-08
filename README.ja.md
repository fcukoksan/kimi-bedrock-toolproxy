[English](README.md) | [日本語](README.ja.md)

# kimi-bedrock-toolproxy

[LiteLLM Proxy](https://docs.litellm.ai/) の上に載せる変換ミドルウェア。
Claude Code から LiteLLM 経由で AWS Bedrock 上の Kimi K2.5 を使う際に発生する
ツール呼び出し・ストリーミングの非互換を吸収する。

## アーキテクチャ

```
Claude Code
    |  Anthropic Messages API (HTTP)
    v
kimi_proxy.py  (:4100)          <-- このリポジトリ
    |  Anthropic Messages API (HTTP)
    v
LiteLLM Proxy  (:4000)          <-- 別途セットアップが必要
    |  Bedrock Converse API
    v
AWS Bedrock  (moonshotai.kimi-k2.5, us-west-2)
```

**LiteLLM Proxy は本リポジトリの範囲外であり、別途インストール・設定・起動が必要。**
LiteLLM が Bedrock モデルへのルーティングと認証を担い、本プロキシはその応答を
Claude Code が期待する形式に変換する。

## このプロキシが解決する問題

| 問題 | 対策 |
|------|------|
| Kimi がツール呼び出しをプレーンテキスト (`<tool>...</tool>`) で返す | 構造化された Anthropic `tool_use` ブロックに変換 |
| LiteLLM + Bedrock のストリーミングが不安定 | upstream を常に非ストリームで呼び、合成 Anthropic SSE を返却 |
| Bedrock が `tools=` パラメータ無しのツール呼び出しを拒否 | `modify_params` リトライ → text-tool フォールバックの段階的リトライ |
| LiteLLM に存在しないモデル名を渡すとエラー | フォールバックモデルで自動リトライ |

## 前提条件

1. **LiteLLM Proxy** がポート 4000 で稼働していること

   ```bash
   pip install litellm
   # config.yaml で Bedrock モデルを定義し起動
   litellm --config ~/.config/litellm/config.yaml --port 4000
   ```

   LiteLLM の `config.yaml` 例:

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

   > `model_name` を Claude のモデル名にすることで、Claude Code のモデル名チェックを通過させる。

2. **AWS 認証情報** が `~/.aws/credentials` に設定済み (us-west-2 リージョン)

3. **Python 3.10+** (外部依存なし、stdlib のみ)

## ファイル構成

| ファイル | 説明 |
|----------|------|
| `kimi_proxy.py` | プロキシサーバ本体 (stdlib only) |
| `test_parser.py` | パーサ・変換のユニットテスト |
| `run.sh` | 環境変数からコマンドライン引数を組み立てて起動 |
| `claude-kimi.sh` | Claude Code 起動スクリプト例 (両サービスのヘルスチェック付き) |
| `litellm-kimi-toolproxy.service` | systemd ユーザーサービス定義 |

## 起動方法

```bash
cd ~/dev/kimi-bedrock-toolproxy
python3 kimi_proxy.py \
  --listen-host 127.0.0.1 \
  --listen-port 4100 \
  --upstream-base-url http://127.0.0.1:4000
```

または `run.sh` 経由 (環境変数で設定):

```bash
LISTEN_PORT=4100 UPSTREAM_BASE_URL=http://127.0.0.1:4000 ./run.sh
```

### 環境変数

| 変数 | デフォルト | 説明 |
|------|-----------|------|
| `LISTEN_HOST` | `127.0.0.1` | リッスンアドレス |
| `LISTEN_PORT` | `4100` | リッスンポート |
| `UPSTREAM_BASE_URL` | `http://127.0.0.1:4000` | LiteLLM Proxy の URL |
| `UPSTREAM_AUTH_TOKEN` | (なし) | LiteLLM が認証を要求する場合の Bearer トークン |
| `INJECT_TOOL_PROMPT` | `1` | ツール形式指示をシステムプロンプトに注入 |
| `FALLBACK_MODEL` | `claude-sonnet-4-5-20250929` | 無効モデルエラー時のリトライ先 |
| `ENABLE_INVALID_MODEL_FALLBACK` | `1` | 無効モデルフォールバックの有効化 |
| `LOG_LEVEL` | `INFO` | ログレベル (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |
| `LOG_FILE` | (なし) | ローテーションファイル出力先 |
| `LOG_PAYLOADS` | `0` | リクエスト/レスポンスのペイロードスニペットをログ出力 |
| `LOG_PAYLOAD_MAX_CHARS` | `6000` | ペイロードスニペットの最大文字数 |
| `LOG_UPSTREAM_ERROR_BODY` | `1` | upstream エラーボディのログ出力 |

## Claude Code との接続

Claude Code はこのプロキシ (4100) に接続する。LiteLLM (4000) に直接接続しない。

```bash
export ANTHROPIC_BASE_URL="http://127.0.0.1:4100"
export ANTHROPIC_AUTH_TOKEN="<any-token-or-empty>"
claude --model claude-sonnet-4-5-20250929
```

実用的な起動スクリプト例として `claude-kimi.sh` を同梱している。

```bash
./claude-kimi.sh                        # デフォルトモデルで起動
./claude-kimi.sh claude-sonnet-4-5-20250929  # モデル名を明示
```

### claude-kimi.sh の動作

`claude-kimi.sh` は以下を順番に実行する:

1. **LiteLLM Proxy (ポート 4000) のヘルスチェック** — 未起動なら `systemctl --user start litellm-proxy` で自動起動し、応答を最大 180 秒待機
2. **Kimi Tool Proxy (ポート 4100) のヘルスチェック** — 同様に未起動なら自動起動し、最大 90 秒待機
3. **LiteLLM 認証キーの読み込み** — `~/.config/litellm/master_key` が存在すればトークンとして使用
4. **Claude Code の起動** — `ANTHROPIC_BASE_URL` を Tool Proxy (4100) に向けて `claude --model` を実行

個人環境で使う場合は `~/claude-kimi.sh` にコピーして利用できる:

```bash
cp claude-kimi.sh ~/claude-kimi.sh
~/claude-kimi.sh
```

## ヘルスチェック

```bash
curl -s http://127.0.0.1:4100/health
```

## systemd (user) セットアップ

```bash
cp litellm-kimi-toolproxy.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now litellm-kimi-toolproxy
systemctl --user status litellm-kimi-toolproxy
```

## テスト

```bash
python3 -m unittest -v test_parser.py
```

## ログ

- 全リクエストに `request_id` を付与し、ライフサイクルイベントをログ出力:
  - `request.start` / `request.end`
  - `messages.request_summary` / `messages.transformed`
  - `upstream.response` / `upstream.http_error` / `upstream.network_error`
  - `messages.invalid_model_retry`
  - `messages.bedrock_missing_tools_retry`
  - `messages.bedrock_text_tool_fallback_retry`
- 全レスポンスに `X-Proxy-Request-Id` ヘッダーを付与
- デフォルトはセーフモード (`LOG_PAYLOADS=0`)。デバッグ時のみ有効化:

```bash
LOG_LEVEL=DEBUG LOG_PAYLOADS=1 LOG_PAYLOAD_MAX_CHARS=12000 ./run.sh
```

## 制限事項

- Kimi が `functions.toolu_xxx` (ID 風トークン) をツール名として返した場合、安全にマッピングできないため変換しない。
- ストリームリクエストでは、ツール出力はブロック単位の合成チャンクで返す (トークン単位ではない)。
