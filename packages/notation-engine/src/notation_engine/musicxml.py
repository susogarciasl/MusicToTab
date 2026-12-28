"""Conversión del esquema interno a MusicXML 3.1 partwise (§6.5, F2.4).

Soporta partes afinadas (clave de Fa para bajo, de Sol para el resto), piano en dos pentagramas
unidos por llave (Sol/derecha y Fa/izquierda), percusión (clave de percusión, notas sin altura,
cabezas en X), pentagrama de tablatura opcional (string/fret) y coloreado de notas por confianza
para el mapa de calor del editor (F2.12).
"""

import math
from dataclasses import dataclass, field
from typing import Any
from xml.etree import ElementTree as ET

from music_schema import EventType, MusicalEvent

from notation_engine.drum_notation import DRUM_STAFF, drum_position
from notation_engine.measures import (
    TPB,
    Chord,
    Measure,
    NoteToken,
    Rest,
    assign_voices,
    build_measures,
    duration_spec,
    tokens_from_events,
    validate_measures,
)
from notation_engine.pitch import (
    key_alterations,
    key_fifths,
    midi_from_name,
    spell_class,
    spell_pitch,
)
from notation_engine.quantize import bar_beats, is_compound
from notation_engine.tablature import string_family

DIVISIONS = TPB

PART_NAMES = {"bass": "Bajo", "drums": "Batería", "guitar": "Guitarra", "piano": "Piano"}
DEFAULT_TUNINGS = {"bass": ["E1", "A1", "D2", "G2"], "guitar": ["E2", "A2", "D3", "G3", "B3", "E4"]}
ACCIDENTAL_NAMES = {
    2: "double-sharp", 1: "sharp", 0: "natural", -1: "flat", -2: "flat-flat"
}  # fmt: skip


@dataclass
class PartSpec:
    instrument: str
    events: list[MusicalEvent]
    name: str | None = None
    tuning: list[str] | None = None
    key: tuple[str, str] | None = None  # (tónica, modo)
    include_tab: bool = False
    extra: dict[str, Any] = field(default_factory=dict)


def _grid_from_events(events: list[MusicalEvent]) -> tuple[float, int, int]:
    tempo, num, den = 120.0, 4, 4
    for ev in events:
        if ev.type == EventType.TEMPO and ev.bpm:
            tempo = float(ev.bpm)
        elif ev.type == EventType.TIME_SIGNATURE and ev.numerator and ev.denominator:
            num, den = int(ev.numerator), int(ev.denominator)
    return tempo, num, den


def _pickup(events: list[MusicalEvent], bar: int) -> tuple[int, float, float | None]:
    """(primer compás, offset de anacrusa en pulsos, longitud del compás de anacrusa o None)."""
    beats0 = [
        ev.beat
        for ev in events
        if ev.measure == 0
        and ev.beat is not None
        and ev.type in (EventType.NOTE, EventType.DRUM_HIT)
    ]
    if not beats0:
        return 1, 0.0, None
    first_beat = min(beats0)
    offset = math.floor((first_beat - 1) * 4) / 4
    return 0, offset, bar - offset


def confidence_color(value: float | None) -> str | None:
    """Verde (≥0,85) → ámbar (≥0,6) → naranja (≥0,35) → rojo."""
    if value is None:
        return None
    v = max(0.0, min(1.0, value))
    if v >= 0.85:
        return "#1a9850"
    if v >= 0.6:
        return "#e0a000"
    if v >= 0.35:
        return "#f46d43"
    return "#d73027"


def _sub(parent: ET.Element, tag: str, text: str | None = None, **attrs: str | None) -> ET.Element:
    el = ET.SubElement(parent, tag, {k: v for k, v in attrs.items() if v is not None})
    if text is not None:
        el.text = text
    return el


def _ticks(ticks: int) -> int:
    return max(1, int(ticks))


def _part_name(instrument: str) -> str:
    if _is_piano_instrument(instrument):
        return PART_NAMES["piano"]
    return PART_NAMES.get(instrument, instrument)


def _is_piano_instrument(instrument: str) -> bool:
    """Reconoce las familias de piano que devuelven los distintos motores."""

    normalized = instrument.strip().lower().replace("-", "_").replace(" ", "_")
    return "piano" in normalized


