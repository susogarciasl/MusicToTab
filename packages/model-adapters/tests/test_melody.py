"""Melodía cantada desde la pista de voz."""

import numpy as np
from model_adapters.analysis.melody import WORK_SR, extract_melody


def _sing(notes: list[tuple[int, float]], sr: int = WORK_SR) -> np.ndarray:
    """Voz sintética: armónicos, vibrato y una entrada deslizada en cada nota (0 = silencio)."""
    parts = []
    for pitch, seconds in notes:
        t = np.arange(int(seconds * sr)) / sr
        if not pitch:
            parts.append(np.zeros(len(t)))
            continue
        bend = -1.0 * np.exp(-t / 0.03) + 0.3 * np.sin(2 * np.pi * 5.5 * t) * (t > 0.2)
        f = 440 * 2 ** ((pitch + bend - 69) / 12)
        phase = 2 * np.pi * np.cumsum(f) / sr
        tone = sum(np.sin(k * phase) / k for k in range(1, 6))
        parts.append(0.2 * tone * np.minimum(1, np.minimum(t, t[::-1]) / 0.03))
    return np.concatenate(parts).astype(np.float32)


def test_sung_notes_come_out_once_each_despite_vibrato_and_slides():
    tune = [(64, 0.5), (67, 0.5), (0, 0.4), (69, 0.8), (67, 0.4), (60, 0.8)]
    notes = extract_melody(_sing(tune), WORK_SR, ("C", "major"))
    assert [n["pitch_midi"] for n in notes] == [64, 67, 69, 67, 60]
    assert abs(notes[2]["onset"] - 1.4) < 0.08
    assert abs(notes[2]["offset"] - 2.2) < 0.08


def test_same_note_on_two_syllables_is_two_notes():
    notes = extract_melody(_sing([(64, 0.5), (64, 0.5)]), WORK_SR)
    assert [n["pitch_midi"] for n in notes] == [64, 64]


def test_silence_has_no_melody():
    assert extract_melody(np.zeros(WORK_SR, dtype=np.float32), WORK_SR) == []


def test_other_sample_rates_and_stereo():
    voice = _sing([(60, 0.6), (64, 0.6)], 44100)
    notes = extract_melody(np.stack([voice, voice]), 44100)
    assert [n["pitch_midi"] for n in notes] == [60, 64]
