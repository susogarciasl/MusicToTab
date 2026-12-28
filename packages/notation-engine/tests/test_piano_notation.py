"""Reglas de escritura del piano: lo que distingue una partitura de un volcado del MIDI."""

from xml.etree import ElementTree as ET

from music_schema import Provenance
from notation_engine import BeatGrid, PartSpec, events_to_musicxml, grid_events, notate_piano

PROV = Provenance(model="test", model_version="0")


def _grid(beats: int = 17) -> BeatGrid:
    times = [i * 0.5 for i in range(beats)]
    return BeatGrid(times, times[::4], 120.0)


def _note(beat: float, length: float, pitch: int, jitter: float = 0.0) -> dict:
    onset = max(0.0, beat * 0.5 + jitter)
    return {"onset": onset, "offset": onset + length * 0.5, "pitch_midi": pitch, "velocity": 80}


def _xml(events) -> ET.Element:
    xml = events_to_musicxml([PartSpec("piano", grid_events(_grid(), "p", PROV) + events)])
    return ET.fromstring(xml[xml.index("<score") :])


def test_detached_playing_is_written_as_plain_quarters():
    events = notate_piano([_note(i, 0.55, 72 + i % 3) for i in range(8)], _grid(), "p", PROV)
    assert {e.notation.duration_beats for e in events} == {1.0}
    right = [n for n in _xml(events).iter("note") if n.findtext("staff") == "1"]
    assert all(n.find("rest") is None for n in right)


def test_uneven_eighths_do_not_become_mixed_triplets():
    jitter = [0.0, 0.03, -0.02, 0.035, 0.01, 0.03, -0.015, 0.03]
    notes = [_note(i / 2, 0.45, 72 + i, jitter[i]) for i in range(8)]
    events = notate_piano(notes, _grid(), "p", PROV)
    assert all(e.notation.tuplet is None for e in events)
    assert [e.beat for e in events] == [1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 4.5]


def test_real_triplets_are_kept_with_one_bracket_per_beat():
    notes = [_note(i / 3, 0.33, 72 + i % 5) for i in range(12)]
    events = notate_piano(notes, _grid(), "p", PROV)
    assert sum(e.notation.tuplet == "3" for e in events) >= 8
    root = _xml(events)
    assert len(root.findall(".//tuplet[@type='start']")) == 4
    assert len(root.findall(".//tuplet[@type='stop']")) == 4


def test_hands_follow_the_music_not_middle_c():
    # La izquierda sube por encima del do central mientras la derecha toca más arriba.
    notes = []
    for i, low in enumerate((48, 55, 60, 64, 60, 55, 48, 55)):
        notes += [_note(i / 2, 0.5, low), _note(i / 2, 0.5, 79 + i % 3)]
    events = notate_piano(notes, _grid(), "p", PROV)
    assert {e.notation.staff for e in events if e.pitch_midi <= 64} == {2}
    assert {e.notation.staff for e in events if e.pitch_midi >= 79} == {1}


def test_sustained_melody_over_moving_notes_uses_two_voices():
    notes = [_note(0, 4, 84), _note(4, 4, 83)]
    notes += [_note(i, 1, 76 + i % 2) for i in range(1, 4)]
    events = notate_piano(notes, _grid(), "p", PROV)
    melody = next(e for e in events if e.pitch_midi == 84)
    assert melody.notation.duration_beats == 4.0
    assert melody.notation.voice == 1
    assert {e.notation.voice for e in events if e.pitch_midi < 80} == {2}


def test_eighths_are_beamed_and_measures_stay_exact():
    notes = [_note(i / 2, 0.5, 72 + i % 4) for i in range(16)]
    root = _xml(notate_piano(notes, _grid(), "p", PROV))
    beams = [b.text for b in root.findall(".//beam[@number='1']")]
    assert beams == ["begin", "continue", "continue", "end"] * 4


def test_empty_input():
    assert notate_piano([], _grid(), "p", PROV) == []
