"""OpenVINO es opcional: nunca puede impedir que se separe con PyTorch."""

import json
import sys
import types

import numpy as np
import pytest
from model_adapters.model_metadata import BS_ROFORMER_CHECKPOINT_SHA256
from model_adapters.separation import openvino_runtime as runtime


@pytest.fixture
def exported(tmp_path, monkeypatch):
    monkeypatch.setenv("MTT_OPENVINO_MODEL_DIR", str(tmp_path))
    monkeypatch.setenv("MTT_OPENVINO_DEVICE", "gpu")
    (tmp_path / "bs-roformer.json").write_text(
        json.dumps({"checkpoint": BS_ROFORMER_CHECKPOINT_SHA256})
    )
    return tmp_path


def fake_openvino(monkeypatch, infer=None, error=None):
    calls = []

    class Core:
        def compile_model(self, path, device, config):
            calls.append((path, device, config))
            if error:
                raise error
            return infer

    monkeypatch.setitem(sys.modules, "openvino", types.SimpleNamespace(Core=Core))
    return calls


def test_disabled_by_default(monkeypatch):
    monkeypatch.delenv("MTT_OPENVINO_DEVICE", raising=False)
    monkeypatch.setitem(sys.modules, "openvino", None)
    assert runtime.load_openvino_network(lambda: None) is None


def test_missing_package_or_model_uses_torch(exported, monkeypatch):
    monkeypatch.setitem(sys.modules, "openvino", None)
    assert runtime.load_openvino_network(lambda: None) is None
    fake_openvino(monkeypatch)
    (exported / "bs-roformer.json").unlink()
    assert runtime.load_openvino_network(lambda: None) is None


def test_unusable_device_uses_torch(exported, monkeypatch):
    fake_openvino(monkeypatch, error=RuntimeError("no GPU"))
    assert runtime.load_openvino_network(lambda: None) is None


def test_model_from_another_checkpoint_is_rejected(exported, monkeypatch):
    calls = fake_openvino(monkeypatch)
    (exported / "bs-roformer.json").write_text(json.dumps({"checkpoint": "otro"}))
    assert runtime.load_openvino_network(lambda: None) is None
    assert calls == []


def test_identity_masks_return_the_same_audio(exported, monkeypatch):
    torch = pytest.importorskip("torch")

    def infer(inputs):
        frames, features = inputs[0].shape[1:]
        masks = np.zeros((1, 6, frames, features), dtype=np.float32)
        masks[..., 0::2] = 1.0  # 1 + 0j
        return [masks]

    calls = fake_openvino(monkeypatch, infer)
    network = runtime.load_openvino_network(lambda: pytest.fail("no hace falta PyTorch"))
    audio = torch.rand(1, 2, 512 * 40) - 0.5
    result = network(audio)
    assert calls[0][1] == "GPU"
    assert result.shape == (1, 6, 2, 512 * 40)
    for stem in range(6):
        assert torch.allclose(result[0, stem], audio[0], atol=1e-4)
    assert network.runtime == "openvino-gpu"


@pytest.mark.parametrize("failure", ["exception", "nan"])
def test_failure_mid_song_continues_with_torch(exported, monkeypatch, failure):
    torch = pytest.importorskip("torch")

    def infer(inputs):
        if failure == "exception":
            raise RuntimeError("CL_OUT_OF_RESOURCES")
        return [np.full((1, 6, *inputs[0].shape[1:]), np.nan, dtype=np.float32)]

    fake_openvino(monkeypatch, infer)
    loads = []

    def load_torch():
        loads.append(1)
        return lambda batch: "torch"

    network = runtime.load_openvino_network(load_torch)
    audio = torch.zeros(1, 2, 512 * 40)
    assert [network(audio), network(audio)] == ["torch", "torch"]
    assert loads == [1]
    assert network.runtime == "torch"
