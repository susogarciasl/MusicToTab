"""Compás de la canción: detectarlo, imponerlo a mano y escribirlo en 3/4 y 6/8."""

import io
from xml.etree import ElementTree as ET

import mido
import numpy as np
import pytest
from music_schema import EventType, Provenance
from notation_engine import (
    ArrangeOptions,
    BeatGrid,
    PartSpec,
    Sources,
    arrange,
    detect_chords,
    events_to_midi,
    events_to_musicxml,
    grid_events,
    notate_piano,
    quantize_notes,
    refine_grid,
)
from notation_engine.arranger import CHORD_STYLES, LEFT_HANDS, LEVELS, RIGHT_HANDS
from notation_engine.grid_refine import METERS

EIGHTH = 0.25
CHORDS = [(0, 4, 7), (9, 0, 4), (5, 9, 0), (7, 11, 2)]


def note(eighth: float, length: float, pitch: int) -> dict:
    return {
        "onset": eighth * EIGHTH,
        "offset": (eighth + length) * EIGHTH,
        "pitch_midi": pitch,
        "velocity": 80,
    }


def song(accents: tuple[int, ...], bars: int = 24) -> Sources:
    """Compases de seis corcheas; `accents` son las corcheas en las que ataca la melodía."""
    piano, bass, voice = [], [], []
    for bar in range(bars):
        root, *_ = chord = CHORDS[bar % 4]
        start = 6 * bar
        bass.append(note(start, 6, 36 + root))
        tones = sorted(60 + c for c in chord)
        piano += [note(start + i, 1, tones[(0, 1, 2, 1, 2, 1)[i]]) for i in range(6)]
        edges = [*accents, 6]
        voice += [
            note(start + a, b - a, tones[k % 3] + 12)
            for k, (a, b) in enumerate(zip(edges, edges[1:], strict=False))
        ]
    return Sources(piano, [], bass, voice)


WALTZ, JIG = song((0, 2, 4)), song((0, 3))


