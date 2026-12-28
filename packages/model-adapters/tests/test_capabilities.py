import pytest
from model_adapters import ModelUnavailableError, capability_matrix, registry


def test_quality_separator_is_strict_by_default(monkeypatch):
    monkeypatch.setattr(registry, "bs_roformer_runtime_available", lambda: False)
    with pytest.raises(ModelUnavailableError, match="quality"):
        registry.get_separator("quality")


def test_quality_separator_fallback_is_explicit_and_truthful(monkeypatch):
    monkeypatch.setattr(registry, "bs_roformer_runtime_available", lambda: False)
    meta = registry.separator_metadata("quality", allow_fallback=True)
    separator = registry.get_separator("quality", allow_fallback=True)
    assert meta["requested_profile"] == "quality"
    assert meta["effective_profile"] == "fast"
    assert meta["model"] == separator.model_name == "hpss-fast"


def test_quality_separator_contract_has_six_stems(monkeypatch):
    pytest.importorskip("bs_roformer", reason="necesita el grupo de dependencias quality")
    monkeypatch.setattr(registry, "bs_roformer_runtime_available", lambda: True)
    meta = registry.separator_metadata("quality")
    assert meta["model"] == "bs_roformer_sw_6s"
    assert set(meta["stem_names"]) == {
        "vocals",
        "piano",
        "bass",
        "drums",
        "guitar",
        "other",
    }

    monkeypatch.setattr(registry, "bs_roformer_runtime_available", lambda: False)
    with pytest.raises(ModelUnavailableError, match="quality"):
        registry.separator_metadata("quality")


def test_capability_matrix_distinguishes_configuration_from_runtime():
    disabled = capability_matrix(quality_configured=False)
    enabled = capability_matrix(quality_configured=True)
    assert disabled["policy"]["strict_default"] is True
    assert disabled["profiles"]["fast"]["available"] is True
    assert disabled["profiles"]["quality"]["available"] is False
    assert enabled["profiles"]["quality"]["available"] is True
    assert "runtime_probe" in enabled["profiles"]["quality"]
    assert enabled["profiles"]["quality"]["transcription"] == {}


def test_authoritative_worker_probe_requires_models(monkeypatch):
    monkeypatch.setattr("model_adapters.capabilities.bs_roformer_runtime_available", lambda: False)
    matrix = capability_matrix(quality_configured=True, runtime_authoritative=True)
    assert matrix["profiles"]["quality"]["configured"] is True
    assert matrix["profiles"]["quality"]["available"] is False
