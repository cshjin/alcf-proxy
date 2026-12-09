import pytest
from fastapi.testclient import TestClient
from alcf_proxy import server, config


class FakeTM:
    def get_valid_token(self): return "TESTTOK"
    def hours_left(self): return 40.0


CATALOG = {
    "clusters": {
        "sophia": {"frameworks": {"vllm": {"models": ["openai/gpt-oss-120b"]}}},
        "metis": {"frameworks": {"api": {"models": ["gpt-oss-120b"]}}},
        "minerva": {"frameworks": {"api": {"models": ["nemotron-3-ultra"]}}},
    }
}


@pytest.fixture
def client(monkeypatch, fixtures_dir):
    cfg = config.Config({"cluster": "sophia", "framework": "vllm"})
    chunks = []
    from alcf_proxy import sse as _sse
    for line in (fixtures_dir / "alcf_chat_stream.txt").read_text().splitlines():
        d = _sse.parse_sse_line(line)
        if d:
            chunks.append(d)
    captured = {}

    # offline catalog for the model router
    monkeypatch.setattr("alcf_proxy.endpoints.fetch_list_endpoints", lambda tok: CATALOG)

    # patch EndpointSelector.stream_chat (the server drives failover through selectors)
    def fake_sel_stream(self, body, token):
        captured["body"] = body
        captured["token"] = token
        captured["endpoints"] = [dict(e) for e in self._endpoints]
        return iter(chunks)
    monkeypatch.setattr("alcf_proxy.server.upstream.EndpointSelector.stream_chat", fake_sel_stream)
    app = server.build_app(cfg, FakeTM())
    return TestClient(app), captured


def test_root_welcome_get_and_post(client):
    import alcf_proxy
    c, _ = client
    for resp in (c.get("/"), c.post("/")):
        assert resp.status_code == 200
        j = resp.json()
        assert j["name"] == "ALCF-Proxy"
        assert j["version"] == alcf_proxy.__version__
        assert "Welcome to ALCF-Proxy" in j["message"]
        assert "https://docs.alcf.anl.gov/services/inference-endpoints" in j["message"]
        assert "https://alcf-proxy.readthedocs.io/en/latest/" in j["message"]
        assert "/v1/chat/completions" in j["endpoints"]


def test_health(client):
    c, _ = client
    j = c.get("/health").json()
    assert j["status"] in ("ok", "degraded")
    assert j["cluster"] == "sophia"
    assert j["token_hours_left"] == 40.0
    assert j["routing"] == "unified"


def test_health_reports_endpoints(client):
    c, _ = client
    j = c.get("/health").json()
    assert "active_endpoint" in j
    assert j["active_endpoint"]["cluster"] == "sophia"
    assert isinstance(j["endpoints"], list) and len(j["endpoints"]) >= 1


def test_responses_route_streams_and_injects_token(client):
    c, captured = client
    r = c.post("/v1/responses", json={"model": "openai/gpt-oss-120b",
                                      "input": [{"type": "message", "role": "user",
                                                 "content": [{"type": "input_text", "text": "hi"}]}],
                                      "stream": True})
    assert r.status_code == 200
    assert captured["token"] == "TESTTOK"
    assert captured["body"]["stream"] is True
    body = r.text
    assert "response.output_text.delta" in body
    assert body.rstrip().endswith("[DONE]")


def test_unified_routing_resolves_basename_across_clusters(client):
    # Client asks for the metis-style id; router must route it (sophia first by priority),
    # with per-endpoint local model ids in the failover chain.
    c, captured = client
    r = c.post("/v1/messages", json={"model": "gpt-oss-120b",
                                     "messages": [{"role": "user", "content": "hi"}],
                                     "stream": True})
    assert r.status_code == 200
    eps = captured["endpoints"]
    assert [e["cluster"] for e in eps] == ["sophia", "metis"]
    assert eps[0]["model"] == "openai/gpt-oss-120b"


