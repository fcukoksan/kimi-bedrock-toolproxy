#!/usr/bin/env python3
"""Anthropic-compatible transforming proxy for LiteLLM + Bedrock Kimi.

Design:
- Client (Claude Code) requests /v1/messages with stream true/false.
- Proxy always calls upstream with stream=false to avoid Kimi streaming issues.
- Proxy rewrites text-encoded tool calls into structured tool_use blocks.
- If client requested stream=true, proxy emits synthetic Anthropic SSE events.
"""

from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import os
import time
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib import error, parse, request

LOGGER = logging.getLogger("kimi-tool-proxy")

MARKER_TOOL_CALL_BEGIN = "<|tool_call_begin|>"
MARKER_TOOL_ARG_BEGIN = "<|tool_call_argument_begin|>"
MARKER_TOOL_CALL_END = "<|tool_call_end|>"
MARKER_SECTION_BEGIN = "<|tool_calls_section_begin|>"
MARKER_SECTION_END = "<|tool_calls_section_end|>"

XML_TOOL_OPEN = "<tool>"
XML_TOOL_CLOSE = "</tool>"
XML_PARAM_OPEN = "<parameter>"
XML_PARAM_CLOSE = "</parameter>"
XML_PARAMS_OPEN = "<parameters>"
XML_PARAMS_CLOSE = "</parameters>"

TOOL_PROMPT = (
    "Tool call contract:\n"
    "If you need to call a tool, output ONLY this exact format and no extra text:\n"
    "<tool>TOOL_NAME</tool>\n"
    "<parameter>{JSON_OBJECT}</parameter>\n"
    "TOOL_NAME must be one of the provided tools."
)
TOOL_LIST_PROMPT_MAX_NAMES = 128


@dataclass
class ToolCallCandidate:
    start: int
    end: int
    name_raw: str
    args_raw: str


@dataclass
class ProxyConfig:
    listen_host: str
    listen_port: int
    upstream_base_url: str
    upstream_auth_token: str | None
    request_timeout_sec: float
    inject_tool_prompt: bool
    log_payloads: bool
    log_payload_max_chars: int
    log_upstream_error_body: bool
    fallback_model: str | None
    enable_invalid_model_fallback: bool


@dataclass
class ToolSpec:
    name: str
    schema_keys: set[str]
    required_keys: set[str]


SENSITIVE_HEADER_KEYS = {
    "authorization",
    "x-api-key",
    "cookie",
    "set-cookie",
    "anthropic-auth-token",
}

SENSITIVE_JSON_KEYS = {
    "authorization",
    "api_key",
    "apikey",
    "token",
    "access_token",
    "secret",
    "password",
}


class UpstreamNetworkError(Exception):
    """Raised when upstream is unreachable."""


def _clean_text_markers(text: str) -> str:
    cleaned = text
    cleaned = cleaned.replace(MARKER_SECTION_BEGIN, "")
    cleaned = cleaned.replace(MARKER_SECTION_END, "")
    return cleaned


def _new_request_id() -> str:
    return f"req_{uuid.uuid4().hex[:12]}"


def _truncate_text(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}...(truncated, len={len(text)})"


def _redact_for_log(value: Any) -> Any:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if k.lower() in SENSITIVE_JSON_KEYS:
                out[k] = "***REDACTED***"
            else:
                out[k] = _redact_for_log(v)
        return out
    if isinstance(value, list):
        return [_redact_for_log(v) for v in value]
    return value


