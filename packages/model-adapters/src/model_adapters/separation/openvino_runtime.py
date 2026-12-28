"""BS-RoFormer con OpenVINO (opcional): CPU o GPU de Intel, sin CUDA.

Solo se convierte la red, de espectro a máscaras: la STFT y su inversa siguen en PyTorch. Hace falta
el grupo de dependencias `openvino` y haber exportado el modelo:

    python -m model_adapters.separation.openvino_runtime

Se activa con MTT_OPENVINO_DEVICE (`GPU` o `CPU`). Sin ella, o si algo falla, separa PyTorch.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from model_adapters.model_metadata import (
    BS_ROFORMER_CHECKPOINT_SHA256,
    bs_roformer_asset_paths,
)

log = logging.getLogger(__name__)

N_FFT = 2048
HOP = 512


def openvino_device() -> str:
    """Dispositivo pedido; vacío si OpenVINO no está activado."""
    return os.environ.get("MTT_OPENVINO_DEVICE", "").strip().upper()


def openvino_model_path() -> Path:
    default = bs_roformer_asset_paths()[0].parent / "openvino"
    return Path(os.environ.get("MTT_OPENVINO_MODEL_DIR", str(default))) / "bs-roformer.xml"


def _spectrum(audio: Any, torch: Any) -> tuple[Any, Any]:
    """(espectro s×f×t×2, entrada de la red 1×t×(f·s·2)) de un audio estéreo."""
    window = torch.hann_window(N_FFT)
    spectrum = torch.view_as_real(
        torch.stft(audio, N_FFT, HOP, N_FFT, window=window, return_complex=True)
    )
    channels, bins, frames, _ = spectrum.shape
    return spectrum, spectrum.permute(2, 1, 0, 3).reshape(1, frames, bins * channels * 2)


def _apply_masks(masks: Any, spectrum: Any, torch: Any) -> Any:
    """Audio 1×n×s×muestras a partir de las máscaras 1×n×t×(f·s·2)."""
    channels, bins, frames, _ = spectrum.shape
    stems = masks.shape[1]
    masks = masks.reshape(stems, frames, bins, channels, 2).permute(0, 3, 2, 1, 4).contiguous()
    masked = torch.view_as_complex(spectrum.contiguous())[None] * torch.view_as_complex(masks)
    audio = torch.istft(
        masked.reshape(stems * channels, bins, frames),
        N_FFT,
        HOP,
        N_FFT,
        window=torch.hann_window(N_FFT),
    )
    return audio.reshape(1, stems, channels, -1)


def export(destination: Path | None = None) -> Path:
    """Convierte los pesos fijados a OpenVINO y anota de qué checkpoint salen."""
    import openvino as ov
    import torch

    from model_adapters.separation.bs_roformer import (
        BS_ROFORMER_CHUNK_SAMPLES,
        BSRoformerSeparator,
    )

    network: Any = BSRoformerSeparator("cpu", use_openvino=False)._model

    class Core(torch.nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.network = network

        def forward(self, x):
            x = network.band_split(x)
            batch, frames, bands, dim = x.shape
            for time_layer, freq_layer in network.layers:
                x = x.permute(0, 2, 1, 3).reshape(batch * bands, frames, dim)
                x, _ = time_layer(x, value_residual=None)
                x = x.reshape(batch, bands, frames, dim).permute(0, 2, 1, 3)
                x, _ = freq_layer(x.reshape(batch * frames, bands, dim), value_residual=None)
                x = x.reshape(batch, frames, bands, dim)
            x = network.final_norm(x)
            return torch.stack([estimator(x) for estimator in network.mask_estimators], dim=1)

    path = destination or openvino_model_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    _, example = _spectrum(torch.zeros(2, BS_ROFORMER_CHUNK_SAMPLES), torch)
    core = Core().eval()
    with torch.no_grad():
        # La primera pasada guarda las posiciones rotatorias; sin ella, dos trazas no coinciden.
        core(example)
        model = ov.convert_model(core, example_input=example, input=[tuple(example.shape)])
    ov.save_model(model, str(path), compress_to_fp16=True)
    path.with_suffix(".json").write_text(
        json.dumps({"checkpoint": BS_ROFORMER_CHECKPOINT_SHA256, "openvino": ov.__version__})
    )
    return path


class OpenVinoNetwork:
    """Sustituto de la red de PyTorch: misma llamada, y vuelve a ella si OpenVINO falla."""

    def __init__(self, device: str, load_torch: Callable[[], Any]):
        import openvino as ov

        path = openvino_model_path()
        exported = json.loads(path.with_suffix(".json").read_text())
        if exported["checkpoint"] != BS_ROFORMER_CHECKPOINT_SHA256:
            raise RuntimeError("The OpenVINO model was exported from a different checkpoint")
        config: dict[str, Any] = {"PERFORMANCE_HINT": "LATENCY"}
        if device == "CPU":
            config["INFERENCE_NUM_THREADS"] = int(os.environ.get("MTT_CPU_THREADS", "0"))
        cache = os.environ.get("MTT_OPENVINO_CACHE_DIR", "")
        if cache:  # compilar para la GPU tarda decenas de segundos
            config["CACHE_DIR"] = cache
        self._compiled = ov.Core().compile_model(str(path), device, config)
        self._load_torch = load_torch
        self._fallback: Any = None
        self.runtime = f"openvino-{device.lower()}"

    def __call__(self, batch: Any) -> Any:
        import torch

        if self._fallback is None:
            try:
                spectrum, network_input = _spectrum(batch[0], torch)
                masks = self._compiled([network_input.numpy()])[0]
                audio = _apply_masks(torch.from_numpy(masks.copy()), spectrum, torch)
                if not bool(torch.isfinite(audio).all()):
                    raise RuntimeError("OpenVINO returned non-finite audio")
                return audio
            except Exception:
                log.exception("OpenVINO ha fallado; la separación sigue con PyTorch")
                self._compiled = None
                self._fallback = self._load_torch()
                self.runtime = "torch"
        return self._fallback(batch)


def load_openvino_network(load_torch: Callable[[], Any]) -> OpenVinoNetwork | None:
    """La red en OpenVINO si está activada y se puede usar; None si hay que usar PyTorch."""
    device = openvino_device()
    if not device:
        return None
    try:
        return OpenVinoNetwork(device, load_torch)
    except Exception as exc:
        log.warning("OpenVINO (%s) no disponible, se usa PyTorch: %s", device, exc)
        return None


if __name__ == "__main__":
    print(export())
