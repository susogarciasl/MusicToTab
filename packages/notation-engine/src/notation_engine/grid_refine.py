"""Ajuste de la rejilla de pulsos a las notas transcritas.

El detector de pulsos trabaja sobre el audio y deja tres defectos que arruinan la partitura: pulsos
con unas decenas de milisegundos de retraso o temblor, el tempo al doble del que escribiría un
músico y el compás empezado en otro pulso. Con las notas delante se corrigen los tres. También se
decide aquí el compás: cuántos pulsos separan los principios detectados y si cada pulso se parte en
dos o en tres.
"""

from collections.abc import Sequence
from typing import Any

import numpy as np

from notation_engine.quantize import BeatGrid

SMOOTH_BEATS = 8  # pulsos a cada lado que deciden la posición de uno
PHASE_WINDOW = 0.2  # pulsos: ataques que se consideran «en el pulso»
DOUBLE_MIN_BPM = 120.0  # por debajo nunca se reduce a la mitad
LOW_PITCH = 52
SNARE_PERIOD_WEIGHT = 0.15
METERS = ("4/4", "3/4", "6/8", "5/4", "7/4")
METER_SHARE = 0.5  # compases que tienen que coincidir para creerse el número de pulsos
TERNARY_MIN = 0.7  # ataques en tercios del pulso a partir de los que el pulso es ternario
EIGHTH_MIN_BPM = 100.0  # un 6/8 contado más deprisa que esto se está contando en corcheas

Note = dict[str, Any]
Times = Sequence[float] | np.ndarray


def _local_fit(values: np.ndarray, weights: np.ndarray | None = None) -> np.ndarray:
    """Recta local por mínimos cuadrados alrededor de cada punto."""
    n = len(values)
    index = np.arange(n, dtype=float)
    out = values.astype(float).copy()
    for i in range(n):
        lo, hi = max(0, i - SMOOTH_BEATS), min(n, i + SMOOTH_BEATS + 1)
        w = np.ones(hi - lo) if weights is None else weights[lo:hi]
        if hi - lo < 4 or np.count_nonzero(w) < 4:
            continue
        slope, base = np.polyfit(index[lo:hi] - i, values[lo:hi], 1, w=np.sqrt(w))
        # Un cambio brusco de tempo no se alisa: ahí manda el pulso detectado.
        if abs(base - values[i]) < 0.12 * abs(slope):
            out[i] = base
    return out


def _align(beats: np.ndarray, onsets: np.ndarray) -> np.ndarray:
    """Lleva cada pulso a donde de verdad atacan las notas de su entorno."""
    index = np.arange(len(beats), dtype=float)
    inside = onsets[(onsets >= beats[0] - 0.1) & (onsets <= beats[-1])]
    if len(inside) < 16:
        return beats
    period = float(np.median(np.diff(beats)))
    position = np.interp(inside, beats, index)
    nearest = np.round(position).astype(int)
    offset = inside - beats[nearest]
    near = np.abs(offset) <= PHASE_WINDOW * period
    offset, nearest = offset[near], nearest[near]
    if len(offset) < 16:
        return beats
    shift = np.zeros(len(beats))
    for i in range(len(beats)):
        around = np.abs(nearest - i) <= 2 * SMOOTH_BEATS
        shift[i] = np.median(offset[around]) if np.count_nonzero(around) >= 5 else np.nan
    known = ~np.isnan(shift)
    if not known.any():
        return beats
    return beats + np.interp(index, index[known], shift[known])


def off_beat_ratio(onsets: np.ndarray, beats: np.ndarray) -> float:
    """Proporción de ataques que no caen en el pulso (rejilla de cuarto de pulso)."""
    grouped = np.unique(np.round(onsets / 0.03).astype(int)) * 0.03
    grouped = grouped[(grouped >= beats[0]) & (grouped < beats[-1])]
    if not len(grouped):
        return 1.0
    position = np.interp(grouped, beats, np.arange(len(beats)))
    return float(np.mean(np.round(position * 4) % 4 != 0))


def is_double_tempo(beats: np.ndarray, onsets: np.ndarray, snares: Sequence[float] = ()) -> bool:
    """¿El pulso detectado es en realidad la corchea?

    En canciones bien medidas al menos cuatro de cada diez ataques caen fuera del pulso (POP909); si
    casi todo va en el pulso y el tempo es alto, se está contando en corcheas. La caja ayuda: en los
    pulsos dos y cuatro confirma el tempo, una vez cada cuatro pulsos lo desmiente.
    """
    bpm = 60.0 / float(np.median(np.diff(beats)))
    if bpm < DOUBLE_MIN_BPM or len(onsets) < 16:
        return False
    limit = 0.24 + (bpm - DOUBLE_MIN_BPM) * 0.006
    hits = np.asarray(snares, dtype=float)
    hits = hits[(hits >= beats[0]) & (hits <= beats[-1])]
    if len(hits) >= 16:
        phase = np.round(np.interp(hits, beats, np.arange(len(beats)))).astype(int) % 4
        share = np.bincount(phase, minlength=4) / len(hits)
        if share.max() > 0.7:
            limit += SNARE_PERIOD_WEIGHT
        elif max(share[0] + share[2], share[1] + share[3]) > 0.8:
            limit -= SNARE_PERIOD_WEIGHT
    return off_beat_ratio(onsets, beats) < limit


