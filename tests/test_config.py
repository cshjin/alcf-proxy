import os
import yaml
from alcf_proxy import config


def test_defaults_when_no_file(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "config_search_paths", lambda: [str(tmp_path / "none.yaml")])
    monkeypatch.setattr(config, "dotenv_search_paths", lambda: [str(tmp_path / ".env")])
    monkeypatch.delenv("ALCF_PROXY_PORT", raising=False)
    cfg = config.load_config()
    assert cfg.host == "127.0.0.1"
    assert cfg.port is None  # no built-in default — must come from .env, config.yaml, or --port
    assert cfg.cluster == "sophia"
    assert cfg.default_model == "openai/gpt-oss-120b"


def test_dotenv_file_sets_port(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("ALCF_PROXY_PORT=4321\n")
    monkeypatch.setattr(config, "config_search_paths", lambda: [str(tmp_path / "none.yaml")])
    monkeypatch.setattr(config, "dotenv_search_paths", lambda: [str(tmp_path / ".env")])
    monkeypatch.delenv("ALCF_PROXY_PORT", raising=False)
    assert "ALCF_PROXY_PORT" not in os.environ
    # load_dotenv() writes straight to os.environ (bypassing monkeypatch's undo tracking since the
    # key doesn't exist yet), so clean it up manually rather than leaking it into later tests.
    try:
        cfg = config.load_config()
        assert cfg.port == 4321
    finally:
        os.environ.pop("ALCF_PROXY_PORT", None)


def test_dotenv_does_not_override_real_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("ALCF_PROXY_PORT=4321\n")
    monkeypatch.setattr(config, "config_search_paths", lambda: [str(tmp_path / "none.yaml")])
    monkeypatch.setattr(config, "dotenv_search_paths", lambda: [str(tmp_path / ".env")])
    monkeypatch.setenv("ALCF_PROXY_PORT", "9999")
    cfg = config.load_config()
    assert cfg.port == 9999


def test_yaml_overrides_defaults(tmp_path, monkeypatch):
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump({"port": 8080, "cluster": "metis", "framework": "api"}))
    monkeypatch.setattr(config, "config_search_paths", lambda: [str(p)])
    monkeypatch.setattr(config, "dotenv_search_paths", lambda: [str(tmp_path / ".env")])
    monkeypatch.delenv("ALCF_PROXY_PORT", raising=False)
    cfg = config.load_config()
    assert cfg.port == 8080
    assert cfg.cluster == "metis"
    assert cfg.framework == "api"
    assert cfg.host == "127.0.0.1"


def test_env_overrides_yaml(tmp_path, monkeypatch):
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump({"port": 8080}))
    monkeypatch.setattr(config, "config_search_paths", lambda: [str(p)])
    monkeypatch.setenv("ALCF_PROXY_PORT", "9090")
    cfg = config.load_config()
    assert cfg.port == 9090


def test_cli_overrides_all(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "config_search_paths", lambda: [])
    monkeypatch.setenv("ALCF_PROXY_PORT", "9090")
    cfg = config.load_config(cli_overrides={"port": 7070})
    assert cfg.port == 7070


def test_init_config_writes_yaml(tmp_path):
    p = tmp_path / "sub" / "config.yaml"
    config.init_config(str(p), {"port": 1234})
    loaded = yaml.safe_load(p.read_text())
    assert loaded["port"] == 1234


def test_save_dotenv_port_writes_file(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "user_config_dir", lambda name: str(tmp_path / "alcf-proxy"))
    path = config.save_dotenv_port(9123)
    assert path == str(tmp_path / "alcf-proxy" / ".env")
    assert "ALCF_PROXY_PORT=9123" in open(path).read()


def test_save_dotenv_port_appends_to_existing(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "user_config_dir", lambda name: str(tmp_path / "alcf-proxy"))
    (tmp_path / "alcf-proxy").mkdir()
    (tmp_path / "alcf-proxy" / ".env").write_text("ALCF_PROXY_HOST=0.0.0.0\n")
    path = config.save_dotenv_port(9123)
    content = open(path).read()
    assert "ALCF_PROXY_HOST=0.0.0.0" in content
    assert "ALCF_PROXY_PORT=9123" in content


def test_endpoints_synthesized_from_primary_plus_defaults():
    cfg = config.Config({"cluster": "sophia", "framework": "vllm",
                         "default_model": "openai/gpt-oss-120b"})
    eps = cfg.endpoints()
    assert eps[0] == {"cluster": "sophia", "framework": "vllm", "model": "openai/gpt-oss-120b"}
    # metis fallback present, model name without openai/ prefix
    assert any(e["cluster"] == "metis" and e["model"] == "gpt-oss-120b" for e in eps)


def test_endpoints_primary_not_duplicated_in_defaults():
    # if primary IS the metis default, it must appear once (as primary)
    cfg = config.Config({"cluster": "metis", "framework": "api", "default_model": "gpt-oss-120b"})
    eps = cfg.endpoints()
    metis = [e for e in eps if e["cluster"] == "metis" and e["framework"] == "api"]
    assert len(metis) == 1
    assert eps[0]["cluster"] == "metis"


def test_default_chain_includes_minerva_last():
    cfg = config.Config({})
    eps = cfg.endpoints()
    assert eps[-1] == {"cluster": "minerva", "framework": "api", "model": "gpt-oss-120b"}
    assert [e["cluster"] for e in eps] == ["sophia", "metis", "minerva"]


def test_cluster_priority_default_and_env_override(monkeypatch):
    assert config.Config({}).cluster_priority == ["sophia", "metis", "minerva"]
    monkeypatch.setattr(config, "config_search_paths", lambda: [])
    monkeypatch.setenv("ALCF_PROXY_CLUSTER_PRIORITY", "metis, sophia")
    cfg = config.load_config()
    assert cfg.cluster_priority == ["metis", "sophia"]


def test_has_explicit_endpoints():
    assert config.Config({}).has_explicit_endpoints() is False
    cfg = config.Config({"endpoints": [{"cluster": "metis", "framework": "api", "model": "m"}]})
    assert cfg.has_explicit_endpoints() is True


def test_endpoints_explicit_list_used_verbatim():
    cfg = config.Config({"endpoints": [
        {"cluster": "metis", "framework": "api", "model": "gpt-oss-120b"},
        {"cluster": "sophia", "framework": "vllm", "model": "openai/gpt-oss-120b"},
    ]})
    eps = cfg.endpoints()
    assert len(eps) == 2
    assert eps[0]["cluster"] == "metis"
    assert eps[1]["cluster"] == "sophia"


def test_tuning_defaults_and_env_coercion(monkeypatch):
    cfg = config.load_config()
    assert cfg.max_concurrency == 16
    assert cfg.keepalive_interval_s == 15.0
    assert cfg.request_timeout_s == 300.0
    assert "workers" not in cfg.as_dict()

    monkeypatch.setenv("ALCF_PROXY_MAX_CONCURRENCY", "32")
    monkeypatch.setenv("ALCF_PROXY_KEEPALIVE_INTERVAL_S", "7.5")
    monkeypatch.setenv("ALCF_PROXY_REQUEST_TIMEOUT_S", "120.5")
    cfg2 = config.load_config()
    assert cfg2.max_concurrency == 32
    assert cfg2.keepalive_interval_s == 7.5
    assert cfg2.request_timeout_s == 120.5