def detected(step: int, per_bar: int, first: int = 0, bars: int = 24) -> BeatGrid:
    """Lo que daría el detector con un pulso cada `step` corcheas."""
    beats = [i * step * EIGHTH for i in range(6 * bars // step + 1)]
    return BeatGrid(beats, beats[first::per_bar], 60 / (step * EIGHTH), per_bar, 4)


def bars_at(grid: BeatGrid) -> np.ndarray:
    return np.array(grid.downbeats) / (6 * EIGHTH)


def test_three_beats_per_bar_is_a_waltz():
    grid = refine_grid(detected(2, 3), WALTZ.harmony(), trust_downbeats=True)
    assert (grid.numerator, grid.denominator, grid.bar) == (3, 4, 3)
    assert np.allclose(bars_at(grid), np.round(bars_at(grid)), atol=0.02)


@pytest.mark.parametrize(("step", "per_bar"), [(3, 2), (1, 6)])
def test_six_eight_whether_the_pulse_or_the_eighth_was_tracked(step: int, per_bar: int):
    grid = refine_grid(detected(step, per_bar), JIG.harmony(), trust_downbeats=True)
    assert (grid.numerator, grid.denominator, grid.bar) == (6, 8, 3)
    assert grid.tempo_bpm == pytest.approx(60 / (2 * EIGHTH), abs=0.5)
    assert np.allclose(bars_at(grid), np.round(bars_at(grid)), atol=0.02)


def test_two_plain_beats_per_bar_stay_in_four():
    pulses = [i * 0.5 for i in range(97)]
    notes = [
        {"onset": i * 0.25, "offset": i * 0.25 + 0.2, "pitch_midi": 60 + i % 5, "velocity": 80}
        for i in range(190)
    ]
    grid = refine_grid(BeatGrid(pulses, pulses[::2], 120.0, 2, 4), notes)
    assert (grid.numerator, grid.denominator) == (4, 4)


def test_irregular_bars_stay_in_four():
    beats = [i * 0.5 for i in range(97)]
    marks = np.cumsum([0, 3, 4, 5, 2, 4, 3, 6, 5, 2, 3, 4, 6, 5])
    grid = refine_grid(BeatGrid(beats, [beats[i] for i in marks], 120.0), WALTZ.harmony())
    assert (grid.numerator, grid.denominator) == (4, 4)


@pytest.mark.parametrize("found", [(2, 3), (2, 4), (3, 2), (3, 4), (1, 6), (1, 4)])
@pytest.mark.parametrize("tempo", ["auto", "keep", "half"])
@pytest.mark.parametrize("meter", METERS)
def test_the_chosen_meter_always_wins(found: tuple[int, int], tempo: str, meter: str):
    grid = refine_grid(detected(*found), JIG.harmony(), tempo=tempo, meter=meter)
    assert f"{grid.numerator}/{grid.denominator}" == meter
    assert np.all(np.diff(grid.beats) > 0)
    assert set(np.diff(grid.measure_starts)) == {grid.bar}


def test_six_eight_can_be_forced_on_an_old_analysis_in_four():
    grid = refine_grid(detected(3, 4, first=1), JIG.harmony(), meter="6/8")
    assert np.allclose(bars_at(grid), np.round(bars_at(grid)), atol=0.02)


def test_chords_change_with_the_dotted_beat():
    grid = refine_grid(detected(3, 2), JIG.harmony(), trust_downbeats=True)
    chords = detect_chords(JIG.harmony(), grid, ("C", "major"))
    assert [c.root for c in chords[:4]] == [0, 9, 5, 7]
    assert [c.start for c in chords[:4]] == [0, 3, 6, 9]


def _bars(xml: str) -> list[ET.Element]:
    part = ET.fromstring(xml.split("\n", 2)[2]).find("part")
    assert part is not None
    return part.findall("measure")


def _voice_lengths(bar: ET.Element) -> set[int]:
    totals: dict[str, int] = {}
    for item in bar.findall("note"):
        if item.find("chord") is None:
            voice = item.findtext("voice", "")
            totals[voice] = totals.get(voice, 0) + int(item.findtext("duration", "0"))
    return set(totals.values())


def test_six_eight_is_engraved_in_two_groups_of_three():
    grid = refine_grid(detected(3, 2), JIG.harmony(), trust_downbeats=True)
    prov = Provenance(model="t", model_version="1")
    events = grid_events(grid, "t", prov) + notate_piano(JIG.piano, grid, "t", prov)
    xml = events_to_musicxml([PartSpec("piano", events)])
    first = _bars(xml)[0]
    assert (first.findtext(".//beats"), first.findtext(".//beat-type")) == ("6", "8")
    assert first.find(".//beat-unit-dot") is not None
    assert first.findtext(".//per-minute") == "80"
    beams = [b.text for n in first.findall("note") for b in n.findall("beam")]
    # La primera corchea la toca la izquierda.
    assert beams == ["begin", "end", "begin", "continue", "end"]
    assert first.find(".//time-modification") is None


@pytest.mark.parametrize(
    ("grid", "source", "signature"),
    [(detected(2, 3), WALTZ, (3, 4)), (detected(3, 2), JIG, (6, 8))],
)
def test_midi_keeps_the_signature_and_the_real_time(grid, source, signature):
    grid = refine_grid(grid, source.harmony(), trust_downbeats=True)
    prov = Provenance(model="t", model_version="1")
    for events in (
        notate_piano(source.piano, grid, "t", prov),
        quantize_notes(source.piano, grid, "t", prov),
    ):
        data = events_to_midi([("piano", events)], grid.tempo_bpm, *signature)
        midi = mido.MidiFile(file=io.BytesIO(data))
        mark = next(m for m in midi.tracks[0] if m.type == "time_signature")
        assert (mark.numerator, mark.denominator) == signature
        assert midi.length == pytest.approx(24 * 6 * EIGHTH, abs=0.3)


@pytest.mark.parametrize("left", LEFT_HANDS)
@pytest.mark.parametrize("name", ["waltz", "jig"])
def test_every_arrangement_fills_its_bars_and_the_hand(left: str, name: str):
    source, raw = (WALTZ, detected(2, 3)) if name == "waltz" else (JIG, detected(3, 2))
    grid = refine_grid(raw, source.harmony(), trust_downbeats=True)
    for right in RIGHT_HANDS:
        for level in LEVELS:
            for chords in CHORD_STYLES if level == "medium" else ("standard",):
                melody = "none" if right in ("chords", "original") else "voice"
                options = ArrangeOptions(left, right, chords, melody, level)
                result = arrange(source, options, grid, "t", ("C", "major"))
                xml = events_to_musicxml(
                    [PartSpec("piano", result.events, extra={"chords": result.chords})]
                )
                assert all(_voice_lengths(b) <= {72} for b in _bars(xml)), options
                assert all(c["measure"] >= 1 and c["beat"] < 4 for c in result.chords)
                if level == "original":
                    continue
                for staff in (1, 2):
                    if staff == 2 and left == "arpeggio" and level == "hard":
                        continue
                    attacks: dict[float, list[int]] = {}
                    for e in result.events:
                        if e.type == EventType.NOTE and e.notation.staff == staff:
                            attacks.setdefault(e.time_seconds, []).append(e.pitch_midi)
                    assert all(max(p) - min(p) <= 12 for p in attacks.values()), options


def test_waltz_accompaniment_is_bass_then_two_chords():
    grid = refine_grid(detected(2, 3), WALTZ.harmony(), trust_downbeats=True)
    options = ArrangeOptions("octaves_chords", "melody", "standard", "voice", "easy")
    result = arrange(WALTZ, options, grid, "t", ("C", "major"))
    first = [
        (e.beat, e.pitch_midi)
        for e in result.events
        if e.type == EventType.NOTE and e.measure == 2 and e.notation.staff == 2
    ]
    beats = sorted({b for b, _ in first})
    assert beats == [1.0, 2.0, 3.0]
    assert len([p for b, p in first if b == 1.0]) == 1