def _summarize_headers(headers: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    if not hasattr(headers, "items"):
        return out
    for key, value in headers.items():
        if key.lower() in SENSITIVE_HEADER_KEYS:
            out[key] = "***REDACTED***"
        else:
            out[key] = value
    return out


def _summarize_content_blocks(content: Any) -> dict[str, int]:
    summary = {"total": 0, "text": 0, "tool_use": 0, "tool_result": 0, "other": 0}
    if not isinstance(content, list):
        return summary
    summary["total"] = len(content)
    for block in content:
        if not isinstance(block, dict):
            summary["other"] += 1
            continue
        block_type = block.get("type")
        if block_type in {"text", "tool_use", "tool_result"}:
            summary[block_type] += 1
        else:
            summary["other"] += 1
    return summary


def _payload_summary(payload: dict[str, Any]) -> dict[str, Any]:
    tools = payload.get("tools")
    messages = payload.get("messages")
    return {
        "model": payload.get("model"),
        "stream": bool(payload.get("stream", False)),
        "max_tokens": payload.get("max_tokens"),
        "temperature": payload.get("temperature"),
        "tool_count": len(tools) if isinstance(tools, list) else 0,
        "message_count": len(messages) if isinstance(messages, list) else 0,
    }


def _log_payload_snippet(payload: Any, max_chars: int) -> str:
    redacted = _redact_for_log(payload)
    text = _json_dumps(redacted)
    return _truncate_text(text, max_chars)


def _is_invalid_model_http_error(status_code: int, response_body: bytes) -> bool:
    if status_code != 400:
        return False
    body_text = _safe_decode_body(response_body)
    return "Invalid model name passed in model=" in body_text


def _is_bedrock_missing_tools_http_error(status_code: int, response_body: bytes) -> bool:
    if status_code != 400:
        return False
    body_text = _safe_decode_body(response_body)
    return "doesn't support tool calling without `tools=` param specified" in body_text


def _payload_meta(payload: dict[str, Any]) -> dict[str, Any]:
    tools = payload.get("tools")
    tool_choice = payload.get("tool_choice")
    tool_choice_type: str | None = None
    if isinstance(tool_choice, dict):
        raw_type = tool_choice.get("type")
        if isinstance(raw_type, str):
            tool_choice_type = raw_type
    elif isinstance(tool_choice, str):
        tool_choice_type = tool_choice

    return {
        "top_level_keys": sorted(payload.keys()),
        "has_tools_key": "tools" in payload,
        "tool_count": len(tools) if isinstance(tools, list) else 0,
        "has_tool_choice": "tool_choice" in payload,
        "tool_choice_type": tool_choice_type,
        "has_output_config": "output_config" in payload,
        "has_litellm_settings": "litellm_settings" in payload,
    }


def _sanitize_upstream_payload(payload: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Apply conservative normalizations for LiteLLM Bedrock compatibility."""
    cloned = dict(payload)
    removed_keys: list[str] = []
    adjusted_fields: list[str] = []

    tools = cloned.get("tools")
    has_tools = isinstance(tools, list) and len(tools) > 0

    if not has_tools:
        if "tools" in cloned:
            cloned.pop("tools", None)
            removed_keys.append("tools")
        for key in ("tool_choice", "parallel_tool_calls", "disable_parallel_tool_use", "tool_config"):
            if key in cloned:
                cloned.pop(key, None)
                removed_keys.append(key)
    else:
        tool_choice = cloned.get("tool_choice")
        if isinstance(tool_choice, dict):
            # Bedrock/LiteLLM combinations can reject "any"; "auto" keeps behavior close enough.
            if tool_choice.get("type") == "any":
                normalized = dict(tool_choice)
                normalized["type"] = "auto"
                cloned["tool_choice"] = normalized
                adjusted_fields.append("tool_choice:any->auto")
        elif tool_choice is not None and not isinstance(tool_choice, str):
            cloned.pop("tool_choice", None)
            removed_keys.append("tool_choice")

    return cloned, {"removed_keys": removed_keys, "adjusted_fields": adjusted_fields}


def _enable_litellm_modify_params(payload: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    cloned = dict(payload)
    added_flags: list[str] = []

    settings = cloned.get("litellm_settings")
    new_settings = dict(settings) if isinstance(settings, dict) else {}
    if new_settings.get("modify_params") is not True:
        new_settings["modify_params"] = True
        added_flags.append("litellm_settings.modify_params")
    cloned["litellm_settings"] = new_settings

    if cloned.get("litellm.modify_params") is not True:
        cloned["litellm.modify_params"] = True
        added_flags.append("litellm.modify_params")

    return cloned, added_flags


def _build_tool_contract_prompt(tool_names: list[str]) -> str:
    cleaned_names = sorted({name.strip() for name in tool_names if isinstance(name, str) and name.strip()})
    if not cleaned_names:
        return TOOL_PROMPT

    listed_names = cleaned_names[:TOOL_LIST_PROMPT_MAX_NAMES]
    lines = [TOOL_PROMPT, "", "Available tools (exact names):"]
    lines.extend(f"- {name}" for name in listed_names)
    hidden_count = len(cleaned_names) - len(listed_names)
    if hidden_count > 0:
        lines.append(f"- ... ({hidden_count} more omitted)")
    return "\n".join(lines)


def _append_system_text(system_value: Any, append_text: str) -> tuple[Any, bool]:
    if not append_text:
        return system_value, False

    if system_value is None:
        return append_text, True

    if isinstance(system_value, str):
        if append_text in system_value:
            return system_value, False
        if not system_value:
            return append_text, True
        return f"{system_value}\n\n{append_text}", True

    if isinstance(system_value, list):
        for block in system_value:
            if not isinstance(block, dict):
                continue
            if block.get("type") != "text":
                continue
            text = block.get("text")
            if isinstance(text, str) and append_text in text:
                return system_value, False
        copied_blocks = list(system_value)
        copied_blocks.append({"type": "text", "text": append_text})
        return copied_blocks, True

    return system_value, False


def _stringify_tool_result_content(value: Any) -> str:
    if isinstance(value, str):
        return value

    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
                continue
            if isinstance(item, dict):
                if item.get("type") == "text" and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                else:
                    parts.append(_json_dumps(item))
                continue
            parts.append(str(item))
        return "\n".join(part for part in parts if part)

    if isinstance(value, dict):
        return _json_dumps(value)

    if value is None:
        return ""

    return str(value)


def _convert_block_to_text(block: dict[str, Any]) -> tuple[str | None, bool]:
    block_type = block.get("type")
    if block_type == "text":
        text = block.get("text")
        return (text if isinstance(text, str) else ""), False

    if block_type == "tool_use":
        name = block.get("name")
        if not isinstance(name, str) or not name:
            name = "unknown_tool"
        tool_input = block.get("input")
        if not isinstance(tool_input, dict):
            tool_input = {}
        converted = (
            f"{MARKER_SECTION_BEGIN}\n"
            f"{XML_TOOL_OPEN}{name}{XML_TOOL_CLOSE}\n"
            f"{XML_PARAM_OPEN}{_json_dumps(tool_input)}{XML_PARAM_CLOSE}\n"
            f"{MARKER_SECTION_END}"
        )
        return converted, True

    if block_type == "tool_result":
        tool_use_id = block.get("tool_use_id")
        if not isinstance(tool_use_id, str) or not tool_use_id:
            tool_use_id = "unknown_tool_use_id"
        content_text = _stringify_tool_result_content(block.get("content"))
        converted = f"<tool_result tool_use_id=\"{tool_use_id}\">\n{content_text}\n</tool_result>"
        return converted, True

    return _json_dumps(block), True


def _downgrade_messages_for_text_tool_mode(payload: dict[str, Any]) -> tuple[dict[str, Any], dict[str, int]]:
    cloned = dict(payload)
    messages = cloned.get("messages")
    if not isinstance(messages, list):
        return cloned, {"converted_messages": 0, "converted_blocks": 0}

    converted_messages = 0
    converted_blocks = 0
    new_messages: list[Any] = []

    for msg in messages:
        if not isinstance(msg, dict):
            new_messages.append(msg)
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            new_messages.append(msg)
            continue

        new_content: list[dict[str, str]] = []
        message_had_conversion = False
        for block in content:
            if not isinstance(block, dict):
                text = str(block)
                if text:
                    new_content.append({"type": "text", "text": text})
                message_had_conversion = True
                converted_blocks += 1
                continue

            converted_text, changed = _convert_block_to_text(block)
            if changed:
                message_had_conversion = True
                converted_blocks += 1
            if converted_text:
                new_content.append({"type": "text", "text": converted_text})

        if message_had_conversion:
            converted_messages += 1

        new_msg = dict(msg)
        new_msg["content"] = new_content
        new_messages.append(new_msg)

    cloned["messages"] = new_messages
    return cloned, {"converted_messages": converted_messages, "converted_blocks": converted_blocks}


def _force_text_tool_mode_payload(
    payload: dict[str, Any],
    *,
    allowed_tool_names: set[str],
    inject_tool_prompt: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Drop upstream-native tool controls and keep tool use as text markers only."""
    cloned, rewrite_stats = _downgrade_messages_for_text_tool_mode(payload)
    removed_keys: list[str] = []

    for key in ("tools", "tool_choice", "parallel_tool_calls", "disable_parallel_tool_use", "tool_config"):
        if key in cloned:
            cloned.pop(key, None)
            removed_keys.append(key)

    injected_prompt = False
    if inject_tool_prompt and allowed_tool_names:
        system_prompt = _build_tool_contract_prompt(sorted(allowed_tool_names))
        updated_system, injected_prompt = _append_system_text(cloned.get("system"), system_prompt)
        if injected_prompt:
            cloned["system"] = updated_system

    return cloned, {
        "removed_keys": removed_keys,
        "injected_prompt": injected_prompt,
        "tool_name_count": len(allowed_tool_names),
        "rewritten_message_count": rewrite_stats["converted_messages"],
        "rewritten_block_count": rewrite_stats["converted_blocks"],
    }


def _extract_token_candidates(text: str) -> list[ToolCallCandidate]:
    out: list[ToolCallCandidate] = []
    pos = 0
    while True:
        start = text.find(MARKER_TOOL_CALL_BEGIN, pos)
        if start < 0:
            break

        name_start = start + len(MARKER_TOOL_CALL_BEGIN)
        arg_begin = text.find(MARKER_TOOL_ARG_BEGIN, name_start)
        if arg_begin < 0:
            break

        call_end = text.find(MARKER_TOOL_CALL_END, arg_begin + len(MARKER_TOOL_ARG_BEGIN))
        if call_end < 0:
            break

        name_raw = text[name_start:arg_begin].strip()
        args_raw = text[arg_begin + len(MARKER_TOOL_ARG_BEGIN):call_end].strip()
        out.append(ToolCallCandidate(start=start, end=call_end + len(MARKER_TOOL_CALL_END), name_raw=name_raw, args_raw=args_raw))
        pos = call_end + len(MARKER_TOOL_CALL_END)

    return out


def _extract_xml_candidates(text: str) -> list[ToolCallCandidate]:
    out: list[ToolCallCandidate] = []
    pos = 0
    while True:
        tool_start = text.find(XML_TOOL_OPEN, pos)
        if tool_start < 0:
            break

        tool_name_start = tool_start + len(XML_TOOL_OPEN)
        tool_end = text.find(XML_TOOL_CLOSE, tool_name_start)
        if tool_end < 0:
            break

        name_raw = text[tool_name_start:tool_end].strip()

        param_open = text.find(XML_PARAM_OPEN, tool_end + len(XML_TOOL_CLOSE))
        param_close = -1
        open_tag = ""
        close_tag = ""

        if param_open >= 0:
            open_tag = XML_PARAM_OPEN
            close_tag = XML_PARAM_CLOSE
            param_close = text.find(close_tag, param_open + len(open_tag))

        if param_open < 0 or param_close < 0:
            param_open = text.find(XML_PARAMS_OPEN, tool_end + len(XML_TOOL_CLOSE))
            if param_open >= 0:
                open_tag = XML_PARAMS_OPEN
                close_tag = XML_PARAMS_CLOSE
                param_close = text.find(close_tag, param_open + len(open_tag))

        if param_open < 0 or param_close < 0:
            pos = tool_end + len(XML_TOOL_CLOSE)
            continue

        args_raw = text[param_open + len(open_tag):param_close].strip()
        out.append(ToolCallCandidate(start=tool_start, end=param_close + len(close_tag), name_raw=name_raw, args_raw=args_raw))
        pos = param_close + len(close_tag)

    return out


def _parse_json_args(args_raw: str) -> dict[str, Any] | None:
    value = args_raw.strip()

    if value.startswith("```"):
        value = value.strip("`")
        if value.lower().startswith("json"):
            value = value[4:]
        value = value.strip()

    # Best-effort extraction for surrounding garbage.
    first = value.find("{")
    last = value.rfind("}")
    if first >= 0 and last > first:
        value = value[first:last + 1]

    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return None

    if isinstance(parsed, dict):
        return parsed
    return None


def _normalize_tool_name(raw: str, allowed_tool_names: set[str]) -> str | None:
    name = raw.strip()
    for prefix in ("functions.", "function.", "tools."):
        if name.startswith(prefix):
            name = name[len(prefix):]

    tail = name.split(".")[-1]

    if tail.startswith("toolu_"):
        return None

    if not allowed_tool_names:
        return tail

    if name in allowed_tool_names:
        return name
    if tail in allowed_tool_names:
        return tail

    lower_map = {tool_name.lower(): tool_name for tool_name in allowed_tool_names}
    if name.lower() in lower_map:
        return lower_map[name.lower()]
    if tail.lower() in lower_map:
        return lower_map[tail.lower()]

    return None


def _lookup_allowed_tool_by_suffix(raw_name: str, allowed_tool_names: set[str]) -> str | None:
    if not raw_name or not allowed_tool_names:
        return None

    value = raw_name.strip().lower()
    if ":" in value:
        value = value.split(":", 1)[0]
    candidates = [
        name
        for name in allowed_tool_names
        if name.lower() == value
        or name.lower().endswith(f"__{value}")
        or name.lower().endswith(f".{value}")
        or name.lower().split("__")[-1] == value
        or name.lower().split(".")[-1] == value
    ]
    if len(candidates) == 1:
        return candidates[0]
    return None


def _pick_allowed_tool_name(
    allowed_tool_names: set[str],
    preferred_names: list[str],
    preferred_suffixes: list[str] | None = None,
) -> str | None:
    lower_map = {name.lower(): name for name in allowed_tool_names}
    for name in preferred_names:
        hit = lower_map.get(name.lower())
        if hit:
            return hit

    if preferred_suffixes:
        for suffix in preferred_suffixes:
            suffix_lc = suffix.lower()
            candidates = [name for name in allowed_tool_names if name.lower().endswith(suffix_lc)]
            if len(candidates) == 1:
                return candidates[0]
    return None


def _resolve_tool_name_by_args(arg_keys: set[str], allowed_tool_names: set[str]) -> str | None:
    # Common Serena find_file shape.
    if {"filename", "relative_path"} <= arg_keys or {"file_mask", "relative_path"} <= arg_keys:
        hit = _pick_allowed_tool_name(
            allowed_tool_names,
            preferred_names=["mcp__plugin_serena_serena__find_file", "find_file"],
            preferred_suffixes=["__find_file", ".find_file"],
        )
        if hit:
            return hit

    # Grep-like shape from Claude/Codex style toolu_* calls.
    if "pattern" in arg_keys:
        hit = _pick_allowed_tool_name(
            allowed_tool_names,
            preferred_names=["Grep", "grep"],
            preferred_suffixes=["__grep", ".grep"],
        )
        if hit:
            return hit

    # Serena search_for_pattern shape.
    if {"substring_pattern", "relative_path"} <= arg_keys:
        hit = _pick_allowed_tool_name(
            allowed_tool_names,
            preferred_names=["mcp__plugin_serena_serena__search_for_pattern", "search_for_pattern"],
            preferred_suffixes=["__search_for_pattern", ".search_for_pattern"],
        )
        if hit:
            return hit

    # Glob-like shape.
    if "pattern" in arg_keys and "path" in arg_keys:
        hit = _pick_allowed_tool_name(
            allowed_tool_names,
            preferred_names=["Glob", "glob"],
            preferred_suffixes=["__glob", ".glob"],
        )
        if hit:
            return hit

    return None


_HOME_DIR = os.path.expanduser("~")
_HOME_DIR_SLASH = _HOME_DIR + "/"


def _abs_to_relative(path: str) -> str:
    """Convert an absolute home-directory path to a relative one."""
    if path == _HOME_DIR:
        return "."
    if path.startswith(_HOME_DIR_SLASH):
        return path[len(_HOME_DIR_SLASH):]
    return path


def _relativize_path_key(normalized: dict[str, Any], key: str = "relative_path") -> None:
    """If *key* in *normalized* is an absolute home-dir path, make it relative."""
    val = normalized.get(key)
    if isinstance(val, str):
        normalized[key] = _abs_to_relative(val)


def _normalize_tool_input_for_tool(tool_name: str, tool_input: dict[str, Any]) -> dict[str, Any]:
    """Adjust common argument shape mismatches for known tools."""
    normalized = dict(tool_input)
    lower_name = tool_name.lower()

    # Serena list_dir expects relative_path/recursive.
    if lower_name.endswith("__list_dir") or lower_name == "list_dir":
        path = normalized.get("path")
        if "relative_path" not in normalized and isinstance(path, str) and path:
            normalized["relative_path"] = _abs_to_relative(path)
            normalized.pop("path", None)
        if "recursive" not in normalized:
            normalized["recursive"] = False
        _relativize_path_key(normalized)

    # Serena find_file expects file_mask + relative_path.
    if lower_name.endswith("__find_file") or lower_name == "find_file":
        if "file_mask" not in normalized and isinstance(normalized.get("filename"), str):
            normalized["file_mask"] = normalized["filename"]
            normalized.pop("filename", None)
        _relativize_path_key(normalized)

    # Grep often uses `glob`; Kimi sometimes emits `filename`.
    if lower_name == "grep" or lower_name.endswith("__grep"):
        if "glob" not in normalized and isinstance(normalized.get("filename"), str):
            normalized["glob"] = normalized["filename"]
            normalized.pop("filename", None)

    # Serena search_for_pattern expects substring_pattern.
    if lower_name.endswith("__search_for_pattern") or lower_name == "search_for_pattern":
        if "substring_pattern" not in normalized and isinstance(normalized.get("pattern"), str):
            normalized["substring_pattern"] = normalized["pattern"]
            normalized.pop("pattern", None)
        _relativize_path_key(normalized)

    return normalized


def parse_tool_segments(
    text: str,
    allowed_tool_names: set[str],
    tool_specs: list[ToolSpec] | None = None,
) -> list[dict[str, Any]]:
    """Parse text into Anthropic-like blocks: text / tool_use."""
    tool_specs = tool_specs or []
    if not allowed_tool_names:
        cleaned = _clean_text_markers(text)
        return [{"type": "text", "text": cleaned}] if cleaned else []

    raw_candidates = _extract_token_candidates(text) + _extract_xml_candidates(text)
    raw_candidates.sort(key=lambda c: (c.start, c.end))

    accepted: list[tuple[ToolCallCandidate, str, dict[str, Any]]] = []
    current_end = -1
    for cand in raw_candidates:
        if cand.start < current_end:
            continue

        tool_input = _parse_json_args(cand.args_raw)
        if tool_input is None:
            continue

        tool_name = _resolve_tool_name(cand.name_raw, tool_input, allowed_tool_names, tool_specs)
        if not tool_name:
            continue

        accepted.append((cand, tool_name, _normalize_tool_input_for_tool(tool_name, tool_input)))
        current_end = cand.end

    if not accepted:
        cleaned = _clean_text_markers(text)
        return [{"type": "text", "text": cleaned}] if cleaned else []

    out: list[dict[str, Any]] = []
    cursor = 0
    for cand, tool_name, tool_input in accepted:
        if cursor < cand.start:
            before = _clean_text_markers(text[cursor:cand.start])
            if before.strip():
                out.append({"type": "text", "text": before})

        out.append(
            {
                "type": "tool_use",
                "id": f"toolu_{uuid.uuid4().hex[:24]}",
                "name": tool_name,
                "input": tool_input,
            }
        )
        cursor = cand.end

    if cursor < len(text):
        tail = _clean_text_markers(text[cursor:])
        if tail.strip():
            out.append({"type": "text", "text": tail})

    return out


def extract_tool_names(request_payload: dict[str, Any]) -> set[str]:
    tools = request_payload.get("tools")
    if not isinstance(tools, list):
        return set()

    names: set[str] = set()
    for tool in tools:
        if isinstance(tool, dict):
            name = tool.get("name")
            if isinstance(name, str) and name:
                names.add(name)
    return names


def extract_tool_specs(request_payload: dict[str, Any]) -> list[ToolSpec]:
    tools = request_payload.get("tools")
    if not isinstance(tools, list):
        return []

    out: list[ToolSpec] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name = tool.get("name")
        if not isinstance(name, str) or not name:
            continue

        input_schema = tool.get("input_schema")
        schema_keys: set[str] = set()
        required_keys: set[str] = set()
        if isinstance(input_schema, dict):
            properties = input_schema.get("properties")
            if isinstance(properties, dict):
                schema_keys = {k for k in properties.keys() if isinstance(k, str)}
            required = input_schema.get("required")
            if isinstance(required, list):
                required_keys = {k for k in required if isinstance(k, str)}

        out.append(ToolSpec(name=name, schema_keys=schema_keys, required_keys=required_keys))

    return out


def _resolve_tool_name(
    raw_name: str,
    tool_input: dict[str, Any],
    allowed_tool_names: set[str],
    tool_specs: list[ToolSpec],
) -> str | None:
    normalized = _normalize_tool_name(raw_name, allowed_tool_names)
    if normalized:
        return normalized

    tail = raw_name.strip().split(".")[-1]
    suffix_match = _lookup_allowed_tool_by_suffix(tail, allowed_tool_names)
    if suffix_match:
        return suffix_match

    heuristic = _resolve_tool_name_by_args({k for k in tool_input.keys() if isinstance(k, str)}, allowed_tool_names)
    if heuristic:
        return heuristic

    if not tail.startswith("toolu_"):
        return None

    arg_keys = {k for k in tool_input.keys() if isinstance(k, str)}

    # Fast-path for command execution tools.
    if "command" in arg_keys:
        bash_like = [
            spec.name
            for spec in tool_specs
            if any(token in spec.name.lower() for token in ("bash", "shell", "terminal", "exec", "command"))
        ]
        if len(bash_like) == 1:
            return bash_like[0]

    scored: list[tuple[int, str]] = []
    for spec in tool_specs:
        score = 0
        overlap = len(arg_keys & spec.schema_keys)
        score += overlap * 3

        if arg_keys and spec.schema_keys and arg_keys <= spec.schema_keys:
            score += 3
        if spec.required_keys and spec.required_keys <= arg_keys:
            score += 2

        if "file_path" in arg_keys and "read" in spec.name.lower():
            score += 1
        if "command" in arg_keys and any(token in spec.name.lower() for token in ("bash", "shell", "exec")):
            score += 2

        scored.append((score, spec.name))

    if not scored:
        return None

    scored.sort(reverse=True, key=lambda x: x[0])
    top_score, top_name = scored[0]
    second_score = scored[1][0] if len(scored) > 1 else -1
    if top_score > 0 and top_score > second_score:
        return top_name

    return None


def transform_message(
    message: dict[str, Any],
    allowed_tool_names: set[str],
    tool_specs: list[ToolSpec] | None = None,
) -> dict[str, Any]:
    content = message.get("content")
    if not isinstance(content, list):
        return message
    tool_specs = tool_specs or []

    rewritten: list[dict[str, Any]] = []
    saw_tool_use = False

    for block in content:
        if not isinstance(block, dict):
            rewritten.append(block)
            continue

        block_type = block.get("type")
        if block_type != "text":
            rewritten.append(block)
            if block_type == "tool_use":
                saw_tool_use = True
            continue

        text = block.get("text", "")
        if not isinstance(text, str):
            rewritten.append(block)
            continue

        segments = parse_tool_segments(text, allowed_tool_names, tool_specs)
        for seg in segments:
            rewritten.append(seg)
            if seg.get("type") == "tool_use":
                saw_tool_use = True

    transformed = dict(message)
    transformed["content"] = rewritten
    if saw_tool_use:
        transformed["stop_reason"] = "tool_use"
        transformed["stop_sequence"] = None

    return transformed


def maybe_inject_tool_prompt(payload: dict[str, Any], inject: bool) -> dict[str, Any]:
    if not inject:
        return payload

    if not isinstance(payload.get("tools"), list) or not payload["tools"]:
        return payload

    cloned = dict(payload)
    tool_prompt = _build_tool_contract_prompt(sorted(extract_tool_names(payload)))
    updated_system, changed = _append_system_text(cloned.get("system"), tool_prompt)
    if changed:
        cloned["system"] = updated_system

    return cloned


def _json_dumps(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def stream_events_from_message(message: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    usage = message.get("usage") if isinstance(message.get("usage"), dict) else {}
    input_tokens = int(usage.get("input_tokens", 0) or 0)
    output_tokens = int(usage.get("output_tokens", 0) or 0)

    message_start = {
        "type": "message_start",
        "message": {
            "id": message.get("id", f"msg_{uuid.uuid4().hex}"),
            "type": "message",
            "role": "assistant",
            "model": message.get("model", "claude-sonnet-4-5-20250929"),
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": input_tokens, "output_tokens": 0},
        },
    }

    events: list[tuple[str, dict[str, Any]]] = [("message_start", message_start)]

    content = message.get("content")
    if isinstance(content, list):
        for idx, block in enumerate(content):
            if not isinstance(block, dict):
                continue

            block_type = block.get("type")
            if block_type == "text":
                events.append(
                    (
                        "content_block_start",
                        {
                            "type": "content_block_start",
                            "index": idx,
                            "content_block": {"type": "text", "text": ""},
                        },
                    )
                )
                text = block.get("text", "")
                if isinstance(text, str) and text:
                    events.append(
                        (
                            "content_block_delta",
                            {
                                "type": "content_block_delta",
                                "index": idx,
                                "delta": {"type": "text_delta", "text": text},
                            },
                        )
                    )
                events.append(("content_block_stop", {"type": "content_block_stop", "index": idx}))

            elif block_type == "tool_use":
                tool_use_id = block.get("id", f"toolu_{uuid.uuid4().hex[:24]}")
                name = block.get("name", "unknown")
                tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}

                events.append(
                    (
                        "content_block_start",
                        {
                            "type": "content_block_start",
                            "index": idx,
                            "content_block": {
                                "type": "tool_use",
                                "id": tool_use_id,
                                "name": name,
                                "input": {},
                            },
                        },
                    )
                )
                events.append(
                    (
                        "content_block_delta",
                        {
                            "type": "content_block_delta",
                            "index": idx,
                            "delta": {
                                "type": "input_json_delta",
                                "partial_json": _json_dumps(tool_input),
                            },
                        },
                    )
                )
                events.append(("content_block_stop", {"type": "content_block_stop", "index": idx}))

    events.append(
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {
                    "stop_reason": message.get("stop_reason", "end_turn"),
                    "stop_sequence": message.get("stop_sequence"),
                },
                "usage": {"output_tokens": output_tokens},
            },
        )
    )
    events.append(("message_stop", {"type": "message_stop"}))
    return events


def _safe_decode_body(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="replace")


def _content_contains_tool_markers(content: Any) -> bool:
    if not isinstance(content, list):
        return False
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "text":
            continue
        text = block.get("text")
        if not isinstance(text, str):
            continue
        if (
            MARKER_TOOL_CALL_BEGIN in text
            or XML_TOOL_OPEN in text
            or XML_PARAMS_OPEN in text
            or XML_PARAM_OPEN in text
        ):
            return True
    return False


def make_handler(config: ProxyConfig):
    upstream = config.upstream_base_url.rstrip("/")

    class ProxyHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        _request_id: str
        _request_started_at: float
        _last_status_code: int | None

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch()

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch()

        def do_PUT(self) -> None:  # noqa: N802
            self._dispatch()

        def do_PATCH(self) -> None:  # noqa: N802
            self._dispatch()

        def do_DELETE(self) -> None:  # noqa: N802
            self._dispatch()

        def send_response(self, code: int, message: str | None = None) -> None:
            self._last_status_code = code
            super().send_response(code, message)

        def log_message(self, fmt: str, *args: Any) -> None:
            self._log_event("DEBUG", "http.log_message", client_ip=self.client_address[0], message=fmt % args)

        def _log_event(self, level: str, event: str, **fields: Any) -> None:
            payload = {"event": event}
            payload.update(fields)
            if hasattr(self, "_request_id"):
                payload["request_id"] = self._request_id
            line = _json_dumps(payload)
            if level == "DEBUG":
                LOGGER.debug(line)
            elif level == "WARNING":
                LOGGER.warning(line)
            elif level == "ERROR":
                LOGGER.error(line)
            else:
                LOGGER.info(line)

        def _dispatch(self) -> None:
            self._request_id = self.headers.get("x-request-id") or _new_request_id()
            self._request_started_at = time.monotonic()
            self._last_status_code = None
            parsed = parse.urlsplit(self.path)
            path_only = parsed.path

            self._log_event(
                "INFO",
                "request.start",
                method=self.command,
                path=path_only,
                query_present=bool(parsed.query),
                client_ip=self.client_address[0],
                user_agent=self.headers.get("User-Agent", ""),
            )

            try:
                if self.command == "GET" and path_only == "/health":
                    self._send_json(200, {"status": "ok", "upstream": upstream})
                    return

                if self.command == "POST" and path_only == "/v1/messages":
                    self._handle_messages()
                    return

                self._forward_raw()
            except BrokenPipeError:
                self._log_event("WARNING", "request.client_disconnected")
            except Exception as exc:  # noqa: BLE001
                self._log_event("ERROR", "request.unhandled_exception", error_type=type(exc).__name__, error=str(exc))
                LOGGER.exception("unhandled exception request_id=%s", self._request_id)
                if self._last_status_code is None:
                    try:
                        self._send_json(500, {"error": {"type": "internal_server_error", "message": "proxy internal error"}})
                    except Exception:  # noqa: BLE001
                        pass
            finally:
                elapsed_ms = int((time.monotonic() - self._request_started_at) * 1000)
                self._log_event(
                    "INFO",
                    "request.end",
                    status_code=self._last_status_code,
                    elapsed_ms=elapsed_ms,
                )

        def _read_request_body(self) -> bytes:
            content_length = int(self.headers.get("Content-Length", "0") or "0")
            if content_length <= 0:
                return b""
            return self.rfile.read(content_length)

        def _build_upstream_headers(self, content_length: int) -> dict[str, str]:
            headers: dict[str, str] = {}
            for key, value in self.headers.items():
                key_lower = key.lower()
                if key_lower in {
                    "host",
                    "content-length",
                    "connection",
                    "accept-encoding",
                    "transfer-encoding",
                }:
                    continue
                headers[key] = value

            headers["Content-Length"] = str(content_length)
            if config.upstream_auth_token:
                headers["Authorization"] = f"Bearer {config.upstream_auth_token}"

            return headers

        def _perform_upstream_request(
            self,
            method: str,
            path_with_query: str,
            body: bytes,
            headers: dict[str, str],
        ) -> tuple[int, dict[str, str], bytes]:
            url = f"{upstream}{path_with_query}"
            req = request.Request(url=url, data=body if body else None, method=method, headers=headers)
            started = time.monotonic()

            try:
                with request.urlopen(req, timeout=config.request_timeout_sec) as resp:
                    response_body = resp.read()
                    response_headers = {k: v for k, v in resp.headers.items()}
                    elapsed_ms = int((time.monotonic() - started) * 1000)
                    self._log_event(
                        "INFO",
                        "upstream.response",
                        method=method,
                        url=url,
                        status_code=resp.getcode(),
                        elapsed_ms=elapsed_ms,
                        response_bytes=len(response_body),
                    )
                    return resp.getcode(), response_headers, response_body
            except error.HTTPError as exc:
                body_bytes = exc.read() if exc.fp else b""
                response_headers = {k: v for k, v in exc.headers.items()} if exc.headers else {}
                elapsed_ms = int((time.monotonic() - started) * 1000)
                fields: dict[str, Any] = {
                    "method": method,
                    "url": url,
                    "status_code": exc.code,
                    "elapsed_ms": elapsed_ms,
                    "response_bytes": len(body_bytes),
                }
                if config.log_upstream_error_body and body_bytes:
                    fields["response_body_snippet"] = _truncate_text(_safe_decode_body(body_bytes), config.log_payload_max_chars)
                self._log_event("WARNING", "upstream.http_error", **fields)
                return exc.code, response_headers, body_bytes
            except error.URLError as exc:
                elapsed_ms = int((time.monotonic() - started) * 1000)
                self._log_event(
                    "ERROR",
                    "upstream.network_error",
                    method=method,
                    url=url,
                    elapsed_ms=elapsed_ms,
                    error=str(exc.reason),
                )
                raise UpstreamNetworkError(str(exc.reason)) from exc

        def _send_json(self, status_code: int, payload: Any) -> None:
            data = _json_dumps(payload).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Proxy-Request-Id", self._request_id)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _send_passthrough(self, status_code: int, headers: dict[str, str], body: bytes) -> None:
            self.send_response(status_code)
            self.send_header("X-Proxy-Request-Id", self._request_id)
            for key, value in headers.items():
                key_lower = key.lower()
                if key_lower in {
                    "transfer-encoding",
                    "content-length",
                    "connection",
                    "content-encoding",
                }:
                    continue
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _handle_messages(self) -> None:
            request_body = self._read_request_body()
            self._log_event("INFO", "messages.request_body", request_bytes=len(request_body))
            try:
                payload = json.loads(request_body.decode("utf-8")) if request_body else {}
            except json.JSONDecodeError:
                self._log_event(
                    "WARNING",
                    "messages.invalid_json",
                    request_body_snippet=_truncate_text(_safe_decode_body(request_body), config.log_payload_max_chars),
                )
                self._send_json(400, {"error": {"type": "invalid_request_error", "message": "invalid JSON body"}})
                return

            if not isinstance(payload, dict):
                self._log_event("WARNING", "messages.invalid_payload_type", payload_type=type(payload).__name__)
                self._send_json(400, {"error": {"type": "invalid_request_error", "message": "JSON body must be object"}})
                return

            stream_requested = bool(payload.get("stream", False))
            allowed_tool_names = extract_tool_names(payload)
            tool_specs = extract_tool_specs(payload)
            self._log_event(
                "INFO",
                "messages.request_summary",
                summary=_payload_summary(payload),
                allowed_tool_names=sorted(allowed_tool_names),
                tool_spec_count=len(tool_specs),
                meta=_payload_meta(payload),
            )
            if config.log_payloads:
                self._log_event(
                    "DEBUG",
                    "messages.request_payload",
                    payload_snippet=_log_payload_snippet(payload, config.log_payload_max_chars),
                )

            upstream_payload = dict(payload)
            upstream_payload["stream"] = False
            upstream_payload = maybe_inject_tool_prompt(upstream_payload, config.inject_tool_prompt)
            upstream_payload, sanitize_meta = _sanitize_upstream_payload(upstream_payload)
            if sanitize_meta["removed_keys"] or sanitize_meta["adjusted_fields"]:
                self._log_event(
                    "INFO",
                    "upstream.payload_sanitized",
                    removed_keys=sanitize_meta["removed_keys"],
                    adjusted_fields=sanitize_meta["adjusted_fields"],
                    meta=_payload_meta(upstream_payload),
                )
            requested_model = upstream_payload.get("model")

            upstream_body = _json_dumps(upstream_payload).encode("utf-8")
            upstream_headers = self._build_upstream_headers(len(upstream_body))
            upstream_headers.setdefault("Content-Type", "application/json")
            self._log_event(
                "DEBUG",
                "upstream.request_prepared",
                headers=_summarize_headers(upstream_headers),
                request_bytes=len(upstream_body),
                stream_forced_false=True,
            )
            if config.log_payloads:
                self._log_event(
                    "DEBUG",
                    "upstream.request_payload",
                    payload_snippet=_log_payload_snippet(upstream_payload, config.log_payload_max_chars),
                )

            try:
                status_code, response_headers, response_body = self._perform_upstream_request(
                    method="POST",
                    path_with_query="/v1/messages",
                    body=upstream_body,
                    headers=upstream_headers,
                )
            except UpstreamNetworkError:
                self._send_json(502, {"error": {"type": "api_error", "message": "upstream unavailable"}})
                return

            if (
                config.enable_invalid_model_fallback
                and config.fallback_model
                and isinstance(requested_model, str)
                and requested_model != config.fallback_model
                and _is_invalid_model_http_error(status_code, response_body)
            ):
                retry_payload = dict(upstream_payload)
                retry_payload["model"] = config.fallback_model
                retry_body = _json_dumps(retry_payload).encode("utf-8")
                retry_headers = self._build_upstream_headers(len(retry_body))
                retry_headers.setdefault("Content-Type", "application/json")

                self._log_event(
                    "WARNING",
                    "messages.invalid_model_retry",
                    requested_model=requested_model,
                    fallback_model=config.fallback_model,
                )
                if config.log_payloads:
                    self._log_event(
                        "DEBUG",
                        "upstream.retry_payload",
                        payload_snippet=_log_payload_snippet(retry_payload, config.log_payload_max_chars),
                    )

                try:
                    status_code, response_headers, response_body = self._perform_upstream_request(
                        method="POST",
                        path_with_query="/v1/messages",
                        body=retry_body,
                        headers=retry_headers,
                    )
                    upstream_payload = retry_payload
                except UpstreamNetworkError:
                    self._send_json(502, {"error": {"type": "api_error", "message": "upstream unavailable"}})
                    return

            if _is_bedrock_missing_tools_http_error(status_code, response_body):
                has_tools = isinstance(upstream_payload.get("tools"), list) and len(upstream_payload["tools"]) > 0
                if has_tools:
                    retry_payload, added_flags = _enable_litellm_modify_params(upstream_payload)
                    self._log_event(
                        "WARNING",
                        "messages.bedrock_missing_tools_retry",
                        added_flags=added_flags,
                        already_enabled=not bool(added_flags),
                        meta=_payload_meta(retry_payload),
                    )
                    retry_body = _json_dumps(retry_payload).encode("utf-8")
                    retry_headers = self._build_upstream_headers(len(retry_body))
                    retry_headers.setdefault("Content-Type", "application/json")
                    if config.log_payloads:
                        self._log_event(
                            "DEBUG",
                            "upstream.retry_payload_missing_tools",
                            payload_snippet=_log_payload_snippet(retry_payload, config.log_payload_max_chars),
                        )
                    try:
                        status_code, response_headers, response_body = self._perform_upstream_request(
                            method="POST",
                            path_with_query="/v1/messages",
                            body=retry_body,
                            headers=retry_headers,
                        )
                        upstream_payload = retry_payload
                    except UpstreamNetworkError:
                        self._send_json(502, {"error": {"type": "api_error", "message": "upstream unavailable"}})
                        return

                    if _is_bedrock_missing_tools_http_error(status_code, response_body):
                        text_retry_payload, text_meta = _force_text_tool_mode_payload(
                            retry_payload,
                            allowed_tool_names=allowed_tool_names,
                            inject_tool_prompt=config.inject_tool_prompt,
                        )
                        self._log_event(
                            "WARNING",
                            "messages.bedrock_text_tool_fallback_retry",
                            removed_keys=text_meta["removed_keys"],
                            injected_prompt=text_meta["injected_prompt"],
                            tool_name_count=text_meta["tool_name_count"],
                            rewritten_message_count=text_meta["rewritten_message_count"],
                            rewritten_block_count=text_meta["rewritten_block_count"],
                            meta=_payload_meta(text_retry_payload),
                        )
                        text_retry_body = _json_dumps(text_retry_payload).encode("utf-8")
                        text_retry_headers = self._build_upstream_headers(len(text_retry_body))
                        text_retry_headers.setdefault("Content-Type", "application/json")
                        if config.log_payloads:
                            self._log_event(
                                "DEBUG",
                                "upstream.retry_payload_text_tool_mode",
                                payload_snippet=_log_payload_snippet(text_retry_payload, config.log_payload_max_chars),
                            )
                        try:
                            status_code, response_headers, response_body = self._perform_upstream_request(
                                method="POST",
                                path_with_query="/v1/messages",
                                body=text_retry_body,
                                headers=text_retry_headers,
                            )
                            upstream_payload = text_retry_payload
                        except UpstreamNetworkError:
                            self._send_json(502, {"error": {"type": "api_error", "message": "upstream unavailable"}})
                            return

            if status_code < 200 or status_code >= 300:
                self._log_event(
                    "WARNING",
                    "messages.upstream_non_2xx",
                    status_code=status_code,
                    response_headers=_summarize_headers(response_headers),
                )
                self._send_passthrough(status_code, response_headers, response_body)
                return

            try:
                upstream_message = json.loads(_safe_decode_body(response_body))
            except json.JSONDecodeError:
                self._log_event(
                    "WARNING",
                    "messages.upstream_invalid_json",
                    response_body_snippet=_truncate_text(_safe_decode_body(response_body), config.log_payload_max_chars),
                )
                self._send_passthrough(status_code, response_headers, response_body)
                return

            if not isinstance(upstream_message, dict):
                self._log_event(
                    "WARNING",
                    "messages.upstream_invalid_payload_type",
                    payload_type=type(upstream_message).__name__,
                )
                self._send_passthrough(status_code, response_headers, response_body)
                return

            if isinstance(requested_model, str):
                upstream_message["model"] = requested_model

            transformed = transform_message(upstream_message, allowed_tool_names, tool_specs)
            before_summary = _summarize_content_blocks(upstream_message.get("content"))
            after_summary = _summarize_content_blocks(transformed.get("content"))
            if _content_contains_tool_markers(upstream_message.get("content")) and after_summary["tool_use"] == 0:
                self._log_event(
                    "WARNING",
                    "messages.tool_parse_miss",
                    content_summary=before_summary,
                    allowed_tool_count=len(allowed_tool_names),
                )
            self._log_event(
                "INFO",
                "messages.transformed",
                before=before_summary,
                after=after_summary,
                stop_reason_before=upstream_message.get("stop_reason"),
                stop_reason_after=transformed.get("stop_reason"),
            )
            if config.log_payloads:
                self._log_event(
                    "DEBUG",
                    "messages.response_payload",
                    payload_snippet=_log_payload_snippet(transformed, config.log_payload_max_chars),
                )

            if not stream_requested:
                self._send_json(200, transformed)
                return

            sse_events = stream_events_from_message(transformed)
            self._log_event("INFO", "messages.stream_synthesized", event_count=len(sse_events))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            # Close stream connection after message_stop to avoid client-side hangs.
            self.send_header("Connection", "close")
            self.send_header("X-Proxy-Request-Id", self._request_id)
            self.end_headers()

            try:
                for event_name, data in sse_events:
                    chunk = f"event: {event_name}\ndata: {_json_dumps(data)}\n\n"
                    self.wfile.write(chunk.encode("utf-8"))
                    self.wfile.flush()
                self._log_event("INFO", "messages.stream_complete", event_count=len(sse_events))
            except BrokenPipeError:
                self._log_event("WARNING", "messages.stream_client_disconnected")
            finally:
                self.close_connection = True

        def _forward_raw(self) -> None:
            body = self._read_request_body()
            self._log_event("INFO", "forward_raw.request", method=self.command, path=self.path, request_bytes=len(body))
            upstream_headers = self._build_upstream_headers(len(body))
            try:
                status_code, response_headers, response_body = self._perform_upstream_request(
                    method=self.command,
                    path_with_query=self.path,
                    body=body,
                    headers=upstream_headers,
                )
            except UpstreamNetworkError:
                self._send_json(502, {"error": {"type": "api_error", "message": "upstream unavailable"}})
                return
            self._send_passthrough(status_code, response_headers, response_body)

    return ProxyHandler


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Kimi Bedrock tool-call transforming proxy")
    parser.add_argument("--listen-host", default=os.getenv("LISTEN_HOST", "127.0.0.1"))
    parser.add_argument("--listen-port", type=int, default=int(os.getenv("LISTEN_PORT", "4100")))
    parser.add_argument(
        "--upstream-base-url",
        default=os.getenv("UPSTREAM_BASE_URL", "http://127.0.0.1:4000"),
    )
    parser.add_argument(
        "--upstream-auth-token",
        default=os.getenv("UPSTREAM_AUTH_TOKEN"),
        help="Optional bearer token forwarded to upstream as Authorization",
    )
    parser.add_argument(
        "--request-timeout-sec",
        type=float,
        default=float(os.getenv("REQUEST_TIMEOUT_SEC", "300")),
    )
    parser.add_argument(
        "--fallback-model",
        default=os.getenv("FALLBACK_MODEL", "claude-sonnet-4-5-20250929"),
        help="Fallback model name used when upstream returns invalid model error",
    )
    parser.add_argument(
        "--enable-invalid-model-fallback",
        dest="enable_invalid_model_fallback",
        action="store_true",
        help="Retry once with fallback model on upstream invalid model errors (default).",
    )
    parser.add_argument(
        "--disable-invalid-model-fallback",
        dest="enable_invalid_model_fallback",
        action="store_false",
        help="Disable retry fallback for upstream invalid model errors.",
    )
    parser.add_argument(
        "--log-level",
        default=os.getenv("LOG_LEVEL", "INFO"),
        help="Logging level: DEBUG, INFO, WARNING, ERROR",
    )
    parser.add_argument(
        "--log-file",
        default=os.getenv("LOG_FILE", ""),
        help="Optional log file path. If empty, logs go to stdout only.",
    )
    parser.add_argument(
        "--log-payloads",
        dest="log_payloads",
        action="store_true",
        help="Log request/response payload snippets (redacted).",
    )
    parser.add_argument(
        "--no-log-payloads",
        dest="log_payloads",
        action="store_false",
        help="Disable payload snippet logs (default).",
    )
    parser.add_argument(
        "--log-payload-max-chars",
        type=int,
        default=int(os.getenv("LOG_PAYLOAD_MAX_CHARS", "6000")),
        help="Max characters for payload snippets in logs.",
    )
    parser.add_argument(
        "--log-upstream-error-body",
        dest="log_upstream_error_body",
        action="store_true",
        help="Include upstream error response snippet in logs (default).",
    )
    parser.add_argument(
        "--no-log-upstream-error-body",
        dest="log_upstream_error_body",
        action="store_false",
        help="Do not log upstream error response bodies.",
    )
    parser.add_argument(
        "--inject-tool-prompt",
        dest="inject_tool_prompt",
        action="store_true",
        help="Inject strict tool format instruction into system prompt (default)",
    )
    parser.add_argument(
        "--no-inject-tool-prompt",
        dest="inject_tool_prompt",
        action="store_false",
        help="Disable system prompt injection",
    )
    parser.set_defaults(
        inject_tool_prompt=os.getenv("INJECT_TOOL_PROMPT", "1") not in {"0", "false", "False"},
        log_payloads=os.getenv("LOG_PAYLOADS", "0") in {"1", "true", "True"},
        log_upstream_error_body=os.getenv("LOG_UPSTREAM_ERROR_BODY", "1") not in {"0", "false", "False"},
        enable_invalid_model_fallback=os.getenv("ENABLE_INVALID_MODEL_FALLBACK", "1") not in {"0", "false", "False"},
    )
    return parser.parse_args()


def configure_logging(level: str, log_file: str | None) -> None:
    log_level = getattr(logging, level.upper(), logging.INFO)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")

    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_file:
        file_handler = logging.handlers.RotatingFileHandler(
            log_file,
            maxBytes=20 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        handlers.append(file_handler)

    for handler in handlers:
        handler.setFormatter(formatter)

    root = logging.getLogger()
    root.setLevel(log_level)
    root.handlers.clear()
    for handler in handlers:
        root.addHandler(handler)


def main() -> int:
    args = parse_args()
    configure_logging(args.log_level, args.log_file or None)

    config = ProxyConfig(
        listen_host=args.listen_host,
        listen_port=args.listen_port,
        upstream_base_url=args.upstream_base_url,
        upstream_auth_token=args.upstream_auth_token,
        request_timeout_sec=args.request_timeout_sec,
        inject_tool_prompt=args.inject_tool_prompt,
        log_payloads=args.log_payloads,
        log_payload_max_chars=args.log_payload_max_chars,
        log_upstream_error_body=args.log_upstream_error_body,
        fallback_model=args.fallback_model or None,
        enable_invalid_model_fallback=args.enable_invalid_model_fallback,
    )

    handler_cls = make_handler(config)
    server = ThreadingHTTPServer((config.listen_host, config.listen_port), handler_cls)

    LOGGER.info(
        _json_dumps(
            {
                "event": "proxy.start",
                "listen_host": config.listen_host,
                "listen_port": config.listen_port,
                "upstream_base_url": config.upstream_base_url,
                "inject_tool_prompt": config.inject_tool_prompt,
                "log_payloads": config.log_payloads,
                "fallback_model": config.fallback_model,
                "enable_invalid_model_fallback": config.enable_invalid_model_fallback,
            }
        )
    )

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        LOGGER.info("shutting down")
    finally:
        server.server_close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
