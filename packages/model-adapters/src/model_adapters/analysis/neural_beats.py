"""Pulsos y principios de compás con beat_this (CPJKU, licencia MIT), en CPU.

Es opcional: hacen falta el grupo de dependencias `quality` y los pesos en MTT_BEAT_THIS_CHECKPOINT.
Sin ellos se usa `librosa`, que no sabe cuántos pulsos tiene el compás.
"""

import os
from importlib.metadata import version
from importlib.util import find_spec
from pathlib import Path

import numpy as np

from model_adapters.analysis.rhythm import RhythmAnalysis
from model_adapters.audio import to_mono

MODEL_NAME = "beat_this-final0"
DEFAULT_CHECKPOINT = "/opt/mtt/models/beat-this/final0.ckpt"
STEADY_BEATS = 6  # intervalos iguales seguidos que confirman un tempo nuevo
METER_PULSES = (2, 3, 4, 5, 6, 7)


def checkpoint_path() -> Path:
    return Path(os.environ.get("MTT_BEAT_THIS_CHECKPOINT", DEFAULT_CHECKPOINT))


def available() -> bool:
    return find_spec("beat_this") is not None and checkpoint_path().is_file()


def _main_period(intervals: np.ndarray) -> float:
    """El intervalo que más se repite, no el mediano: puede haber muchos dobles."""
    votes = [np.count_nonzero(np.abs(intervals - p) < 0.12 * p) for p in intervals]
    center = intervals[int(np.argmax(votes))]
    return float(np.median(intervals[np.abs(intervals - center) < 0.12 * center]))


def regular_beats(beats: np.ndarray) -> np.ndarray:
    """Rejilla sin huecos: rellena los pulsos callados y quita los repetidos.

    El detector pasa a ratos a contar el doble o la mitad; se lleva todo al pulso que más dura. Un
    tempo nuevo que no sea múltiplo del anterior y se mantenga es un cambio de verdad y se respeta.
    """
    beats = np.unique(np.asarray(beats, dtype=float))
    if len(beats) < 4:
        return beats
    intervals = np.diff(beats)
    period = _main_period(intervals)
    recent: list[float] = [period] * 4
    out = [float(beats[0])]
    for i, beat in enumerate(beats[1:]):
        local = float(np.median(recent))
        start = out[-1]
        gap = float(beat) - start
        ratio = gap / local
        times = max(1, round(ratio))
        ahead = intervals[i : i + STEADY_BEATS]
        steady = len(ahead) == STEADY_BEATS and bool(np.all(np.abs(ahead - gap) < 0.12 * gap))
        multiple = min(abs(ratio - times), abs(ratio - 0.5)) < 0.12
        if steady and not multiple:
            recent, times = [gap] * 4, 1
        elif ratio < 0.6:
            continue
        out += [start + gap * k / times for k in range(1, times)]
        out.append(float(beat))
        recent = [*recent, gap / times][-8:]
    return np.array(out)


def rhythm_from_beats(beats: np.ndarray, downbeats: np.ndarray) -> RhythmAnalysis | None:
    """Análisis con los pulsos detectados; `numerator` son los pulsos entre principios de compás."""
    grid = regular_beats(beats)
    if len(grid) < 8:
        return None
    marks = sorted({int(np.argmin(np.abs(grid - d))) for d in downbeats})
    spacing = np.bincount(np.diff(marks)) if len(marks) > 1 else np.zeros(1, dtype=int)
    pulses = int(np.argmax(spacing)) if spacing.any() else 4
    intervals = np.diff(grid)
    return RhythmAnalysis(
        tempo_bpm=round(60.0 / float(np.median(intervals)), 2),
        beats=[round(float(b), 4) for b in grid],
        downbeats=[round(float(grid[i]), 4) for i in marks],
        numerator=pulses if pulses in METER_PULSES else 4,
        denominator=4,
        beat_confidence=round(
            float(1.0 - np.clip(np.std(intervals) / np.mean(intervals), 0, 1)), 3
        ),
        model_name=MODEL_NAME,
        model_version=version("beat_this"),
    )


def analyze_beats(y: np.ndarray, sr: int) -> RhythmAnalysis | None:
    from beat_this.inference import Audio2Beats

    tracker = Audio2Beats(checkpoint_path=str(checkpoint_path()), device="cpu", dbn=False)
    beats, downbeats = tracker(np.asarray(to_mono(y), dtype=np.float32), sr)
    return rhythm_from_beats(np.asarray(beats), np.asarray(downbeats))