def test_unknown_model_returns_400(client):
    c, _ = client
    r = c.post("/v1/messages", json={"model": "no-such-model",
                                     "messages": [{"role": "user", "content": "hi"}],
                                     "stream": True})
    assert r.status_code == 400
    assert "alcf-proxy models" in r.text


def test_messages_route(client):
    c, _ = client
    r = c.post("/v1/messages", json={"model": "openai/gpt-oss-120b",
                                     "messages": [{"role": "user", "content": "hi"}],
                                     "stream": True})
    assert r.status_code == 200
    assert "message_start" in r.text


def test_models_route_openai_shape(client):
    c, _ = client
    r = c.get("/v1/models")
    assert r.status_code == 200
    j = r.json()
    assert j["object"] == "list"
    ids = [m["id"] for m in j["data"]]
    assert "openai/gpt-oss-120b" in ids and "nemotron-3-ultra" in ids
    assert all(m.get("owned_by") for m in j["data"])


def test_catalog_outage_falls_back_to_configured_chain(monkeypatch, fixtures_dir):
    # If list-endpoints is unavailable, routing falls back to the configured chain instead of
    # failing every request.
    cfg = config.Config({"cluster": "sophia", "framework": "vllm"})
    monkeypatch.setattr("alcf_proxy.endpoints.fetch_list_endpoints",
                        lambda tok: (_ for _ in ()).throw(RuntimeError("catalog down")))
    chunks = []
    from alcf_proxy import sse as _sse
    for line in (fixtures_dir / "alcf_chat_stream.txt").read_text().splitlines():
        d = _sse.parse_sse_line(line)
        if d:
            chunks.append(d)
    seen = {}

    def fake_sel_stream(self, body, token):
        seen["endpoints"] = [dict(e) for e in self._endpoints]
        return iter(chunks)
    monkeypatch.setattr("alcf_proxy.server.upstream.EndpointSelector.stream_chat", fake_sel_stream)
    app = server.build_app(cfg, FakeTM())
    c = TestClient(app)
    r = c.post("/v1/messages", json={"model": "openai/gpt-oss-120b",
                                     "messages": [{"role": "user", "content": "hi"}],
                                     "stream": True})
    assert r.status_code == 200
    # fell back to the config-synthesized chain (sophia primary + built-in failover)
    assert seen["endpoints"][0]["cluster"] == "sophia"
    assert len(seen["endpoints"]) >= 2


def test_explicit_endpoints_config_bypasses_router(monkeypatch, fixtures_dir):
    cfg = config.Config({"endpoints": [
        {"cluster": "metis", "framework": "api", "model": "gpt-oss-120b"}]})
    monkeypatch.setattr("alcf_proxy.endpoints.fetch_list_endpoints", lambda tok: CATALOG)
    chunks = []
    from alcf_proxy import sse as _sse
    for line in (fixtures_dir / "alcf_chat_stream.txt").read_text().splitlines():
        d = _sse.parse_sse_line(line)
        if d:
            chunks.append(d)
    seen = {}

    def fake_sel_stream(self, body, token):
        seen["endpoints"] = [dict(e) for e in self._endpoints]
        return iter(chunks)
    monkeypatch.setattr("alcf_proxy.server.upstream.EndpointSelector.stream_chat", fake_sel_stream)
    app = server.build_app(cfg, FakeTM())
    c = TestClient(app)
    r = c.post("/v1/messages", json={"model": "anything",
                                     "messages": [{"role": "user", "content": "hi"}],
                                     "stream": True})
    assert r.status_code == 200
    assert seen["endpoints"] == [{"cluster": "metis", "framework": "api", "model": "gpt-oss-120b"}]
    assert c.get("/health").json()["routing"] == "explicit"


