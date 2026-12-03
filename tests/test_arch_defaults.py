from __future__ import annotations

import pytest

from pedacito import arch_defaults


@pytest.mark.parametrize("model_id", [
    "inkling",
    "inkling-small",
    "inkling-2-mini",
    "inkling-2-small",
])
def test_inkling_model_ids_match_family(model_id):
    entry = arch_defaults.match_arch(model_id)
    assert entry is not None
    assert entry["family"] == "inkling"


@pytest.mark.parametrize("architecture", ["inkling", "inklingmoe", "inkling2"])
def test_inkling_gguf_architecture_slugs_match_family(architecture):
    entry = arch_defaults.match_arch(
        "custom-finetune", {"architecture": architecture})
    assert entry is not None
    assert entry["family"] == "inkling"


def test_inkling_architecture_defaults():
    entry = arch_defaults.match_arch("inkling-small")
    assert (entry["temperature"], entry["temperature_answer"]) == (0.35, 0.3)
    assert (entry["thinking_temperature"],
            entry["thinking_temperature_answer"]) == (0.65, 0.6)
    assert entry["sampler"] == {"top_p": 0.95}
    assert entry["context_tokens"] == 32768
    assert entry["specialties"] == ("general", "coding")
