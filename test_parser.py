import os
import unittest

from kimi_proxy import (
    ToolSpec,
    _build_tool_contract_prompt,
    _downgrade_messages_for_text_tool_mode,
    _enable_litellm_modify_params,
    _force_text_tool_mode_payload,
    _is_bedrock_missing_tools_http_error,
    _is_invalid_model_http_error,
    _sanitize_upstream_payload,
    parse_tool_segments,
    stream_events_from_message,
    transform_message,
)


class ToolParserTests(unittest.TestCase):
    def test_detects_invalid_model_http_error(self):
        body = b'{\"error\":{\"message\":\"400: Invalid model name passed in model=claude-haiku-4-5-20251001\"}}'
        self.assertTrue(_is_invalid_model_http_error(400, body))
        self.assertFalse(_is_invalid_model_http_error(500, body))

    def test_detects_bedrock_missing_tools_http_error(self):
        body = (
            b'{"error":{"message":"litellm.UnsupportedParamsError: Bedrock doesn\'t support tool calling '
            b'without `tools=` param specified"}}'
        )
        self.assertTrue(_is_bedrock_missing_tools_http_error(400, body))
        self.assertFalse(_is_bedrock_missing_tools_http_error(500, body))

    def test_sanitize_upstream_payload_removes_tool_controls_without_tools(self):
        payload = {
            "model": "claude-sonnet-4-5-20250929",
            "messages": [{"role": "user", "content": [{"type": "text", "text": "hello"}]}],
            "tools": [],
            "tool_choice": {"type": "auto"},
            "parallel_tool_calls": True,
        }
        sanitized, meta = _sanitize_upstream_payload(payload)
        self.assertNotIn("tools", sanitized)
        self.assertNotIn("tool_choice", sanitized)
        self.assertNotIn("parallel_tool_calls", sanitized)
        self.assertIn("tools", meta["removed_keys"])

    def test_enable_litellm_modify_params_adds_flags(self):
        payload = {"model": "claude-sonnet-4-5-20250929"}
        updated, added = _enable_litellm_modify_params(payload)
        self.assertTrue(updated["litellm_settings"]["modify_params"])
        self.assertTrue(updated["litellm.modify_params"])
        self.assertIn("litellm_settings.modify_params", added)

    def test_build_tool_contract_prompt_lists_tools(self):
        prompt = _build_tool_contract_prompt(["Bash", "Read"])
        self.assertIn("Tool call contract:", prompt)
        self.assertIn("- Bash", prompt)
        self.assertIn("- Read", prompt)

    def test_force_text_tool_mode_payload_drops_tools_and_injects_prompt(self):
        payload = {
            "model": "claude-sonnet-4-5-20250929",
            "tools": [{"name": "Bash"}],
            "tool_choice": {"type": "auto"},
            "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
        }
        out, meta = _force_text_tool_mode_payload(
            payload,
            allowed_tool_names={"Bash"},
            inject_tool_prompt=True,
        )
        self.assertNotIn("tools", out)
        self.assertNotIn("tool_choice", out)
        self.assertIn("tools", meta["removed_keys"])
        self.assertTrue(meta["injected_prompt"])
        self.assertIn("Available tools", out["system"])

    def test_downgrade_messages_converts_tool_blocks_to_text(self):
        payload = {
            "messages": [
                {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "before"},
                        {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "pwd"}},
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "toolu_1", "content": [{"type": "text", "text": "/tmp"}]}
                    ],
                },
            ]
        }
        out, stats = _downgrade_messages_for_text_tool_mode(payload)
        self.assertEqual(stats["converted_messages"], 2)
        self.assertEqual(stats["converted_blocks"], 2)
        assistant_content = out["messages"][0]["content"]
        user_content = out["messages"][1]["content"]
        self.assertEqual(assistant_content[0]["type"], "text")
        self.assertEqual(assistant_content[1]["type"], "text")
        self.assertIn("<tool>Bash</tool>", assistant_content[1]["text"])
        self.assertIn("<tool_result tool_use_id=\"toolu_1\">", user_content[0]["text"])

    def test_parses_xml_tool_call(self):
        text = "<tool>read_file</tool>\n<parameter>{\"file_path\":\"/etc/hostname\"}</parameter>"
        blocks = parse_tool_segments(text, {"read_file"})

        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["type"], "tool_use")
        self.assertEqual(blocks[0]["name"], "read_file")
        self.assertEqual(blocks[0]["input"]["file_path"], "/etc/hostname")

    def test_parses_token_style_tool_call(self):
        text = (
            "<|tool_calls_section_begin|>\n"
            "<|tool_call_begin|>functions.read_file<|tool_call_argument_begin|>{\"file_path\":\"/tmp/a.txt\"}<|tool_call_end|>\n"
            "<|tool_calls_section_end|>"
        )
        blocks = parse_tool_segments(text, {"read_file"})

        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["type"], "tool_use")
        self.assertEqual(blocks[0]["name"], "read_file")
        self.assertEqual(blocks[0]["input"]["file_path"], "/tmp/a.txt")

    def test_unknown_toolu_id_is_not_forced_to_tool_use(self):
        text = (
            "<|tool_call_begin|>functions.toolu_abc123<|tool_call_argument_begin|>{\"x\":1}<|tool_call_end|>"
        )
        blocks = parse_tool_segments(text, {"read_file"})

        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["type"], "text")

    def test_toolu_id_resolved_to_bash_by_schema(self):
        text = (
            "<|tool_call_begin|>functions.toolu_abc123<|tool_call_argument_begin|>"
            "{\"command\":\"ls -la\",\"description\":\"list files\"}"
            "<|tool_call_end|>"
        )
        specs = [
            ToolSpec(name="Read", schema_keys={"file_path", "offset", "limit"}, required_keys={"file_path"}),
            ToolSpec(name="Bash", schema_keys={"command", "description"}, required_keys={"command"}),
        ]
        blocks = parse_tool_segments(text, {"Read", "Bash"}, specs)

        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["type"], "tool_use")
        self.assertEqual(blocks[0]["name"], "Bash")
        self.assertEqual(blocks[0]["input"]["command"], "ls -la")

    def test_toolu_pattern_path_maps_to_grep(self):
        home = os.path.expanduser("~")
        text = (
            "<|tool_call_begin|>functions.toolu_abc123<|tool_call_argument_begin|>"
            f'{{"pattern":"codex","path":"{home}/dev/myproject"}}'
            "<|tool_call_end|>"
        )
        blocks = parse_tool_segments(text, {"Grep", "Glob"})
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["type"], "tool_use")
        self.assertEqual(blocks[0]["name"], "Grep")
        self.assertEqual(blocks[0]["input"]["pattern"], "codex")

    def test_toolu_relative_path_filename_maps_to_serena_find_file(self):
        home = os.path.expanduser("~")
        text = (
            "<|tool_call_begin|>functions.toolu_abc123<|tool_call_argument_begin|>"
            f'{{"relative_path":"{home}/dev/myproject","filename":"**/codex*"}}'
            "<|tool_call_end|>"
        )
        blocks = parse_tool_segments(text, {"mcp__plugin_serena_serena__find_file"})
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["type"], "tool_use")
        self.assertEqual(blocks[0]["name"], "mcp__plugin_serena_serena__find_file")
        self.assertEqual(blocks[0]["input"]["relative_path"], "dev/myproject")
        self.assertEqual(blocks[0]["input"]["file_mask"], "**/codex*")
        self.assertNotIn("filename", blocks[0]["input"])

    def test_xml_list_dir_maps_to_serena_tool_name_and_relative_path(self):
        home = os.path.expanduser("~")
        text = f'<tool>list_dir</tool><parameter>{{"path":"{home}/dev/myproject"}}</parameter>'
        blocks = parse_tool_segments(text, {"mcp__plugin_serena_serena__list_dir"})

        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["type"], "tool_use")
        self.assertEqual(blocks[0]["name"], "mcp__plugin_serena_serena__list_dir")
        self.assertEqual(blocks[0]["input"]["relative_path"], "dev/myproject")
        self.assertFalse(blocks[0]["input"]["recursive"])

    def test_no_tools_provided_keeps_text(self):
        text = '<tool>Read:0</tool><parameter>{"file":"/tmp/a.txt"}</parameter>'
        blocks = parse_tool_segments(text, set())
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["type"], "text")

    def test_transform_sets_stop_reason_tool_use(self):
        message = {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-sonnet-4-5-20250929",
            "content": [
                {
                    "type": "text",
                    "text": "<tool>read_file</tool><parameter>{\"file_path\":\"/etc/hosts\"}</parameter>",
                }
            ],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 2},
        }

        out = transform_message(message, {"read_file"})

        self.assertEqual(out["stop_reason"], "tool_use")
        self.assertEqual(out["content"][0]["type"], "tool_use")

    def test_stream_events_include_tool_use_delta(self):
        message = {
            "id": "msg_1",
            "model": "claude-sonnet-4-5-20250929",
            "content": [
                {"type": "tool_use", "id": "toolu_abc", "name": "read_file", "input": {"file_path": "/x"}}
            ],
            "stop_reason": "tool_use",
            "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 20},
        }

        events = stream_events_from_message(message)
        event_names = [name for name, _ in events]

        self.assertIn("message_start", event_names)
        self.assertIn("content_block_start", event_names)
        self.assertIn("content_block_delta", event_names)
        self.assertIn("content_block_stop", event_names)
        self.assertIn("message_delta", event_names)
        self.assertEqual(event_names[-1], "message_stop")


if __name__ == "__main__":
    unittest.main()
