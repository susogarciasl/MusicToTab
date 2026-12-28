"""Construcción ligera de exportaciones desde filas persistidas.

Estas funciones forman parte del plano HTTP y no deben importar el pipeline de inferencia.
"""

import uuid
from typing import Any

from mtt_core.models import MusicalEventRow, ScoreVersion, Track
from music_schema import MusicalEvent
from notation_engine import (
    PartSpec,
    events_to_midi,
    events_to_musicxml,
    transpose_events,
    transpose_key,
)
from notation_engine.tablature import attach_tablature, config_for, string_family
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


def row_to_event(row: MusicalEventRow) -> MusicalEvent:
    return MusicalEvent.model_validate(
        {
            "id": row.key or str(row.id),
            "track_id": str(row.track_id),
            "type": row.type,
            "time_seconds": row.time_seconds,
            "duration_seconds": row.duration_seconds,
            "measure": row.measure,
            "beat": row.beat,
            "pitch_midi": row.pitch_midi,
            "velocity": row.velocity,
            "drum_class": row.drum_class,
            "bpm": row.bpm,
            "numerator": row.numerator,
            "denominator": row.denominator,
            "confidence": row.confidence,
            "notation": row.notation,
            "tablature": row.tablature,
            "provenance": row.provenance,
        }
    )


async def load_version_events(
    session: AsyncSession, score_version_id: uuid.UUID
) -> list[MusicalEvent]:
    rows = await session.scalars(
        select(MusicalEventRow)
        .where(MusicalEventRow.score_version_id == score_version_id)
        .order_by(MusicalEventRow.time_seconds)
    )
    return [row_to_event(row) for row in rows]


async def build_midi_export(
    session: AsyncSession,
    project_id: uuid.UUID,
    version_ids: list[uuid.UUID],
    tempo_bpm: float,
    numerator: int,
    denominator: int,
    quantized: bool = False,
    semitones: int = 0,
) -> tuple[bytes, list[tuple[str, list[MusicalEvent]]]]:
    del project_id  # Conserva el contrato existente; la selección se hace mediante version_ids.
    tracks: list[tuple[str, list[MusicalEvent]]] = []
    for version_id in version_ids:
        version = await session.get(ScoreVersion, version_id)
        if version is None:
            continue
        track = await session.get(Track, version.track_id)
        events = transpose_events(await load_version_events(session, version_id), semitones)
        tracks.append((track.instrument if track else "unknown", events))
    data = events_to_midi(
        tracks,
        tempo_bpm=tempo_bpm,
        numerator=numerator,
        denominator=denominator,
        quantized=quantized,
    )
    return data, tracks


def transpose_symbols(
    chords: list[dict[str, Any]] | None, semitones: int
) -> list[dict[str, Any]]:
    """Cifrado transportado: fundamental y bajo son clases de altura."""
    return [
        {
            **chord,
            "root": (chord["root"] + semitones) % 12,
            "bass": None if chord.get("bass") is None else (chord["bass"] + semitones) % 12,
        }
        for chord in chords or []
    ]


async def part_spec_for_version(
    session: AsyncSession, version: ScoreVersion, include_tab: bool = False, semitones: int = 0
) -> PartSpec:
    track = await session.get(Track, version.track_id)
    events = transpose_events(await load_version_events(session, version.id), semitones)
    instrument = track.instrument if track else "unknown"
    # Al transportar, o en transcripciones sin digitación, se calcula para lo que se exporta.
    if include_tab and string_family(instrument) and not any(e.tablature for e in events):
        attach_tablature(events, config_for(instrument, track.tuning if track else None))
    key_info = (version.parameters or {}).get("key") or {}
    key = (key_info["tonic"], key_info["mode"]) if key_info.get("tonic") else None
    return PartSpec(
        instrument=instrument,
        events=events,
        tuning=track.tuning if track else None,
        key=transpose_key(key, semitones),
        include_tab=include_tab and any(event.tablature is not None for event in events),
        extra={"chords": transpose_symbols((version.parameters or {}).get("chords"), semitones)},
    )


async def build_musicxml_export(
    session: AsyncSession,
    version_ids: list[uuid.UUID],
    title: str | None = None,
    color_by_confidence: bool = False,
    include_tab: bool = True,
    semitones: int = 0,
) -> str:
    parts = []
    for version_id in version_ids:
        version = await session.get(ScoreVersion, version_id)
        if version is not None:
            parts.append(await part_spec_for_version(session, version, include_tab, semitones))
    return events_to_musicxml(parts, title=title, color_by_confidence=color_by_confidence)
