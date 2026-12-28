"""Etapa 7 — Publicación (§5.1): exportaciones MIDI por pista y combinada (F1.21)."""

import hashlib
import uuid
from typing import Any

from mtt_core.models import Export, MusicalEventRow, ScoreVersion, Track
from music_schema import MusicalEvent
from notation_engine import PartSpec, events_to_midi, events_to_musicxml
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from mtt_orchestrator.pipeline import StageContext, StageSpec, register_stage
from mtt_orchestrator.stages.common import object_key


async def key_inputs(ctx: StageContext) -> dict[str, Any]:
    return {"versions": ctx.results["postprocess"]["versions"], "version": "publish-2"}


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
    return [row_to_event(r) for r in rows]


async def build_midi_export(
    session: AsyncSession,
    project_id: uuid.UUID,
    version_ids: list[uuid.UUID],
    tempo_bpm: float,
    numerator: int,
    denominator: int,
    quantized: bool = False,
) -> tuple[bytes, list[tuple[str, list[MusicalEvent]]]]:
    tracks: list[tuple[str, list[MusicalEvent]]] = []
    for vid in version_ids:
        version = await session.get(ScoreVersion, vid)
        if version is None:
            continue
        track = await session.get(Track, version.track_id)
        events = await load_version_events(session, vid)
        tracks.append((track.instrument if track else "unknown", events))
    data = events_to_midi(
        tracks,
        tempo_bpm=tempo_bpm,
        numerator=numerator,
        denominator=denominator,
        quantized=quantized,
    )
    return data, tracks


async def part_spec_for_version(
    session: AsyncSession, version: ScoreVersion, include_tab: bool = False
) -> PartSpec:
    track = await session.get(Track, version.track_id)
    events = await load_version_events(session, version.id)
    key_info = (version.parameters or {}).get("key") or {}
    key = (key_info["tonic"], key_info["mode"]) if key_info.get("tonic") else None
    return PartSpec(
        instrument=track.instrument if track else "unknown",
        events=events,
        tuning=track.tuning if track else None,
        key=key,
        include_tab=include_tab and any(e.tablature is not None for e in events),
    )


async def build_musicxml_export(
    session: AsyncSession,
    version_ids: list[uuid.UUID],
    title: str | None = None,
    color_by_confidence: bool = False,
    include_tab: bool = True,
) -> str:
    parts = []
    for vid in version_ids:
        version = await session.get(ScoreVersion, vid)
        if version is not None:
            parts.append(await part_spec_for_version(session, version, include_tab))
    return events_to_musicxml(parts, title=title, color_by_confidence=color_by_confidence)


async def _store_export(
    ctx: StageContext, key: str, data: bytes, mime: str, fmt: str, version_id: uuid.UUID | None
) -> Export:
    await ctx.storage.put_bytes(key, data, mime)
    export = Export(
        project_id=ctx.project.id,
        score_version_id=version_id,
        format=fmt,
        uri=key,
        checksum=hashlib.sha256(data).hexdigest(),
    )
    ctx.session.add(export)
    await ctx.session.flush()
    return export


async def _latest_transcription_versions(
    ctx: StageContext, replacements: dict[uuid.UUID, uuid.UUID]
) -> list[uuid.UUID]:
    """Devuelve una versión vigente por pista, sustituyendo sólo las recién publicadas."""
    tracks = (
        await ctx.session.scalars(
            select(Track)
            .where(
                Track.project_id == ctx.project.id,
                Track.source_type.like("transcription%"),
            )
            .order_by(Track.created_at)
        )
    ).all()
    result: list[uuid.UUID] = []
    for track in tracks:
        if track.id in replacements:
            result.append(replacements[track.id])
            continue
        latest = await ctx.session.scalar(
            select(ScoreVersion)
            .where(ScoreVersion.track_id == track.id)
            .order_by(ScoreVersion.revision.desc())
        )
        if latest is not None:
            result.append(latest.id)
    return result


async def _delete_export_rows(ctx: StageContext, exports: list[Export]) -> None:
    for export in exports:
        try:
            await ctx.storage.delete_object(export.uri)
        except Exception as exc:  # noqa: BLE001 — la fila obsoleta no debe bloquear el resultado
            ctx.log.warning("publish.export_delete_failed", uri=export.uri, error=str(exc))
        await ctx.session.delete(export)


