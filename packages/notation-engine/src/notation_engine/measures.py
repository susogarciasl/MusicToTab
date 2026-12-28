"""Partición en compases, separación de voces, silencios y ligaduras (§6.5, F2.1–F2.3).

Trabaja en **ticks enteros** (TPB por negra) para que las sumas de compás sean exactas: TPB=24
es divisible por 2, 3, 4, 6 y 8, de modo que semicorcheas, corcheas con puntillo, tresillos de
corchea y de semicorchea caen todos en ticks enteros.

Entrada: eventos ya cuantizados (con `measure`, `beat` y `notation.duration_beats`).
Salida: compases con voces cuyos elementos (acordes/silencios) suman exactamente la duración del
compás, con notas partidas y ligadas en las barras.
"""

from dataclasses import dataclass, field

from music_schema import EventType, MusicalEvent

from notation_engine.drum_notation import drum_position

TPB = 24  # ticks por negra

# (ticks, tipo MusicXML, puntillos, modificación de tiempo (actual, normal) o None)
DURATION_TABLE: list[tuple[int, str, int, tuple[int, int] | None]] = [
    (96, "whole", 0, None),
    (72, "half", 1, None),
    (48, "half", 0, None),
    (36, "quarter", 1, None),
    (24, "quarter", 0, None),
    (18, "eighth", 1, None),
    (12, "eighth", 0, None),
    (9, "16th", 1, None),
    (6, "16th", 0, None),
    (3, "32nd", 0, None),
]
TRIPLET_TABLE: list[tuple[int, str, int, tuple[int, int] | None]] = [
    (32, "half", 0, (3, 2)),
    (16, "quarter", 0, (3, 2)),
    (8, "eighth", 0, (3, 2)),
    (4, "16th", 0, (3, 2)),
]
_SPEC = {t[0]: (t[1], t[2], t[3]) for t in DURATION_TABLE + TRIPLET_TABLE}
_BINARY = [t[0] for t in DURATION_TABLE]
_TRIPLET = [t[0] for t in TRIPLET_TABLE]


def to_ticks(beats: float) -> int:
    return int(round(beats * TPB))


def duration_spec(ticks: int) -> tuple[str, int, tuple[int, int] | None] | None:
    return _SPEC.get(ticks)


def decompose_duration(ticks: int) -> list[int]:
    """Descompone una duración (ticks) en valores estándar, de mayor a menor y **suma exacta**.

    Un resto sub-fusa (1-2 ticks, que aparece al mezclar material binario y de tresillo en el
    mismo compás) se absorbe en la última pieza en vez de desbordar: la duración escrita queda
    ligeramente no estándar pero el compás cuadra al tick.
    """
    if ticks <= 0:
        return []
    if ticks in _SPEC:
        return [ticks]
    remaining = ticks
    pieces: list[int] = []
    for value in _BINARY:  # binario primero por legibilidad
        while remaining >= value:
            pieces.append(value)
            remaining -= value
    if remaining > 0:
        for value in _TRIPLET:
            while remaining >= value:
                pieces.append(value)
                remaining -= value
    if remaining > 0:
        if pieces:
            pieces[-1] += remaining  # absorbe el resto sub-fusa
        else:
            pieces.append(remaining)
    return pieces


@dataclass
class NoteToken:
    event_id: str
    position: int  # ticks desde el inicio de la partitura
    duration: int  # ticks
    pitch_midi: int | None = None
    drum_class: str | None = None
    velocity: int = 80
    confidence: float | None = None
    tablature: dict | None = None
    voice: int = 1
    staff: int | None = None  # piano: 1 derecha, 2 izquierda

    @property
    def end(self) -> int:
        return self.position + self.duration


@dataclass
class Chord:
    position: int
    duration: int
    notes: list[NoteToken]
    tie_start: bool = False
    tie_stop: bool = False


@dataclass
class Rest:
    position: int
    duration: int
    whole_measure: bool = False


Item = Chord | Rest


@dataclass
class Measure:
    number: int
    start: int  # ticks
    length: int  # ticks
    implicit: bool = False
    voices: dict[int, list[Item]] = field(default_factory=dict)


def event_confidence(event: MusicalEvent) -> float | None:
    if event.confidence is None:
        return None
    values = [
        v
        for v in (
            event.confidence.onset,
            event.confidence.pitch,
            event.confidence.duration,
            event.confidence.classification,
        )
        if v is not None
    ]
    return min(values) if values else None


