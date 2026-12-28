"""De notas tocadas a partitura de piano legible.

Una partitura no es la transcripción literal del tiempo: agrupa las notas de cada pulso bajo una
misma figura, escribe cada nota hasta la siguiente de su mano salvo que el silencio sea evidente y
sólo abre una segunda voz cuando una nota se mantiene mientras otras se mueven. Los parámetros se
ajustan con `tests/notation-evaluation`, que compara contra partituras reales.
"""

from bisect import bisect_right
from dataclasses import dataclass
from itertools import product
from typing import Any

from music_schema import Confidence, EventType, MusicalEvent, NotationInfo, Provenance

from notation_engine.quantize import BeatGrid, _event_id, written_duration

RIGHT, LEFT = 1, 2


@dataclass(frozen=True)
class NotationConfig:
    chord_window: float = 0.035  # s entre ataques seguidos de un mismo acorde
    hand_shift: float = 0.06  # desplazar la mano, por semitono
    hand_reach: float = 0.25  # salir de la octava que cubría
    hand_span: float = 1.5  # abrir la mano más de una octava
    hand_register: float = 0.10  # derecha en graves o izquierda en agudos
    hand_crossing: float = 0.10  # manos cruzadas
    timing_sigma: float = 0.028  # s de imprecisión normal al tocar
    collision_cost: float = 4.0  # dos ataques distintos en el mismo sitio
    family_change_cost: float = 1.5  # pasar de binario a tresillo o al revés
    hands_mismatch_cost: float = 4.0  # una mano en tresillo y la otra en binario
    held_beats: float = 0.7  # solape mínimo para que una nota sea voz mantenida
    held_ratio: float = 1.9  # y cuántas veces supera la distancia al ataque siguiente
    rest_ratio: float = 0.15  # sonido/distancia por debajo del cual se escribe silencio
    rest_min_beats: float = 1.0  # hueco mínimo que merece un silencio


DEFAULT_CONFIG = NotationConfig()
# Coste a priori de cada subdivisión del pulso: cuanto más rara en partituras reales, más cara.
SUBDIVISION_COST = {1: 0.0, 2: 0.6, 4: 1.4, 3: 1.6, 6: 2.7, 8: 4.0}


@dataclass
class _Note:
    source: dict[str, Any]
    position: float  # pulsos, continua
    end: float  # pulsos, continua
    pitch: int
    hand: int = RIGHT
    onset: float = 0.0  # pulsos, cuantizada
    duration: float = 1.0
    voice: int = 1
    ternary: bool = False


def _clusters(notes: list[_Note], window: float) -> list[list[_Note]]:
    """Notas atacadas a la vez (acorde), encadenando ataques más próximos que `window`."""
    groups: list[list[_Note]] = []
    for note in notes:
        onset = note.source["onset"]
        if (
            groups
            and onset - groups[-1][-1].source["onset"] <= window
            and onset - groups[-1][0].source["onset"] <= 2 * window
        ):
            groups[-1].append(note)
        else:
            groups.append([note])
    return groups


@dataclass(frozen=True)
class _Hand:
    low: int
    high: int
    time: float

    def cost(self, low: int, high: int, time: float, cfg: NotationConfig) -> float:
        """Coste de llevar la mano de su última posición a la nueva."""
        reach = max(0, high - self.low - 12) + max(0, self.high - low - 12)
        shift = abs((low + high) - (self.low + self.high)) / 2
        return (cfg.hand_shift * shift + cfg.hand_reach * reach) / (
            0.6 + min(2.0, max(0.0, time - self.time))
        )


def assign_hands(notes: list[_Note], config: NotationConfig = DEFAULT_CONFIG) -> None:
    """Reparte las notas entre manos minimizando extensiones, saltos y cruces (haz de búsqueda)."""
    beam: list[tuple[float, _Hand, _Hand, Any]] = [
        (0.0, _Hand(45, 52, -9.0), _Hand(67, 74, -9.0), None)
    ]
    groups = [sorted(g, key=lambda n: n.pitch) for g in _clusters(notes, config.chord_window)]
    for group in groups:
        time = group[0].source["onset"]
        pitches = [n.pitch for n in group]
        options: dict[tuple[_Hand, _Hand], tuple[float, _Hand, _Hand, Any]] = {}
        for cost, left, right, path in beam:
            for cut in range(len(pitches) + 1):
                total, new_left, new_right = cost, left, right
                for part, is_left in ((pitches[:cut], True), (pitches[cut:], False)):
                    if not part:
                        continue
                    low, high = part[0], part[-1]
                    total += config.hand_span * max(0, high - low - 12)
                    total += 0.6 * max(0, len(part) - 4)
                    if is_left:
                        total += left.cost(low, high, time, config)
                        total += config.hand_register * max(0, high - 62)
                        new_left = _Hand(low, high, time)
                    else:
                        total += right.cost(low, high, time, config)
                        total += config.hand_register * max(0, 58 - low)
                        new_right = _Hand(low, high, time)
                total += config.hand_crossing * max(0, new_left.high - new_right.low)
                key = (new_left, new_right)
                if key not in options or total < options[key][0]:
                    options[key] = (total, new_left, new_right, (path, cut))
        beam = sorted(options.values(), key=lambda s: s[0])[:32]
    path = beam[0][3]
    for group in reversed(groups):
        path, cut = path
        for index, note in enumerate(group):
            note.hand = LEFT if index < cut else RIGHT


