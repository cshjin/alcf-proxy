"""Server-Sent Events codec for the proxy."""
from __future__ import annotations

import json


def sse_frame(payload: dict, frontend: str = "chat") -> bytes:
    if frontend == "anthropic":
        ev_type = payload.get("type", "message_delta")
        return f"event: {ev_type}\ndata: {json.dumps(payload)}\n\n".encode()
    if frontend == "responses":
        ev_type = payload.get("type")
        if ev_type:
            return f"event: {ev_type}\ndata: {json.dumps(payload)}\n\n".encode()
    return f"data: {json.dumps(payload)}\n\n".encode()


def sse_done(frontend: str = "chat") -> bytes:
    if frontend == "anthropic":
        return b""
    return b"data: [DONE]\n\n"


def sse_keepalive() -> bytes:
    return b": keepalive\n\n"


def sse_error(message: str, frontend: str = "chat", err_type: str | None = None) -> bytes:
    if frontend == "anthropic":
        payload = {"type": "error", "error": {"type": err_type or "api_error", "message": message}}
        return f"event: error\ndata: {json.dumps(payload)}\n\n".encode()
    if frontend == "responses":
        payload = {
            "type": "error",
            "code": err_type or "server_error",
            "message": message,
            "param": None,
            "sequence_number": 0,
        }
        return f"event: error\ndata: {json.dumps(payload)}\n\n".encode()
    payload = {"error": {"message": message, "type": err_type or "server_error"}}
    return f"data: {json.dumps(payload)}\n\n".encode()


def parse_sse_event(line: str) -> tuple[str, dict | None]:
    """Parse one SSE line into ('done' | 'chunk' | 'ignore', payload)."""
    line = line.strip()
    if not line.startswith("data:"):
        return ("ignore", None)
    body = line[len("data:"):].strip()
    if not body:
        return ("ignore", None)
    if body == "[DONE]":
        return ("done", None)
    parsed = json.loads(body)
    if not isinstance(parsed, dict):
        return ("ignore", None)
    return ("chunk", parsed)


def parse_sse_line(line: str) -> dict | None:
    kind, payload = parse_sse_event(line)
    return payload if kind == "chunk" else None
