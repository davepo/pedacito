"""R-505 (v0.8.6): regression coverage for two dogfood Medium bugs.

M6: container-to-host aliases (``host.docker.internal`` and Podman's
    ``host.containers.internal``) reach a model server on the *same* machine as
    the agent, so they must classify as local self-hosted endpoints -- never as
    hosted APIs, which dropped local-only protections and local tuning.
M7: a sub-cent ``--max-cost`` cap must render its real value in the budget-stop
    message (``max_cost=$0.0005``), never rounded to ``$0.00``.

Hermetic: Config objects and a direct budget check, no network.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import config as config_mod
from pedacito import llm as llm_mod
from pedacito import servers
from pedacito.config import Config
from pedacito.llm.client import _format_usd

CONTAINER_HOST_URLS = (
    "http://host.docker.internal:11434/v1",
    "http://host.containers.internal:11434/v1",
    "http://HOST.DOCKER.INTERNAL:11434/v1",
    "http://Host.Containers.Internal:1234/v1",
)


@pytest.mark.parametrize("url", CONTAINER_HOST_URLS)
def test_container_host_aliases_are_local(url):
    assert config_mod._endpoint_is_local(url) is True
    assert servers.is_local_url(url) is True
    cfg = Config(base_url=url, provider="ollama", model="qwen3-8b")
    assert config_mod.is_hosted(cfg) is False


def test_container_host_alias_without_port_is_local():
    assert config_mod._endpoint_is_local("http://host.docker.internal") is True
    assert config_mod._endpoint_is_local(
        "http://host.containers.internal:8080") is True


def test_public_host_stays_hosted():
    # The alias fix must not turn arbitrary remote names into local servers.
    assert config_mod._endpoint_is_local(
        "https://api.openai.com/v1") is False
    cfg = Config(base_url="https://api.openai.com/v1", model="gpt-6")
    assert config_mod.is_hosted(cfg) is True


def _client(max_cost: float) -> "llm_mod.LLMClient":
    cfg = Config()
    cfg.base_url = "https://api.openai.com/v1"
    cfg.model = "gpt-6"
    cfg.sources = {}
    cfg.max_cost = max_cost
    return llm_mod.LLMClient(cfg)


def test_sub_cent_budget_stop_shows_real_max_cost():
    client = _client(0.0005)
    client.stats["cost"] = 0.0006
    with pytest.raises(llm_mod.BudgetExceeded) as excinfo:
        client._check_budget()
    message = str(excinfo.value)
    assert "max_cost=$0.0005" in message
    assert "$0.0006" in message
    assert "max_cost=$0.00." not in message


@pytest.mark.parametrize("amount,expected", [
    (0.0005, "$0.0005"),
    (0.0006, "$0.0006"),
    (0.005, "$0.0050"),
    (0.015, "$0.015"),
    (0.05, "$0.05"),
    (1.5, "$1.50"),
    (1.2345, "$1.2345"),
    (0.0, "$0.0000"),
])
def test_format_usd_keeps_sub_cent_precision(amount, expected):
    assert _format_usd(amount) == expected
