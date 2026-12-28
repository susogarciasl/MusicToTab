"""Rejilla de pulsos y cuantización adaptativa (§5.1, §6.5).

Los eventos conservan su tiempo absoluto (`time_seconds`); la cuantización rellena
`measure`, `beat` y `notation` (duración escrita). Para cada evento se elige la subdivisión
—binaria (semicorcheas) o ternaria (tresillos de corchea)— que minimiza el error.
"""

import bisect
import math
import uuid
from dataclasses import dataclass
from typing import Any

import numpy as np
from music_schema import (
    Confidence,
    EventType,
    MusicalEvent,
    NotationInfo,
    Provenance,
    WrittenDuration,
)

WRITTEN_VALUES: list[tuple[WrittenDuration, int, float]] = [
    (WrittenDuration.WHOLE, 0, 4.0),
    (WrittenDuration.HALF, 1, 3.0),
    (WrittenDuration.HALF, 0, 2.0),
    (WrittenDuration.QUARTER, 1, 1.5),
    (WrittenDuration.QUARTER, 0, 1.0),
    (WrittenDuration.EIGHTH, 1, 0.75),
    (WrittenDuration.EIGHTH, 0, 0.5),
    (WrittenDuration.SIXTEENTH, 1, 0.375),
    (WrittenDuration.SIXTEENTH, 0, 0.25),
    (WrittenDuration.THIRTY_SECOND, 0, 0.125),
]

STEP_TO_WRITTEN: dict[float, tuple[WrittenDuration, str | None]] = {
    2.0: (WrittenDuration.HALF, None),
    1.0: (WrittenDuration.QUARTER, None),
    0.5: (WrittenDuration.EIGHTH, None),
    0.25: (WrittenDuration.SIXTEENTH, None),
    1 / 3: (WrittenDuration.EIGHTH, "3"),
}


def written_duration(beats: float) -> tuple[WrittenDuration, int]:
    """Valor escrito (y puntillos) más cercano a una duración en pulsos de negra."""
    beats = max(beats, 0.125)
    best = min(WRITTEN_VALUES, key=lambda item: abs(np.log2(item[2]) - np.log2(beats)))
    return best[0], best[1]


def bar_beats(numerator: int, denominator: int) -> int:
    """Negras que caben en un compás: las posiciones se cuentan siempre en negras."""
    return max(1, round(numerator * 4 / denominator))


def is_compound(numerator: int, denominator: int) -> bool:
    """6/8 y familia: el pulso es la negra con puntillo y se divide en tres corcheas."""
    return denominator == 8 and numerator % 3 == 0


