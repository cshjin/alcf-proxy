from alcf_proxy import sse


def test_frame():
    out = sse.sse_frame({"type": "x", "n": 1})
    assert out == b'data: {"type": "x", "n": 1}\n\n'


def test_frame_anthropic():
    out = sse.sse_frame({"type": "message_start", "message": {}}, frontend="anthropic")
    assert out.startswith(b"event: message_start\ndata: ")
    assert out.endswith(b"\n\n")


def test_frame_responses():
    out = sse.sse_frame({"type": "response.output_text.delta", "delta": "hi"}, frontend="responses")
    assert out.startswith(b"event: response.output_text.delta\ndata: ")
    assert out.endswith(b"\n\n")


def test_done():
    assert sse.sse_done() == b"data: [DONE]\n\n"
    assert sse.sse_done("responses") == b"data: [DONE]\n\n"
    assert sse.sse_done("anthropic") == b""


def test_parse_data_line():
    assert sse.parse_sse_line('data: {"a": 1}') == {"a": 1}


def test_parse_done_returns_none():
    assert sse.parse_sse_line("data: [DONE]") is None


def test_parse_blank_returns_none():
    assert sse.parse_sse_line("") is None
    assert sse.parse_sse_line("event: ping") is None


def test_keepalive_and_error_frames():
    import json
    assert sse.sse_keepalive() == b": keepalive\n\n"

    err_chat = sse.sse_error("boom", frontend="chat")
    assert err_chat.startswith(b"data: ") and err_chat.endswith(b"\n\n")
    chat_payload = json.loads(err_chat.decode().split("data: ", 1)[1].strip())
    assert chat_payload == {"error": {"message": "boom", "type": "server_error"}}

    err_anth = sse.sse_error("boom", frontend="anthropic")
    assert err_anth.startswith(b"event: error\ndata: ") and err_anth.endswith(b"\n\n")
    anth_payload = json.loads(err_anth.decode().split("data: ", 1)[1].strip())
    assert anth_payload == {"type": "error", "error": {"type": "api_error", "message": "boom"}}

    err_resp = sse.sse_error("boom", frontend="responses")
    assert err_resp.startswith(b"event: error\ndata: ") and err_resp.endswith(b"\n\n")
    resp_payload = json.loads(err_resp.decode().split("data: ", 1)[1].strip())
    assert resp_payload["type"] == "error"
    assert resp_payload["message"] == "boom"
    assert resp_payload["code"] == "server_error"
    assert "sequence_number" in resp_payload


def test_parse_sse_event_distinguishes_done():
    assert sse.parse_sse_event("data: [DONE]") == ("done", None)
    assert sse.parse_sse_event('data: {"x": 1}') == ("chunk", {"x": 1})
    assert sse.parse_sse_event(": keepalive") == ("ignore", None)
    assert sse.parse_sse_event("data: ") == ("ignore", None)
    assert sse.parse_sse_event("data: null") == ("ignore", None)
    assert sse.parse_sse_event("data: [1, 2]") == ("ignore", None)
