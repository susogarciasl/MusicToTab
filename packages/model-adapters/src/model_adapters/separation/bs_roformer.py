"""Separador de seis fuentes con BS-RoFormer-SW para CPU o CUDA.

El checkpoint produce siempre `vocals`, `piano`, `bass`, `drums`, `guitar` y `other`.
La corrección de consistencia se asigna únicamente a `other`, de modo que los cinco stems
semánticos no se contaminan para forzar artificialmente la reconstrucción de la mezcla.
"""

from __future__ import annotations

import copy
import time
from collections.abc import Callable
from importlib.metadata import version
from typing import Any

import numpy as np

from model_adapters.audio import resample, rms
from model_adapters.base import ModelUnavailableError, StemSet
from model_adapters.model_metadata import (
    BS_ROFORMER_ADAPTER_VERSION,
    BS_ROFORMER_CHECKPOINT_SHA256,
    BS_ROFORMER_MODEL_NAME,
    BS_ROFORMER_STEMS,
    bs_roformer_asset_paths,
)
from model_adapters.runtime_device import torch_device_info
from model_adapters.separation.openvino_runtime import load_openvino_network

BS_ROFORMER_SAMPLE_RATE = 44_100
# Ventana CPU de 6,67 s: reduce el coste cuadrático de atención frente a los 13,35 s del
# checkpoint sin cambiar pesos ni número de stems. El adaptador usa 25 % de solapamiento.
BS_ROFORMER_CHUNK_SAMPLES = 294_400

def enforce_six_stem_consistency(
    mixture: np.ndarray,
    stems: dict[str, np.ndarray],
) -> tuple[dict[str, np.ndarray], float]:
    """Asigna a `other` sólo la energía no explicada y devuelve el error RMS final."""
    if set(stems) != set(BS_ROFORMER_STEMS):
        raise ValueError("The quality separator must produce exactly six stems")
    corrected = {name: np.asarray(stem, dtype=np.float32) for name, stem in stems.items()}
    correction = mixture - sum(corrected.values())
    corrected["other"] = np.asarray(corrected["other"] + correction, dtype=np.float32)
    error = mixture - sum(corrected.values())
    return corrected, float(np.sqrt(np.mean(np.square(error))))