async def _prune_replaced_versions(
    ctx: StageContext, replacements: dict[uuid.UUID, uuid.UUID]
) -> None:
    """Hace efectivo el reemplazo tras publicar correctamente los nuevos artefactos.

    Queda también la versión inmediatamente anterior, para poder volver a ella.
    """
    for track_id, current_id in replacements.items():
        old_ids = list(
            await ctx.session.scalars(
                select(ScoreVersion.id)
                .where(
                    ScoreVersion.track_id == track_id,
                    ScoreVersion.id != current_id,
                )
                .order_by(ScoreVersion.revision.desc())
            )
        )[1:]
        if not old_ids:
            continue
        old_exports = list(
            await ctx.session.scalars(select(Export).where(Export.score_version_id.in_(old_ids)))
        )
        await _delete_export_rows(ctx, old_exports)
        await ctx.session.execute(
            update(ScoreVersion).where(ScoreVersion.parent_id.in_(old_ids)).values(parent_id=None)
        )
        await ctx.session.execute(
            delete(MusicalEventRow).where(MusicalEventRow.score_version_id.in_(old_ids))
        )
        await ctx.session.execute(delete(ScoreVersion).where(ScoreVersion.id.in_(old_ids)))
        ctx.log.info(
            "publish.track_replaced",
            track_id=str(track_id),
            score_version_id=str(current_id),
            removed_versions=len(old_ids),
        )


async def run(ctx: StageContext) -> dict[str, Any]:
    post = ctx.results["postprocess"]
    tempo, num, den = post["tempo_bpm"], post["numerator"], post["denominator"]
    exports: dict[str, Any] = {}
    base = object_key(ctx.project.id, "jobs", str(ctx.job.id), "exports")
    xml_mime = "application/vnd.recordare.musicxml+xml"

    replacements: dict[uuid.UUID, uuid.UUID] = {}
    for instrument, info in post["versions"].items():
        vid = uuid.UUID(info["score_version_id"])
        replacements[uuid.UUID(info["track_id"])] = vid
        data, _ = await build_midi_export(
            ctx.session,
            ctx.project.id,
            [vid],
            info.get("tempo_bpm", tempo),
            info.get("numerator", num),
            info.get("denominator", den),
        )
        exp = await _store_export(ctx, f"{base}/{instrument}.mid", data, "audio/midi", "midi", vid)
        exports[instrument] = {"export_id": str(exp.id), "key": exp.uri, "bytes": len(data)}
        xml = await build_musicxml_export(ctx.session, [vid], title=ctx.project.title)
        xexp = await _store_export(
            ctx, f"{base}/{instrument}.musicxml", xml.encode("utf-8"), xml_mime, "musicxml", vid
        )
        exports[f"{instrument}_musicxml"] = {"export_id": str(xexp.id), "key": xexp.uri}

    # Los combinados anteriores representan otra composición de pistas. El nuevo combinado se
    # construye con la versión vigente de todas las pistas, incluidas las no afectadas por el job.
    old_combined = list(
        await ctx.session.scalars(
            select(Export).where(
                Export.project_id == ctx.project.id,
                Export.score_version_id.is_(None),
            )
        )
    )
    all_ids = await _latest_transcription_versions(ctx, replacements)
    if len(all_ids) > 1:
        data, _ = await build_midi_export(ctx.session, ctx.project.id, all_ids, tempo, num, den)
        exp = await _store_export(ctx, f"{base}/all.mid", data, "audio/midi", "midi", None)
        exports["all"] = {"export_id": str(exp.id), "key": exp.uri, "bytes": len(data)}
        xml = await build_musicxml_export(ctx.session, all_ids, title=ctx.project.title)
        xexp = await _store_export(
            ctx, f"{base}/all.musicxml", xml.encode("utf-8"), xml_mime, "musicxml", None
        )
        exports["all_musicxml"] = {"export_id": str(xexp.id), "key": xexp.uri}
    await _delete_export_rows(ctx, old_combined)
    await _prune_replaced_versions(ctx, replacements)
    return {"exports": exports}


register_stage(StageSpec("publish", key_inputs, run))
