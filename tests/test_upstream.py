import httpx
import pytest
from alcf_proxy import upstream


class FakeStream:
    def __init__(self, lines, status=200):
        self._lines = lines
        self.status_code = status
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def iter_lines(self): return iter(self._lines)
    def read(self): return b""
    @property
    def text(self): return ""


def test_stream_chat_yields_chunks(monkeypatch):
    lines = ['data: {"choices":[{"delta":{"content":"hi"}}]}', "data: [DONE]"]
    def fake_stream(method, url, **kw):
        assert kw["headers"]["Authorization"] == "Bearer T"
        assert kw["json"]["stream"] is True
        return FakeStream(lines)
    monkeypatch.setattr(httpx, "stream", fake_stream)
    got = list(upstream.stream_chat({"messages": [], "stream": True}, "T", "sophia", "vllm"))
    assert got == [{"choices": [{"delta": {"content": "hi"}}]}]


def test_maintenance_raises(monkeypatch):
    import json
    def fake_stream(method, url, **kw):
        fs = FakeStream([], status=503)
        fs.read = lambda: json.dumps({"error": {"code": "cluster_under_maintenance"}}).encode()
        return fs
    monkeypatch.setattr(httpx, "stream", fake_stream)
    with pytest.raises(upstream.UpstreamError) as e:
        list(upstream.stream_chat({"messages": []}, "T", "sophia", "vllm"))
    assert "maintenance" in str(e.value).lower()


def test_high_assurance_401_gives_reauth_guidance(monkeypatch):
    # ALCF's 30-day high-assurance policy: token file looks valid but the gateway rejects with
    # 401 "Permission denied from internal policies". Must surface actionable guidance.
    import json
    def fake_stream(method, url, **kw):
        fs = FakeStream([], status=401)
        fs.read = lambda: json.dumps({"error": {"code": "unauthorized", "message":
            "Error: Permission denied from internal policies. This is likely due to a "
            "high-assurance timeout. Please logout ..."}}).encode()
        return fs
    monkeypatch.setattr(httpx, "stream", fake_stream)
    with pytest.raises(upstream.UpstreamError) as e:
        list(upstream.stream_chat({"messages": []}, "T", "sophia", "vllm"))
    msg = str(e.value)
    assert "app.globus.org/logout" in msg
    assert "alcf-proxy auth login" in msg


def test_plain_401_still_reports_status(monkeypatch):
    def fake_stream(method, url, **kw):
        fs = FakeStream([], status=401)
        fs.read = lambda: b'{"error": "bad token"}'
        return fs
    monkeypatch.setattr(httpx, "stream", fake_stream)
    with pytest.raises(upstream.UpstreamError) as e:
        list(upstream.stream_chat({"messages": []}, "T", "sophia", "vllm"))
    assert "401" in str(e.value)


# ---- failover: EndpointSelector ----

ENDPOINTS = [
    {"cluster": "sophia", "framework": "vllm", "model": "openai/gpt-oss-120b"},
    {"cluster": "metis", "framework": "api", "model": "gpt-oss-120b"},
]


def _maint_stream():
    import json
    fs = FakeStream([], status=503)
    fs.read = lambda: json.dumps({"error": {"code": "cluster_under_maintenance"}}).encode()
    return fs


def test_selector_fails_over_to_next_endpoint(monkeypatch):
    calls = []
    def fake_stream(method, url, **kw):
        calls.append(url)
        if "sophia" in url:
            return _maint_stream()  # primary down
        return FakeStream(['data: {"choices":[{"delta":{"content":"hi"}}]}', "data: [DONE]"])
    monkeypatch.setattr(httpx, "stream", fake_stream)
    sel = upstream.EndpointSelector(ENDPOINTS)
    got = list(sel.stream_chat({"model": "REQ", "messages": []}, "T"))
    assert got == [{"choices": [{"delta": {"content": "hi"}}]}]
    # tried sophia first, then metis
    assert "sophia" in calls[0] and "metis" in calls[-1]