def test_explicit_mode_models_lists_chain_not_catalog(monkeypatch):
    # With an explicit endpoints: override, /v1/models must advertise what the chain actually
    # serves — not the full catalog (which would let a GUI pick a model it can never get).
    cfg = config.Config({"endpoints": [
        {"cluster": "metis", "framework": "api", "model": "gpt-oss-120b"}]})
    monkeypatch.setattr("alcf_proxy.endpoints.fetch_list_endpoints", lambda tok: CATALOG)
    app = server.build_app(cfg, FakeTM())
    c = TestClient(app)
    j = c.get("/v1/models").json()
    assert [m["id"] for m in j["data"]] == ["gpt-oss-120b"]


def test_proxy_api_key_enforced_when_set(monkeypatch, fixtures_dir):
    # ALCF_PROXY_API_KEY must be ENFORCED inbound (not just permission-to-bind): the proxy
    # injects the user's real ALCF token upstream.
    monkeypatch.setenv("ALCF_PROXY_API_KEY", "sekret")
    monkeypatch.setattr("alcf_proxy.endpoints.fetch_list_endpoints", lambda tok: CATALOG)
    cfg = config.Config({})
    app = server.build_app(cfg, FakeTM())
    c = TestClient(app)
    # / and /health stay open (welcome + liveness)
    assert c.get("/").status_code == 200
    assert c.post("/").status_code == 200
    assert c.get("/health").status_code == 200
    # wrong/missing key -> 401
    assert c.get("/v1/models").status_code == 401
    assert c.get("/v1/models", headers={"Authorization": "Bearer wrong"}).status_code == 401
    r = c.post("/v1/messages", headers={"Authorization": "Bearer wrong"},
               json={"model": "gpt-oss-120b", "messages": [], "stream": True})
    assert r.status_code == 401
    # correct key -> passes auth
    assert c.get("/v1/models",
                 headers={"Authorization": "Bearer sekret"}).status_code == 200


def test_no_proxy_api_key_means_open_localhost(monkeypatch):
    monkeypatch.delenv("ALCF_PROXY_API_KEY", raising=False)
    monkeypatch.setattr("alcf_proxy.endpoints.fetch_list_endpoints", lambda tok: CATALOG)
    app = server.build_app(config.Config({}), FakeTM())
    c = TestClient(app)
    assert c.get("/v1/models").status_code == 200


def test_all_endpoints_down_returns_502_not_broken_200(monkeypatch, fixtures_dir):
    # C3 regression: if upstream is unavailable, the client must get a clean 502, not a 200 with
    # an empty/silent body (which happens if the failure is raised inside the stream generator).
    cfg = config.Config({"cluster": "sophia", "framework": "vllm"})
    monkeypatch.setattr("alcf_proxy.endpoints.fetch_list_endpoints", lambda tok: CATALOG)

    def boom(self, body, token):
        raise __import__("alcf_proxy.upstream", fromlist=["UpstreamError"]).UpstreamError("all down")
    monkeypatch.setattr("alcf_proxy.server.upstream.EndpointSelector.stream_chat", boom)
    app = server.build_app(cfg, FakeTM())
    c = TestClient(app)
    r = c.post("/v1/responses", json={"model": "openai/gpt-oss-120b",
               "input": [{"type": "message", "role": "user",
                          "content": [{"type": "input_text", "text": "hi"}]}], "stream": True})
    assert r.status_code == 502
    assert "down" in r.text.lower() or "error" in r.text.lower()


def test_messages_route_anthropic_sse_formatting(client):
    c, _ = client
    r = c.post("/v1/messages", json={"model": "gpt-oss-120b",
                                     "messages": [{"role": "user", "content": "hi"}],
                                     "stream": True})
    assert r.status_code == 200
    assert "text/event-stream" in r.headers.get("content-type", "")
    assert "event: message_start" in r.text
    assert "data: " in r.text
    assert "[DONE]" not in r.text


def test_messages_route_non_streaming(client):
    c, _ = client
    r = c.post("/v1/messages", json={"model": "gpt-oss-120b",
                                     "messages": [{"role": "user", "content": "hi"}],
                                     "stream": False})
    assert r.status_code == 200
    assert "application/json" in r.headers.get("content-type", "")
    j = r.json()
    assert j["type"] == "message"
    assert j["role"] == "assistant"
    text_blocks = [b for b in j["content"] if b.get("type") == "text"]
    thinking_blocks = [b for b in j["content"] if b.get("type") == "thinking"]
    assert text_blocks and text_blocks[0]["text"] == "hello world"
    assert thinking_blocks and "hello world" in thinking_blocks[0]["thinking"]