@dataclass
class BeatGrid:
    beats: list[float]
    downbeats: list[float]
    tempo_bpm: float
    numerator: int = 4
    denominator: int = 4

    def __post_init__(self) -> None:
        self.bar = bar_beats(self.numerator, self.denominator)
        self.compound = is_compound(self.numerator, self.denominator)
        self.beats = sorted(float(b) for b in self.beats)
        if len(self.beats) < 2:
            # Rejilla sintética a partir del tempo cuando el tracking no ha dado pulsos.
            period = 60.0 / (self.tempo_bpm if self.tempo_bpm > 0 else 120.0)
            start = self.beats[0] if self.beats else 0.0
            self.beats = [start + i * period for i in range(64)]
            self.downbeats = self.downbeats or [start]
        self.beat_period = float(np.median(np.diff(self.beats)))
        # Los trackers de pulso pueden omitir una introducción poco rítmica (por ejemplo,
        # un piano solo) y devolver su primer beat varios segundos después del inicio. Sin
        # extender la rejilla, esas notas se convierten en una anacrusa de muchos compases y
        # `locate()` produce pulsos negativos. Extrapolamos el tempo y la fase de compás hacia
        # el segundo cero; el tiempo absoluto original de cada nota se conserva.
        downbeats = sorted(float(d) for d in self.downbeats)
        if downbeats:
            measure_period = self.beat_period * self.bar
            missing_measures = math.ceil(max(0.0, downbeats[0]) / measure_period)
            if missing_measures:
                first = downbeats[0]
                downbeats = [
                    first - index * measure_period
                    for index in range(missing_measures, 0, -1)
                ] + downbeats
            target_start = min(0.0, downbeats[0])
        else:
            target_start = 0.0

        missing_beats = math.ceil(max(0.0, self.beats[0] - target_start) / self.beat_period)
        if missing_beats:
            first = self.beats[0]
            self.beats = [
                first - index * self.beat_period for index in range(missing_beats, 0, -1)
            ] + self.beats
        self.downbeats = downbeats
        self.measure_starts = sorted({self._nearest_beat_index(d) for d in self.downbeats}) or [0]

    def _nearest_beat_index(self, t: float) -> int:
        i = bisect.bisect_left(self.beats, t)
        candidates = [j for j in (i - 1, i) if 0 <= j < len(self.beats)]
        return min(candidates, key=lambda j: abs(self.beats[j] - t))

    def beat_position(self, t: float) -> float:
        """Posición continua en pulsos (índice de pulso + fracción)."""
        if t < self.beats[0]:
            return (t - self.beats[0]) / self.beat_period
        if t >= self.beats[-1]:
            return (len(self.beats) - 1) + (t - self.beats[-1]) / self.beat_period
        i = bisect.bisect_right(self.beats, t) - 1
        span = self.beats[i + 1] - self.beats[i]
        return i + (t - self.beats[i]) / span

    def quantize(
        self, position: float, subdivisions: tuple[int, ...] = (4, 3)
    ) -> tuple[float, float]:
        """Devuelve (posición cuantizada, paso usado en pulsos)."""
        if self.compound:  # sus tríos de corcheas ya caen en mitades de negra
            subdivisions = tuple(s for s in subdivisions if s % 3) or (4,)
        best_pos, best_step, best_err = position, 1.0 / subdivisions[0], float("inf")
        for s in subdivisions:
            candidate = round(position * s) / s
            err = abs(candidate - position)
            if err < best_err - 1e-9:
                best_pos, best_step, best_err = candidate, 1.0 / s, err
        return best_pos, best_step

    def locate(self, position: float) -> tuple[int, float]:
        """(compás 1-based, pulso dentro del compás 1-based). Compás 0 = anacrusa."""
        starts = self.measure_starts
        if position < starts[0]:
            return 0, position - (starts[0] - self.bar) + 1
        k = bisect.bisect_right(starts, position) - 1
        offset = position - starts[k]
        measure = k + 1
        if k == len(starts) - 1 and offset >= self.bar:
            extra = int(offset // self.bar)
            measure += extra
            offset -= extra * self.bar
        return measure, offset + 1

    def pulse_grid(self) -> "BeatGrid":
        """La misma canción contada en negras con puntillo, dos por compás de 6/8."""
        first = self.measure_starts[0]
        count = int((len(self.beats) - 1 - first) / 1.5) + 1
        pulses = [self.position_to_seconds(first + 1.5 * k) for k in range(count)]
        return BeatGrid(pulses, pulses[::2], self.tempo_bpm / 1.5, 2, 4)

    def seconds_to_beats(self, seconds: float) -> float:
        return seconds / self.beat_period

    def beats_to_seconds(self, beats: float) -> float:
        return beats * self.beat_period

    def position_to_seconds(self, position: float) -> float:
        """Inversa de `beat_position`, interpolando la rejilla de tempo local."""
        if position < 0:
            return self.beats[0] + position * self.beat_period
        index = int(position)
        fraction = position - index
        if index >= len(self.beats) - 1:
            return self.beats[-1] + (position - (len(self.beats) - 1)) * self.beat_period
        return self.beats[index] + fraction * (self.beats[index + 1] - self.beats[index])

    def to_dict(self) -> dict[str, Any]:
        return {
            "beats": self.beats,
            "downbeats": self.downbeats,
            "tempo_bpm": self.tempo_bpm,
            "numerator": self.numerator,
            "denominator": self.denominator,
        }


def _event_id() -> str:
    return f"evt_{uuid.uuid4().hex[:16]}"


def grid_events(grid: BeatGrid, track_id: str, provenance: Provenance) -> list[MusicalEvent]:
    first = grid.beats[0] if grid.beats else 0.0
    return [
        MusicalEvent(
            id=_event_id(),
            track_id=track_id,
            type=EventType.TEMPO,
            time_seconds=max(0.0, first),
            bpm=grid.tempo_bpm,
            measure=1,
            beat=1.0,
            provenance=provenance,
        ),
        MusicalEvent(
            id=_event_id(),
            track_id=track_id,
            type=EventType.TIME_SIGNATURE,
            time_seconds=max(0.0, first),
            numerator=grid.numerator,
            denominator=grid.denominator,
            measure=1,
            beat=1.0,
            provenance=provenance,
        ),
    ]


def adaptive_subdivisions(
    grid: "BeatGrid",
    positions: list[float],
    index: int,
    base: tuple[int, ...],
    adaptive: bool = True,
) -> tuple[int, ...]:
    """Tolerancia adaptativa (§6.5): a tempos altos o en pasajes poco densos se evita la rejilla
    de semicorcheas, que a esos tempos convierte el jitter de onset en síncopas espurias."""
    if not adaptive or base in ((4,), (3,)):
        return base
    # A tempos altos la rejilla de semicorcheas convierte el jitter de onset en síncopas
    # espurias; se sustituye la subdivisión 4 por corcheas (2). Umbral conservador.
    if grid.tempo_bpm >= 150:
        reduced = tuple(s for s in base if s != 4)
        return reduced + ((2,) if 2 not in reduced else ())
    return base


def quantize_notes(
    notes: list[dict[str, Any]],
    grid: BeatGrid,
    track_id: str,
    provenance: Provenance,
    subdivisions: tuple[int, ...] = (4, 3),
    adaptive: bool = True,
    preserve_microtiming: bool = False,
) -> list[MusicalEvent]:
    events: list[MusicalEvent] = []
    positions = [grid.beat_position(n["onset"]) for n in notes]
    for index, n in enumerate(notes):
        pos = positions[index]
        subs = adaptive_subdivisions(grid, positions, index, subdivisions, adaptive)
        q_pos, step = grid.quantize(pos, subs)
        microtiming = n["onset"] - grid.position_to_seconds(q_pos)
        measure, beat = grid.locate(q_pos)
        raw_beats = grid.seconds_to_beats(n["offset"] - n["onset"])
        dur_beats = max(step, round(raw_beats / step) * step)
        written, dots = written_duration(dur_beats)
        events.append(
            MusicalEvent(
                id=_event_id(),
                track_id=track_id,
                type=EventType.NOTE,
                time_seconds=round(n["onset"], 4),
                duration_seconds=round(n["offset"] - n["onset"], 4),
                measure=measure,
                beat=round(beat, 3),
                pitch_midi=int(n["pitch_midi"]),
                velocity=int(n.get("velocity", 80)),
                confidence=Confidence(
                    onset=n.get("onset_confidence"),
                    pitch=n.get("pitch_confidence"),
                    duration=n.get("duration_confidence"),
                ),
                notation=NotationInfo(
                    voice=1,
                    written_duration=written,
                    dots=dots,
                    tuplet="3" if abs(step - 1 / 3) < 1e-9 else None,
                    duration_beats=round(dur_beats, 4),
                    microtiming_offset_seconds=(
                        round(microtiming, 4) if preserve_microtiming else None
                    ),
                    technique=n.get("technique"),
                ),
                provenance=provenance,
            )
        )
    return events


def quantize_hits(
    hits: list[dict[str, Any]],
    grid: BeatGrid,
    track_id: str,
    provenance: Provenance,
    subdivisions: tuple[int, ...] = (4, 3),
    adaptive: bool = True,
    preserve_microtiming: bool = False,
) -> list[MusicalEvent]:
    events: list[MusicalEvent] = []
    positions = [grid.beat_position(h["onset"]) for h in hits]
    for index, h in enumerate(hits):
        pos = positions[index]
        subs = adaptive_subdivisions(grid, positions, index, subdivisions, adaptive)
        q_pos, step = grid.quantize(pos, subs)
        microtiming = h["onset"] - grid.position_to_seconds(q_pos)
        measure, beat = grid.locate(q_pos)
        written, tuplet = STEP_TO_WRITTEN.get(round(step, 6), (WrittenDuration.SIXTEENTH, None))
        events.append(
            MusicalEvent(
                id=_event_id(),
                track_id=track_id,
                type=EventType.DRUM_HIT,
                time_seconds=round(h["onset"], 4),
                duration_seconds=0.0,
                measure=measure,
                beat=round(beat, 3),
                velocity=int(h.get("velocity", 90)),
                drum_class=h["drum_class"],
                confidence=Confidence(
                    onset=h.get("confidence"), classification=h.get("confidence")
                ),
                notation=NotationInfo(
                    voice=1,
                    written_duration=written,
                    tuplet=tuplet,
                    duration_beats=round(step, 4),
                    microtiming_offset_seconds=(
                        round(microtiming, 4) if preserve_microtiming else None
                    ),
                ),
                provenance=provenance,
            )
        )
    return events
