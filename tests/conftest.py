import pathlib

import pytest

from alcf_proxy import config

FIXTURES = pathlib.Path(__file__).parent / "fixtures"


@pytest.fixture
def fixtures_dir():
    return FIXTURES


@pytest.fixture(autouse=True)
def _isolate_local_config(request, monkeypatch):
    """Keep offline unit tests self-contained from any developer ~/.config/alcf-proxy files."""
    if request.node.get_closest_marker("live") is not None:
        return
    monkeypatch.setattr(config, "config_search_paths", lambda: [])
    monkeypatch.setattr(config, "dotenv_search_paths", lambda: [])