def test_chat_completions_non_streaming(client):
    c, _ = client
    r = c.post("/v1/chat/completions", json={"model": "gpt-oss-120b",
                                             "messages": [{"role": "user", "content": "hi"}],
                                             "stream": False})
    assert r.status_code == 200
    assert "application/json" in r.headers.get("content-type", "")
    j = r.json()
    assert j["object"] == "chat.completion"
    assert j["choices"][0]["message"]["content"] == "hello world"


def test_responses_non_streaming(client):
    c, _ = client
    r = c.post("/v1/responses", json={"model": "gpt-oss-120b",
                                      "input": [{"type": "message", "role": "user",
                                                 "content": [{"type": "input_text", "text": "hi"}]}],
                                      "stream": False})
    assert r.status_code == 200
    assert "application/json" in r.headers.get("content-type", "")
    j = r.json()
    assert j["object"] == "response"


def test_messages_context_window_suffix_routed(client):
    c, _ = client
    r = c.post("/v1/messages", json={"model": "gpt-oss-120b[1m]",
                                     "messages": [{"role": "user", "content": "hi"}],
                                     "stream": True})
    assert r.status_code == 200


def test_midstream_interruption_does_not_emit_done(monkeypatch):
    cfg = config.Config({"cluster": "sophia", "framework": "vllm"})
    monkeypatch.setattr("alcf_proxy.endpoints.fetch_list_endpoints", lambda tok: CATALOG)

    async def broken_astream(self, body, token, timeout_s=180.0):
        async def _gen():
            yield {"choices": [{"delta": {"content": "partial"}}]}
            raise __import__("alcf_proxy.upstream", fromlist=["StreamInterruptedError"]).StreamInterruptedError("cut")
        return _gen()

    monkeypatch.setattr("alcf_proxy.server.upstream.EndpointSelector.astream_chat", broken_astream)
    app = server.build_app(cfg, FakeTM())
    c = TestClient(app)
    r = c.post("/v1/chat/completions", json={"model": "openai/gpt-oss-120b",
                                             "messages": [{"role": "user", "content": "hi"}],
                                             "stream": True})
    assert r.status_code == 200
    assert "partial" in r.text
    assert "server_error" in r.text
    assert "[DONE]" not in r.text


def test_non_streaming_interruption_returns_502(monkeypatch):
    cfg = config.Config({"cluster": "sophia", "framework": "vllm"})
    monkeypatch.setattr("alcf_proxy.endpoints.fetch_list_endpoints", lambda tok: CATALOG)

    async def broken_astream(self, body, token, timeout_s=180.0):
        async def _gen():
            yield {"choices": [{"delta": {"content": "partial"}}]}
            raise __import__("alcf_proxy.upstream", fromlist=["StreamInterruptedError"]).StreamInterruptedError("cut")
        return _gen()

    monkeypatch.setattr("alcf_proxy.server.upstream.EndpointSelector.astream_chat", broken_astream)
    app = server.build_app(cfg, FakeTM())
    c = TestClient(app)
    r = c.post("/v1/chat/completions", json={"model": "openai/gpt-oss-120b",
                                             "messages": [{"role": "user", "content": "hi"}],
                                             "stream": False})
    assert r.status_code == 502