def _piano_staves(tokens: list[NoteToken], split_midi: int = 60) -> list[list[NoteToken]]:
    """Tokens de cada pentagrama (derecha, izquierda). Los eventos sin mano asignada —versiones
    antiguas o editadas— se reparten por altura y sus voces se deducen del solape."""
    pending = [t for t in tokens if t.staff is None]
    pitches = sorted(t.pitch_midi or 0 for t in pending)
    if len(pending) == len(tokens) and pitches:
        # Si todo cae a un lado del corte, la mediana evita dejar una mano vacía.
        if pitches[0] >= split_midi or pitches[-1] < split_midi:
            split_midi = pitches[len(pitches) // 2]
    staves = []
    for staff in (1, 2):
        own = [
            t for t in pending if ((t.pitch_midi or 0) >= split_midi) == (staff == 1)
        ]
        known = [t for t in tokens if t.staff == staff]
        staves.append(assign_voices(own + known) if own else known)
    return staves


def events_to_musicxml(
    parts: list[PartSpec],
    title: str | None = None,
    color_by_confidence: bool = False,
    software: str = "MusicToTab",
) -> str:
    root = ET.Element("score-partwise", version="3.1")
    if title:
        _sub(_sub(root, "work"), "work-title", title)
    ident = _sub(root, "identification")
    _sub(_sub(ident, "encoding"), "software", software)
    part_list = _sub(root, "part-list")

    prepared: list[tuple[str, PartSpec]] = []
    for index, spec in enumerate(parts, start=1):
        part_id = f"P{index}"
        score_part = _sub(part_list, "score-part", id=part_id)
        _sub(score_part, "part-name", spec.name or _part_name(spec.instrument))
        if spec.instrument == "drums":
            for pos in DRUM_STAFF.values():
                inst = _sub(score_part, "score-instrument", id=f"{part_id}-I{pos.midi}")
                _sub(inst, "instrument-name", pos.label)
            for pos in DRUM_STAFF.values():
                mi = _sub(score_part, "midi-instrument", id=f"{part_id}-I{pos.midi}")
                _sub(mi, "midi-channel", "10")
                _sub(mi, "midi-unpitched", str(pos.midi + 1))
        prepared.append((part_id, spec))

    layouts = [_layout(spec) for _, spec in prepared]
    n_measures = max((lay["n_measures"] for lay in layouts), default=1)

    for (part_id, spec), lay in zip(prepared, layouts, strict=True):
        part = _sub(root, "part", id=part_id)
        staves = [
            build_measures(
                tokens, lay["bar"], n_measures, lay["first_measure"], lay["pickup_length"],
                lay["pulse"],
            )
            for tokens in lay["staves"]
        ]
        problems = [p for measures in staves for p in validate_measures(measures)]
        if problems:
            raise ValueError("Compases inconsistentes: " + "; ".join(problems[:5]))
        _write_part(part, part_id, spec, lay, staves, color_by_confidence)

    ET.indent(root, space="  ")
    body = ET.tostring(root, encoding="unicode")
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE score-partwise PUBLIC "-//Recordare//DTD MusicXML 3.1 Partwise//EN" '
        '"http://www.musicxml.org/dtds/partwise.dtd">\n' + body + "\n"
    )


def _layout(spec: PartSpec) -> dict[str, Any]:
    tempo, numerator, denominator = _grid_from_events(spec.events)
    bar = bar_beats(numerator, denominator)
    first_measure, pickup_offset, pickup_length = _pickup(spec.events, bar)
    tokens = tokens_from_events(spec.events, bar, first_measure, pickup_offset)
    if _is_piano_instrument(spec.instrument):
        staves = _piano_staves(tokens)
    elif spec.instrument != "drums":
        staves = [assign_voices(tokens)]
    else:
        staves = [tokens]
    last_end = max((t.end for t in tokens), default=0)  # ticks
    measure_ticks = bar * TPB
    if pickup_length is not None:
        after_pickup = max(0, last_end - int(round(pickup_length * TPB)))
        n_measures = 1 + max(1, math.ceil(after_pickup / measure_ticks))
    else:
        n_measures = max(1, math.ceil(last_end / measure_ticks))
    fifths = key_fifths(*spec.key) if spec.key else 0
    return {
        "tempo": tempo,
        "numerator": numerator,
        "bar": bar,
        "pulse": TPB * 3 // 2 if is_compound(numerator, denominator) else TPB,
        "denominator": denominator,
        "first_measure": first_measure,
        "pickup_length": pickup_length,
        "staves": staves,
        "n_measures": n_measures,
        "fifths": fifths,
        "mode": spec.key[1] if spec.key else "major",
    }


