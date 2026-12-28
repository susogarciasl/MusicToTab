"""Acordes de la canción a partir de las notas transcritas.

Un acorde por pulso, elegido con todas las pistas a la vez y suavizado con Viterbi para que cambie
donde cambia la armonía: sobre todo a principio de compás y en su mitad, casi nunca a contratiempo.
"""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

import numpy as np

from notation_engine.pitch import NOTE_NAMES
from notation_engine.quantize import BeatGrid

Note = dict[str, Any]

# Semitonos desde la fundamental, con su coste de rareza en pop.
QUALITIES: dict[str, tuple[tuple[int, ...], float]] = {
    "maj": ((0, 4, 7), 0.0),
    "min": ((0, 3, 7), 0.0),
    "7": ((0, 4, 7, 10), 0.10),
    "maj7": ((0, 4, 7, 11), 0.10),
    "min7": ((0, 3, 7, 10), 0.08),
    "sus4": ((0, 5, 7), 0.12),
    "sus2": ((0, 2, 7), 0.16),
    "dim": ((0, 3, 6), 0.16),
}
TRIAD_OF = {"7": "maj", "maj7": "maj", "min7": "min"}
SUFFIX = {
    "maj": "", "min": "m", "7": "7", "maj7": "maj7", "min7": "m7",
    "sus4": "sus4", "sus2": "sus2", "dim": "dim",
}  # fmt: skip
MAJOR_SCALE = (0, 2, 4, 5, 7, 9, 11)
BASS_LIMIT = 55

CHANGE_COST = {"bar": 0.25, "half": 0.45, "beat": 0.9}
NO_CHORD_SCORE = 0.25


@dataclass(frozen=True)
class Chord:
    start: float  # pulsos de la rejilla
    end: float
    root: int  # clase de altura
    quality: str
    bass: int | None = None  # si no es la fundamental

    @property
    def tones(self) -> tuple[int, ...]:
        return tuple((self.root + i) % 12 for i in QUALITIES[self.quality][0])

    def triad(self) -> "Chord":
        return replace(self, quality=TRIAD_OF.get(self.quality, self.quality))

    def transposed(self, semitones: int) -> "Chord":
        bass = None if self.bass is None else (self.bass + semitones) % 12
        return replace(self, root=(self.root + semitones) % 12, bass=bass)


def estimate_key(notes: Sequence[Note], chords: Sequence[Chord] = ()) -> tuple[str, str] | None:
    """Tonalidad por las notas que más suenan y los acordes en los que descansa la canción."""
    weight = np.zeros(12)
    for note in notes:
        weight[note["pitch_midi"] % 12] += min(2.0, note["offset"] - note["onset"])
    if not weight.any():
        return None
    share = weight / weight.sum()
    signature = max(
        range(12), key=lambda t: sum(share[(t + s) % 12] for s in MAJOR_SCALE) + 0.05 * share[t]
    )
    # Mayor o su relativo menor: el acorde que más dura y en el que se acaba.
    rest = {"major": 0.0, "minor": 0.0}
    for chord in chords:
        quality = TRIAD_OF.get(chord.quality, chord.quality)
        if chord.root == signature and quality == "maj":
            rest["major"] += chord.end - chord.start
        elif chord.root == (signature + 9) % 12 and quality == "min":
            rest["minor"] += chord.end - chord.start
    if chords and rest["minor"] > 1.3 * rest["major"]:
        return NOTE_NAMES[(signature + 9) % 12], "minor"
    return NOTE_NAMES[signature], "major"


def _diatonic(root: int, tones: tuple[int, ...], key: tuple[str, str] | None) -> float:
    """Coste por salirse de la tonalidad; la dominante del relativo menor apenas paga."""
    if key is None or key[0] not in NOTE_NAMES:
        return 0.0
    tonic = NOTE_NAMES.index(key[0]) + (3 if key[1] == "minor" else 0)
    scale = {(tonic + s) % 12 for s in MAJOR_SCALE}
    outside = sum(t not in scale for t in tones)
    if outside and root == (tonic + 4) % 12:
        return 0.02 * outside
    return 0.07 * outside


