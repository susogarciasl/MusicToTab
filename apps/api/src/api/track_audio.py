"""Ficheros que se calculan a partir de una pista y se guardan junto al proyecto."""

import asyncio
import sys
from contextlib import nullcontext
from pathlib import Path

from mtt_core.models import AudioAsset

# Al cambiar un cálculo, subir su versión: lo guardado con la anterior deja de usarse.
WAVEFORM_VERSION = 1
RENDITION_VERSION = 1
# De cada pista se guardan las últimas usadas: cada una ocupa como un WAV entero, o más.
KEPT_RENDITIONS = 3

# Cada una ocupa un núcleo y varios cientos de MB; las muy largas, más de 1 GB y de una en una.
_rendering = asyncio.Semaphore(3)
_rendering_long = asyncio.Lock()
LONG_SECONDS = 600
_in_progress: dict[str, asyncio.Lock] = {}


def waveform_key(asset: AudioAsset) -> str:
    return f"projects/{asset.project_id}/waveforms/{asset.id}-{WAVEFORM_VERSION}.json"


def rendition_key(asset: AudioAsset, semitones: int, tempo_percent: int) -> str:
    """La pista en otro tono o a otra velocidad."""
    name = f"{semitones}-at-{tempo_percent}-{RENDITION_VERSION}.wav"
    return f"projects/{asset.project_id}/renditions/{asset.id}/{name}"


def kept_renditions(asset: AudioAsset) -> list[tuple[int, int]]:
    """[(semitonos, velocidad en %)], la última usada primero."""
    return [(int(tone), int(tempo)) for tone, tempo in (asset.meta or {}).get("renditions") or []]


def derived_keys(asset: AudioAsset) -> list[str]:
    """Lo que hay que borrar cuando se borra la pista."""
    renditions = [rendition_key(asset, *value) for value in kept_renditions(asset)]
    return [waveform_key(asset), *renditions]


def preparing(key: str) -> asyncio.Lock:
    """Dos peticiones del mismo fichero no lo calculan dos veces."""
    return _in_progress.setdefault(key, asyncio.Lock())


async def render_file(
    source: Path, target: Path, semitones: int, tempo_percent: int, seconds: float
) -> None:
    """Va en otro proceso: el motor no suelta el intérprete y pararía la API entera."""
    long = seconds * 100 / tempo_percent > LONG_SECONDS
    async with _rendering_long if long else nullcontext(), _rendering:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "api.audio_pitch",
            str(source),
            str(target),
            str(semitones),
            str(tempo_percent),
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, error = await process.communicate()
        except BaseException:
            process.kill()
            raise
    if process.returncode != 0:
        raise RuntimeError(error.decode(errors="replace").strip().splitlines()[-1:])
