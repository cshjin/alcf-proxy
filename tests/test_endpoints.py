import json
from alcf_proxy import endpoints


def test_chat_url():
    assert endpoints.chat_url("sophia", "vllm").endswith("/sophia/vllm/v1/chat/completions")


def test_base_url():
    assert endpoints.base_url("metis", "api").endswith("/metis/api/v1")


def test_parse_list_endpoints(fixtures_dir):
    payload = json.loads((fixtures_dir / "list_endpoints.json").read_text())
    models = endpoints._parse_list_endpoints(payload)
    assert isinstance(models, list) and models
    assert any("sophia/vllm" in m for m in models)


def test_fetch_list_endpoints_sends_versioned_user_agent(monkeypatch):
    import httpx
    import pytest
    import alcf_proxy

    captured = {}

    class FakeResp:
        def __init__(self, status_code=200, data=None, text=""):
            self.status_code = status_code
            self._data = data or {}
            self.text = text

        def raise_for_status(self):
            if self.status_code >= 400:
                raise httpx.HTTPStatusError("err", request=None, response=self)

        def json(self):
            return self._data

    def fake_get(url, headers=None, timeout=None):
        captured["headers"] = headers
        return FakeResp(200, {"clusters": {}})

    monkeypatch.setattr(httpx, "get", fake_get)
    assert endpoints.fetch_list_endpoints("TOK") == {"clusters": {}}
    assert captured["headers"]["Authorization"] == "Bearer TOK"
    assert captured["headers"]["User-Agent"] == alcf_proxy.USER_AGENT
    assert alcf_proxy.__version__ in captured["headers"]["User-Agent"]

    monkeypatch.setattr(
        httpx,
        "get",
        lambda url, **kw: FakeResp(401, text="Permission denied from internal policies"),
    )
    with pytest.raises(endpoints.GatewayAuthError):
        endpoints.fetch_list_endpoints("TOK")