def detect_chords(
    notes: Sequence[Note],
    grid: BeatGrid,
    key: tuple[str, str] | None = None,
) -> list[Chord]:
    """Acordes que cubren todo lo que suena. Las notas pueden traer `weight`."""
    if not notes:
        return []
    if grid.compound:  # los acordes cambian con el pulso, que es la negra con puntillo
        return [
            replace(c, start=c.start * 1.5, end=c.end * 1.5)
            for c in detect_chords(notes, grid.pulse_grid(), key)
        ]
    last = max(grid.beat_position(n["offset"]) for n in notes)
    beats = max(1, int(np.ceil(last - 1e-6)))
    chroma = np.zeros((beats, 12))
    low = np.zeros((beats, 12))
    for note in notes:
        start, end = grid.beat_position(note["onset"]), grid.beat_position(note["offset"])
        weight = float(note.get("weight", 1.0)) * (0.4 + note.get("velocity", 80) / 127)
        pitch = int(note["pitch_midi"])
        for k in range(max(0, int(start + 0.08)), min(beats - 1, int(end)) + 1):
            overlap = min(end, k + 1) - max(start, k)
            if overlap <= 0.05:
                continue
            amount = weight * min(1.0, overlap)
            chroma[k, pitch % 12] += amount
            if pitch <= BASS_LIMIT:
                low[k, pitch % 12] += amount * (1.0 + (BASS_LIMIT - pitch) / 12)
    total = chroma.sum(axis=1)
    sounding = total > 0.05 * (np.median(total[total > 0]) if (total > 0).any() else 1.0)
    chroma = np.sqrt(chroma / (total[:, None] + 1e-9))
    low = low / (low.sum(axis=1, keepdims=True) + 1e-9)

    states: list[tuple[int, str]] = [(r, q) for r in range(12) for q in QUALITIES]
    scores = np.zeros((beats, len(states) + 1))
    for j, (root, quality) in enumerate(states):
        intervals, rarity = QUALITIES[quality]
        tones = tuple((root + i) % 12 for i in intervals)
        profile = np.zeros(12)
        profile[list(tones)] = 1.0
        profile[tones[0]] = 1.25
        profile[tones[1]] = 1.1  # la tercera decide mayor o menor
        profile /= np.linalg.norm(profile)
        missing = np.mean([chroma[:, t] < 0.12 for t in tones[1:]], axis=0)
        scores[:, j] = (
            chroma @ profile
            + 0.45 * low[:, root]
            + 0.10 * low[:, list(tones[1:])].sum(axis=1)
            - 0.18 * missing
            - rarity
            - _diatonic(root, tones, key)
        )
    scores[:, -1] = NO_CHORD_SCORE
    scores[~sounding, :-1] = 0.0

    starts = set(grid.measure_starts)
    path_cost = scores[0].copy()
    back = np.zeros((beats, len(states) + 1), dtype=int)
    for k in range(1, beats):
        offset = grid.locate(float(k))[1] - 1
        if k in starts or abs(offset) < 1e-6:
            change = CHANGE_COST["bar"]
        elif grid.bar % 2 == 0 and abs(offset - grid.bar / 2) < 1e-6:
            change = CHANGE_COST["half"]
        else:
            change = CHANGE_COST["beat"]
        best = int(np.argmax(path_cost))
        jump = path_cost[best] - change
        stay = path_cost
        back[k] = np.where(stay >= jump, np.arange(len(states) + 1), best)
        path_cost = np.maximum(stay, jump) + scores[k]
    state = int(np.argmax(path_cost))
    path = [state]
    for k in range(beats - 1, 0, -1):
        state = int(back[k, state])
        path.append(state)
    path.reverse()

    chords: list[Chord] = []
    start = 0
    for k in range(1, beats + 1):
        if k < beats and path[k] == path[start]:
            continue
        if path[start] < len(states):
            root, quality = states[path[start]]
            chord = Chord(float(start), float(k), root, quality)
            bass = low[start:k].sum(axis=0)
            top = int(np.argmax(bass))
            if top != root and top in chord.tones and bass[top] > 2.0 * bass[root] + 1e-9:
                chord = replace(chord, bass=top)
            chords.append(chord)
        start = k
    return chords


def chord_at(chords: Sequence[Chord], position: float) -> Chord | None:
    return next((c for c in chords if c.start - 1e-6 <= position < c.end - 1e-6), None)