def test_stream_emits_keepalive_when_idle(monkeypatch):
    import asyncio
    cfg = config.Config({"cluster": "sophia", "framework": "vllm", "keepalive_interval_s": 0.02})
    monkeypatch.setattr("alcf_proxy.endpoints.fetch_list_endpoints", lambda tok: CATALOG)

    async def slow_astream(self, body, token, timeout_s=300.0):
        async def _gen():
            await asyncio.sleep(0.06)
            yield {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}
        return _gen()

    monkeypatch.setattr("alcf_proxy.server.upstream.EndpointSelector.astream_chat", slow_astream)
    app = server.build_app(cfg, FakeTM())
    c = TestClient(app)

    # Chat frontend
    r = c.post("/v1/chat/completions", json={"model": "openai/gpt-oss-120b",
                                             "messages": [{"role": "user", "content": "hi"}],
                                             "stream": True})
    assert r.status_code == 200
    assert ": keepalive" in r.text
    assert "[DONE]" in r.text

    # Anthropic frontend
    r2 = c.post("/v1/messages", json={"model": "openai/gpt-oss-120b",
                                      "messages": [{"role": "user", "content": "hi"}],
                                      "stream": True})
    assert r2.status_code == 200
    assert ": keepalive" in r2.text
    assert "event: message_stop" in r2.text
    assert "[DONE]" not in r2.text

    # Responses frontend
    r3 = c.post("/v1/responses", json={"model": "openai/gpt-oss-120b",
                                       "input": [{"type": "message", "role": "user",
                                                  "content": [{"type": "input_text", "text": "hi"}]}],
                                       "stream": True})
    assert r3.status_code == 200
    assert ": keepalive" in r3.text
    assert "event: response.completed" in r3.text
    assert "[DONE]" in r3.text


def test_midstream_interruption_non_chat_frontends(monkeypatch):
    import json
    cfg = config.Config({"cluster": "sophia", "framework": "vllm"})
    monkeypatch.setattr("alcf_proxy.endpoints.fetch_list_endpoints", lambda tok: CATALOG)

    async def broken_astream(self, body, token, timeout_s=300.0):
        async def _gen():
            yield {"id": "c1", "model": "openai/gpt-oss-120b", "choices": [{"delta": {"role": "assistant", "content": "partial"}}]}
            raise __import__("alcf_proxy.upstream", fromlist=["StreamInterruptedError"]).StreamInterruptedError("cut")
        return _gen()

    monkeypatch.setattr("alcf_proxy.server.upstream.EndpointSelector.astream_chat", broken_astream)
    app = server.build_app(cfg, FakeTM())
    c = TestClient(app)

    # Anthropic mid-stream error: valid api_error event, no message_stop
    ra = c.post("/v1/messages", json={"model": "openai/gpt-oss-120b",
                                      "messages": [{"role": "user", "content": "hi"}],
                                      "stream": True})
    assert ra.status_code == 200
    assert "event: error" in ra.text
    assert "event: message_stop" not in ra.text
    err_data_a = json.loads(ra.text.split("event: error\ndata: ", 1)[1].split("\n\n", 1)[0])
    assert err_data_a["type"] == "error"
    assert err_data_a["error"]["type"] == "api_error"
    assert "cut" in err_data_a["error"]["message"]

    # Responses mid-stream error: top-level message/code/sequence_number, no response.completed/[DONE]
    rr = c.post("/v1/responses", json={"model": "openai/gpt-oss-120b",
                                       "input": [{"type": "message", "role": "user",
                                                  "content": [{"type": "input_text", "text": "hi"}]}],
                                       "stream": True})
    assert rr.status_code == 200
    assert "event: error" in rr.text
    assert "response.completed" not in rr.text
    assert "[DONE]" not in rr.text
    err_data_r = json.loads(rr.text.split("event: error\ndata: ", 1)[1].split("\n\n", 1)[0])
    assert err_data_r["type"] == "error"
    assert "cut" in err_data_r["message"]
    assert err_data_r["code"] == "server_error"
    assert "sequence_number" in err_data_r


