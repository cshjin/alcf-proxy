import json
from alcf_proxy import translate


def _chat_chunks(fixtures_dir):
    from alcf_proxy import sse
    chunks = []
    for line in (fixtures_dir / "alcf_chat_stream.txt").read_text().splitlines():
        d = sse.parse_sse_line(line)
        if d:
            chunks.append(d)
    return chunks


def test_responses_request_to_chat():
    body = {"model": "m", "input": [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
        "stream": True}
    chat = translate.to_chat_request("responses", body)
    assert "messages" in chat
    assert chat["messages"][0]["role"] == "user"


def test_chat_request_passthrough_shape():
    body = {"model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": True}
    chat = translate.to_chat_request("chat", body)
    assert chat["messages"][0]["content"] == "hi"


def test_stream_chat_to_responses(fixtures_dir):
    chunks = _chat_chunks(fixtures_dir)
    events = list(translate.stream_to_frontend("responses", iter(chunks)))
    types = [e.get("type") for e in events]
    assert types[0] == "response.created"
    assert "response.output_text.delta" in types
    assert any("hello world" in (e.get("delta") or "") for e in events
               if e.get("type") == "response.output_text.delta")


def test_stream_chat_to_anthropic(fixtures_dir):
    chunks = _chat_chunks(fixtures_dir)
    events = list(translate.stream_to_frontend("anthropic", iter(chunks)))
    types = [e.get("type") for e in events]
    assert types[0] == "message_start"
    assert "content_block_delta" in types


def test_stream_chat_to_chat_passthrough(fixtures_dir):
    # C1 regression: chat frontend must forward real content (chat chunks have no "type" key).
    chunks = _chat_chunks(fixtures_dir)
    events = list(translate.stream_to_frontend("chat", iter(chunks)))
    assert events, "chat frontend produced no events"
    assert "hello world" in "".join(str(e) for e in events)


def test_responses_stream_has_terminal(fixtures_dir):
    # C2 regression: must end with response.completed even when finish_reason rides the last
    # content chunk (real ALCF shape) and the converter emits no stream_end on its own.
    chunks = _chat_chunks(fixtures_dir)
    types = [e.get("type") for e in translate.stream_to_frontend("responses", iter(chunks))]
    assert types[-1] == "response.completed"


def test_anthropic_stream_has_terminal(fixtures_dir):
    chunks = _chat_chunks(fixtures_dir)
    types = [e.get("type") for e in translate.stream_to_frontend("anthropic", iter(chunks))]
    assert "message_stop" in types


def test_chunks_to_chat_response(fixtures_dir):
    chunks = _chat_chunks(fixtures_dir)
    resp = translate.chunks_to_chat_response(chunks)
    assert resp["object"] == "chat.completion"
    assert resp["choices"][0]["message"]["content"] == "hello world"
    assert resp["choices"][0]["finish_reason"] == "stop"


def test_response_to_frontend_chat(fixtures_dir):
    chunks = _chat_chunks(fixtures_dir)
    resp = translate.response_to_frontend("chat", chunks)
    assert resp["object"] == "chat.completion"
    assert resp["choices"][0]["message"]["content"] == "hello world"


def test_response_to_frontend_anthropic(fixtures_dir):
    chunks = _chat_chunks(fixtures_dir)
    resp = translate.response_to_frontend("anthropic", chunks)
    assert resp["type"] == "message"
    assert resp["role"] == "assistant"
    text_blocks = [b for b in resp["content"] if b.get("type") == "text"]
    thinking_blocks = [b for b in resp["content"] if b.get("type") == "thinking"]
    assert text_blocks and text_blocks[0]["text"] == "hello world"
    assert thinking_blocks and "hello world" in thinking_blocks[0]["thinking"]


def test_response_to_frontend_responses(fixtures_dir):
    chunks = _chat_chunks(fixtures_dir)
    resp = translate.response_to_frontend("responses", chunks)
    assert resp["object"] == "response"
    assert any(item.get("type") == "message" for item in resp["output"])


def test_chunks_to_chat_response_tools_and_reasoning():
    mock_chunks = [
        {"id": "c1", "created": 123456, "model": "test-model", "choices": [{"delta": {"role": "assistant", "reasoning_content": "thinking..."}}]},
        {"id": "c1", "choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "run_bash", "arguments": "{\"cmd\": \"ls\"}"}}]}}]},
        {"id": "c1", "choices": [{"finish_reason": "tool_calls", "delta": {}}]},
        {"usage": {"prompt_tokens": 10, "completion_tokens": 20}}
    ]
    resp = translate.chunks_to_chat_response(mock_chunks)
    msg = resp["choices"][0]["message"]
    assert msg["reasoning_content"] == "thinking..."
    assert len(msg["tool_calls"]) == 1
    assert msg["tool_calls"][0]["function"]["name"] == "run_bash"
    assert resp["usage"]["prompt_tokens"] == 10
    assert resp["usage"]["completion_tokens"] == 20


def test_chunks_to_chat_response_handles_reasoning_field_and_details():
    mock_chunks = [
        {"id": "c2", "model": "inkling-2-small", "choices": [{"delta": {"role": "assistant", "reasoning": "step1 "}}]},
        {"id": "c2", "choices": [{"delta": {"reasoning": "step2", "content": "OK"}}]},
        {"id": "c2", "choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"usage": {"prompt_tokens": 18, "completion_tokens": 79, "completion_tokens_details": {"reasoning_tokens": 71}}},
    ]
    resp = translate.chunks_to_chat_response(mock_chunks)
    msg = resp["choices"][0]["message"]
    assert msg["content"] == "OK"
    assert msg["reasoning"] == "step1 step2"
    assert resp["usage"]["completion_tokens_details"]["reasoning_tokens"] == 71


def test_chunks_to_chat_response_does_not_double_dual_reasoning_fields():
    # Some vLLM servers emit both `reasoning_content` and `reasoning` in the same delta.
    mock_chunks = [
        {"id": "c3", "model": "m", "choices": [{"delta": {"reasoning_content": "step1 ", "reasoning": "step1 "}}]},
        {"id": "c3", "choices": [{"delta": {"reasoning_content": "step2", "reasoning": "step2", "content": "hi"}, "finish_reason": "stop"}]},
    ]
    resp = translate.chunks_to_chat_response(mock_chunks)
    msg = resp["choices"][0]["message"]
    assert msg["reasoning_content"] == "step1 step2"
    assert msg["content"] == "hi"


def test_response_to_frontend_preserves_alt_reasoning_field_for_non_chat():
    mock_chunks = [
        {"id": "c4", "model": "inkling-2-small", "choices": [{"delta": {"role": "assistant", "reasoning": "think first"}}]},
        {"id": "c4", "choices": [{"delta": {"content": "answer"}, "finish_reason": "stop"}]},
    ]
    anth = translate.response_to_frontend("anthropic", mock_chunks)
    assert any(b.get("type") == "thinking" and "think first" in b.get("thinking", "") for b in anth["content"])
    assert any(b.get("type") == "text" and b.get("text") == "answer" for b in anth["content"])

    responses = translate.response_to_frontend("responses", mock_chunks)
    assert any(item.get("type") == "reasoning" for item in responses["output"])
    assert any(item.get("type") == "message" for item in responses["output"])

