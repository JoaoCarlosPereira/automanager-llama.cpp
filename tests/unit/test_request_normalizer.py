"""Tests for malformed historical tool-call normalization."""

import json
import pytest

from request_normalizer import (
    normalize_opencode_go_payload,
    CUSTOM_TOOL_INPUT_FIELD,
    RECOVERED_ARGUMENTS_FIELD,
    normalize_custom_tools_for_local,
    normalize_tool_call_arguments,
)


def test_opencode_compatibility_preserves_history_and_converts_custom_tools():
    payload = {
        "messages": [{"role": "assistant", "content": [], "tool_calls": [{"id": "call1", "type": "function", "function": {"name": "run", "arguments": "{}"}}]}],
        "tools": [{"type": "custom", "name": "ApplyPatch", "description": "Apply a patch"}],
    }
    result, changes = normalize_opencode_go_payload(payload)
    assert changes == 2
    assert result["messages"][0]["content"] is None
    assert result["messages"][0]["tool_calls"] == payload["messages"][0]["tool_calls"]
    assert result["tools"][0]["function"]["name"] == "ApplyPatch"
    assert payload["messages"][0]["content"] == []
    assert payload["tools"][0]["type"] == "custom"


def _payload(arguments):
    return {
        "model": "model.gguf",
        "messages": [
            {"role": "user", "content": "do it"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "write", "arguments": arguments},
                }],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "done"},
        ],
        "tools": [{
            "type": "function",
            "function": {"name": "write", "parameters": {"type": "object"}},
        }],
    }


def test_valid_json_arguments_are_untouched_without_copy():
    payload = _payload('{"path":"ok"}')

    normalized, repairs = normalize_tool_call_arguments(payload)

    assert normalized is payload
    assert repairs == 0


def test_truncated_arguments_are_repaired_and_raw_text_is_preserved():
    raw = '{"task":"unfinished'
    payload = _payload(raw)

    normalized, repairs = normalize_tool_call_arguments(payload)
    repaired = normalized["messages"][1]["tool_calls"][0]["function"]["arguments"]

    assert repairs == 1
    assert normalized is not payload
    assert json.loads(repaired) == {RECOVERED_ARGUMENTS_FIELD: raw}
    assert payload["messages"][1]["tool_calls"][0]["function"]["arguments"] == raw
    assert normalized["tools"] is payload["tools"]


def test_non_string_arguments_are_serialized_for_llama_cpp():
    payload = _payload({"path": "already-decoded"})

    normalized, repairs = normalize_tool_call_arguments(payload)
    repaired = normalized["messages"][1]["tool_calls"][0]["function"]["arguments"]

    assert repairs == 1
    assert json.loads(repaired) == {"path": "already-decoded"}


def test_user_content_and_top_level_tool_schema_are_not_modified():
    payload = _payload('{"broken":')
    original_tools = payload["tools"]
    original_user = payload["messages"][0]

    normalized, repairs = normalize_tool_call_arguments(payload)

    assert repairs == 1
    assert normalized["tools"] is original_tools
    assert normalized["messages"][0] is original_user


def test_custom_tool_is_converted_for_local_without_mutating_input():
    function_tool = {
        "type": "function",
        "function": {"name": "read", "parameters": {"type": "object"}},
    }
    custom_tool = {
        "type": "custom",
        "name": "ApplyPatch",
        "description": "Apply a patch",
        "format": {"type": "grammar", "syntax": "lark", "definition": "start: /.+/"},
    }
    payload = {
        "messages": [{"role": "user", "content": "change it"}],
        "tools": [function_tool, custom_tool],
    }

    normalized, conversions = normalize_custom_tools_for_local(payload)

    converted = normalized["tools"][1]
    assert conversions == 1
    assert normalized is not payload
    assert normalized["messages"] is payload["messages"]
    assert normalized["tools"][0] is function_tool
    assert converted["type"] == "function"
    assert converted["function"]["name"] == "ApplyPatch"
    assert "Custom input format:" in converted["function"]["description"]
    assert converted["function"]["parameters"]["required"] == [
        CUSTOM_TOOL_INPUT_FIELD
    ]
    assert payload["tools"][1] is custom_tool
    assert payload["tools"][1]["type"] == "custom"


def test_custom_tool_normalizer_is_noop_without_custom_tools():
    payload = _payload('{"path":"ok"}')

    normalized, conversions = normalize_custom_tools_for_local(payload)

    assert normalized is payload
    assert conversions == 0


def test_opencode_restores_custom_call_and_history():
    from request_normalizer import restore_custom_tool_response
    payload = {'messages': [{'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'x', 'type': 'custom', 'custom': {'name': 'ApplyPatch', 'input': 'patch'}}]}]}
    normalized, _ = normalize_opencode_go_payload(payload)
    assert json.loads(normalized['messages'][0]['tool_calls'][0]['function']['arguments']) == {'input': 'patch'}
    response = {'choices': [{'message': {'tool_calls': [{'id': 'x', 'type': 'function', 'function': {'name': 'ApplyPatch', 'arguments': '{"input":"patch"}'}}]}}]}
    restored = json.loads(restore_custom_tool_response(json.dumps(response).encode(), {'ApplyPatch'}))
    assert restored['choices'][0]['message']['tool_calls'][0]['custom'] == {'name': 'ApplyPatch', 'input': 'patch'}


@pytest.mark.asyncio
async def test_opencode_restores_fragmented_stream():
    from request_normalizer import restore_custom_tool_stream
    events = [
        {'choices': [{'index': 0, 'delta': {'tool_calls': [{'index': 0, 'id': 'c1', 'type': 'function', 'function': {'name': 'ApplyPatch', 'arguments': '{"in'}}]}, 'finish_reason': None}]},
        {'choices': [{'index': 0, 'delta': {'tool_calls': [{'index': 0, 'function': {'arguments': 'put":"patch"}'}}]}, 'finish_reason': None}]},
        {'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'tool_calls'}]},
    ]
    wire = b''.join(b'data: ' + json.dumps(e).encode() + b'\n\n' for e in events) + b'data: [DONE]\n\n'
    async def source():
        for pos in range(0, len(wire), 7): yield wire[pos:pos + 7]
    result = b''.join([chunk async for chunk in restore_custom_tool_stream(source(), {'ApplyPatch'})])
    lines = [json.loads(line[5:]) for line in result.splitlines() if line.startswith(b'data: ') and line != b'data: [DONE]']
    calls = [c for e in lines for choice in e['choices'] for c in choice.get('delta', {}).get('tool_calls', [])]
    assert calls == [{'index': 0, 'id': 'c1', 'type': 'custom', 'custom': {'name': 'ApplyPatch', 'input': 'patch'}}]