@dataclass
class _VoiceCtx:
    part_id: str
    is_drums: bool
    written_shift: int
    fifths: int
    key_alts: dict[str, int]
    color_by_confidence: bool
    pulse: int = TPB  # ticks por pulso: negra, o negra con puntillo en 6/8


def _write_part(
    part: ET.Element,
    part_id: str,
    spec: PartSpec,
    lay: dict[str, Any],
    staves: list[list[Measure]],
    color_by_confidence: bool,
) -> None:
    is_drums = spec.instrument == "drums"
    tuning = spec.tuning or DEFAULT_TUNINGS.get(string_family(spec.instrument) or "")
    has_tab = spec.include_tab and not is_drums and tuning is not None
    written_shift = 12 if string_family(spec.instrument) else 0  # suenan una octava abajo
    ctx = _VoiceCtx(
        part_id=part_id,
        is_drums=is_drums,
        written_shift=written_shift,
        fifths=lay["fifths"],
        key_alts=key_alterations(lay["fifths"]),
        color_by_confidence=color_by_confidence,
        pulse=lay["pulse"],
    )

    for index, m in enumerate(staves[0]):
        attrs: dict[str, str | None] = {
            "number": str(m.number),
            "implicit": "yes" if m.implicit else None,
        }
        measure_el = _sub(part, "measure", **attrs)
        if index == 0:
            _write_attributes(measure_el, spec, lay, has_tab, tuning, written_shift)

        measure_ticks = _ticks(m.length)
        written = 0  # voces ya escritas en el compás
        for staff, measures in enumerate(staves, start=1):
            sm = measures[index]
            # Una voz secundaria sin notas en este compás no se escribe.
            voices = [
                v
                for v in sorted(sm.voices)
                if v == min(sm.voices) or any(isinstance(it, Chord) for it in sm.voices[v])
            ]
            sounding = [v for v in voices if any(isinstance(it, Chord) for it in sm.voices[v])]
            if sounding and not is_drums:
                voices = sounding
            accidentals = {} if is_drums else _accidentals(ctx, [sm.voices[v] for v in voices])
            for position, voice in enumerate(voices):
                if written:
                    _sub(_sub(measure_el, "backup"), "duration", str(measure_ticks))
                # Voces de cada pentagrama numeradas de cuatro en cuatro (1-4, 5-8).
                number = voice + 4 * (staff - 1)
                stem = None
                if len(voices) > 1 and not is_drums:
                    stem = "up" if position == 0 else "down"
                _write_voice(
                    measure_el, ctx, sm.voices[voice], number, staff, accidentals, False,
                    measure_ticks, stem, hide_rests=position > 0 and len(staves) > 1,
                    harmonies=None if written else _harmonies(spec, m),
                )
                written += 1
        if has_tab:
            for voice in sorted(m.voices):
                _sub(_sub(measure_el, "backup"), "duration", str(measure_ticks))
                _write_voice(
                    measure_el, ctx, m.voices[voice], voice + len(m.voices), 2, {}, True,
                    measure_ticks,
                )


def _accidentals(ctx: _VoiceCtx, voices: list[list[Chord | Rest]]) -> dict[tuple[int, int], int]:
    """Alteraciones que hay que imprimir en un pentagrama, en orden temporal entre sus voces."""
    state: dict[tuple[str, int], int] = {}
    printed: dict[tuple[int, int], int] = {}
    chords = [it for items in voices for it in items if isinstance(it, Chord)]
    for chord in sorted(chords, key=lambda c: c.position):
        for index, token in enumerate(chord.notes):
            step, alter, octave = spell_pitch(
                (token.pitch_midi or 0) + ctx.written_shift, ctx.fifths
            )
            if chord.tie_stop:
                continue  # la ligadura ya lleva la alteración
            if alter != state.get((step, octave), ctx.key_alts[step]):
                printed[(id(chord), index)] = alter
                state[(step, octave)] = alter
    return printed


