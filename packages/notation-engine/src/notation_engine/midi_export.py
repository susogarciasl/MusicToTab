"""Exportación MIDI desde el esquema interno (§6.5, F1.21)."""

import io
import math

import mido
from music_schema import EventType, MusicalEvent

from notation_engine.quantize import bar_beats

GM_DRUM_MAP: dict[str, int] = {
    "kick": 36,
    "snare": 38,
    "hihat_closed": 42,
    "hihat_open": 46,
    "tom_low": 45,
    "tom_mid": 47,
    "tom_high": 50,
    "crash": 49,
    "ride": 51,
}

GM_PROGRAM: dict[str, int] = {
    "piano": 0,
    "acoustic_piano": 0,
    "electric_piano": 4,
    "chromatic_percussion": 11,
    "organ": 19,
    "guitar": 25,
    "acoustic_guitar": 25,
    "clean_electric_guitar": 27,
    "distorted_electric_guitar": 30,
    "bass": 33,
    "acoustic_bass": 32,
    "electric_bass": 33,
    "violin": 40,
    "viola": 41,
    "cello": 42,
    "contrabass": 43,
    "orchestral_harp": 46,
    "timpani": 47,
    "string_ensemble": 48,
    "synth_strings": 50,
    "voice": 52,
    "orchestra_hit": 55,
    "trumpet": 56,
    "trombone": 57,
    "tuba": 58,
    "french_horn": 60,
    "brass_section": 61,
    "soprano_sax": 64,
    "alto_sax": 65,
    "tenor_sax": 66,
    "baritone_sax": 67,
    "oboe": 68,
    "english_horn": 69,
    "bassoon": 70,
    "clarinet": 71,
    "flutes": 73,
    "synth_lead": 80,
    "synth_pad": 89,
}
DRUM_CHANNEL = 9


def _pickup(events: list[MusicalEvent], bar: int) -> tuple[float, float] | None:
    beats = [
        event.beat
        for event in events
        if event.measure == 0
        and event.beat is not None
        and event.type in (EventType.NOTE, EventType.DRUM_HIT)
    ]
    if not beats:
        return None
    offset = math.floor((min(beats) - 1) * 4) / 4
    return offset, max(0.0, bar - offset)


def _global_beat(
    event: MusicalEvent,
    bar: int,
    pickup: tuple[float, float] | None = None,
) -> float | None:
    if event.measure is None or event.beat is None:
        return None
    if pickup is not None:
        offset, length = pickup
        if event.measure == 0:
            return event.beat - 1 - offset
        return length + (event.measure - 1) * bar + (event.beat - 1)
    return (event.measure - 1) * bar + (event.beat - 1)


def events_to_midi(
    tracks: list[tuple[str, list[MusicalEvent]]],
    tempo_bpm: float,
    numerator: int = 4,
    denominator: int = 4,
    ticks_per_beat: int = 480,
    quantized: bool = True,
) -> bytes:
    """Genera un fichero MIDI tipo 1: pista de metadatos + una pista por instrumento.

    Con `quantized=True` se usan compás/pulso (partitura limpia); si no, el tiempo absoluto.
    """
    mid = mido.MidiFile(type=1, ticks_per_beat=ticks_per_beat)
    meta = mido.MidiTrack()
    meta.append(mido.MetaMessage("set_tempo", tempo=mido.bpm2tempo(tempo_bpm), time=0))
    meta.append(
        mido.MetaMessage("time_signature", numerator=numerator, denominator=denominator, time=0)
    )
    mid.tracks.append(meta)

    beats_per_second = tempo_bpm / 60.0
    bar = bar_beats(numerator, denominator)

    for channel_index, (instrument, events) in enumerate(tracks):
        pickup = _pickup(events, bar)
        track = mido.MidiTrack()
        track.append(mido.MetaMessage("track_name", name=instrument, time=0))
        is_drums = instrument == "drums"
        channel = DRUM_CHANNEL if is_drums else min(channel_index, 15) if channel_index != 9 else 10
        if not is_drums:
            track.append(
                mido.Message(
                    "program_change",
                    program=GM_PROGRAM.get(instrument, 0),
                    channel=channel,
                    time=0,
                )
            )

        messages: list[tuple[int, int, mido.Message]] = []
        for ev in events:
            if ev.type not in (EventType.NOTE, EventType.DRUM_HIT):
                continue
            gb = _global_beat(ev, bar, pickup) if quantized else None
            if (
                gb is not None
                and ev.notation is not None
                and ev.notation.microtiming_offset_seconds is not None
            ):
                gb += ev.notation.microtiming_offset_seconds * beats_per_second
            if gb is None:
                gb = ev.time_seconds * beats_per_second
            start_tick = max(0, int(round(gb * ticks_per_beat)))
            if ev.type == EventType.DRUM_HIT:
                note = GM_DRUM_MAP.get(ev.drum_class or "snare", 38)
                length = ticks_per_beat // 8
            else:
                note = int(ev.pitch_midi or 0)
                dur_beats = (
                    ev.notation.duration_beats
                    if quantized and ev.notation and ev.notation.duration_beats
                    else ev.duration_seconds * beats_per_second
                )
                length = max(1, int(round(dur_beats * ticks_per_beat)))
            velocity = int(max(1, min(127, ev.velocity or 80)))
            on = mido.Message("note_on", note=note, velocity=velocity, channel=channel)
            off = mido.Message("note_off", note=note, velocity=0, channel=channel)
            messages.append((start_tick, 1, on))
            messages.append((start_tick + length, 0, off))

        messages.sort(key=lambda m: (m[0], m[1]))
        last_tick = 0
        for tick, _, msg in messages:
            msg.time = tick - last_tick
            track.append(msg)
            last_tick = tick
        track.append(mido.MetaMessage("end_of_track", time=0))
        mid.tracks.append(track)

    buffer = io.BytesIO()
    mid.save(file=buffer)
    return buffer.getvalue()
