"""Safe normalization for malformed OpenAI-compatible request history."""

from __future__ import annotations

import json
from typing import Any, Dict, Tuple


RECOVERED_ARGUMENTS_FIELD = "_automanager_recovered_raw_arguments"
CUSTOM_TOOL_INPUT_FIELD = "input"


def _custom_tool_description(tool: Dict[str, Any]) -> str:
    description = str(tool.get("description") or "").strip()
    custom_format = tool.get("format")
    if custom_format is None:
        return description

    try:
        serialized_format = json.dumps(
            custom_format, ensure_ascii=False, separators=(",", ":")
        )
    except (TypeError, ValueError):
        serialized_format = str(custom_format)

    format_note = f"Custom input format: {serialized_format}"
    return f"{description}\n\n{format_note}" if description else format_note


def normalize_custom_tools_for_local(
    payload: Dict[str, Any],
) -> Tuple[Dict[str, Any], int]:
    """Expose OpenAI custom tools as functions understood by llama.cpp.

    Cursor currently declares ApplyPatch with ``type=custom``. llama.cpp's
    chat-template endpoint rejects that OpenAI tool variant before either
    tokenization or inference. Local models receive an equivalent function
    taking one raw string field; platform requests remain untouched because
    callers apply this conversion only to local backends.
    """
    tools = payload.get("tools")
    if not isinstance(tools, list):
        return payload, 0

    normalized_payload = payload
    normalized_tools = tools
    conversions = 0

    for tool_index, tool in enumerate(tools):
        if not isinstance(tool, dict) or tool.get("type") != "custom":
            continue
        name = tool.get("name")
        if not isinstance(name, str) or not name.strip():
            continue

        if normalized_payload is payload:
            normalized_payload = dict(payload)
            normalized_tools = list(tools)
            normalized_payload["tools"] = normalized_tools

        normalized_tools[tool_index] = {
            "type": "function",
            "function": {
                "name": name,
                "description": _custom_tool_description(tool),
                "parameters": {
                    "type": "object",
                    "properties": {
                        CUSTOM_TOOL_INPUT_FIELD: {"type": "string"},
                    },
                    "required": [CUSTOM_TOOL_INPUT_FIELD],
                    "additionalProperties": False,
                },
            },
        }
        conversions += 1

    return normalized_payload, conversions


def normalize_opencode_go_payload(payload: Dict[str, Any]) -> Tuple[Dict[str, Any], int]:
    """Adapt Cursor's custom tools and empty assistant content for Go."""
    normalized, conversions = normalize_custom_tools_for_local(payload)
    messages = normalized.get("messages")
    if isinstance(messages, list):
        fixed = []
        changed = False
        for message in messages:
            if isinstance(message, dict) and message.get("role") == "assistant" and message.get("content") == []:
                message = {**message, "content": None}
                changed = True
            if isinstance(message, dict) and isinstance(message.get("tool_calls"), list):
                calls = []
                for call in message["tool_calls"]:
                    if isinstance(call, dict) and call.get("type") == "custom" and isinstance(call.get("custom"), dict):
                        custom = call["custom"]
                        call = {**call, "type": "function", "function": {"name": custom.get("name"), "arguments": json.dumps({"input": custom.get("input", "")}, ensure_ascii=False)}}
                        call.pop("custom", None)
                        changed = True
                    calls.append(call)
                message = {**message, "tool_calls": calls}
            fixed.append(message)
        if changed:
            normalized = {**normalized, "messages": fixed}
            conversions += 1
    return normalized, conversions


def _normalized_arguments(value: Any) -> tuple[str, bool]:
    """Return llama.cpp-compatible JSON arguments and whether they changed."""
    if isinstance(value, str):
        try:
            json.loads(value)
            return value, False
        except (json.JSONDecodeError, TypeError):
            recovered = {RECOVERED_ARGUMENTS_FIELD: value}
            return json.dumps(
                recovered, ensure_ascii=False, separators=(",", ":")
            ), True

    try:
        return json.dumps(
            value if value is not None else {},
            ensure_ascii=False,
            separators=(",", ":"),
        ), True
    except (TypeError, ValueError):
        recovered = {RECOVERED_ARGUMENTS_FIELD: str(value)}
        return json.dumps(
            recovered, ensure_ascii=False, separators=(",", ":")
        ), True


