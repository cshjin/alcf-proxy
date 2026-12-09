"""llm-rosetta IR engine: frontend format <-> IR <-> ALCF chat/completions."""
from __future__ import annotations

from typing import Iterator

from llm_rosetta import (
    AnthropicConverter,
    OpenAIChatConverter,
    OpenAIResponsesConverter,
)
from llm_rosetta.types.ir import stream as _S

_CONVERTERS = {
    "chat": OpenAIChatConverter,
    "responses": OpenAIResponsesConverter,
    "anthropic": AnthropicConverter,
}
_chat = OpenAIChatConverter()


def _converter(frontend: str):
    return _CONVERTERS[frontend]()


def to_chat_request(frontend: str, body: dict) -> dict:
    conv = _converter(frontend)
    ir = conv.request_from_provider(body)
    result = _chat.request_to_provider(ir)
    return result[0] if isinstance(result, (list, tuple)) else result


def _emit(target, event, ctx) -> list[dict]:
    out = target.stream_response_to_provider(event, ctx)
    if out is None:
        return []
    items = out if isinstance(out, list) else [out]
    return [p for p in items if isinstance(p, dict) and p.get("type")]


class StreamTranslator:
    """Incremental chat-chunk -> frontend-event translator for sync and async streams."""

    def __init__(self, frontend: str):
        self._frontend = frontend
        # The upstream is already chat/completions, so the chat frontend is an identity passthrough.
        # (Chat chunks have no "type" key, so they must NOT go through the IR converter/_emit filter.)
        self._passthrough = frontend == "chat"
        if not self._passthrough:
            self._target = _converter(frontend)
            self._src_ctx = _chat.create_stream_context()
            self._dst_ctx = self._target.create_stream_context()
            self._saw_stream_end = False

    def feed(self, chunk: dict) -> list[dict]:
        if self._passthrough:
            return [chunk]
        out: list[dict] = []
        for ev in _chat.stream_response_from_provider(chunk, self._src_ctx):
            if isinstance(ev, dict) and ev.get("type") == "stream_end":
                self._saw_stream_end = True
            out.extend(_emit(self._target, ev, self._dst_ctx))
        return out

    def finish(self) -> list[dict]:
        # ALCF puts finish_reason on the last content chunk, so the chat converter emits a `finish`
        # IR event but no `stream_end`. Target converters need stream_end to flush their terminal
        # frame (response.completed / message_stop). Synthesize it if we didn't see one.
        if self._passthrough or self._saw_stream_end:
            return []
        return _emit(self._target, _S.StreamEndEvent(type="stream_end"), self._dst_ctx)


def stream_to_frontend(frontend: str, chat_chunks) -> Iterator[dict]:
    tr = StreamTranslator(frontend)
    for chunk in chat_chunks:
        yield from tr.feed(chunk)
    yield from tr.finish()


def chunks_to_chat_response(chat_chunks) -> dict:
    import time

    content = ""
    reasoning_content = ""
    reasoning_field: str | None = None
    tool_calls: list[dict] = []
    finish_reason = "stop"
    model = ""
    resp_id = "chatcmpl-"
    created = 0
    prompt_tokens = 0
    completion_tokens = 0
    usage_extra: dict = {}
    for c in chat_chunks:
        if not isinstance(c, dict):
            continue
        resp_id = c.get("id") or resp_id
        model = c.get("model") or model
        if c.get("created"):
            created = c["created"]
        usage = c.get("usage")
        if usage:
            prompt_tokens = usage.get("prompt_tokens", prompt_tokens)
            completion_tokens = usage.get("completion_tokens", completion_tokens)
            if usage.get("completion_tokens_details"):
                usage_extra["completion_tokens_details"] = usage["completion_tokens_details"]
        for choice in c.get("choices", []):
            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]
            delta = choice.get("delta", {})
            if delta.get("content"):
                content += delta["content"]
            for rf in ("reasoning_content", "reasoning", "reasoning_text"):
                val = delta.get(rf)
                if isinstance(val, str) and val:
                    reasoning_content += val
                    if reasoning_field is None:
                        reasoning_field = rf
                    break
            if delta.get("tool_calls"):
                for tc in delta["tool_calls"]:
                    idx = tc.get("index", len(tool_calls))
                    while len(tool_calls) <= idx:
                        tool_calls.append({"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                    if tc.get("id"):
                        tool_calls[idx]["id"] = tc["id"]
                    if tc.get("type"):
                        tool_calls[idx]["type"] = tc["type"]
                    fn = tc.get("function", {})
                    if fn.get("name"):
                        tool_calls[idx]["function"]["name"] += fn["name"]
                    if fn.get("arguments"):
                        tool_calls[idx]["function"]["arguments"] += fn["arguments"]
    msg: dict = {"role": "assistant", "content": content if (content or not tool_calls) else None}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    if reasoning_content:
        msg[reasoning_field or "reasoning_content"] = reasoning_content
    usage_out: dict = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens or len(content.split()),
        "total_tokens": prompt_tokens + (completion_tokens or len(content.split())),
        **usage_extra,
    }
    return {
        "id": resp_id,
        "object": "chat.completion",
        "created": created or int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": msg, "finish_reason": finish_reason}],
        "usage": usage_out,
    }


def response_to_frontend(frontend: str, chat_chunks) -> dict:
    accum = chunks_to_chat_response(chat_chunks)
    if frontend == "chat":
        return accum
    # llm-rosetta's OpenAIChatConverter only reads `reasoning_content`; normalize alternate
    # upstream field names so non-streaming Anthropic/Responses responses preserve thinking blocks.
    for choice in accum.get("choices") or ():
        msg = choice.get("message")
        if isinstance(msg, dict) and "reasoning_content" not in msg:
            for rf in ("reasoning", "reasoning_text"):
                if rf in msg:
                    msg["reasoning_content"] = msg.pop(rf)
                    break
    target = _converter(frontend)
    ir = _chat.response_from_provider(accum)
    return target.response_to_provider(ir)