def test_semaphore_released_on_cancel_and_client_disconnect(monkeypatch):
    """Regression: cancelling during TTFT probe or disconnecting before/during streaming
    must immediately close upstream streams and release the concurrency semaphore."""
    import asyncio
    from alcf_proxy import upstream as up_mod

    async def _run():
        # Case 1: CancelledError during TTFT probe
        cfg = config.Config({
            "max_concurrency": 1,
            "keepalive_interval_s": 0.01,
            "endpoints": [{"cluster": "sophia", "framework": "vllm", "model": "m"}],
        })
        entered = asyncio.Event()
        calls = 0

        async def slow_probe(self, body, token, timeout_s=300.0):
            nonlocal calls
            calls += 1
            entered.set()
            if calls == 1:
                await asyncio.sleep(10)
            async def _gen():
                yield {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}
            return _gen()

        monkeypatch.setattr(up_mod.EndpointSelector, "astream_chat", slow_probe)
        app = server.build_app(cfg, FakeTM())
        route_ep = [r for r in app.routes if getattr(r, "path", None) == "/v1/chat/completions"][0].endpoint

        class FakeReq:
            async def json(self):
                return {"model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": True}

        t1 = asyncio.create_task(route_ep(FakeReq()))
        await entered.wait()
        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1

        # Request 2 must not deadlock (semaphore must have been released)
        resp = await asyncio.wait_for(route_ep(FakeReq()), timeout=0.5)
        assert resp.status_code == 200

        # Cases 2 & 3: ASGI client disconnect before gen() starts and during send() after keepalive
        for case in ("before_start", "during_send"):
            upstream_closed = False
            call_n = 0

            async def _upstream_gen(body, token, cluster, framework, **kw):
                nonlocal upstream_closed, call_n
                call_n += 1
                n = call_n
                try:
                    if n == 1:
                        yield {"choices": [{"delta": {"content": "first"}}]}
                        await asyncio.sleep(10)
                    yield {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}
                finally:
                    if n == 1:
                        upstream_closed = True

            # Use REAL EndpointSelector.astream_chat (testing _PrefixedAsyncStream cleanup too!)
            monkeypatch.undo()
            monkeypatch.setattr(up_mod, "astream_chat", _upstream_gen)
            app2 = server.build_app(cfg, FakeTM())

            scope = {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.3"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/v1/chat/completions",
                "raw_path": b"/v1/chat/completions",
                "query_string": b"",
                "headers": [(b"content-type", b"application/json")],
            }
            body_bytes = b'{"model":"m","messages":[{"role":"user","content":"hi"}],"stream":true}'
            disconnect_now = asyncio.Event()
            sent_req = False

            async def receive1():
                nonlocal sent_req
                if not sent_req:
                    sent_req = True
                    return {"type": "http.request", "body": body_bytes, "more_body": False}
                await disconnect_now.wait()
                return {"type": "http.disconnect"}

            async def send1(msg):
                if case == "before_start" and msg["type"] == "http.response.start":
                    disconnect_now.set()
                    await asyncio.sleep(1)
                elif case == "during_send" and msg["type"] == "http.response.body" and b"keepalive" in msg.get("body", b""):
                    disconnect_now.set()
                    await asyncio.sleep(1)

            await app2(scope, receive1, send1)
            assert upstream_closed is True, f"{case}: upstream stream was not closed on disconnect"

            # Next request must succeed immediately without deadlocking on the semaphore
            sent_req2 = False
            resp2 = []

            async def receive2():
                nonlocal sent_req2
                if not sent_req2:
                    sent_req2 = True
                    return {"type": "http.request", "body": body_bytes, "more_body": False}
                await asyncio.sleep(10)
                return {"type": "http.disconnect"}

            async def send2(msg):
                resp2.append(msg)

            await asyncio.wait_for(app2(scope, receive2, send2), timeout=0.5)
            assert any(m.get("status") == 200 for m in resp2)

        # Case 4: Client disconnects via http.disconnect during TTFT probe and non-streaming collect
        for stream_flag in (True, False):
            closed = False
            probe_started = asyncio.Event()
            call_i = 0

            async def _slow_upstream(body, token, cluster, framework, **kw):
                nonlocal closed, call_i
                call_i += 1
                n = call_i
                try:
                    if n == 1:
                        if stream_flag:
                            probe_started.set()
                            await asyncio.sleep(10)
                            yield {"choices": [{"delta": {"content": "never"}, "finish_reason": "stop"}]}
                        else:
                            yield {"choices": [{"delta": {"content": "part1"}}]}
                            probe_started.set()
                            await asyncio.sleep(10)
                            yield {"choices": [{"delta": {"content": "part2"}, "finish_reason": "stop"}]}
                    else:
                        yield {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}
                finally:
                    if n == 1:
                        closed = True

            monkeypatch.undo()
            monkeypatch.setattr(up_mod, "astream_chat", _slow_upstream)
            app3 = server.build_app(cfg, FakeTM())
            scope = {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.3"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/v1/chat/completions",
                "raw_path": b"/v1/chat/completions",
                "query_string": b"",
                "headers": [(b"content-type", b"application/json")],
            }
            payload = (
                b'{"model":"m","messages":[{"role":"user","content":"hi"}],"stream":true}'
                if stream_flag
                else b'{"model":"m","messages":[{"role":"user","content":"hi"}],"stream":false}'
            )
            sent_first = False

            async def recv_disc():
                nonlocal sent_first
                if not sent_first:
                    sent_first = True
                    return {"type": "http.request", "body": payload, "more_body": False}
                await probe_started.wait()
                return {"type": "http.disconnect"}

            msgs1 = []
            async def send_noop(m):
                msgs1.append(m)

            await asyncio.wait_for(app3(scope, recv_disc, send_noop), timeout=0.5)
            assert closed is True
            assert any(m.get("status") == 499 for m in msgs1)

            # Next request succeeds immediately -> semaphore was released
            sent_second = False
            msgs2 = []

            async def recv_ok():
                nonlocal sent_second
                if not sent_second:
                    sent_second = True
                    return {"type": "http.request", "body": payload, "more_body": False}
                await asyncio.sleep(10)
                return {"type": "http.disconnect"}

            async def send_ok(m):
                msgs2.append(m)

            await asyncio.wait_for(app3(scope, recv_ok, send_ok), timeout=0.5)
            assert any(m.get("status") == 200 for m in msgs2)

    asyncio.run(_run())