HARMONY_KINDS = {
    "maj": ("major", ""),
    "min": ("minor", "m"),
    "7": ("dominant", "7"),
    "maj7": ("major-seventh", "maj7"),
    "min7": ("minor-seventh", "m7"),
    "sus4": ("suspended-fourth", "sus4"),
    "sus2": ("suspended-second", "sus2"),
    "dim": ("diminished", "dim"),
}


def _harmonies(spec: PartSpec, measure: Measure) -> list[tuple[int, dict[str, Any]]]:
    """Acordes de un compás como (tick, acorde), en orden."""
    found = [
        (round((float(c["beat"]) - 1) * TPB), c)
        for c in spec.extra.get("chords") or []
        if c["measure"] == measure.number and c["quality"] in HARMONY_KINDS
    ]
    return sorted(found, key=lambda f: f[0])


def _write_harmony(parent: ET.Element, chord: dict[str, Any], fifths: int, offset: int) -> None:
    harmony = _sub(parent, "harmony", placement="above")

    def note(tag: str, pitch_class: int) -> None:
        step, alter = spell_class(pitch_class, fifths)
        el = _sub(harmony, tag)
        _sub(el, f"{tag}-step", step)
        if alter:
            _sub(el, f"{tag}-alter", str(alter))

    kind, text = HARMONY_KINDS[chord["quality"]]
    note("root", chord["root"])
    _sub(harmony, "kind", kind).set("text", text)
    if chord.get("bass") is not None:
        note("bass", chord["bass"])
    if offset:
        _sub(harmony, "offset", str(offset))
    _sub(harmony, "staff", "1")


BEAM_LEVELS = {"eighth": 1, "16th": 2, "32nd": 3}