def _beat_cost(onsets: list[float], subdivision: int, sigma: float, cfg: NotationConfig) -> float:
    if not onsets:
        return 0.0
    cost, previous = SUBDIVISION_COST[subdivision], None
    for fraction in onsets:
        slot = round(fraction * subdivision)
        cost += min(9.0, ((fraction - slot / subdivision) / sigma) ** 2 / 2)
        if slot == previous:
            cost += cfg.collision_cost
        previous = slot
    return cost


def quantize_onsets(notes: list[_Note], grid: BeatGrid, cfg: NotationConfig) -> None:
    """Elige una subdivisión por pulso y mano, con el pulso entero y sus vecinos a la vista."""
    beats: dict[int, dict[int, list[list[_Note]]]] = {}
    for hand in (RIGHT, LEFT):
        for group in _clusters([n for n in notes if n.hand == hand], cfg.chord_window):
            index = int(sum(n.position for n in group) / len(group) // 1)
            beats.setdefault(index, {RIGHT: [], LEFT: []})[hand].append(group)
    if not beats:
        return
    allowed = [s for s in SUBDIVISION_COST if not (grid.compound and s % 3 == 0)]
    states = list(product(allowed, allowed))
    ternary = {s: (s[0] % 3 == 0, s[1] % 3 == 0) for s in states}
    order = sorted(beats)
    costs = dict.fromkeys(states, 0.0)
    back: list[dict[tuple[int, int], tuple[int, int]]] = []
    for index in order:
        span = grid.position_to_seconds(index + 1) - grid.position_to_seconds(index)
        sigma = max(0.03, cfg.timing_sigma / max(span, 0.1))
        fractions = {
            hand: [sum(n.position for n in g) / len(g) - index for g in groups]
            for hand, groups in beats[index].items()
        }
        local = {
            hand: {s: _beat_cost(fractions[hand], s, sigma, cfg) for s in SUBDIVISION_COST}
            for hand in (RIGHT, LEFT)
        }
        both = bool(fractions[RIGHT] and fractions[LEFT])
        # Sólo importa la familia (binaria/ternaria) del pulso previo: cuatro casos, no 36.
        best: dict[tuple[bool, bool], tuple[float, tuple[int, int]]] = {}
        for state, value in costs.items():
            family = ternary[state]
            if family not in best or value < best[family][0]:
                best[family] = (value, state)
        new_costs, pointers = {}, {}
        for state in states:
            family = ternary[state]
            value, origin = min(
                (v + cfg.family_change_cost * ((f[0] != family[0]) + (f[1] != family[1])), s)
                for f, (v, s) in best.items()
            )
            mismatch = both and family[0] != family[1] and 1 not in state
            new_costs[state] = (
                value
                + local[RIGHT][state[0]]
                + local[LEFT][state[1]]
                + (cfg.hands_mismatch_cost if mismatch else 0.0)
            )
            pointers[state] = origin
        costs = new_costs
        back.append(pointers)
    state = min(costs, key=lambda s: costs[s])
    for index, pointers in zip(reversed(order), reversed(back), strict=True):
        for hand, subdivision in ((RIGHT, state[0]), (LEFT, state[1])):
            for group in beats[index][hand]:
                fraction = sum(n.position for n in group) / len(group) - index
                slot = round(fraction * subdivision)
                for note in group:
                    note.onset = index + slot / subdivision
                    note.ternary = subdivision % 3 == 0 and slot % subdivision != 0
        state = pointers[state]


def _bar_end(grid: BeatGrid, position: float) -> float:
    starts = grid.measure_starts
    k = bisect_right(starts, position + 1e-6)
    if k < len(starts):
        return float(starts[k])
    last = starts[-1]
    return last + ((position + 1e-6 - last) // grid.bar + 1) * grid.bar


def _nice_length(length: float, limit: float) -> float:
    """Duración escrita normal más próxima que no pase del límite."""
    values = [v for v in (0.25, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 4.0) if v <= limit + 1e-6]
    return min(values, key=lambda v: abs(v - length)) if values else limit


def shape_durations(notes: list[_Note], grid: BeatGrid, cfg: NotationConfig) -> None:
    """Escribe cada mano como una línea continua y separa las notas mantenidas en otra voz."""
    for hand in (RIGHT, LEFT):
        chords: dict[float, list[_Note]] = {}
        for note in sorted((n for n in notes if n.hand == hand), key=lambda n: (n.onset, n.pitch)):
            chords.setdefault(round(note.onset, 4), []).append(note)
        onsets = sorted(chords)
        held: list[_Note] = []
        for i, onset in enumerate(onsets):
            following = onsets[i + 1] if i + 1 < len(onsets) else None
            if following is None:
                continue
            gap = following - onset
            candidates = [
                n
                for n in chords[onset]
                if n.end - following >= cfg.held_beats and n.end - onset >= cfg.held_ratio * gap
            ]
            # Si todo el acorde se mantiene es pedal o legato, no otra voz, salvo que las notas que
            # vienen debajo o encima lo acompañen de verdad (la mano no puede tocar lo que sujeta).
            if len(candidates) == len(chords[onset]):
                until = min(n.end for n in candidates)
                inside = [m.pitch for o in onsets[i + 1 :] if o < until - 0.1 for m in chords[o]]
                low = min(n.pitch for n in candidates)
                high = max(n.pitch for n in candidates)
                if not inside or not (max(inside) < low or min(inside) > high):
                    continue
                if max(high, *inside) - min(low, *inside) > 14:
                    continue
            held.extend(candidates)
        held_ids = {id(n) for n in held}
        moving = [o for o in onsets if any(id(n) not in held_ids for n in chords[o])]
        for line, is_held in ((moving, False), (sorted({n.onset for n in held}), True)):
            for i, onset in enumerate(line):
                group = [n for n in chords[round(onset, 4)] if (id(n) in held_ids) == is_held]
                bar = _bar_end(grid, onset)
                target = line[i + 1] if i + 1 < len(line) else bar
                if not is_held:
                    # La línea que se mueve descansa también sobre los ataques de la mantenida.
                    later = [o for o in onsets if o > onset + 1e-6]
                    if later and later[0] < target:
                        target = later[0]
                sounding = max(n.end for n in group) - onset
                if target > bar and sounding < bar - onset + 0.5:
                    target = bar
                distance = target - onset
                length = distance
                if is_held:
                    length = _nice_length(min(sounding, distance), distance)
                elif (
                    sounding < cfg.rest_ratio * distance
                    and distance - sounding >= cfg.rest_min_beats
                ):
                    length = _nice_length(sounding, distance)
                for note in group:
                    note.duration = max(length, 1 / 12)
        _number_voices([n for n in notes if n.hand == hand], held_ids, grid)


def _number_voices(notes: list[_Note], held: set[int], grid: BeatGrid) -> None:
    """Voz 1 = la línea de arriba. Sólo pasa a la 2 lo que suena mientras otra nota se mantiene."""
    moving = [n for n in notes if id(n) not in held]
    for note in (n for n in notes if id(n) in held):
        until = note.onset + note.duration - 1e-6
        under = [m for m in moving if note.onset - 1e-6 <= m.onset < until]
        if not under:
            continue
        if note.pitch >= sum(m.pitch for m in under) / len(under):
            for other in under:
                other.voice = 2
        else:
            note.voice = 2


def notate_piano(
    notes: list[dict[str, Any]],
    grid: BeatGrid,
    track_id: str,
    provenance: Provenance,
    preserve_microtiming: bool = False,
    config: NotationConfig = DEFAULT_CONFIG,
) -> list[MusicalEvent]:
    """Eventos de piano con compás, pulso, figura, mano (`staff`) y voz listos para grabar."""
    items = [
        _Note(n, grid.beat_position(n["onset"]), grid.beat_position(n["offset"]), n["pitch_midi"])
        for n in sorted(notes, key=lambda n: (n["onset"], n["pitch_midi"]))
    ]
    if not items:
        return []
    if all("hand" in item.source for item in items):
        for item in items:  # un arreglo ya trae decidida la mano de cada nota
            item.hand = item.source["hand"]
    else:
        assign_hands(items, config)
    quantize_onsets(items, grid, config)
    shape_durations(items, grid, config)
    events = []
    for item in items:
        n = item.source
        measure, beat = grid.locate(item.onset)
        written, dots = written_duration(item.duration)
        microtiming = n["onset"] - grid.position_to_seconds(item.onset)
        events.append(
            MusicalEvent(
                id=_event_id(),
                track_id=track_id,
                type=EventType.NOTE,
                time_seconds=round(n["onset"], 4),
                duration_seconds=round(n["offset"] - n["onset"], 4),
                measure=measure,
                beat=round(beat, 4),
                pitch_midi=int(n["pitch_midi"]),
                velocity=int(n.get("velocity", 80)),
                confidence=Confidence(
                    onset=n.get("onset_confidence"),
                    pitch=n.get("pitch_confidence"),
                    duration=n.get("duration_confidence"),
                ),
                notation=NotationInfo(
                    voice=item.voice,
                    staff=item.hand,
                    written_duration=written,
                    dots=dots,
                    tuplet="3" if item.ternary else None,
                    duration_beats=round(item.duration, 4),
                    microtiming_offset_seconds=(
                        round(max(-2.0, min(2.0, microtiming)), 4) if preserve_microtiming else None
                    ),
                    technique=n.get("technique"),
                ),
                provenance=provenance,
            )
        )
    return events