def _beat_chroma(beats: np.ndarray, notes: Sequence[Note]) -> np.ndarray:
    chroma = np.zeros((len(beats), 12))
    index = np.arange(len(beats), dtype=float)
    for note in notes:
        start, end = np.interp([note["onset"], note["offset"]], beats, index)
        for k in range(int(start), min(len(beats) - 1, int(end)) + 1):
            chroma[k, note["pitch_midi"] % 12] += max(0.0, min(end, k + 1) - max(start, k))
    return chroma


def downbeat_phase(beats: np.ndarray, notes: Sequence[Note], numerator: int) -> int | None:
    """Pulso en el que empieza el compás: donde cambia la armonía y atacan los graves largos."""
    if len(beats) < numerator * 4 or len(notes) < 16:
        return None
    chroma = _beat_chroma(beats, notes)
    norm = np.linalg.norm(chroma, axis=1) + 1e-9
    change = np.zeros(len(beats))
    for k in range(2, len(beats) - 1):
        before, after = chroma[k - 2 : k].sum(0), chroma[k : k + 2].sum(0)
        size = np.linalg.norm(before) * np.linalg.norm(after)
        if size > 1e-6 and norm[k] > 1e-6:
            change[k] = 1.0 - float(before @ after) / size
    bass = np.zeros(len(beats))
    index = np.arange(len(beats), dtype=float)
    for note in notes:
        if note["pitch_midi"] > LOW_PITCH:
            continue
        position = float(np.interp(note["onset"], beats, index))
        k = round(position)
        if abs(position - k) < 0.15:
            length = float(np.interp(note["offset"], beats, index)) - position
            bass[k] = max(bass[k], min(length, numerator))
    scores = [
        float(change[p::numerator].mean() + 0.15 * bass[p::numerator].mean())
        for p in range(numerator)
    ]
    order = sorted(range(numerator), key=lambda p: scores[p], reverse=True)
    if scores[order[0]] < 1.08 * scores[order[1]]:
        return None  # empate: no hay motivo para corregir al detector
    return order[0]


def pulses_per_bar(beats: Times, downbeats: Times) -> int | None:
    """Pulsos por compás que se repiten en la mayoría de la canción, si los hay."""
    if len(beats) < 8 or len(downbeats) < 4:
        return None
    found = np.diff(_indexes(beats, downbeats))
    counts = np.bincount(found[found > 0])
    best = int(np.argmax(counts))
    return best if counts[best] >= METER_SHARE * counts.sum() else None


def _indexes(beats: Times, times: Times) -> np.ndarray:
    grid = np.asarray(beats, dtype=float)
    return np.array([int(np.argmin(np.abs(grid - t))) for t in times], dtype=int)


def ternary_share(beats: np.ndarray, onsets: np.ndarray) -> float:
    """De los ataques fuera del pulso, cuántos caen en los tercios y no en mitades o cuartos."""
    inside = onsets[(onsets >= beats[0]) & (onsets < beats[-1])]
    position = np.interp(inside, beats, np.arange(len(beats))) % 1.0
    off = position[(position > 0.17) & (position < 0.83)]
    if len(off) < 16:
        return 0.0
    thirds = np.minimum(np.abs(off - 1 / 3), np.abs(off - 2 / 3))
    halves = np.min([np.abs(off - q) for q in (0.25, 0.5, 0.75)], axis=0)
    return float(np.mean(thirds < halves))


def _phase(beats: np.ndarray, downbeats: Times, bar: int) -> int:
    """Pulso del compás en el que caen más principios detectados."""
    if not len(downbeats):
        return 0
    return int(np.argmax(np.bincount(_indexes(beats, downbeats) % bar, minlength=bar)))