def tokens_from_events(
    events: list[MusicalEvent], numerator: int, first_measure: int, pickup_offset: float
) -> list[NoteToken]:
    """Convierte eventos cuantizados en tokens con posición y duración en ticks."""
    tokens: list[NoteToken] = []
    for ev in events:
        if ev.type not in (EventType.NOTE, EventType.DRUM_HIT):
            continue
        if ev.measure is None or ev.beat is None:
            continue
        pos_beats = (ev.measure - first_measure) * numerator + (ev.beat - 1) - pickup_offset
        dur_beats = (
            ev.notation.duration_beats if ev.notation and ev.notation.duration_beats else 0.25
        )
        voice = 1
        if ev.type == EventType.DRUM_HIT and ev.drum_class:
            voice = drum_position(ev.drum_class.value).voice
        elif ev.notation and ev.notation.staff:
            voice = ev.notation.voice
        tokens.append(
            NoteToken(
                event_id=ev.id,
                position=max(0, to_ticks(pos_beats)),
                duration=max(3, to_ticks(dur_beats)),
                pitch_midi=ev.pitch_midi,
                drum_class=ev.drum_class.value if ev.drum_class else None,
                velocity=ev.velocity or 80,
                confidence=event_confidence(ev),
                tablature=ev.tablature.model_dump() if ev.tablature else None,
                voice=voice,
                staff=ev.notation.staff if ev.notation else None,
            )
        )
    tokens.sort(key=lambda t: (t.position, -(t.pitch_midi or 0)))
    return tokens


def assign_voices(tokens: list[NoteToken], max_voices: int = 4) -> list[NoteToken]:
    """Separa notas solapadas en voces (greedy); notas simultáneas de igual duración forman
    acorde. Las voces se numeran de la más aguda a la más grave."""
    voices: list[list[NoteToken]] = []
    for token in tokens:
        placed = False
        for voice in voices:
            last = voice[-1]
            same_chord = last.position == token.position and last.duration == token.duration
            if same_chord or last.end <= token.position:
                voice.append(token)
                placed = True
                break
        if not placed:
            if len(voices) < max_voices:
                voices.append([token])
            else:
                voice = min(voices, key=lambda v: v[-1].end)
                # Al agotarse las voces todavía debemos terminar la nota anterior justo antes
                # del nuevo ataque. Mantener aquí el mínimo normal de 3 ticks introduce un
                # solape cuando dos rejillas (p. ej. semicorchea y tresillo) dejan sólo 1–2
                # ticks entre ataques.
                voice[-1].duration = max(1, token.position - voice[-1].position)
                voice.append(token)

    def mean_pitch(voice: list[NoteToken]) -> float:
        pitches = [t.pitch_midi for t in voice if t.pitch_midi is not None]
        return sum(pitches) / len(pitches) if pitches else 0.0

    voices.sort(key=mean_pitch, reverse=True)
    for index, voice in enumerate(voices, start=1):
        for token in voice:
            token.voice = index
    return [t for voice in voices for t in voice]


def _split_pieces(
    local_pos: int,
    duration: int,
    measure_ticks: int = 4 * TPB,
    rest: bool = False,
    pulse: int = TPB,
) -> list[tuple[int, int]]:
    """Parte una duración en figuras que dejan ver los pulsos, como en una partitura impresa.

    Desde un pulso caben blancas, puntillos y redondas; a contratiempo se admite la síncopa
    corchea-negra-corchea si no tapa la mitad del compás; lo demás se liga en el pulso siguiente.
    """
    pieces: list[tuple[int, int]] = []
    pos, remaining = local_pos, duration
    middle = measure_ticks // 2 if measure_ticks % (4 * TPB) == 0 else None

    def add(value: int) -> None:
        nonlocal pos, remaining
        pieces.append((pos, value))
        pos += value
        remaining -= value

    while pulse != TPB and remaining > 0:
        # Compás compuesto: figuras con puntillo desde el pulso y nada que lo tape a contratiempo.
        if pos % pulse == 0 and remaining >= pulse:
            add(2 * pulse if remaining >= 2 * pulse and pos == 0 and not rest else pulse)
        else:
            for value in decompose_duration(min(remaining, pulse - pos % pulse)):
                add(value)
    while remaining > 0:
        offset = pos % TPB
        to_beat = TPB - offset
        if offset == 0 and remaining >= TPB:
            whole = remaining // TPB * TPB
            if remaining == 36 and not (rest and pos % (2 * TPB)):
                add(36)
            elif rest and (pos % (2 * TPB) or whole == 3 * TPB):
                # Los silencios largos no se cruzan con la parte fuerte.
                add(TPB if pos % (2 * TPB) else min(whole, 2 * TPB))
            else:
                add(next(v for v in (96, 72, 48, 24) if v <= whole))
        elif offset == TPB // 2 and remaining == TPB and not rest and pos + to_beat != middle:
            add(TPB)
        else:
            chunk = min(remaining, to_beat)
            for value in decompose_duration(chunk):
                add(value)
    return pieces