def _beams(items: list[Chord | Rest], measure_ticks: int, pulse: int = TPB) -> dict[int, list[str]]:
    """Barras por pulso; sólo corcheas en 4/4 y 2/4 se unen de dos en dos pulsos."""
    kinds = [(duration_spec(it.duration) or ("16th", 0, None)) for it in items]
    levels = [
        BEAM_LEVELS.get(k[0], 0) if isinstance(it, Chord) else 0
        for it, k in zip(items, kinds, strict=True)
    ]
    even = pulse == TPB and measure_ticks % (2 * TPB) == 0

    def window(i: int) -> int:
        pair = items[i].position // (2 * TPB)
        same = [j for j, it in enumerate(items) if it.position // (2 * TPB) == pair]
        plain = all(levels[j] == 1 and kinds[j][:] == ("eighth", 0, None) for j in same)
        return -pair - 1 if even and plain and len(same) == 4 else items[i].position // pulse

    groups: list[list[int]] = []
    for i, level in enumerate(levels):
        if not level:
            continue
        if groups and groups[-1][-1] == i - 1 and window(groups[-1][-1]) == window(i):
            groups[-1].append(i)
        else:
            groups.append([i])
    out: dict[int, list[str]] = {}
    for group in groups:
        if len(group) < 2:
            continue
        for k, i in enumerate(group):
            marks = []
            for level in range(1, levels[i] + 1):
                before = k > 0 and levels[group[k - 1]] >= level
                after = k + 1 < len(group) and levels[group[k + 1]] >= level
                if before and after:
                    marks.append("continue")
                elif after:
                    marks.append("begin")
                elif before:
                    marks.append("end")
                else:
                    marks.append("backward hook" if k else "forward hook")
            out[i] = marks
    return out


def _tuplets(items: list[Chord | Rest]) -> tuple[set[int], set[int], set[int]]:
    """(inicios, finales, miembros de seisillo): un grupo se cierra en cuanto completa pulso.

    Los que son todo silencio no se marcan: sería un corchete sobre nada.
    """
    starts, stops, six = set(), set(), set()
    group: list[int] = []

    def close() -> None:
        if any(isinstance(items[j], Chord) for j in group):
            starts.add(group[0])
            stops.add(group[-1])
        group.clear()

    for i, item in enumerate(items):
        found = duration_spec(item.duration)
        if not (found and found[2]):
            close()
            continue
        group.append(i)
        if (item.position + item.duration) % TPB == 0:
            if len(group) > 3 and all(items[j].duration <= TPB // 3 for j in group):
                six.update(group)
            close()
    close()
    return starts, stops, six


def _write_tuplet(notations: ET.Element, idx: int, starts: set[int], stops: set[int],
                  beamed: bool) -> None:
    if idx in starts:
        _sub(notations, "tuplet", type="start", bracket="no" if beamed else "yes")
    if idx in stops:
        _sub(notations, "tuplet", type="stop")


def _write_attributes(
    measure_el: ET.Element,
    spec: PartSpec,
    lay: dict[str, Any],
    has_tab: bool,
    tuning: list[str] | None,
    written_shift: int,
) -> None:
    attributes = _sub(measure_el, "attributes")
    _sub(attributes, "divisions", str(DIVISIONS))
    key = _sub(attributes, "key")
    _sub(key, "fifths", str(lay["fifths"]))
    _sub(key, "mode", lay["mode"])
    time = _sub(attributes, "time")
    _sub(time, "beats", str(lay["numerator"]))
    _sub(time, "beat-type", str(lay["denominator"]))
    grand_staff = len(lay["staves"]) == 2
    if has_tab or grand_staff:
        _sub(attributes, "staves", "2")
    clef = _sub(attributes, "clef", number="1" if has_tab or grand_staff else None)
    if spec.instrument == "drums":
        _sub(clef, "sign", "percussion")
        _sub(clef, "line", "2")
    elif string_family(spec.instrument) == "bass":
        _sub(clef, "sign", "F")
        _sub(clef, "line", "4")
    else:
        _sub(clef, "sign", "G")
        _sub(clef, "line", "2")
    if grand_staff:
        left_clef = _sub(attributes, "clef", number="2")
        _sub(left_clef, "sign", "F")
        _sub(left_clef, "line", "4")
    if has_tab and tuning is not None:
        tab_clef = _sub(attributes, "clef", number="2")
        _sub(tab_clef, "sign", "TAB")
        _sub(tab_clef, "line", "5")
        details = _sub(attributes, "staff-details", number="2")
        _sub(details, "staff-lines", str(len(tuning)))
        for line, name in enumerate(tuning, start=1):
            step, alter, octave = spell_pitch(midi_from_name(name), 0)
            st = _sub(details, "staff-tuning", line=str(line))
            _sub(st, "tuning-step", step)
            if alter:
                _sub(st, "tuning-alter", str(alter))
            _sub(st, "tuning-octave", str(octave))
    if written_shift:
        transpose = _sub(attributes, "transpose")
        _sub(transpose, "diatonic", "0")
        _sub(transpose, "chromatic", "0")
        _sub(transpose, "octave-change", "-1")
    direction = _sub(measure_el, "direction", placement="above")
    metro = _sub(_sub(direction, "direction-type"), "metronome")
    _sub(metro, "beat-unit", "quarter")
    if lay["pulse"] != TPB:
        _sub(metro, "beat-unit-dot")
    _sub(metro, "per-minute", str(int(round(lay["tempo"] * TPB / lay["pulse"]))))
    _sub(direction, "sound", tempo=str(int(round(lay["tempo"]))))


def _write_voice(
    measure_el: ET.Element,
    ctx: _VoiceCtx,
    items: list[Chord | Rest],
    voice: int,
    staff: int,
    accidentals: dict[tuple[int, int], int],
    tab: bool,
    measure_ticks: int,
    stem: str | None = None,
    hide_rests: bool = False,
    harmonies: list[tuple[int, dict[str, Any]]] | None = None,
) -> None:
    pending = list(harmonies or [])
    beams = {} if tab else _beams(items, measure_ticks, ctx.pulse)
    tuplet_starts, tuplet_stops, sextuplets = _tuplets(items)
    if tab:
        # El ritmo se lee en el pentagrama de arriba. OpenSheetMusicDisplay, además, descuadra las
        # líneas siguientes si dibuja un tresillo en la tablatura.
        tuplet_starts, tuplet_stops = set(), set()
    for idx, item in enumerate(items):
        kind, dots, tuplet = duration_spec(item.duration) or ("16th", 0, None)
        if idx in sextuplets:
            tuplet = (6, 4)
        while pending and pending[0][0] < item.position + item.duration:
            tick, chord = pending.pop(0)
            _write_harmony(measure_el, chord, ctx.fifths, max(0, tick - item.position))

        if isinstance(item, Rest):
            note = _sub(measure_el, "note", **{"print-object": "no" if hide_rests else None})
            rest = _sub(note, "rest", measure="yes" if item.whole_measure else None)
            if ctx.is_drums and not item.whole_measure:
                _sub(rest, "display-step", "C" if voice == 1 else "F")
                _sub(rest, "display-octave", "5" if voice == 1 else "4")
            _sub(note, "duration", str(_ticks(item.duration)))
            _sub(note, "voice", str(voice))
            if not item.whole_measure:
                _sub(note, "type", kind)
                for _ in range(dots):
                    _sub(note, "dot")
                if tuplet:
                    tm = _sub(note, "time-modification")
                    _sub(tm, "actual-notes", str(tuplet[0]))
                    _sub(tm, "normal-notes", str(tuplet[1]))
            _sub(note, "staff", str(staff))
            # Un tresillo puede empezar o acabar en silencio.
            if tuplet and not item.whole_measure and idx in tuplet_starts | tuplet_stops:
                _write_tuplet(_sub(note, "notations"), idx, tuplet_starts, tuplet_stops, False)
            continue

        for n_index, token in enumerate(item.notes):
            color = confidence_color(token.confidence) if ctx.color_by_confidence else None
            note = _sub(measure_el, "note", color=color, id=f"{token.event_id}-{staff}-{idx}")
            if n_index > 0:
                _sub(note, "chord")
            pos = drum_position(token.drum_class or "snare") if ctx.is_drums else None
            if pos is not None:
                unp = _sub(note, "unpitched")
                _sub(unp, "display-step", pos.display_step)
                _sub(unp, "display-octave", str(pos.display_octave))
            else:
                step, alter, octave = spell_pitch(
                    (token.pitch_midi or 0) + ctx.written_shift, ctx.fifths
                )
                pitch = _sub(note, "pitch")
                _sub(pitch, "step", step)
                if alter:
                    _sub(pitch, "alter", str(alter))
                _sub(pitch, "octave", str(octave))
            _sub(note, "duration", str(_ticks(item.duration)))
            if pos is not None:
                _sub(note, "instrument", id=f"{ctx.part_id}-I{pos.midi}")
            _sub(note, "voice", str(voice))
            _sub(note, "type", kind)
            for _ in range(dots):
                _sub(note, "dot")
            if pos is None and not tab:
                printed = accidentals.get((id(item), n_index))
                if printed is not None:
                    _sub(note, "accidental", ACCIDENTAL_NAMES[printed])
            if tuplet:
                tm = _sub(note, "time-modification")
                _sub(tm, "actual-notes", str(tuplet[0]))
                _sub(tm, "normal-notes", str(tuplet[1]))
            if pos is not None:
                _sub(note, "stem", "up" if voice == 1 else "down")
            elif stem is not None:
                _sub(note, "stem", stem)
            if pos is not None and pos.notehead == "x":
                _sub(note, "notehead", "x", color=color)
            elif color:
                _sub(note, "notehead", "normal", color=color)
            _sub(note, "staff", str(staff))
            for level, mark in enumerate(beams.get(idx, []) if n_index == 0 else [], start=1):
                _sub(note, "beam", mark, number=str(level))
            notations = _sub(note, "notations")
            if item.tie_stop:
                _sub(note, "tie", type="stop")
                _sub(notations, "tied", type="stop")
            if item.tie_start:
                _sub(note, "tie", type="start")
                _sub(notations, "tied", type="start")
            if tuplet and n_index == 0:
                _write_tuplet(notations, idx, tuplet_starts, tuplet_stops, idx in beams)
            if tab and token.tablature:
                technical = _sub(notations, "technical")
                _sub(technical, "string", str(token.tablature["string"]))
                _sub(technical, "fret", str(token.tablature["fret"]))
            if len(notations) == 0:
                note.remove(notations)
