"""En qué segundo de la canción cae cada compás impreso, para seguir la partitura con el audio."""

from collections.abc import Sequence
from typing import Any

import numpy as np

from notation_engine.musicxml import PartSpec, _layout
from notation_engine.quantize import BeatGrid


def stored_grid(grid: BeatGrid, skip: int = 0) -> dict[str, list[Any]]:
    """La rejilla con la que se escribió una versión. `skip`: compases que no se imprimen."""
    return {
        "beats": [round(beat, 3) for beat in grid.beats],
        "starts": grid.measure_starts[skip:],
    }


def _seconds(beats: Sequence[float], position: float) -> float:
    """Segundo de una posición en negras; fuera de la rejilla sigue al tempo del extremo."""
    last = len(beats) - 1
    period = float(np.median(np.diff(beats)))
    if position < 0:
        return beats[0] + position * period
    if position >= last:
        return beats[last] + (position - last) * period
    return float(np.interp(position, range(len(beats)), beats))


def _from_grid(
    grid: dict[str, list[Any]], first: int, count: int, bar: int, offset: float
) -> list[list[list[float]]]:
    beats, starts = grid["beats"], grid["starts"]

    def start(measure: int) -> float:
        index = measure - 1
        if index < 0:
            return starts[0] + index * bar
        if index < len(starts):
            return starts[index]
        return starts[-1] + (index - len(starts) + 1) * bar

    bars = []
    for measure in range(first, first + count):
        begin, end = start(measure), start(measure + 1)
        skipped = offset if measure == 0 else 0.0
        inside = [q for q in range(bar) if q > skipped and begin + q < end]
        points = [[0.0, _seconds(beats, begin + skipped)]]
        points += [[q - skipped, _seconds(beats, begin + q)] for q in inside]
        points.append([bar - skipped, _seconds(beats, end)])
        bars.append(points)
    return bars


def _from_events(
    spec: PartSpec, first: int, count: int, bar: int, offset: float, tempo: float, exact: bool
) -> list[list[list[float]]]:
    """Versiones sin rejilla guardada: se deduce de dónde se escribió y cuándo suena cada nota."""
    heard: dict[float, list[float]] = {}
    for event in spec.events:
        if event.measure is None or event.beat is None or event.type.value not in _SOUNDING:
            continue
        place = (event.measure - first) * bar + event.beat - 1 - offset
        heard.setdefault(round(place, 3), []).append(event.time_seconds)
    period = 60.0 / tempo
    places = np.array(sorted(heard))
    times = np.array([float(np.median(heard[p])) for p in places])

    def seconds(place: float) -> float:
        if not len(places):
            return place * period
        if exact and places[0] <= place <= places[-1]:
            return float(np.interp(place, places, times))
        # Lo tocado se adelanta y se atrasa: el pulso es la recta de las notas de alrededor.
        near = np.argsort(np.abs(places - place))[:9]
        near = near[np.abs(places[near] - place) <= 2 * bar]
        if len(near) >= 4 and np.ptp(places[near]) >= 2:
            slope, base = np.polyfit(places[near] - place, times[near], 1)
            if 0.5 * period < slope < 2 * period:
                return float(base)
        closest = int(np.argmin(np.abs(places - place)))
        return float(times[closest] + (place - places[closest]) * period)

    bars = []
    begin = 0.0
    for measure in range(first, first + count):
        length = bar - offset if measure == 0 else float(bar)
        inside = [q for q in np.arange(0.0, length, 1.0)] + [length]
        bars.append([[float(q), seconds(begin + float(q))] for q in inside])
        begin += length
    # Dos ajustes vecinos pueden cruzarse unas milésimas; el tiempo nunca va hacia atrás.
    previous = -np.inf
    for points in bars:
        for point in points:
            point[1] = previous = max(point[1], previous)
    return bars


_SOUNDING = ("note", "drum_hit")


def bar_timeline(
    spec: PartSpec, grid: dict[str, list[Any]] | None = None, exact: bool = False
) -> dict[str, Any]:
    """Compases en el orden en que se imprimen, cada uno con sus puntos [negra, segundo].

    `exact`: los tiempos de las notas son ya los de la rejilla (versiones escritas por el programa).
    """
    layout = _layout(spec)
    first, count, bar = layout["first_measure"], layout["n_measures"], layout["bar"]
    length = layout["pickup_length"]
    offset = 0.0 if length is None else bar - length
    if grid and len(grid.get("beats") or []) > 1 and grid.get("starts"):
        bars = _from_grid(grid, first, count, bar, offset)
    else:
        bars = _from_events(spec, first, count, bar, offset, layout["tempo"], exact)
    return {
        "numerator": layout["numerator"],
        "denominator": layout["denominator"],
        "pickup": offset,
        "bars": [
            {
                "number": first + index,
                "points": [[round(q, 4), round(t, 4)] for q, t in points],
            }
            for index, points in enumerate(bars)
        ],
    }