def build_measures(
    tokens: list[NoteToken],
    numerator: int,
    n_measures: int,
    first_number: int = 1,
    pickup_length: float | None = None,
    pulse: int = TPB,
) -> list[Measure]:
    """Reparte los tokens en compases y voces, partiendo notas en las barras (ligadas) y
    rellenando huecos con silencios. Cada voz de cada compás suma exactamente su longitud."""
    measures: list[Measure] = []
    start = 0
    full = numerator * TPB
    for i in range(n_measures):
        length = full
        implicit = False
        if i == 0 and pickup_length is not None:
            length = to_ticks(pickup_length)
            implicit = True
        measures.append(Measure(first_number + i, start, length, implicit))
        start += length
    score_length = start
    voices = sorted({t.voice for t in tokens}) or [1]

    for voice in voices:
        vtokens = sorted([t for t in tokens if t.voice == voice], key=lambda t: t.position)
        chords: list[Chord] = []
        for t in vtokens:
            if chords and chords[-1].position == t.position:
                chords[-1].notes.append(t)
                chords[-1].duration = min(chords[-1].duration, t.duration)
            else:
                chords.append(Chord(t.position, t.duration, [t]))
        for k, chord in enumerate(chords):
            if k + 1 < len(chords):
                chord.duration = min(
                    chord.duration, max(1, chords[k + 1].position - chord.position)
                )
            chord.duration = min(chord.duration, max(1, score_length - chord.position))

        for m in measures:
            m.voices[voice] = []
        for chord in chords:
            pos, remaining, first_piece = chord.position, chord.duration, True
            while remaining > 0:
                mm = _measure_at(measures, pos)
                if mm is None:
                    break
                chunk = min(remaining, mm.start + mm.length - pos)
                pieces = _split_pieces(pos - mm.start, chunk, full, pulse=pulse)
                for j, (local_pos, value) in enumerate(pieces):
                    is_last = remaining - chunk <= 0 and j == len(pieces) - 1
                    mm.voices[voice].append(
                        Chord(
                            local_pos,
                            value,
                            chord.notes,
                            tie_start=not is_last,
                            tie_stop=not (first_piece and j == 0),
                        )
                    )
                first_piece = False
                pos += chunk
                remaining -= chunk

        for m in measures:
            items = sorted(m.voices[voice], key=lambda it: it.position)
            filled: list[Item] = []
            cursor = 0
            for it in items:
                if it.position > cursor:
                    filled.extend(_rests(cursor, it.position - cursor, full, pulse))
                filled.append(it)
                cursor = it.position + it.duration
            if not items:
                filled.append(Rest(0, m.length, whole_measure=True))
            elif cursor < m.length:
                filled.extend(_rests(cursor, m.length - cursor, full, pulse))
            # Garantía final de suma exacta: absorbe cualquier desajuste residual (por solapes
            # recortados o material solapado) en la última pieza, para no fallar con audio real.
            measure_total = sum(it.duration for it in filled)
            if filled and measure_total != m.length:
                filled[-1].duration = max(
                    1, filled[-1].duration + (m.length - measure_total)
                )
            m.voices[voice] = filled
    return measures


def _measure_at(measures: list[Measure], position: int) -> Measure | None:
    for m in measures:
        if m.start <= position < m.start + m.length:
            return m
    return None


def _rests(
    position: int, duration: int, measure_ticks: int = 4 * TPB, pulse: int = TPB
) -> list[Rest]:
    pieces = _split_pieces(position, duration, measure_ticks, rest=True, pulse=pulse)
    return [Rest(p, v) for p, v in pieces]


def validate_measures(measures: list[Measure]) -> list[str]:
    """Incidencias si alguna voz no suma exactamente la longitud del compás (§6.5)."""
    problems: list[str] = []
    for m in measures:
        for voice, items in m.voices.items():
            total = sum(it.duration for it in items)
            if total != m.length:
                problems.append(f"compás {m.number} voz {voice}: {total} ≠ {m.length} ticks")
    return problems
