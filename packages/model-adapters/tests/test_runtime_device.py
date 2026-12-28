import pytest
from model_adapters.runtime_device import (
    configured_compute_backend,
    onnx_execution_providers,
    torch_device_info,
)


def test_cpu_is_the_explicit_local_default(monkeypatch):
    pytest.importorskip("torch", reason="necesita el grupo de dependencias quality")
    monkeypatch.delenv("MTT_COMPUTE_BACKEND", raising=False)
    assert configured_compute_backend() == "cpu"
    assert torch_device_info()["type"] == "cpu"


def test_onnx_cuda_requires_gpu_provider():
    with pytest.raises(RuntimeError, match="CUDAExecutionProvider"):
        onnx_execution_providers(["CPUExecutionProvider"], requested="cuda")


def test_onnx_auto_uses_cuda_when_available():
    providers, device = onnx_execution_providers(
        ["CUDAExecutionProvider", "CPUExecutionProvider"],
        requested="auto",
    )
    assert providers[0] == "CUDAExecutionProvider"
    assert device == "cuda"
