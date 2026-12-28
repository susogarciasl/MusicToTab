"""Arreglos de piano a partir de lo transcrito, para que la canción se reconozca al tocarla solo.

Entradas: notas de piano, guitarra, bajo y voz, la rejilla y los acordes. Cada mano se elige por
separado (acompañamiento de la izquierda, melodía o acordes en la derecha) y el nivel decide cuántas
notas y qué ritmos. Todo se coloca en pulsos exactos: el MIDI y la partitura son lo mismo.
"""

from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from music_schema import MusicalEvent, Provenance

from notation_engine.chords import Chord, chord_at, detect_chords
from notation_engine.grid_refine import fuse_repeated_bass
from notation_engine.piano_notation import LEFT, RIGHT, _clusters, _Note, assign_hands, notate_piano
from notation_engine.pitch import NOTE_NAMES
from notation_engine.quantize import BeatGrid, grid_events

ARRANGER = "piano-arranger"
ARRANGER_VERSION = "4"

LEVELS = ("easy", "medium", "hard", "original")
LEFT_HANDS = ("original", "bass", "root", "octaves", "octaves_chords", "arpeggio")
RIGHT_HANDS = ("original", "melody", "melody_chords", "chords")
CHORD_STYLES = ("original", "standard", "simple")
MELODIES = ("none", "voice", "guitar", "voice_guitar")

MAJOR_SCALE = (0, 2, 4, 5, 7, 9, 11)
HAND_SPAN = 12
EASY_REACH = 9
FAST_JUMP = 0.5  # pulsos
FILL_GAP = 3.0  # pulsos sin voz a partir de los que entra otro instrumento

Note = dict[str, Any]


class ArrangementError(ValueError):
    """La combinación pedida no se puede hacer con las pistas que hay."""


@dataclass(frozen=True)
class ArrangeOptions:
    left: str = "octaves_chords"
    right: str = "melody_chords"
    chords: str = "standard"
    melody: str = "voice"
    level: str = "medium"

    def __post_init__(self) -> None:
        for value, allowed in (
            (self.left, LEFT_HANDS),
            (self.right, RIGHT_HANDS),
            (self.chords, CHORD_STYLES),
            (self.melody, MELODIES),
            (self.level, LEVELS),
        ):
            if value not in allowed:
                raise ArrangementError(f"Unknown option: {value}")
        if self.right in ("melody", "melody_chords") and self.melody == "none":
            raise ArrangementError("Choose where the melody comes from")


@dataclass
class Sources:
    piano: list[Note] = field(default_factory=list)
    guitar: list[Note] = field(default_factory=list)
    bass: list[Note] = field(default_factory=list)
    voice: list[Note] = field(default_factory=list)
    lead: list[Note] = field(default_factory=list)  # guitarra solista, si está separada

    def harmony(self) -> list[Note]:
        return [
            *self.piano,
            *self.guitar,
            *({**n, "weight": 1.5} for n in self.bass),
        ]


@dataclass
class _Placed:
    position: float  # pulsos
    end: float
    pitch: int
    velocity: int
    hand: int = RIGHT


@dataclass(frozen=True)
class _Level:
    slots: int  # posiciones por pulso para la melodía
    under: int  # notas de acorde bajo la melodía
    chord_every: float  # pulsos entre acordes repetidos


_LEVEL = {
    "easy": _Level(2, 1, 4.0),
    "medium": _Level(4, 2, 2.0),
    "hard": _Level(4, 3, 1.0),
    "original": _Level(4, 3, 1.0),
}


# ---------------------------------------------------------------- melodía


def _scale(key: tuple[str, str] | None) -> set[int]:
    if key is None or key[0] not in NOTE_NAMES:
        return set(range(12))
    tonic = NOTE_NAMES.index(key[0]) + (3 if key[1] == "minor" else 0)
    return {(tonic + s) % 12 for s in MAJOR_SCALE}