def test_selector_remaps_model_per_endpoint(monkeypatch):
    seen = {}
    def fake_stream(method, url, **kw):
        if "sophia" in url:
            return _maint_stream()
        seen["model"] = kw["json"]["model"]
        return FakeStream(["data: [DONE]"])
    monkeypatch.setattr(httpx, "stream", fake_stream)
    sel = upstream.EndpointSelector(ENDPOINTS)
    list(sel.stream_chat({"model": "whatever", "messages": []}, "T"))
    assert seen["model"] == "gpt-oss-120b"  # remapped to metis endpoint's model


def test_selector_sticky_after_failover(monkeypatch):
    calls = []
    def fake_stream(method, url, **kw):
        calls.append(url)
        if "sophia" in url:
            return _maint_stream()
        return FakeStream(["data: [DONE]"])
    monkeypatch.setattr(httpx, "stream", fake_stream)
    sel = upstream.EndpointSelector(ENDPOINTS)
    list(sel.stream_chat({"model": "m", "messages": []}, "T"))
    calls.clear()
    list(sel.stream_chat({"model": "m", "messages": []}, "T"))
    # second request goes straight to metis (sticky), does not re-probe sophia
    assert all("metis" in u for u in calls)


def test_selector_all_down_raises(monkeypatch):
    monkeypatch.setattr(httpx, "stream", lambda method, url, **kw: _maint_stream())
    sel = upstream.EndpointSelector(ENDPOINTS)
    with pytest.raises(upstream.UpstreamError):
        list(sel.stream_chat({"model": "m", "messages": []}, "T"))


def test_selector_active_endpoint(monkeypatch):
    sel = upstream.EndpointSelector(ENDPOINTS)
    assert sel.active() == ENDPOINTS[0]


def test_stream_chat_raises_on_truncated_stream_without_done_or_finish(monkeypatch):
    lines = ['data: {"choices":[{"delta":{"content":"partial"}}]}']
    monkeypatch.setattr(httpx, "stream", lambda method, url, **kw: FakeStream(lines))
    gen = upstream.stream_chat({"messages": []}, "T", "sophia", "vllm")
    assert next(gen) == {"choices": [{"delta": {"content": "partial"}}]}
    with pytest.raises(upstream.StreamInterruptedError):
        next(gen)


def test_stream_chat_accepts_finish_reason_even_without_done(monkeypatch):
    lines = ['data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}']
    monkeypatch.setattr(httpx, "stream", lambda method, url, **kw: FakeStream(lines))
    got = list(upstream.stream_chat({"messages": []}, "T", "sophia", "vllm"))
    assert len(got) == 1


def test_stream_chat_403_raises_upstream_error_without_retry(monkeypatch):
    sent = []

    def fake_stream(method, url, **kw):
        sent.append(kw["json"])
        fs = FakeStream([], status=403)
        fs.read = lambda: b"<html><title>Forbidden</title></html>"
        return fs

    monkeypatch.setattr(httpx, "stream", fake_stream)
    with pytest.raises(upstream.UpstreamError) as exc:
        list(upstream.stream_chat({"messages": [{"role": "user", "content": "hi"}]}, "T", "sophia", "vllm"))
    assert "403" in str(exc.value)
    assert len(sent) == 1


def test_stream_chat_malformed_json_raises_stream_interrupted(monkeypatch):
    lines = ['data: {"choices":[{"delta":{"con']
    monkeypatch.setattr(httpx, "stream", lambda method, url, **kw: FakeStream(lines))
    with pytest.raises(upstream.StreamInterruptedError):
        list(upstream.stream_chat({"messages": []}, "T", "sophia", "vllm"))


def test_selector_sync_fails_over_on_stream_interrupted(monkeypatch):
    calls = []

    def fake_stream(method, url, **kw):
        calls.append(url)
        if "sophia" in url:
            return FakeStream([])  # empty 200 without [DONE] -> StreamInterruptedError
        return FakeStream(['data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}', "data: [DONE]"])

    monkeypatch.setattr(httpx, "stream", fake_stream)
    sel = upstream.EndpointSelector(ENDPOINTS)
    got = list(sel.stream_chat({"model": "REQ", "messages": []}, "T"))
    assert got[0]["choices"][0]["delta"]["content"] == "ok"
    assert "sophia" in calls[0] and "metis" in calls[1]