def _compound_grid(
    beats: np.ndarray,
    downbeats: Times,
    notes: Sequence[Note],
    onsets: np.ndarray,
    trust_downbeats: bool,
) -> BeatGrid:
    """Rejilla de 6/8 en negras, tres por compás, tanto si se detectó el pulso como la corchea."""
    bpm = 60.0 / float(np.median(np.diff(beats)))
    found = pulses_per_bar(beats, downbeats)
    eighths = found == 6 or (
        ternary_share(beats, onsets) < TERNARY_MIN and bpm >= EIGHTH_MIN_BPM
    )
    bar = 6 if eighths else 2
    phase = _phase(beats, downbeats, bar)
    if not (trust_downbeats and found in (bar, 3 if eighths else 4)):
        better = downbeat_phase(beats, notes, bar)
        phase = phase if better is None else better
    beats = beats[phase:]
    if not eighths:
        index = np.arange(len(beats), dtype=float)
        beats = np.interp(np.arange(0, len(beats) - 1 + 1e-6, 1 / 3), index, beats)
    quarters = beats[::2]
    return BeatGrid(
        beats=[round(float(b), 4) for b in quarters],
        downbeats=[round(float(b), 4) for b in quarters[::3]],
        tempo_bpm=round(60.0 / float(np.median(np.diff(quarters))), 2),
        numerator=6,
        denominator=8,
    )


def detect_meter(beats: Times, downbeats: Times, onsets: Times) -> str:
    """Compás de la canción entera. Ante la duda, 4/4."""
    found = pulses_per_bar(beats, downbeats)
    if found in (3, 5, 7):
        return f"{found}/4"
    if found == 6:
        return "6/8"
    if found == 2 and ternary_share(np.asarray(beats), np.asarray(onsets)) >= TERNARY_MIN:
        return "6/8"
    return "4/4"


def refine_grid(
    grid: BeatGrid,
    notes: Sequence[Note],
    snares: Sequence[float] = (),
    tempo: str = "auto",
    meter: str = "auto",
    trust_downbeats: bool = False,
) -> BeatGrid:
    """Rejilla ajustada a las notas.

    `tempo`: auto, keep (el detectado) o half (la mitad). `meter`: auto o uno de `METERS`. En
    `grid` van los pulsos y los principios de compás tal como los dio el detector;
    con `trust_downbeats` no se corrige el inicio del compás si casa con el compás elegido.
    """
    beats = np.asarray(grid.beats, dtype=float)
    if len(beats) < 8 or not len(notes):
        return grid
    onsets = np.array(sorted(n["onset"] for n in notes), dtype=float)
    beats = _align(_local_fit(beats), np.sort(np.concatenate([onsets, np.asarray(snares)])))
    beats = np.maximum.accumulate(_local_fit(beats))
    # Los principios de compás se siguen por índice: `beats` ya está movido.
    downbeats = [float(beats[i]) for i in _indexes(grid.beats, grid.downbeats)]
    if meter == "auto":
        meter = detect_meter(beats, downbeats, onsets)
    if meter == "6/8":
        if tempo == "half":
            beats = beats[_phase(beats, downbeats, 2) :: 2]
        return _compound_grid(beats, downbeats, notes, onsets, trust_downbeats)
    bar = int(meter.split("/")[0])
    phase = _phase(beats, downbeats, bar)
    halve = tempo == "auto" and bar == 4 and is_double_tempo(beats, onsets, snares)
    if tempo == "half" or halve:
        candidates = [beats[p::2] for p in (0, 1)]
        # El pulso que se queda es el que comparten los principios de compás y los graves.
        found = [downbeat_phase(beats, notes, 2), phase % 2]
        keep = next(p for p in found if p is not None)
        beats, phase = candidates[keep], (phase - keep) // 2 % bar
    if not (trust_downbeats and pulses_per_bar(beats, downbeats) == bar):
        better = downbeat_phase(beats, notes, bar)
        phase = phase if better is None else better
    bpm = 60.0 / float(np.median(np.diff(beats)))
    return BeatGrid(
        beats=[round(float(b), 4) for b in beats],
        downbeats=[round(float(b), 4) for b in beats[phase::bar]],
        tempo_bpm=round(bpm, 2),
        numerator=bar,
        denominator=4,
    )


def fuse_repeated_bass(notes: Sequence[Note], grid: BeatGrid) -> list[Note]:
    """Une los graves troceados: una nota mantenida que el modelo devuelve como muchas seguidas.

    Se conservan las repeticiones a partir de la corchea, que son las que alguien toca.
    """
    shortest = 0.4 * grid.beat_period
    out: list[Note] = []
    last: dict[int, tuple[Note, float]] = {}
    for note in sorted(notes, key=lambda n: (n["onset"], n["pitch_midi"])):
        pitch = note["pitch_midi"]
        held = last.get(pitch)
        if held is not None and pitch <= LOW_PITCH:
            kept, end = held
            if note["onset"] - kept["onset"] < shortest and note["onset"] - end < 0.12:
                kept["offset"] = max(kept["offset"], note["offset"])
                kept["velocity"] = max(kept.get("velocity", 80), note.get("velocity", 80))
                last[pitch] = (kept, kept["offset"])
                continue
        copy = dict(note)
        out.append(copy)
        last[pitch] = (copy, copy["offset"])
    return out