def clean_melody(
    notes: Sequence[Note], grid: BeatGrid, key: tuple[str, str] | None
) -> list[_Placed]:
    """Una línea cantable: sin portamentos escritos como notas ni saltos de octava del detector."""
    line = [
        _Placed(
            grid.beat_position(n["onset"]),
            grid.beat_position(n["offset"]),
            int(n["pitch_midi"]),
            int(n.get("velocity", 80)),
        )
        for n in sorted(notes, key=lambda n: n["onset"])
    ]
    # Misma nota en otra octava y sin aire entre medias: es una sola, en la octava de su entorno.
    merged: list[_Placed] = []
    for i, note in enumerate(line):
        last = merged[-1] if merged else None
        jump = last is not None and abs(note.pitch - last.pitch) == 12
        if last is not None and jump and note.position - last.end < 0.12:
            around = [
                m.pitch for m in line[max(0, i - 4) : i + 4] if m.pitch % 12 != note.pitch % 12
            ]
            center = sorted(around)[len(around) // 2] if around else last.pitch
            last.pitch = min((last.pitch, note.pitch), key=lambda p: abs(p - center))
            last.end = max(last.end, note.end)
        else:
            merged.append(note)
    # Nota de paso ajena a la escala, pegada a la siguiente: es la voz llegando a ella.
    scale = _scale(key)
    out: list[_Placed] = []
    for i, note in enumerate(merged):
        after = merged[i + 1] if i + 1 < len(merged) else None
        passing = note.pitch % 12 not in scale and note.end - note.position < 0.35
        if (
            passing
            and after
            and after.position - note.end < 0.15
            and abs(after.pitch - note.pitch) <= 2
        ):
            after.position = note.position
            continue
        if passing and out and note.position - out[-1].end < 0.15:
            out[-1].end = note.end
            continue
        out.append(note)
    return out


def _to_grid(
    line: list[_Placed], slots: int, relaxed: bool, pulse: float = 1.0
) -> list[_Placed]:
    """Una nota por casilla; si coinciden varias queda la más larga, y sin huecos de respiración.

    Con `relaxed` sólo hay semicorcheas en los pulsos con tres notas o más; el resto va a
    corcheas, que es como se imprime una melodía cantada con libertad.
    """
    crowded: dict[int, int] = {}
    for note in line:
        beat = int(note.position + 0.125)
        crowded[beat] = crowded.get(beat, 0) + 1
    chosen: dict[int, _Placed] = {}
    for note in line:
        slot = round(note.position * slots)
        if relaxed and crowded[int(note.position + 0.125)] < 3:
            eighth = round(note.position * slots / 2) * 2
            slot = eighth if eighth not in chosen else slot
        rival = chosen.get(slot)
        if rival is not None:
            free = slot + 1
            keep, drop = (
                (note, rival)
                if note.end - note.position > rival.end - rival.position
                else (rival, note)
            )
            chosen[slot] = keep
            if keep is rival and free not in chosen and drop.end * slots > free + 0.3:
                chosen[free] = drop
            continue
        chosen[slot] = note
    order = sorted(chosen)
    out: list[_Placed] = []
    for i, slot in enumerate(order):
        note = chosen[slot]
        following = order[i + 1] / slots if i + 1 < len(order) else None
        end = max(round(note.end * slots), slot + 1) / slots
        if following is not None and (end > following or following - end <= 0.5):
            end = following
        out.append(_Placed(slot / slots, end, note.pitch, note.velocity))
    joined: list[_Placed] = []
    for note in out:
        # A corcheas, dos ataques seguidos de la misma nota dentro del pulso son uno.
        if (
            slots == 2
            and joined
            and joined[-1].pitch == note.pitch
            and joined[-1].end == note.position
            and note.position % pulse
            and note.end - note.position <= 0.5
        ):
            joined[-1].end = note.end
            continue
        joined.append(note)
    return joined


def _skyline(notes: Sequence[Note], grid: BeatGrid, start: float, end: float) -> list[_Placed]:
    """La voz más aguda de un acompañamiento, para cubrir un hueco de la melodía."""
    slots: dict[int, _Placed] = {}
    for n in notes:
        position = grid.beat_position(n["onset"])
        slot = round(position * 2)
        if not start <= slot / 2 < end or n["pitch_midi"] < 55:
            continue
        rival = slots.get(slot)
        if rival is None or n["pitch_midi"] > rival.pitch:
            slots[slot] = _Placed(
                slot / 2, grid.beat_position(n["offset"]), n["pitch_midi"], n.get("velocity", 70)
            )
    out: list[_Placed] = []
    for slot in sorted(slots):
        note = slots[slot]
        if out and note.pitch < out[-1].pitch - 7 and note.position < out[-1].end:
            continue  # nota interior mientras la de arriba sigue sonando
        if out:
            out[-1].end = note.position if note.position - out[-1].position < 4 else out[-1].end
        note.end = max(note.position + 0.5, min(note.end, end))
        out.append(note)
    return out


def build_melody(
    sources: Sources, options: ArrangeOptions, grid: BeatGrid, key: tuple[str, str] | None
) -> list[_Placed]:
    if options.melody == "none":
        return []
    slots = _LEVEL[options.level].slots
    end = max(grid.beat_position(n["offset"]) for n in sources.harmony() or sources.voice)
    if options.melody == "guitar":
        if not (sources.lead or sources.guitar):
            raise ArrangementError("There is no transcribed guitar to take the melody from")
        return _skyline(sources.lead or sources.guitar, grid, 0.0, end)
    if not sources.voice:
        raise ArrangementError("There is no voice track to take the melody from")
    pulse = 1.5 if grid.compound else 1.0
    line = _to_grid(clean_melody(sources.voice, grid, key), slots, options.level == "medium", pulse)
    if options.melody == "voice" or not line:
        return line
    fill = sources.lead or sources.guitar or sources.piano
    edges = [0.0, *(v for n in line for v in (n.position, n.end)), end]
    out = list(line)
    for left, right in zip(edges[::2], edges[1::2], strict=True):
        if right - left >= FILL_GAP:
            low, high = (left + 0.5 if left else 0.0), right - 0.5
            out += [n for n in _skyline(fill, grid, low, high)]
    return sorted(out, key=lambda n: n.position)


def _register(line: list[_Placed], floor: int) -> None:
    """Sube octavas enteras hasta dejar sitio al acompañamiento."""
    if not line:
        return
    weighted = sorted(n.pitch for n in line for _ in range(max(1, round((n.end - n.position) * 4))))
    shift = 0
    while weighted[len(weighted) // 2] + shift < floor:
        shift += 12
    for note in line:
        note.pitch += shift
        while note.pitch > 96:
            note.pitch -= 12


# ---------------------------------------------------------------- acordes


def _in_range(pitch_class: int, low: int) -> int:
    """Primera nota de esa clase a partir de `low`."""
    return low + (pitch_class - low) % 12


def voice_chord(
    chord: Chord, style: str, heard: Sequence[int] = (), full: bool = True
) -> list[int]:
    """Notas del acorde para la mano derecha, sin melodía encima.

    `simple`: tríada en estado fundamental (do = do mi sol). `standard`: con la quinta abajo (do =
    sol do mi), que es la posición cómoda y la que menos se mueve. `original`: las notas que de
    verdad suenan en la grabación.
    """
    if style == "original" and len({p % 12 for p in heard}) >= 3:
        return sorted(heard)
    if style == "simple":
        tones = chord.triad().tones
        root = _in_range(tones[0], 57)
        return [root + (t - tones[0]) % 12 for t in tones]
    tones = chord.tones if full else chord.triad().tones
    fifth = _in_range(tones[2], 55)
    return sorted(fifth + (t - tones[2]) % 12 for t in tones)


def heard_voicing(chord: Chord, notes: Sequence[Note], grid: BeatGrid) -> list[int]:
    """Las alturas del acorde que más suenan en la grabación, en una posición tocable."""
    weight: dict[int, float] = {}
    for n in notes:
        start, end = grid.beat_position(n["onset"]), grid.beat_position(n["offset"])
        overlap = min(end, chord.end) - max(start, chord.start)
        if overlap > 0.1 and 52 <= n["pitch_midi"] <= 76 and n["pitch_midi"] % 12 in chord.tones:
            weight[n["pitch_midi"]] = weight.get(n["pitch_midi"], 0.0) + overlap
    best: tuple[float, list[int]] = (0.0, [])
    for low in weight:
        window = {p: w for p, w in weight.items() if low <= p <= low + HAND_SPAN}
        top = sorted(window, key=lambda p: window[p], reverse=True)
        chosen: list[int] = []
        for p in top:
            if len(chosen) < 4 and p % 12 not in {c % 12 for c in chosen}:
                chosen.append(p)
        score = sum(window[p] for p in chosen) * (1 + len(chosen))
        if score > best[0]:
            best = (score, sorted(chosen))
    return best[1]


def _below(shape: Sequence[int], melody: int, count: int) -> list[int]:
    """Baja el acorde bajo la melodía y se queda con lo que alcanza la mano."""
    if count <= 0:
        return []
    classes = [p % 12 for p in shape if p % 12 != melody % 12]
    candidates = sorted((melody - 1 - (melody - 1 - c) % 12 for c in classes), reverse=True)
    # Pegado a la melodía ensucia: segundas sólo si no hay otra cosa.
    clear = [p for p in candidates if melody - p >= 3] or candidates
    # La fundamental ya está en la izquierda: con una sola nota se prefiere la tercera.
    third = [p for p in clear if p % 12 == shape_third(shape) and melody - p <= EASY_REACH]
    return third if count == 1 and third else clear[:count]


def shape_third(shape: Sequence[int]) -> int:
    """Clase de la tercera (o cuarta o segunda) de una tríada colocada por `voice_chord`."""
    classes = sorted({p % 12 for p in shape})
    for root in classes:
        inside = {(c - root) % 12 for c in classes}
        if 7 in inside:
            return next(((root + i) % 12 for i in (4, 3, 5, 2) if i in inside), root)
    return classes[len(classes) // 2]


# ---------------------------------------------------------------- mano izquierda


def _pattern(
    kind: str,
    chord: Chord,
    level: str,
    meter: int,
    chords_above: bool,
    low: int,
    compound: bool = False,
) -> list[tuple[float, float, list[int]]]:
    """Figura de un compás: (pulso, duración, notas).

    La mano no se mueve dentro del acorde: todo cabe entre la tónica y su octava. Sólo el arpegio
    difícil la pasa, nota a nota.
    """
    root = _in_range(chord.root, low)
    up = root + 12
    tones = chord.triad().tones
    fifth, third = root + (tones[2] - tones[0]) % 12, root + (tones[1] - tones[0]) % 12
    fast = level in ("hard", "original")
    # Una tercera tan grave emborrona; si la derecha ya la toca, sobra.
    inner = [fifth] if level == "easy" or (chords_above and third < 45) else [third, fifth]
    if compound:
        return _compound_pattern(kind, level, root, third, fifth, inner)
    if meter == 3 and not fast and kind != "arpeggio":  # vals: bajo y dos partes débiles
        weak = {"root": [], "octaves": [up], "octaves_chords": [*inner, up]}[kind]
        if kind == "root" or (kind == "octaves" and level == "easy"):
            return [(0.0, 3.0, [root, *weak])]
        return [(0.0, 1.0, [root]), (1.0, 1.0, weak), (2.0, 1.0, weak)]
    if kind == "root":
        if level == "easy":
            return [(0.0, float(meter), [root])]
        step = 1.0 if fast else 2.0
        return [(b, step, [root]) for b in _steps(meter, step)]
    if kind == "octaves":
        if level == "easy":
            return [(0.0, float(meter), [root, up])]
        step = 0.5 if fast else 1.0
        return [(b, step, [up if i % 2 else root]) for i, b in enumerate(_steps(meter, step))]
    if kind == "octaves_chords":
        if level == "easy":
            return [
                (b, 2.0, [*inner, up] if i % 2 else [root])
                for i, b in enumerate(_steps(meter, 2.0))
            ]
        if not fast:
            return [
                (b, 1.0, [*inner, up] if i % 2 else [root])
                for i, b in enumerate(_steps(meter, 1.0))
            ]
        return [(b, 0.5, inner if i % 2 else [root, up]) for i, b in enumerate(_steps(meter, 0.5))]
    if level == "easy":
        turn = [root, fifth, up, fifth]
        return [(b, 1.0, [turn[i % 4]]) for i, b in enumerate(_steps(meter, 1.0))]
    turn = (
        [root, fifth, up, third + 12, fifth + 12, third + 12, up, fifth]
        if fast
        else [root, fifth, up, fifth, third, fifth, up, fifth]
    )
    return [(b, 0.5, [turn[i % 8]]) for i, b in enumerate(_steps(meter, 0.5))]


def _compound_pattern(
    kind: str, level: str, root: int, third: int, fifth: int, inner: list[int]
) -> list[tuple[float, float, list[int]]]:
    """Las mismas figuras en 6/8: dos pulsos de tres corcheas."""
    up = root + 12
    fast = level in ("hard", "original")
    if kind == "arpeggio":
        if level == "easy":
            return [(0.0, 1.0, [root]), (1.0, 0.5, [fifth]), (1.5, 1.0, [up]), (2.5, 0.5, [fifth])]
        turn = (
            [root, fifth, up, third + 12, up, fifth]
            if fast
            else [root, third, fifth, up, fifth, third]
        )
        return [(i / 2, 0.5, [pitch]) for i, pitch in enumerate(turn)]
    if level == "easy" and kind != "octaves_chords":
        return [(0.0, 3.0, [root] if kind == "root" else [root, up])]
    if kind == "root":
        return [(0.0, 1.5, [root]), (1.5, 1.5, [root])]
    if kind == "octaves":
        if fast:
            return [(i / 2, 0.5, [up if i % 3 else root]) for i in range(6)]
        return [(0.0, 1.5, [root]), (1.5, 1.5, [up])]
    if fast:
        return [(i / 2, 0.5, inner if i % 3 else [root, up]) for i in range(6)]
    return [(0.0, 1.5, [root]), (1.5, 1.5, [*inner, up])]


def _steps(meter: int, step: float) -> list[float]:
    return [i * step for i in range(int(meter / step + 1e-6))]


def _spans(chords: Sequence[Chord], grid: BeatGrid) -> list[tuple[float, float, Chord]]:
    """Cada acorde partido en sus compases: el patrón vuelve a empezar en cada uno."""
    out = []
    for chord in chords:
        start = chord.start
        while start < chord.end - 1e-6:
            offset = grid.locate(start)[1] - 1
            stop = min(chord.end, start + max(1.0, grid.bar - offset))
            out.append((start, stop, chord))
            start = stop
    return out


def pattern_left(options: ArrangeOptions, chords: Sequence[Chord], grid: BeatGrid) -> list[_Placed]:
    out: list[_Placed] = []
    above = options.right in ("chords", "melody_chords")
    # Con acordes fijos en la derecha (desde sol3) la izquierda baja para no pisarlos.
    low = 36 if options.right == "chords" else 40
    for start, stop, chord in _spans(chords, grid):
        for offset, length, pitches in _pattern(
            options.left, chord, options.level, grid.bar, above, low, grid.compound
        ):
            position = start + offset
            if position >= stop - 1e-6:
                break
            strong = offset == 0
            for pitch in pitches:
                out.append(
                    _Placed(
                        position, min(stop, position + length), pitch, 72 if strong else 60, LEFT
                    )
                )
    return out


def bass_left(
    sources: Sources, options: ArrangeOptions, chords: Sequence[Chord], grid: BeatGrid
) -> list[_Placed]:
    """La línea real del bajo; donde no toca, la nota más grave del piano o la tónica."""
    low_piano = [n for n in sources.piano if n["pitch_midi"] <= 52]
    slots = {"easy": 1, "medium": 2}.get(options.level, 4)
    skip = 2  # en «fácil», una nota cada dos negras; en 6/8, una por pulso
    if grid.compound and options.level == "easy":
        slots, skip = 2, 3
    out: list[_Placed] = []
    for start, stop, chord in _spans(chords, grid):
        found: dict[int, _Placed] = {}
        for origin in (sources.bass, low_piano):
            for n in origin:
                position = grid.beat_position(n["onset"])
                slot = round(position * slots)
                if not start - 1e-6 <= slot / slots < stop - 1e-6:
                    continue
                if options.level == "easy" and (slot - round(start * slots)) % skip:
                    continue
                pitch = n["pitch_midi"]
                rival = found.get(slot)
                if rival is None or pitch < rival.pitch:
                    found[slot] = _Placed(
                        slot / slots, grid.beat_position(n["offset"]), pitch, 72, LEFT
                    )
            if found:
                break
        first = round(start * slots)
        if not found or min(found) - first > slots:
            found[first] = _Placed(start, stop, _in_range(chord.root, 28), 72, LEFT)
        order = sorted(found)
        for i, slot in enumerate(order):
            note = found[slot]
            following = order[i + 1] / slots if i + 1 < len(order) else stop
            note.end = following if following - note.end < 1.0 else round(note.end * 2) / 2
            note.end = max(note.end, note.position + 1 / slots)
            out.append(note)
    return out


# ---------------------------------------------------------------- piano de la grabación


def _without_ghosts(notes: Sequence[Note], chords: Sequence[Chord], grid: BeatGrid) -> list[Note]:
    """Sin los toques de menos de una décima ajenos al acorde, que son ruido de la separación."""
    out = []
    for note in notes:
        chord = chord_at(chords, grid.beat_position(note["onset"]) + 0.1)
        foreign = chord is not None and note["pitch_midi"] % 12 not in chord.tones
        if not (foreign and note["offset"] - note["onset"] < 0.1):
            out.append(note)
    return out


def _piano_hands(sources: Sources, grid: BeatGrid) -> list[_Placed]:
    notes = [
        _Note(n, grid.beat_position(n["onset"]), grid.beat_position(n["offset"]), n["pitch_midi"])
        for n in sorted(sources.piano, key=lambda n: (n["onset"], n["pitch_midi"]))
    ]
    if notes:
        assign_hands(notes)
    return [
        _Placed(n.position, n.end, n.pitch, int(n.source.get("velocity", 80)), n.hand)
        for n in notes
    ]


def thin_out(notes: Sequence[_Placed], level: str, compound: bool = False) -> list[_Placed]:
    """Simplifica lo tocado: rejilla más gruesa y menos notas por mano, sin perder los extremos."""
    if level == "original":
        return list(notes)
    slots, sizes = {
        "easy": (1, {RIGHT: 2, LEFT: 1}),
        "medium": (2, {RIGHT: 3, LEFT: 2}),
        "hard": (4, {RIGHT: 4, LEFT: 3}),
    }[level]
    if compound:
        slots = max(2, slots)
    out: list[_Placed] = []
    for hand in (RIGHT, LEFT):
        groups: dict[int, dict[int, _Placed]] = {}
        for note in notes:
            if note.hand != hand:
                continue
            slot = round(note.position * slots)
            if level == "easy" and abs(note.position * slots - slot) > 0.3:
                continue
            rival = groups.setdefault(slot, {}).get(note.pitch)
            if rival is None or rival.end < note.end:
                groups[slot][note.pitch] = note
        order = sorted(groups)
        for i, slot in enumerate(order):
            pitches = sorted(groups[slot], reverse=hand == RIGHT)
            keep = [p for p in pitches if abs(p - pitches[0]) <= HAND_SPAN]
            # Primero la línea exterior y después la nota más separada de ella.
            keep = [keep[0], *sorted(keep[1:], key=lambda p: -abs(p - keep[0]))][: sizes[hand]]
            following = order[i + 1] / slots if i + 1 < len(order) else None
            for pitch in keep:
                note = groups[slot][pitch]
                end = max(round(note.end * slots), slot + 1) / slots
                if level == "easy" and following is not None:
                    end = min(max(end, following), following)
                out.append(_Placed(slot / slots, end, pitch, note.velocity, hand))
    return out


# ---------------------------------------------------------------- mano derecha


def _chord_attacks(
    options: ArrangeOptions, sources: Sources, chords: Sequence[Chord], grid: BeatGrid
) -> list[tuple[float, float, Chord]]:
    """Dónde se tocan los acordes cuando la derecha sólo acompaña."""
    out = []
    played: set[int] = set()
    if options.level == "original":
        ordered = sorted(
            (n for n in sources.piano + sources.guitar if n["pitch_midi"] > 52),
            key=lambda n: n["onset"],
        )
        items = [_Note(n, grid.beat_position(n["onset"]), 0.0, n["pitch_midi"]) for n in ordered]
        for group in _clusters(items, 0.035):
            if len({n.pitch for n in group}) >= 2:
                played.add(round(sum(n.position for n in group) / len(group) * 2))
    for start, stop, chord in _spans(chords, grid):
        if options.level == "original":
            inside = [s / 2 for s in sorted(played) if start < s / 2 < stop - 1e-6]
            starts = [start, *inside]
        elif grid.compound and options.level != "easy":
            taps = (0, 1, 1.5, 2.5) if options.level == "hard" else (0, 1.5)
            starts = [start + o for o in taps if start + o < stop - 1e-6]
        elif options.level == "hard":
            # Negras con anticipación: el acompañamiento pop de siempre.
            starts = [start + o for o in (0, 1, 1.5, 2.5, 3) if start + o < stop - 1e-6]
        else:
            step = 4.0 if options.level == "easy" else 1.0
            starts = [
                start + o for o in _steps(max(1, round(stop - start)), min(step, stop - start))
            ]
        for i, position in enumerate(starts):
            out.append((position, starts[i + 1] if i + 1 < len(starts) else stop, chord))
    return out


def chords_right(
    options: ArrangeOptions, sources: Sources, chords: Sequence[Chord], grid: BeatGrid
) -> list[_Placed]:
    full = options.level != "easy"
    heard = {
        c: heard_voicing(c, sources.piano + sources.guitar, grid)
        if options.chords == "original"
        else []
        for c in chords
    }
    return [
        _Placed(position, end, pitch, 66)
        for position, end, chord in _chord_attacks(options, sources, chords, grid)
        for pitch in voice_chord(chord, options.chords, heard[chord], full)
    ]


def melody_right(
    options: ArrangeOptions,
    sources: Sources,
    melody: list[_Placed],
    chords: Sequence[Chord],
    grid: BeatGrid,
) -> list[_Placed]:
    """Melodía arriba y, si se pide, el acorde debajo en los cambios y en las partes fuertes."""
    out = [_Placed(n.position, n.end, n.pitch, 92) for n in melody]
    if options.right == "melody":
        return out
    level = _LEVEL[options.level]
    every = level.chord_every
    if grid.compound:
        every = 3.0 if options.level == "easy" else 1.5
    elif grid.bar == 3 and every > 1:
        every = 3.0
    onsets = [n.position for n in melody]
    for start, stop, chord in _spans(chords, grid):
        heard = (
            heard_voicing(chord, sources.piano + sources.guitar, grid)
            if options.chords == "original"
            else []
        )
        shape = voice_chord(chord, options.chords, heard, options.level != "easy")
        position = start
        while position < stop - 1e-6:
            window = min(stop, position + every)
            index = bisect_right(onsets, position + 1e-6) - 1
            sounding = index >= 0 and melody[index].end > position + 1e-6
            if sounding and onsets[index] >= position - 1e-6:
                target, note = position, melody[index]
            else:
                # Con la melodía sujeta o a punto de entrar, el acorde espera a su ataque.
                nearby = index + 1 < len(melody) and onsets[index + 1] < min(window, position + 1.0)
                if nearby and (sounding or onsets[index + 1] <= position + 0.5):
                    target, note = onsets[index + 1], melody[index + 1]
                elif sounding:
                    target, note = position, melody[index]
                else:
                    until = min([window, *(o for o in onsets if o > position)])
                    out += [
                        _Placed(position, until, p, 62)
                        for p in _near(shape, melody, index)[-(level.under + 1) :]
                    ]
                    position = window
                    continue
            # El acorde que entra con la melodía sujeta dura hasta el ataque siguiente.
            later = min([window, *(o for o in onsets if o > target + 1e-6)])
            end = later if target > note.position + 1e-6 else note.end
            for pitch in _below(shape, note.pitch, level.under):
                out.append(_Placed(target, max(end, target + 0.25), pitch, 62))
            position = window
    return out


def _near(shape: Sequence[int], melody: list[_Placed], index: int) -> list[int]:
    """El acorde solo, justo por debajo de las notas de melodía que lo rodean."""
    around = [n.pitch for n in melody[index + 1 : index + 3]] or [76]
    shifted = [[p + 12 * k for p in shape] for k in (-1, 0, 1)]
    below = [s for s in shifted if s[-1] < min(around)]
    return below[-1] if below else shifted[0]


def original_right(
    options: ArrangeOptions, piano: list[_Placed], melody: list[_Placed]
) -> list[_Placed]:
    """La derecha del piano grabado, con la melodía encima si se pide."""
    if not melody:
        return piano
    under = _LEVEL[options.level].under
    onsets = [n.position for n in melody]
    out = [_Placed(n.position, n.end, n.pitch, 92) for n in melody]
    taken: dict[float, int] = {}
    for note in sorted(piano, key=lambda n: (n.position, -n.pitch)):
        index = bisect_right(onsets, note.position + 0.1) - 1
        if index < 0 or melody[index].end <= note.position + 0.1:
            nxt = melody[index + 1].position if index + 1 < len(melody) else None
            if nxt is not None and note.end > nxt:
                note.end = max(nxt, note.position + 0.25)
            out.append(note)
            continue
        top = melody[index].pitch
        if not top - HAND_SPAN <= note.pitch < top - 1:
            continue
        key = round(note.position * 4) / 4
        if taken.get(key, 0) < under:
            taken[key] = taken.get(key, 0) + 1
            note.end = min(note.end, melody[index].end)
            out.append(note)
    return out


# ---------------------------------------------------------------- todo junto


def _gather_left(
    notes: list[_Placed], chords: Sequence[Chord], grid: BeatGrid, always: bool
) -> list[_Placed]:
    """Sube los graves lejanos para que la izquierda no salga de una octava en cada acorde.

    Sin `always`, sólo donde el salto no da tiempo: más de una octava en media negra o menos.
    """
    for start, stop, _ in _spans(chords, grid):
        inside = sorted(
            (n for n in notes if start - 1e-6 <= n.position < stop - 1e-6),
            key=lambda n: n.position,
        )
        rushed = any(
            abs(a.pitch - b.pitch) > HAND_SPAN and b.position - a.position <= FAST_JUMP
            for i, a in enumerate(inside)
            for b in inside[i + 1 : i + 9]
        )
        if not (always or rushed):
            continue
        top = max((n.pitch for n in inside), default=0)
        for note in inside:
            while note.pitch < top - HAND_SPAN:
                note.pitch += 12
    return notes


def _within_reach(notes: list[_Placed], hand: int) -> list[_Placed]:
    """Lo que suena a la vez en una mano cabe en una octava, contando las notas sujetas."""
    side = -1 if hand == RIGHT else 1  # manda la voz exterior: melodía o bajo
    attacks: dict[float, list[_Placed]] = {}
    for note in notes:
        attacks.setdefault(round(note.position, 3), []).append(note)
    out: list[_Placed] = []
    for position in sorted(attacks):
        group = sorted(attacks[position], key=lambda n: side * n.pitch)
        held = [n for n in out[-24:] if n.end > position + 1e-6]
        if hand == RIGHT and held:
            line = max(held, key=lambda n: n.pitch)
            if line.pitch > group[0].pitch:  # la melodía sigue sujeta: no se corta
                group = [n for n in group if line.pitch - n.pitch <= HAND_SPAN]
        if not group:
            continue
        group = [n for n in group if abs(n.pitch - group[0].pitch) <= HAND_SPAN]
        low, high = min(n.pitch for n in group), max(n.pitch for n in group)
        for note in sorted(held, key=lambda n: side * n.pitch):
            if max(high, note.pitch) - min(low, note.pitch) > HAND_SPAN:
                note.end = position
            else:
                low, high = min(low, note.pitch), max(high, note.pitch)
        out += group
    return out


def _separate_hands(notes: list[_Placed]) -> list[_Placed]:
    """Sin notas repetidas ni la izquierda por encima de la derecha."""
    unique: dict[tuple[float, int], _Placed] = {}
    for note in sorted(notes, key=lambda n: (n.hand, -n.velocity)):
        unique.setdefault((round(note.position, 3), note.pitch), note)
    right = sorted((n for n in unique.values() if n.hand == RIGHT), key=lambda n: n.position)
    out = list(right)
    starts = [n.position for n in right]
    for note in (n for n in unique.values() if n.hand == LEFT):
        last = bisect_right(starts, note.position + 1e-6)
        over = [n.pitch for n in right[max(0, last - 12) : last] if n.end > note.position + 1e-6]
        if not over or note.pitch < min(over):
            out.append(note)
    # Una tecla no se puede volver a tocar sin soltarla.
    previous: dict[int, _Placed] = {}
    for note in sorted(out, key=lambda n: n.position):
        held = previous.get(note.pitch)
        if held is not None and held.end > note.position:
            held.end = note.position
        previous[note.pitch] = note
    return [n for n in out if n.end - n.position > 0.02]


@dataclass
class Arrangement:
    events: list[MusicalEvent]
    chords: list[dict[str, Any]]  # measure, beat, root, quality, bass
    n_notes: int
    skip: int = 0  # compases del principio que no se imprimen


def chord_symbols(chords: Sequence[Chord], grid: BeatGrid, skip: int = 0) -> list[dict[str, Any]]:
    out = []
    for chord in chords:
        measure, beat = grid.locate(chord.start)
        out.append(
            {
                "measure": measure - skip,
                "beat": round(beat, 3),
                "root": chord.root,
                "quality": chord.quality,
                "bass": chord.bass,
            }
        )
    return out


def arrange(
    sources: Sources,
    options: ArrangeOptions,
    grid: BeatGrid,
    track_id: str,
    key: tuple[str, str] | None = None,
    chords: Sequence[Chord] | None = None,
) -> Arrangement:
    """Arreglo completo. La rejilla debe venir ya ajustada con `refine_grid`."""
    if not sources.harmony():
        raise ArrangementError("Transcribe the song (or its piano) first")
    if "original" in (options.left, options.right) and not sources.piano:
        raise ArrangementError("There is no transcribed piano to take the original part from")
    sources = replace(sources, piano=fuse_repeated_bass(sources.piano, grid))
    if chords is None:
        chords = detect_chords(sources.harmony(), grid, key)
    sources.piano = _without_ghosts(sources.piano, chords, grid)
    melody = build_melody(sources, options, grid, key)
    piano = _piano_hands(sources, grid) if "original" in (options.left, options.right) else []

    if options.right == "original":
        _register(melody, 60)
        right = thin_out([n for n in piano if n.hand == RIGHT], options.level, grid.compound)
        right = original_right(options, right, melody)
    elif options.right == "chords":
        right = chords_right(options, sources, chords, grid)
    else:
        _register(melody, 67 if options.right == "melody_chords" else 60)
        right = melody_right(options, sources, melody, chords, grid)

    if options.left == "original":
        # Si la derecha ya no hace el acompañamiento, la izquierda recoge lo que quede a su alcance.
        reach = LEFT if options.right == "original" else None
        part = [n for n in piano if n.hand == reach or (reach is None and n.pitch < 60)]
        for note in part:
            note.hand = LEFT
        left = thin_out(part, options.level, grid.compound)
    elif options.left == "bass":
        left = bass_left(sources, options, chords, grid)
    else:
        left = pattern_left(options, chords, grid)

    if options.level != "original":  # «original» es lo que se tocó, quepa o no en la mano
        if options.left in ("original", "bass"):
            always = options.left == "original" and options.level != "hard"
            left = _gather_left(left, chords, grid, always)
        left, right = _within_reach(left, LEFT), _within_reach(right, RIGHT)
    placed = _separate_hands(right + left)
    if not placed:
        raise ArrangementError("This combination leaves no notes to play")
    provenance = Provenance(
        model=ARRANGER, model_version=ARRANGER_VERSION, generated_at=datetime.now(UTC)
    )
    notes = [
        {
            "onset": max(0.0, grid.position_to_seconds(n.position)),
            "offset": max(0.02, grid.position_to_seconds(n.end)),
            "pitch_midi": n.pitch,
            "velocity": n.velocity,
            "hand": n.hand,
        }
        for n in placed
    ]
    events = notate_piano(notes, grid, track_id, provenance)
    skip = min((e.measure or 0) for e in events) - 1
    for event in events:
        event.measure = (event.measure or 0) - skip
    first = min(e.time_seconds for e in events)
    header = grid_events(grid, track_id, provenance)
    for event in header:
        event.time_seconds = min(first, max(0.0, event.time_seconds))
    symbols = [c for c in chord_symbols(chords, grid, skip) if c["measure"] >= 1]
    return Arrangement(header + events, symbols, len(events), skip)


__all__ = [
    "ArrangeOptions",
    "Arrangement",
    "ArrangementError",
    "Sources",
    "arrange",
    "chord_at",
    "chord_symbols",
    "clean_melody",
    "voice_chord",
]
