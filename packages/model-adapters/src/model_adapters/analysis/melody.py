"""Melodía cantada a partir de la pista de voz separada.

pYIN da la altura en cada instante y un Viterbi la convierte en notas: prefiere la nota estable a
los portamentos, el vibrato y los saltos de octava del seguidor. Con la voz ya separada, recupera la
melodía completa donde un transcriptor general sólo da fragmentos.
"""

from typing import Any

import librosa
import numpy as np

from model_adapters.audio import resample, to_mono

MODEL_NAME = "pyin-melody"
MODEL_VERSION = "1"

WORK_SR = 16000
HOP = 256
FRAME = 1024
LOW, HIGH = 40, 84  # mi2 a do6
CHANGE_COST = 5.0
OFF_KEY_COST = 0.12
SILENCE_COST = 1.1
MIN_NOTE_SECONDS = 0.09
MAJOR_SCALE = (0, 2, 4, 5, 7, 9, 11)
NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


def _pitch_path(midi: np.ndarray, voiced: np.ndarray, key: tuple[str, str] | None) -> np.ndarray:
    """Nota de cada trama (0 = silencio) minimizando distancia a la altura y cambios de nota."""
    pitches = np.arange(LOW, HIGH + 1)
    outside = np.zeros(len(pitches))
    if key is not None and key[0] in NAMES:
        tonic = NAMES.index(key[0]) + (3 if key[1] == "minor" else 0)
        scale = {(tonic + s) % 12 for s in MAJOR_SCALE}
        outside = np.array([OFF_KEY_COST * (p % 12 not in scale) for p in pitches])
    frames = len(midi)
    cost = np.zeros((frames, len(pitches) + 1))
    distance = np.abs(np.where(voiced, midi, 0.0)[:, None] - pitches[None, :])
    cost[:, :-1] = np.where(voiced[:, None], np.minimum(3.0, 2.0 * distance**2), 1.5) + outside
    cost[:, -1] = np.where(voiced, SILENCE_COST, 0.0)
    total = cost[0].copy()
    back = np.zeros((frames, cost.shape[1]), dtype=np.int16)
    own = np.arange(cost.shape[1])
    for i in range(1, frames):
        best = int(np.argmin(total))
        jump = total[best] + CHANGE_COST
        back[i] = np.where(total <= jump, own, best)
        total = np.minimum(total, jump) + cost[i]
    state = int(np.argmin(total))
    path = np.zeros(frames, dtype=int)
    for i in range(frames - 1, -1, -1):
        path[i] = 0 if state == len(pitches) else int(pitches[state])
        state = int(back[i, state])
    return path


def extract_melody(
    audio: np.ndarray, sr: int, key: tuple[str, str] | None = None
) -> list[dict[str, Any]]:
    """Notas de la voz principal: `onset`, `offset`, `pitch_midi`, `velocity`."""
    y = np.asarray(to_mono(audio), dtype=np.float32)
    if sr != WORK_SR:
        y = resample(y, sr, WORK_SR)
    if y.size < FRAME * 4 or not np.any(np.abs(y) > 1e-3):
        return []
    f0, voiced_flag, _ = librosa.pyin(
        y, fmin=80.0, fmax=1000.0, sr=WORK_SR, frame_length=FRAME, hop_length=HOP, resolution=0.25
    )
    rms = np.resize(librosa.feature.rms(y=y, frame_length=FRAME, hop_length=HOP)[0], len(f0))
    loud = float(np.percentile(rms, 95)) + 1e-9
    voiced = np.asarray(voiced_flag, dtype=bool) & np.isfinite(f0) & (rms > 0.03 * loud)
    midi = np.where(voiced, librosa.hz_to_midi(np.where(voiced, f0, 440.0)), 0.0)
    path = _pitch_path(midi, voiced, key)

    seconds = HOP / WORK_SR
    onset_env = np.resize(librosa.onset.onset_strength(y=y, sr=WORK_SR, hop_length=HOP), len(f0))
    attacks = librosa.onset.onset_detect(
        onset_envelope=onset_env, sr=WORK_SR, hop_length=HOP, units="frames", delta=0.12,
        wait=int(0.12 / seconds),
    )  # fmt: skip
    # Misma nota, otra sílaba: hay ataque y la energía cae justo antes.
    syllables = {
        int(a)
        for a in attacks
        if rms[max(0, a - 6) : a + 1].min() < 0.7 * rms[a : a + 8].max(initial=1e-9)
    }
    notes: list[dict[str, Any]] = []
    start = 0
    for i in range(1, len(path) + 1):
        split = i in syllables and i - start >= int(0.12 / seconds)
        if i < len(path) and path[i] == path[start] and not split:
            continue
        length = (i - start) * seconds
        if path[start] and length >= MIN_NOTE_SECONDS:
            level = float(rms[start:i].max()) / loud
            notes.append(
                {
                    "onset": round(start * seconds, 3),
                    "offset": round(i * seconds, 3),
                    "pitch_midi": int(path[start]),
                    "velocity": int(np.clip(55 + 45 * level, 40, 110)),
                }
            )
        start = i
    return _drop_octave_errors(notes)


def _drop_octave_errors(notes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fuera los coros y ruidos sueltos a más de una séptima de la línea de su entorno."""
    out = []
    for i, note in enumerate(notes):
        around = [
            n["pitch_midi"]
            for n in notes[max(0, i - 8) : i + 9]
            for _ in range(max(1, int((n["offset"] - n["onset"]) / 0.1)))
        ]
        if abs(note["pitch_midi"] - float(np.median(around))) <= 11:
            out.append(note)
    return out
