"""Mezcla transportada: cambia el tono sin cambiar la duración (mismo motor que el reproductor)."""

import sys
from pathlib import Path

import numpy as np
import soundfile as sf

TONALITY_LIMIT_HZ = 8000.0


def shift_pitch(
    audio: np.ndarray, sample_rate: int, semitones: int, speed: float = 1.0
) -> np.ndarray:
    """Audio (canales × muestras) `semitones` más arriba o abajo, alineado con el original.

    Con `speed` 0.5 dura el doble, en el mismo tono.
    """
    import python_stretch

    stretch = python_stretch.Signalsmith.Stretch()
    stretch.preset(audio.shape[0], sample_rate)
    stretch.setTransposeSemitones(semitones, TONALITY_LIMIT_HZ / sample_rate)
    stretch.setTimeFactor(speed)
    out = np.asarray(stretch.process(np.ascontiguousarray(audio, dtype=np.float32)))
    return out[:, : round(audio.shape[1] / speed)]


def mix_transposed(
    sources: list[tuple[Path, float]], fixed: list[bool], semitones: int, target: Path
) -> tuple[float, int, int]:
    """Suma las pistas, transporta las que tienen tono y escribe el MP3.

    Se transporta la suma y no cada pista: cuesta lo mismo que una sola.
    """
    infos = [sf.info(str(path)) for path, _ in sources]
    sample_rate = infos[0].samplerate
    if any(info.samplerate != sample_rate for info in infos):
        raise ValueError("The tracks have different sample rates")
    channels = max(1, min(2, max(info.channels for info in infos)))
    frames = max(info.frames for info in infos)
    pitched = np.zeros((channels, frames), dtype=np.float32)
    percussion = np.zeros((channels, frames), dtype=np.float32) if any(fixed) else None
    for (path, volume), is_fixed in zip(sources, fixed, strict=True):
        bus = percussion if is_fixed and percussion is not None else pitched
        with sf.SoundFile(str(path)) as reader:
            position = 0
            for block in reader.blocks(sample_rate * 10, dtype="float32", always_2d=True):
                part = block[:, :channels].T * volume  # mono: se copia a los dos canales
                end = min(frames, position + part.shape[1])
                bus[:, position:end] += part[:, : end - position]
                position = end
    if np.any(pitched):
        pitched = shift_pitch(pitched, sample_rate, semitones)
    if percussion is not None:
        pitched += percussion
    np.clip(pitched, -1.0, 1.0, out=pitched)
    with sf.SoundFile(
        str(target), "w", sample_rate, channels, format="MP3", subtype="MPEG_LAYER_III"
    ) as writer:
        for start in range(0, frames, sample_rate * 10):
            writer.write(pitched[:, start : start + sample_rate * 10].T)
    return frames / sample_rate, sample_rate, channels


def render_file(source: Path, target: Path, semitones: int, speed: float) -> None:
    """Una pista entera en otro tono y a otra velocidad, en WAV."""
    audio, sample_rate = sf.read(str(source), dtype="float32", always_2d=True)
    channels = np.ascontiguousarray(audio[:, :2].T)
    del audio
    shifted = shift_pitch(channels, sample_rate, semitones, speed)
    del channels
    np.clip(shifted, -1.0, 1.0, out=shifted)
    with sf.SoundFile(
        str(target), "w", sample_rate, shifted.shape[0], format="WAV", subtype="PCM_16"
    ) as writer:
        for start in range(0, shifted.shape[1], sample_rate * 10):
            writer.write(shifted[:, start : start + sample_rate * 10].T)


if __name__ == "__main__":
    render_file(Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]) / 100)