class BSRoformerSeparator:
    model_name = BS_ROFORMER_MODEL_NAME
    profile = "quality"
    stem_names = BS_ROFORMER_STEMS
    weights_sha256 = BS_ROFORMER_CHECKPOINT_SHA256

    def __init__(self, device: str | None = None, use_openvino: bool = True):
        try:
            import torch
            import yaml
            from bs_roformer import get_model_from_config
            from bs_roformer.inference import SafeLoaderWithTuple
            from ml_collections import ConfigDict
        except ImportError as exc:
            raise ModelUnavailableError(
                "BS-RoFormer is not installed; install the 'quality' group"
            ) from exc

        checkpoint, config_path = bs_roformer_asset_paths()
        if not checkpoint.is_file() or not config_path.is_file():
            raise ModelUnavailableError(
                "Faltan los pesos fijados de BS-RoFormer-SW; ejecuta la precarga quality"
            )

        device_info = torch_device_info(device)
        if device_info["type"] == "unavailable":
            raise ModelUnavailableError(str(device_info.get("reason")))
        target_device = str(device_info["type"])

        with config_path.open(encoding="utf-8") as stream:
            config = ConfigDict(yaml.load(stream, Loader=SafeLoaderWithTuple))

        def load_torch():
            model = get_model_from_config("bs_roformer", config)
            state = torch.load(
                checkpoint,
                map_location=torch.device("cpu"),
                weights_only=True,
            )
            model.load_state_dict(state)
            return model.eval().to(target_device)

        # OpenVINO es una alternativa opcional para CPU y GPU de Intel; con CUDA no pinta nada.
        network = (
            load_openvino_network(load_torch) if use_openvino and target_device == "cpu" else None
        )

        self.model_version = (
            f"{version('bs-roformer-infer')}+ckpt.{BS_ROFORMER_CHECKPOINT_SHA256[:12]}."
            f"{BS_ROFORMER_ADAPTER_VERSION}"
        )
        self.device = target_device
        self.device_info = device_info
        self._torch = torch
        self._model = network or load_torch()
        self._config = config
        self.last_run_metadata: dict[str, Any] = {}

    def _demix(
        self,
        mixture,
        *,
        chunk_samples: int,
        overlap: float,
        progress_callback: Callable[[int, int, float], None] | None = None,
    ) -> tuple[dict[str, np.ndarray], dict[str, float | int]]:
        """Overlap-add independiente del dispositivo, con memoria residente en el acelerador."""
        torch = self._torch
        nnf = torch.nn.functional
        step = max(1, int(round(chunk_samples * (1.0 - overlap))))
        border = chunk_samples - step
        original_samples = int(mixture.shape[-1])
        padded = mixture
        if border > 0 and original_samples > 2 * border:
            padded = nnf.pad(mixture, (border, border), mode="reflect")

        total_samples = int(padded.shape[-1])
        num_chunks = max(1, (total_samples + step - 1) // step)
        # La acumulación permanece en RAM: reservar resultado+contador de una canción larga en
        # VRAM consumiría varios GiB sin acelerar la inferencia de cada ventana.
        result = torch.zeros((len(BS_ROFORMER_STEMS), *padded.shape), dtype=torch.float32)
        counter = torch.zeros_like(result)
        window = torch.ones(chunk_samples, dtype=torch.float32)
        if border > 0:
            window[:border] = torch.linspace(0.0, 1.0, border)
            window[-border:] = torch.linspace(1.0, 0.0, border)

        started = time.perf_counter()
        first_chunk_seconds = 0.0
        with torch.inference_mode():
            offset = 0
            chunk_index = 0
            while offset < total_samples:
                part = padded[:, offset : offset + chunk_samples]
                length = int(part.shape[-1])
                if length < chunk_samples:
                    missing = chunk_samples - length
                    if length > missing and length > 1:
                        part = nnf.pad(part, (0, missing), mode="reflect")
                    else:
                        part = nnf.pad(part, (0, missing), mode="constant", value=0.0)

                chunk_started = time.perf_counter()
                estimate = self._model(part.unsqueeze(0))[0]
                if chunk_index == 0:
                    first_chunk_seconds = time.perf_counter() - chunk_started

                chunk_window = window.clone()
                if offset == 0 and border > 0:
                    chunk_window[:border] = 1.0
                if offset + chunk_samples >= total_samples and border > 0:
                    chunk_window[-border:] = 1.0
                weighted = chunk_window[:length]
                estimate_cpu = estimate[..., :length].to("cpu")
                result[..., offset : offset + length] += estimate_cpu * weighted
                counter[..., offset : offset + length] += weighted
                offset += step
                chunk_index += 1
                if progress_callback is not None:
                    progress_callback(
                        chunk_index,
                        num_chunks,
                        time.perf_counter() - started,
                    )

        estimated = result / counter.clamp_min(1e-8)
        if padded.shape[-1] != original_samples:
            estimated = estimated[..., border : border + original_samples]
        arrays = estimated.cpu().numpy()
        np.nan_to_num(arrays, copy=False, nan=0.0)
        stems = {
            name: np.asarray(arrays[index], dtype=np.float32)
            for index, name in enumerate(self._config.training.instruments)
        }
        return stems, {
            "first_chunk_seconds": first_chunk_seconds,
            "inference_seconds": time.perf_counter() - started,
            "num_chunks": num_chunks,
        }

    def separate(
        self,
        audio: np.ndarray,
        sr: int,
        options: dict[str, Any] | None = None,
    ) -> StemSet:
        y = audio if audio.ndim == 2 else audio[None, :]
        if y.shape[0] == 1:
            y = np.repeat(y, 2, axis=0)
        elif y.shape[0] != 2:
            raise ValueError("BS-RoFormer requires mono or stereo audio")
        y = np.asarray(resample(y, sr, BS_ROFORMER_SAMPLE_RATE), dtype=np.float32)

        config = copy.deepcopy(self._config)
        # El checkpoint se publicó y verificó con dos ventanas solapadas (50 %).
        config.inference.chunk_size = BS_ROFORMER_CHUNK_SAMPLES
        mixture = self._torch.from_numpy(y).to(self.device)
        run_options = dict(options or {})
        overlap = float(run_options.get("overlap", 0.25))
        overlap = min(0.5, max(0.1, overlap))
        progress_callback = run_options.get("_progress_callback")
        if progress_callback is not None and not callable(progress_callback):
            raise TypeError("_progress_callback debe ser invocable")
        estimates, timing = self._demix(
            mixture,
            chunk_samples=int(config.inference.chunk_size),
            overlap=overlap,
            progress_callback=progress_callback,
        )
        stems = {
            name: np.asarray(estimates[name][..., : y.shape[-1]], dtype=np.float32)
            for name in BS_ROFORMER_STEMS
        }

        # El modelo no impone suma exacta. La energía no explicada pertenece por contrato a resto.
        stems, consistency_rms = enforce_six_stem_consistency(y, stems)
        mix_rms = rms(y)
        reconstruction_snr_db = float(
            min(160.0, 20.0 * np.log10((mix_rms + 1e-12) / (consistency_rms + 1e-12)))
        )

        energy = sum(rms(stem) ** 2 for stem in stems.values()) + 1e-12
        metrics = {
            name: {
                "rms": rms(stem),
                "energy_ratio": float(rms(stem) ** 2 / energy),
            }
            for name, stem in stems.items()
        }
        self.last_run_metadata = {
            "overlap": overlap,
            "chunk_samples": int(config.inference.chunk_size),
            **timing,
            "mixture_consistency_rms": consistency_rms,
            "reconstruction_snr_db": reconstruction_snr_db,
            "correction_target": "other",
            "device": self.device,
            "runtime": getattr(self._model, "runtime", "torch"),
        }
        return StemSet(
            stems=stems,
            sr=BS_ROFORMER_SAMPLE_RATE,
            metrics=metrics,
            model_name=self.model_name,
            model_version=self.model_version,
        )