def normalize_tool_call_arguments(
    payload: Dict[str, Any],
) -> Tuple[Dict[str, Any], int]:
    """Repair invalid historical ``function.arguments`` without mutating input.

    OpenAI-compatible clients store tool-call arguments as JSON strings. An
    interrupted stream can leave one of those strings truncated. llama.cpp's
    chat-template parser rejects the entire history in that case. Valid strings
    remain byte-for-byte unchanged; malformed raw text is preserved inside a
    valid JSON object so both tokenization and inference see identical input.
    """
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return payload, 0

    normalized_payload = payload
    normalized_messages = messages
    repairs = 0

    for message_index, message in enumerate(messages):
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        tool_calls = message.get("tool_calls")
        if not isinstance(tool_calls, list):
            continue

        for call_index, tool_call in enumerate(tool_calls):
            if not isinstance(tool_call, dict):
                continue
            function = tool_call.get("function")
            if not isinstance(function, dict) or "arguments" not in function:
                continue

            arguments, changed = _normalized_arguments(function.get("arguments"))
            if not changed:
                continue

            if normalized_payload is payload:
                normalized_payload = dict(payload)
                normalized_messages = list(messages)
                normalized_payload["messages"] = normalized_messages

            current_message = normalized_messages[message_index]
            if current_message is message:
                current_message = dict(message)
                current_message["tool_calls"] = list(tool_calls)
                normalized_messages[message_index] = current_message

            current_calls = current_message["tool_calls"]
            current_call = dict(current_calls[call_index])
            current_function = dict(function)
            current_function["arguments"] = arguments
            current_call["function"] = current_function
            current_calls[call_index] = current_call
            repairs += 1

    return normalized_payload, repairs


def custom_tool_names(payload: Dict[str, Any]) -> set[str]:
    return {t['name'] for t in payload.get('tools', []) if isinstance(t, dict) and t.get('type') == 'custom' and isinstance(t.get('name'), str)}


def restore_custom_tool_call(call: Dict[str, Any], names: set[str]) -> Dict[str, Any]:
    function = call.get('function') or {}
    if call.get('type') != 'function' or function.get('name') not in names:
        return call
    try:
        arguments = json.loads(function.get('arguments') or '{}')
        raw = arguments['input']
        if not isinstance(raw, str):
            return call
    except (ValueError, TypeError, KeyError):
        return call
    result = {k: v for k, v in call.items() if k not in ('function', 'type')}
    result.update(type='custom', custom={'name': function['name'], 'input': raw})
    return result


def restore_custom_tool_response(content: bytes, names: set[str]) -> bytes:
    if not names:
        return content
    try:
        data = json.loads(content)
        for choice in data.get('choices', []):
            message = choice.get('message') or {}
            if isinstance(message.get('tool_calls'), list):
                message['tool_calls'] = [restore_custom_tool_call(c, names) for c in message['tool_calls']]
        return json.dumps(data, ensure_ascii=False).encode('utf-8')
    except (ValueError, TypeError, AttributeError):
        return content


async def restore_custom_tool_stream(source, names: set[str]):
    """Buffer tool-call deltas until complete; pass text and metadata through."""
    buffer = b''
    pending = {}
    async for chunk in source:
        buffer += chunk
        while b'\n' in buffer:
            line, buffer = buffer.split(b'\n', 1)
            suffix = b'\n'
            if not line.startswith(b'data:') or line.strip() == b'data: [DONE]':
                yield line + suffix
                continue
            try:
                event = json.loads(line[5:].strip())
                choices = event.get('choices', [])
                for choice in choices:
                    ci = choice.get('index', 0)
                    delta = choice.get('delta') or {}
                    calls = delta.pop('tool_calls', None)
                    if calls:
                        for call in calls:
                            key = (ci, call.get('index', 0))
                            item = pending.setdefault(key, {'index': key[1], 'type': 'function', 'function': {'name': '', 'arguments': ''}})
                            if call.get('id'): item['id'] = call['id']
                            fn = call.get('function') or {}
                            for field in ('name', 'arguments'):
                                item['function'][field] += fn.get(field) or ''
                    if choice.get('finish_reason') and any(k[0] == ci for k in pending):
                        assembled = [restore_custom_tool_call(pending.pop(k), names) for k in sorted(list(pending)) if k[0] == ci]
                        tool_event = dict(event)
                        tool_event['choices'] = [{'index': ci, 'delta': {'tool_calls': assembled}, 'finish_reason': None}]
                        yield b'data: ' + json.dumps(tool_event, ensure_ascii=False).encode('utf-8') + b'\n\n'
                yield b'data: ' + json.dumps(event, ensure_ascii=False).encode('utf-8') + suffix
            except (ValueError, TypeError, AttributeError):
                yield line + suffix
    if buffer:
        yield buffer