def test_max_concurrency_limits_inflight_and_lifespan_closes_client(monkeypatch):
    import asyncio
    from alcf_proxy import upstream as up_mod

    # Verify lifespan closes pooled AsyncClient on shutdown
    closed_calls = []

    async def fake_aclose():
        closed_calls.append(True)

    monkeypatch.setattr(up_mod, "aclose_async_client", fake_aclose)
    cfg = config.Config({
        "max_concurrency": 2,
        "endpoints": [{"cluster": "sophia", "framework": "vllm", "model": "m"}],
    })
    app = server.build_app(cfg, FakeTM())
    with TestClient(app) as c:
        assert c.get("/health").json()["max_concurrency"] == 2
    assert closed_calls == [True]

    # Verify max_concurrency=2 caps concurrent in-flight upstream requests
    async def _concurrency():
        in_flight = 0
        peak = 0

        async def tracked_astream(body, token, cluster, framework, **kw):
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            try:
                await asyncio.sleep(0.05)
                yield {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}
            finally:
                in_flight -= 1

        monkeypatch.setattr(up_mod, "astream_chat", tracked_astream)
        app2 = server.build_app(cfg, FakeTM())
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/chat/completions",
            "raw_path": b"/v1/chat/completions",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
        }
        body_bytes = b'{"model":"m","messages":[{"role":"user","content":"hi"}],"stream":false}'

        async def _call():
            sent = False
            msgs = []

            async def receive():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": body_bytes, "more_body": False}
                await asyncio.sleep(10)
                return {"type": "http.disconnect"}

            async def send(m):
                msgs.append(m)

            await app2(scope, receive, send)
            assert any(m.get("status") == 200 for m in msgs)

        await asyncio.gather(*[_call() for _ in range(5)])
        assert peak == 2

    asyncio.run(_concurrency())