def test_astream_chat_errors_timeouts_and_truncation(monkeypatch):
    import asyncio

    class FakeAsyncResp:
        def __init__(self, status_code, lines, raw=b""):
            self.status_code = status_code
            self._lines = lines
            self._raw = raw

        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def aread(self): return self._raw
        async def aiter_lines(self):
            for l in self._lines:
                yield l

    class FakeAsyncClient:
        def __init__(self, responses):
            self.responses = list(responses)
            self.calls = []
        def stream(self, method, url, **kw):
            self.calls.append(kw)
            item = self.responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    async def _run():
        # Per-request timeout_s is passed on every stream() call even on the same client
        fake = FakeAsyncClient([
            FakeAsyncResp(200, ['data: {"choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}]}', "data: [DONE]"]),
            FakeAsyncResp(200, ['data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}', "data: [DONE]"]),
        ])
        monkeypatch.setattr(upstream, "_get_async_client", lambda: fake)
        chunks1 = [c async for c in upstream.astream_chat({"messages": []}, "T", "sophia", "vllm", timeout_s=45.0)]
        chunks2 = [c async for c in upstream.astream_chat({"messages": []}, "T", "sophia", "vllm", timeout_s=210.0)]
        assert chunks1[0]["choices"][0]["delta"]["content"] == "hi"
        assert chunks2[0]["choices"][0]["delta"]["content"] == "ok"
        assert fake.calls[0]["timeout"].read == 45.0
        assert fake.calls[0]["timeout"].connect == 15.0
        assert fake.calls[1]["timeout"].read == 210.0

        # StreamInterruptedError on dropped stream without finish_reason/[DONE]
        fake2 = FakeAsyncClient([FakeAsyncResp(200, ['data: {"choices":[{"delta":{"content":"cut"}}]}'])])
        monkeypatch.setattr(upstream, "_get_async_client", lambda: fake2)
        agen = upstream.astream_chat({"messages": [{"role": "user", "content": "x"}]}, "T", "sophia", "vllm")
        assert await agen.__anext__() == {"choices": [{"delta": {"content": "cut"}}]}
        with pytest.raises(upstream.StreamInterruptedError) as exc_drop:
            await agen.__anext__()
        assert exc_drop.value.retryable is True

        # Malformed mid-JSON line raises StreamInterruptedError (not JSONDecodeError)
        fake_bad = FakeAsyncClient([FakeAsyncResp(200, ['data: {"choices":[{"delta":{"con'])])
        monkeypatch.setattr(upstream, "_get_async_client", lambda: fake_bad)
        with pytest.raises(upstream.StreamInterruptedError):
            await upstream.astream_chat({"messages": []}, "T", "sophia", "vllm").__anext__()

        # ReadTimeout sets retryable=False so EndpointSelector fails over without another 300s wait
        fake_rt = FakeAsyncClient([httpx.ReadTimeout("timed out")])
        monkeypatch.setattr(upstream, "_get_async_client", lambda: fake_rt)
        with pytest.raises(upstream.StreamInterruptedError) as exc_rt:
            await upstream.astream_chat({"messages": []}, "T", "sophia", "vllm").__anext__()
        assert exc_rt.value.retryable is False

        # 503 maintenance + 401 policy + 403 error
        fake3 = FakeAsyncClient([FakeAsyncResp(503, [], b'{"error":"cluster_under_maintenance"}')])
        monkeypatch.setattr(upstream, "_get_async_client", lambda: fake3)
        with pytest.raises(upstream.EndpointDown):
            await upstream.astream_chat({"messages": []}, "T", "sophia", "vllm").__anext__()

        fake4 = FakeAsyncClient([FakeAsyncResp(401, [], b'Permission denied from internal policies')])
        monkeypatch.setattr(upstream, "_get_async_client", lambda: fake4)
        with pytest.raises(upstream.UpstreamError) as exc_401:
            await upstream.astream_chat({"messages": []}, "T", "sophia", "vllm").__anext__()
        assert "globus" in str(exc_401.value).lower()

        fake5 = FakeAsyncClient([FakeAsyncResp(403, [], b'Forbidden')])
        monkeypatch.setattr(upstream, "_get_async_client", lambda: fake5)
        with pytest.raises(upstream.UpstreamError) as exc_403:
            await upstream.astream_chat({"messages": []}, "T", "sophia", "vllm").__anext__()
        assert "403" in str(exc_403.value)

    asyncio.run(_run())


