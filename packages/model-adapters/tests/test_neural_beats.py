"""Limpieza de los pulsos de beat_this, sin cargar el modelo."""

import numpy as np
import pytest
from model_adapters.analysis import neural_beats


@pytest.fixture(autouse=True)
def _version(monkeypatch):
    monkeypatch.setattr(neural_beats, "version", lambda _: "test")


def test_silent_beats_are_filled_and_repeated_ones_dropped():
    beats = np.arange(40) * 0.5
    heard = np.sort(np.append(np.delete(beats, [9, 10, 25]), 7.08))
    assert np.allclose(neural_beats.regular_beats(heard), beats)


def test_tempo_changes_are_followed():
    slow = 20 + np.arange(1, 30) * 0.8
    beats = np.concatenate([np.arange(41) * 0.5, slow])
    assert len(neural_beats.regular_beats(beats)) == len(beats)


def test_a_detector_that_jumps_between_pulse_levels_is_evened_out():
    eighths = np.arange(120) * 0.35
    # Tramos en los que solo oye una corchea de cada dos, a ratos sueltos y a ratos seguidos.
    missing = [25, 28, 30, 33, 36, 39, 42, *range(71, 100, 2)]
    assert np.allclose(neural_beats.regular_beats(np.delete(eighths, missing)), eighths)


@pytest.mark.parametrize("pulses", [2, 3, 4, 5, 6, 7])
def test_pulses_per_bar_come_from_the_downbeats(pulses: int):
    beats = np.arange(84) * 0.5
    marks = np.delete(beats[1::pulses], 4)  # un principio de compás sin detectar
    rhythm = neural_beats.rhythm_from_beats(beats, marks)
    assert rhythm is not None
    assert (rhythm.numerator, rhythm.denominator) == (pulses, 4)
    assert rhythm.tempo_bpm == 120.0


def test_almost_no_beats_means_no_analysis():
    assert neural_beats.rhythm_from_beats(np.arange(5) * 0.5, np.array([0.0])) is None


def test_without_weights_it_is_not_available(monkeypatch, tmp_path):
    monkeypatch.setenv("MTT_BEAT_THIS_CHECKPOINT", str(tmp_path / "no.ckpt"))
    assert not neural_beats.available()
