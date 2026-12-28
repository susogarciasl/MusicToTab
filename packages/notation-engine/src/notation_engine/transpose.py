"""Transporte de una partitura completa: notas, sin tocar la batería."""

from collections.abc import Sequence

from music_schema import EventType, MusicalEvent

MAX_SEMITONES = 12
PITCH_RANGE = (21, 108)  # teclado de 88 teclas


def transpose_events(events: Sequence[MusicalEvent], semitones: int) -> list[MusicalEvent]:
    """Copia de los eventos `semitones` más arriba o más abajo.

    Una nota que se saldría del teclado se queda en la octava más próxima que cabe. La tablatura no
    se transporta (los trastes serían otros), así que se quita.
    """
    if not semitones:
        return list(events)
    low, high = PITCH_RANGE

    def shift(pitch: int) -> int:
        moved = pitch + semitones
        while moved < low:
            moved += 12
        while moved > high:
            moved -= 12
        return moved

    out: list[MusicalEvent] = []
    for event in events:
        if event.type == EventType.NOTE and event.pitch_midi is not None:
            event = event.model_copy(
                update={"pitch_midi": shift(event.pitch_midi), "tablature": None}
            )
        elif event.type == EventType.CHORD and event.pitches_midi:
            event = event.model_copy(
                update={"pitches_midi": [shift(p) for p in event.pitches_midi]}
            )
        out.append(event)
    return out
