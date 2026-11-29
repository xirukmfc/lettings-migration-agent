"""Tests are fast and offline: no LLM call ever leaves the machine (CLAUDE.md rule 18),
and no test writes a trace into the repo's traces/ (rule 25)."""

import pytest

from letmiga import llm


def _no_network(url, headers, body):
    raise RuntimeError("network is off in tests: pass a fake transport to LLMClient")


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path_factory):
    from letmiga import langfuse
    monkeypatch.setattr(llm, "http_transport", _no_network)
    monkeypatch.setattr(langfuse, "http_post", _no_network)   # LangFuse too: nothing leaves in tests
    monkeypatch.setattr(langfuse, "http_get", lambda url, headers: _no_network(url, headers, None))
    monkeypatch.setattr(llm, "TRACE_DIR", tmp_path_factory.mktemp("traces"))
    # the registers too: blank keys win over .env, so `--registry auto` replays in every test
    for key in ("COMPANIES_HOUSE_API_KEY", "EPC_API_TOKEN"):
        monkeypatch.setenv(key, "")


@pytest.fixture(autouse=True)
def pinned_models(monkeypatch):
    """Tests check how the client works (retries, fallback, cost), not which model a role runs on
    today. The Mapper role is pinned to the two-provider setup those tests were written for; the
    real choice in config/models.toml is checked by test_llm.test_config_file_roles."""
    real = llm.load_config

    def pinned(path=llm.CONFIG):
        cfg = real(path)
        if path == llm.CONFIG:
            cfg["roles"] = {**cfg["roles"], "mapper": "openai:gpt-4.1-mini"}
        return cfg
    monkeypatch.setattr(llm, "load_config", pinned)


@pytest.fixture
def sandbox_url(tmp_path):
    """A real target sandbox on a free local port, for tests of the HTTP handover."""
    import threading
    from letmiga import sandbox
    server = sandbox.serve(0, tmp_path / "sandbox.db")
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()
