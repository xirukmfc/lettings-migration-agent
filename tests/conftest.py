"""Tests are fast and offline: no LLM call ever leaves the machine (CLAUDE.md rule 18),
and no test writes a trace into the repo's traces/ (rule 25)."""

import pytest

from letmiga import llm


def _no_network(url, headers, body):
    raise RuntimeError("network is off in tests: pass a fake transport to LLMClient")


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path_factory):
    monkeypatch.setattr(llm, "http_transport", _no_network)
    monkeypatch.setattr(llm, "TRACE_DIR", tmp_path_factory.mktemp("traces"))
