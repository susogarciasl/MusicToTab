import numpy as np
import pytest
from music_schema import EventType, MusicalEvent, Provenance
from notation_engine import (
    BeatGrid,
    PartSpec,
    bar_timeline,
    events_to_musicxml,
    grid_events,
    quantize_notes,
    stored_grid,
)

PROV = Provenance(model="test", model_version="1")


def _song(numerator: int = 4, skip_beats: int = 0, drift: float = 0.004):
    """Canción que se acelera poco a poco; los toques se adelantan y atrasan hasta 25 ms."""
    beats = np.cumsum([0.4] + [0.6 - drift * i for i in range(47)]).tolist()
    grid = BeatGrid(beats, beats[::numerator], 100.0, numerator, 4)
    jitter = np.random.default_rng(1).uniform(-0.025, 0.025, len(beats))
    notes = [
        {"onset": b + j, "offset": b + 0.4, "pitch_midi": 60}
        for b, j in list(zip(beats, jitter, strict=True))[skip_beats:]
    ]
    return grid, grid_events(grid, "t", PROV) + quantize_notes(notes, grid, "t", PROV)


def _starts(timeline) -> list[float]:
    return [bar["points"][0][1] for bar in timeline["bars"]]


@pytest.mark.parametrize("numerator", [3, 4])
def test_stored_grid_gives_each_printed_bar_its_second(numerator):
    grid, events = _song(numerator)
    spec = PartSpec("electric_bass", events)
    timeline = bar_timeline(spec, stored_grid(grid))
    assert len(timeline["bars"]) == events_to_musicxml([spec]).count("<measure ")
    first = timeline["bars"][0]["number"]
    expected = [
        grid.position_to_seconds(grid.measure_starts[m - 1])
        for m in range(first, first + 5)
    ]
    assert _starts(timeline)[:5] == pytest.approx(expected, abs=0.002)
    assert all(bar["points"][-1][0] == numerator for bar in timeline["bars"])


def test_older_versions_take_it_from_their_notes():
    grid, events = _song()
    spec = PartSpec("electric_bass", events)
    exact = _starts(bar_timeline(spec, stored_grid(grid)))
    guessed = bar_timeline(spec)
    # Menos de lo que se nota al tocar, y sin copiar el temblor de cada nota.
    assert np.abs(np.array(exact[1:]) - np.array(_starts(guessed)[1:])).max() < 0.025
    times = [t for bar in guessed["bars"] for _, t in bar["points"]]
    assert times == sorted(times)


def test_pickup_bar_only_lasts_what_is_printed():
    events = [
        MusicalEvent(
            id=f"n{i}",
            track_id="t",
            type=EventType.NOTE,
            time_seconds=1.5 + i * 0.5,
            duration_seconds=0.4,
            measure=(i + 3) // 4,
            beat=(i + 3) % 4 + 1,
            pitch_midi=60,
        )
        for i in range(9)
    ]
    grid = BeatGrid([i * 0.5 for i in range(20)], [2.0, 4.0, 6.0, 8.0], 120.0)
    grid_dict = {"beats": grid.beats, "starts": [4, 8, 12]}
    for timeline in (
        bar_timeline(PartSpec("electric_bass", events), grid_dict),
        bar_timeline(PartSpec("electric_bass", events), exact=True),
    ):
        assert timeline["pickup"] == 3
        assert [b["number"] for b in timeline["bars"]] == [0, 1, 2]
        assert timeline["bars"][0]["points"] == [[0, 1.5], [1, 2.0]]
        assert timeline["bars"][1]["points"][0] == [0, 2.0]