def test_endpoint_selector_astream_failover_and_probe_retry(monkeypatch):
    import asyncio

    async def _run():
        calls = []

        async def fake_astream(body, token, cluster, framework, **kw):
            calls.append((cluster, body["model"]))
            if cluster == "sophia":
                # First probe interrupted (retryable), second hits maintenance -> failover to metis
                if calls.count(("sophia", "openai/gpt-oss-120b")) == 1:
                    raise upstream.StreamInterruptedError("blip", retryable=True)
                    yield {}
                raise upstream.EndpointDown("maint")
                yield {}
            yield {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}

        monkeypatch.setattr(upstream, "astream_chat", fake_astream)
        sel = upstream.EndpointSelector(ENDPOINTS)
        agen = await sel.astream_chat({"model": "REQ", "messages": []}, "T")
        got = [c async for c in agen]
        assert got[0]["choices"][0]["delta"]["content"] == "ok"
        assert sel.active()["cluster"] == "metis"
        assert calls[0][0] == "sophia" and calls[1][0] == "sophia" and calls[2][0] == "metis"

        # Non-retryable ReadTimeout fails over immediately without retrying sophia
        rt_calls = []

        async def rt_astream(body, token, cluster, framework, **kw):
            rt_calls.append(cluster)
            if cluster == "sophia":
                raise upstream.StreamInterruptedError("read timeout", retryable=False)
                yield {}
            yield {"choices": [{"delta": {"content": "from-metis"}, "finish_reason": "stop"}]}

        monkeypatch.setattr(upstream, "astream_chat", rt_astream)
        sel_rt = upstream.EndpointSelector(ENDPOINTS)
        agen_rt = await sel_rt.astream_chat({"model": "REQ", "messages": []}, "T")
        got_rt = [c async for c in agen_rt]
        assert got_rt[0]["choices"][0]["delta"]["content"] == "from-metis"
        assert rt_calls == ["sophia", "metis"]

        # Closing returned stream BEFORE first __anext__() still closes underlying upstream generator
        closed_underlying = False

        async def track_close_astream(body, token, cluster, framework, **kw):
            nonlocal closed_underlying
            try:
                yield {"choices": [{"delta": {"content": "first"}}]}
                yield {"choices": [{"delta": {"content": "second"}, "finish_reason": "stop"}]}
            finally:
                closed_underlying = True

        monkeypatch.setattr(upstream, "astream_chat", track_close_astream)
        sel_close = upstream.EndpointSelector(ENDPOINTS)
        unstarted = await sel_close.astream_chat({"model": "REQ", "messages": []}, "T")
        await unstarted.aclose()
        assert closed_underlying is True

        # Empty stream with [DONE]
        async def empty_astream(body, token, cluster, framework, **kw):
            if False:
                yield {}

        monkeypatch.setattr(upstream, "astream_chat", empty_astream)
        sel2 = upstream.EndpointSelector(ENDPOINTS)
        agen2 = await sel2.astream_chat({"model": "REQ", "messages": []}, "T")
        assert [c async for c in agen2] == []
        await agen2.aclose()

        # All down -> UpstreamError
        async def down_astream(body, token, cluster, framework, **kw):
            raise upstream.EndpointDown("down")
            yield {}

        monkeypatch.setattr(upstream, "astream_chat", down_astream)
        sel3 = upstream.EndpointSelector(ENDPOINTS)
        with pytest.raises(upstream.UpstreamError):
            await sel3.astream_chat({"model": "REQ", "messages": []}, "T")

    asyncio.run(_run())


def test_client_singletons_and_lifecycle():
    import asyncio

    # _get_sync_client reuses instance
    c1 = upstream._get_sync_client()
    c2 = upstream._get_sync_client()
    assert c1 is c2

    # _get_async_client reuses instance within running loop and aclose_async_client cleans up
    async def _chk():
        a1 = upstream._get_async_client()
        a2 = upstream._get_async_client()
        assert a1 is a2
        await upstream.aclose_async_client()
        assert a1.is_closed
        a3 = upstream._get_async_client()
        assert a3 is not a1
        await upstream.aclose_async_client()

    asyncio.run(_chk())
