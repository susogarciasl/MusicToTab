"""Pistas, versiones de partitura, eventos, edición, regeneración y exportaciones (§9.1)."""

import hashlib
import uuid
from typing import Annotated, Any

from arq.connections import ArqRedis
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from mtt_core.jobs import STAGES, JobState
from mtt_core.models import (
    Export,
    MusicalEventRow,
    ProcessingJob,
    Project,
    ScoreVersion,
    Track,
)
from mtt_core.queues import stage_queue
from mtt_core.storage import Storage
from music_schema import MusicalEvent
from notation_engine import MAX_SEMITONES, bar_timeline
from observability import current_trace_id, get_logger
from sqlalchemy import delete, func, or_, select, update

from api.deps import CurrentUser, SessionDep, SettingsDep
from api.exporting import (
    build_midi_export,
    build_musicxml_export,
    part_spec_for_version,
    row_to_event,
)
from api.queue import get_arq_pool
from api.routers.projects import OwnedProject
from api.schemas import (
    EditEventsRequest,
    ExportRequest,
    ExportResponse,
    RegenerateRequest,
    ScoreVersionResponse,
    TrackResponse,
    TrackUpdate,
)
from api.storage import get_storage
from api.worker_capabilities import quality_worker_available

router = APIRouter(prefix="/v1", tags=["tracks"])
log = get_logger("api.tracks")
StorageDep = Annotated[Storage, Depends(get_storage)]
ArqPoolDep = Annotated[ArqRedis, Depends(get_arq_pool)]

EDITABLE_FIELDS = {
    "time_seconds",
    "duration_seconds",
    "measure",
    "beat",
    "pitch_midi",
    "velocity",
    "drum_class",
    "notation",
    "tablature",
}


@router.get("/projects/{project_id}/tracks", response_model=list[TrackResponse])
async def list_tracks(project: OwnedProject, session: SessionDep):
    tracks = (
        await session.scalars(
            select(Track).where(Track.project_id == project.id).order_by(Track.created_at)
        )
    ).all()
    result: list[TrackResponse] = []
    # Las notas de batería no entran en una versión para piano.
    notes_at = await session.scalar(
        select(func.max(ScoreVersion.created_at))
        .join(Track, Track.id == ScoreVersion.track_id)
        .where(
            Track.project_id == project.id,
            Track.source_type.like("transcription%"),
            Track.instrument != "drums",
        )
    )
    for t in tracks:
        versions = (
            await session.scalars(
                select(ScoreVersion)
                .where(ScoreVersion.track_id == t.id)
                .order_by(ScoreVersion.revision)
            )
        ).all()
        items = []
        for v in versions:
            n = await session.scalar(
                select(func.count())
                .select_from(MusicalEventRow)
                .where(MusicalEventRow.score_version_id == v.id)
            )
            items.append(
                ScoreVersionResponse(
                    id=str(v.id),
                    revision=v.revision,
                    parent_id=str(v.parent_id) if v.parent_id else None,
                    created_by=v.created_by,
                    # La rejilla de pulsos ocupa mucho y se pide aparte (`/timeline`).
                    parameters={k: p for k, p in (v.parameters or {}).items() if k != "grid"},
                    job_id=str(v.job_id) if v.job_id else None,
                    created_at=v.created_at,
                    n_events=int(n or 0),
                )
            )
        result.append(
            TrackResponse(
                id=str(t.id),
                source_instrument=t.source_instrument,
                instrument=t.instrument,
                display_name=t.display_name,
                source_type=t.source_type,
                tuning=t.tuning,
                model_ref=t.model_ref,
                versions=items,
                outdated=bool(
                    t.source_type == "arrangement"
                    and versions
                    and notes_at is not None
                    and versions[-1].created_at < notes_at
                ),
            )
        )
    return result


async def get_owned_track(track_id: str, user: CurrentUser, session: SessionDep) -> Track:
    try:
        tid = uuid.UUID(track_id)
    except ValueError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Track not found") from exc
    track = await session.get(Track, tid)
    project = await session.get(Project, track.project_id) if track else None
    if (
        track is None
        or project is None
        or project.owner_id != user.id
        or project.is_demo_template
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Track not found")
    return track


OwnedTrack = Annotated[Track, Depends(get_owned_track)]


@router.patch("/tracks/{track_id}", response_model=TrackResponse)
async def update_track(body: TrackUpdate, track: OwnedTrack, session: SessionDep):
    """Modifica la presentación, asignación musical o afinación de una pista."""
    if body.tuning is not None:
        track.tuning = body.tuning
    if body.instrument is not None:
        track.instrument = body.instrument
    if "display_name" in body.model_fields_set:
        track.display_name = body.display_name.strip() if body.display_name else None
    await session.commit()
    await session.refresh(track)
    versions = (
        await session.scalars(
            select(ScoreVersion)
            .where(ScoreVersion.track_id == track.id)
            .order_by(ScoreVersion.revision)
        )
    ).all()
    items = [
        ScoreVersionResponse(
            id=str(v.id),
            revision=v.revision,
            parent_id=str(v.parent_id) if v.parent_id else None,
            created_by=v.created_by,
            parameters=v.parameters,
            job_id=str(v.job_id) if v.job_id else None,
            created_at=v.created_at,
        )
        for v in versions
    ]
    return TrackResponse(
        id=str(track.id),
        source_instrument=track.source_instrument,
        instrument=track.instrument,
        display_name=track.display_name,
        source_type=track.source_type,
        tuning=track.tuning,
        model_ref=track.model_ref,
        versions=items,
    )


@router.delete("/tracks/{track_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_track(track: OwnedTrack, session: SessionDep, storage: StorageDep):
    """Borra una pista y todo su material derivado: versiones, eventos y exportaciones."""
    version_ids = (
        await session.scalars(select(ScoreVersion.id).where(ScoreVersion.track_id == track.id))
    ).all()
    await session.execute(delete(MusicalEventRow).where(MusicalEventRow.track_id == track.id))
    if version_ids:
        # Los ficheros combinados no tienen score_version_id, pero también quedan obsoletos
        # al retirar una de sus partes.
        exports = (
            await session.scalars(
                select(Export).where(
                    Export.project_id == track.project_id,
                    or_(
                        Export.score_version_id.in_(version_ids), Export.score_version_id.is_(None)
                    ),
                )
            )
        ).all()
        for e in exports:
            try:
                await storage.delete_object(e.uri)
            except Exception as exc:  # noqa: BLE001
                log.warning("track.export_delete_failed", uri=e.uri, error=str(exc))
            await session.delete(e)
        # anula la auto-referencia parent_id antes del borrado masivo (FK en Postgres)
        await session.execute(
            update(ScoreVersion).where(ScoreVersion.track_id == track.id).values(parent_id=None)
        )
        await session.execute(delete(ScoreVersion).where(ScoreVersion.track_id == track.id))
    await session.delete(track)
    await session.commit()
    log.info("track.deleted", track_id=str(track.id), versions=len(version_ids))


def event_row(ev: MusicalEvent, version_id: uuid.UUID, track_id: uuid.UUID) -> MusicalEventRow:
    return MusicalEventRow(
        score_version_id=version_id,
        track_id=track_id,
        key=ev.id,
        type=ev.type.value,
        time_seconds=ev.time_seconds,
        duration_seconds=ev.duration_seconds,
        measure=ev.measure,
        beat=ev.beat,
        pitch_midi=ev.pitch_midi,
        velocity=ev.velocity,
        drum_class=ev.drum_class.value if ev.drum_class else None,
        bpm=ev.bpm,
        numerator=ev.numerator,
        denominator=ev.denominator,
        confidence=ev.confidence.model_dump(exclude_none=True) if ev.confidence else None,
        notation=ev.notation.model_dump(exclude_none=True) if ev.notation else None,
        tablature=ev.tablature.model_dump(exclude_none=True) if ev.tablature else None,
        provenance=ev.provenance.model_dump(mode="json", exclude_none=True)
        if ev.provenance
        else None,
    )


async def get_owned_version(
    score_version_id: str, user: CurrentUser, session: SessionDep
) -> tuple[ScoreVersion, Project]:
    try:
        vid = uuid.UUID(score_version_id)
    except ValueError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Version not found") from exc
    version = await session.get(ScoreVersion, vid)
    if version is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Version not found")
    track = await session.get(Track, version.track_id)
    project = await session.get(Project, track.project_id) if track else None
    if (
        project is None
        or project.owner_id != user.id
        or project.is_demo_template
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Version not found")
    return version, project


OwnedVersion = Annotated[tuple[ScoreVersion, Project], Depends(get_owned_version)]


@router.get("/score-versions/{score_version_id}/events")
async def list_events(owned: OwnedVersion, session: SessionDep) -> dict[str, Any]:
    version, _ = owned
    rows = await session.scalars(
        select(MusicalEventRow)
        .where(MusicalEventRow.score_version_id == version.id)
        .order_by(MusicalEventRow.time_seconds)
    )
    events = [row_to_event(r).model_dump(mode="json", exclude_none=True) for r in rows]
    return {"score_version_id": str(version.id), "revision": version.revision, "events": events}


def export_response(e: Export, url: str | None) -> ExportResponse:
    return ExportResponse(
        id=str(e.id),
        format=e.format,
        status=e.status,
        score_version_id=str(e.score_version_id) if e.score_version_id else None,
        checksum=e.checksum,
        download_url=url,
        created_at=e.created_at,
    )


async def latest_revision(session: SessionDep, track_id: uuid.UUID) -> int:
    rev = await session.scalar(
        select(func.max(ScoreVersion.revision)).where(ScoreVersion.track_id == track_id)
    )
    return int(rev or 0)


@router.get("/score-versions/{score_version_id}/musicxml")
async def get_musicxml(
    owned: OwnedVersion,
    session: SessionDep,
    color_by_confidence: bool = False,
    include_tab: bool = True,
    semitones: Annotated[int, Query(ge=-MAX_SEMITONES, le=MAX_SEMITONES)] = 0,
) -> Response:
    """Renderiza el MusicXML de una versión bajo demanda para el visor/editor (F2.4, F2.6)."""
    version, project = owned
    xml = await build_musicxml_export(
        session,
        [version.id],
        title=project.title,
        color_by_confidence=color_by_confidence,
        include_tab=include_tab,
        semitones=semitones,
    )
    return Response(content=xml, media_type="application/vnd.recordare.musicxml+xml")


@router.get("/score-versions/{score_version_id}/timeline")
async def get_timeline(owned: OwnedVersion, session: SessionDep) -> dict[str, Any]:
    """Cuándo suena en la grabación cada compás impreso, para tocar con la partitura delante."""
    version, _ = owned
    params = version.parameters or {}
    spec = await part_spec_for_version(session, version)
    # Una nota editada puede cambiar de sitio, pero los pulsos siguen siendo los de la canción.
    return {
        "score_version_id": str(version.id),
        "semitones": int((params.get("arrangement") or {}).get("semitones") or 0),
        **bar_timeline(spec, params.get("grid"), exact=params.get("source") == "arrangement"),
    }


@router.patch("/score-versions/{score_version_id}/events", response_model=ScoreVersionResponse)
async def edit_events(
    body: EditEventsRequest,
    owned: OwnedVersion,
    user: CurrentUser,
    session: SessionDep,
):
    """Edición optimista con control de versión (§9.4, F2.9-F2.10).

    Crea una nueva `ScoreVersion` humana hija de la actual aplicando las operaciones sobre los
    eventos (identificados por su clave estable). Si otra revisión posterior ya existe para la
    pista, devuelve 409 y el cliente resuelve el conflicto."""
    version, project = owned
    current = await latest_revision(session, version.track_id)
    if body.base_revision != current:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Conflict: the base revision is "
            f"{body.base_revision}, but the current revision is {current}",
        )

    rows = (
        await session.scalars(
            select(MusicalEventRow).where(MusicalEventRow.score_version_id == version.id)
        )
    ).all()
    events_by_key: dict[str, MusicalEvent] = {}
    order: list[str] = []
    for r in rows:
        ev = row_to_event(r)
        key = r.key or ev.id
        events_by_key[key] = ev
        order.append(key)

    for op in body.operations:
        if op.op == "delete":
            if op.key in events_by_key:
                events_by_key.pop(op.key)
                order.remove(op.key)
        elif op.op == "update":
            if op.key not in events_by_key:
                raise HTTPException(status.HTTP_404_NOT_FOUND, f"Event not found: {op.key}")
            base = events_by_key[op.key].model_dump()
            invalid = set(op.fields) - EDITABLE_FIELDS
            if invalid:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_CONTENT, f"Fields cannot be edited: {invalid}"
                )
            base.update(op.fields)
            events_by_key[op.key] = MusicalEvent.model_validate(base)
        elif op.op == "insert":
            new_id = op.key or f"evt_{uuid.uuid4().hex[:16]}"
            data = {"id": new_id, "track_id": str(version.track_id), **op.fields}
            event = MusicalEvent.model_validate(data)
            events_by_key[new_id] = event
            order.append(new_id)

    # Snapshot inmutable: la base y sus exportaciones permanecen recuperables.
    edited_version = ScoreVersion(
        track_id=version.track_id,
        parent_id=version.id,
        revision=current + 1,
        created_by=body.author or user.email,
        parameters={
            **(version.parameters or {}),
            "edit": {"base_version_id": str(version.id), "base_revision": current},
        },
        job_id=None,
    )
    session.add(edited_version)
    await session.flush()

    for key in order:
        ev = events_by_key[key]
        session.add(
            MusicalEventRow(
                score_version_id=edited_version.id,
                track_id=version.track_id,
                key=key,
                type=ev.type.value,
                time_seconds=ev.time_seconds,
                duration_seconds=ev.duration_seconds,
                measure=ev.measure,
                beat=ev.beat,
                pitch_midi=ev.pitch_midi,
                velocity=ev.velocity,
                drum_class=ev.drum_class.value if ev.drum_class else None,
                bpm=ev.bpm,
                numerator=ev.numerator,
                denominator=ev.denominator,
                confidence=ev.confidence.model_dump(exclude_none=True) if ev.confidence else None,
                notation=ev.notation.model_dump(exclude_none=True) if ev.notation else None,
                tablature=ev.tablature.model_dump(exclude_none=True) if ev.tablature else None,
                provenance=ev.provenance.model_dump(mode="json", exclude_none=True)
                if ev.provenance
                else None,
            )
        )
    await session.commit()
    await session.refresh(edited_version)
    log.info(
        "events.edited",
        track_id=str(edited_version.track_id),
        revision=edited_version.revision,
        parent_id=str(version.id),
        ops=len(body.operations),
    )
    return ScoreVersionResponse(
        id=str(edited_version.id),
        revision=edited_version.revision,
        parent_id=str(version.id),
        created_by=edited_version.created_by,
        parameters=edited_version.parameters,
        job_id=None,
        created_at=edited_version.created_at,
        n_events=len(order),
    )


@router.post("/score-versions/{score_version_id}/restore", response_model=ScoreVersionResponse)
async def restore_version(
    owned: OwnedVersion,
    user: CurrentUser,
    session: SessionDep,
):
    """Restaura un snapshot histórico creando una revisión nueva; nunca rebobina ni sobrescribe."""
    source, _ = owned
    latest = await session.scalar(
        select(ScoreVersion)
        .where(ScoreVersion.track_id == source.track_id)
        .order_by(ScoreVersion.revision.desc())
    )
    if latest is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "The track has no current revision")
    restored = ScoreVersion(
        track_id=source.track_id,
        parent_id=latest.id,
        revision=latest.revision + 1,
        created_by=user.email,
        parameters={
            **(source.parameters or {}),
            "restore": {
                "source_version_id": str(source.id),
                "source_revision": source.revision,
                "previous_latest_id": str(latest.id),
            },
        },
        job_id=None,
    )
    session.add(restored)
    await session.flush()
    rows = (
        await session.scalars(
            select(MusicalEventRow).where(MusicalEventRow.score_version_id == source.id)
        )
    ).all()
    session.add_all(event_row(row_to_event(row), restored.id, source.track_id) for row in rows)
    await session.commit()
    await session.refresh(restored)
    log.info(
        "score_version.restored",
        source_id=str(source.id),
        restored_id=str(restored.id),
        revision=restored.revision,
    )
    return ScoreVersionResponse(
        id=str(restored.id),
        revision=restored.revision,
        parent_id=str(latest.id),
        created_by=restored.created_by,
        parameters=restored.parameters,
        job_id=None,
        created_at=restored.created_at,
        n_events=len(rows),
    )


@router.post(
    "/score-versions/{score_version_id}/regenerate",
    status_code=status.HTTP_202_ACCEPTED,
)
async def regenerate(
    body: RegenerateRequest,
    owned: OwnedVersion,
    session: SessionDep,
    settings: SettingsDep,
    pool: ArqPoolDep,
) -> dict[str, Any]:
    """Regenera un intervalo temporal de una pista sin reprocesar separación ni análisis (§5.2,
    F2.13-F2.14): crea un trabajo con `segment` y `regenerate`; las etapas tempranas se reutilizan
    por idempotencia y postprocess fusiona el intervalo nuevo con el resto de la versión base."""
    version, project = owned
    if body.end_seconds <= body.start_seconds:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Empty time range")
    track = await session.get(Track, version.track_id)
    if track is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Track not found")

    audio_asset_id = await _find_original(session, project.id)
    if audio_asset_id is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "The original audio was not found")

    previous_separation = dict((version.parameters or {}).get("separation", {}))
    requested_profile = (
        body.separation_profile
        or previous_separation.get("requested_profile")
        or settings.default_separation_profile
    )
    quality_available = await quality_worker_available(
        pool, quality_configured=settings.quality_profile_enabled
    )
    if requested_profile == "quality" and not quality_available and not body.allow_fallback:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "code": "quality_unavailable",
                "message": "No quality worker is enabled; use fast or allow fallback",
                "capabilities_url": "/v1/system/capabilities",
            },
        )
    execution_profile = (
        "fast" if requested_profile == "quality" and not quality_available else requested_profile
    )
    params = {
        "audio_asset_id": audio_asset_id,
        "mode": "literal",
        "instruments": [
            {"type": track.source_instrument or track.instrument, "tuning": track.tuning}
        ],
        "separation_profile": requested_profile,
        "execution_profile": execution_profile,
        "allow_fallback": body.allow_fallback,
        "separation_options": body.separation_options.model_dump(),
        "notation": (body.notation.model_dump() if body.notation else {"quantization": "adaptive"}),
        "segment": [body.start_seconds, body.end_seconds],
        "regenerate": {
            "base_version_id": str(version.id),
            "start_seconds": body.start_seconds,
            "end_seconds": body.end_seconds,
        },
    }
    job = ProcessingJob(
        project_id=project.id,
        kind="regeneration",
        state=JobState.QUEUED,
        stage=STAGES[0],
        params=params,
        max_retries=settings.job_max_retries,
        trace_id=current_trace_id(),
    )
    session.add(job)
    await session.commit()
    await session.refresh(job)
    await pool.enqueue_job(
        "run_stage",
        str(job.id),
        STAGES[0],
        job.trace_id,
        _queue_name=stage_queue(execution_profile, STAGES[0]),
    )
    log.info(
        "version.regenerate", job_id=str(job.id), interval=[body.start_seconds, body.end_seconds]
    )
    return {"job_id": str(job.id), "state": job.state, "events_url": f"/v1/jobs/{job.id}/events"}


async def _find_original(session: SessionDep, project_id: uuid.UUID) -> str | None:
    from mtt_core.models import AudioAsset

    project = await session.get(Project, project_id)
    configured_fixed_id = (project.settings or {}).get("fixed_audio_asset_id") if project else None
    try:
        fixed_id = uuid.UUID(str(configured_fixed_id))
    except (TypeError, ValueError, AttributeError):
        fixed_id = None
    query = select(AudioAsset).where(
        AudioAsset.project_id == project_id,
        AudioAsset.kind == "original",
        AudioAsset.status == "ready",
    )
    if fixed_id is not None:
        query = query.where(AudioAsset.id == fixed_id)
    asset = await session.scalar(query.order_by(AudioAsset.created_at, AudioAsset.id).limit(1))
    return str(asset.id) if asset else None


@router.post(
    "/score-versions/{score_version_id}/exports",
    status_code=status.HTTP_201_CREATED,
    response_model=ExportResponse,
)
async def create_export(
    body: ExportRequest, owned: OwnedVersion, session: SessionDep, storage: StorageDep
):
    """Genera MIDI o MusicXML bajo demanda para una versión (§9.1, F2.16)."""
    version, project = owned
    params = version.parameters or {}
    if body.format == "musicxml":
        xml = await build_musicxml_export(
            session,
            [version.id],
            title=project.title,
            color_by_confidence=body.color_by_confidence,
            include_tab=body.include_tab,
            semitones=body.semitones,
        )
        data = xml.encode("utf-8")
        mime = "application/vnd.recordare.musicxml+xml"
        ext = "musicxml"
    else:
        data, _ = await build_midi_export(
            session,
            project.id,
            [version.id],
            tempo_bpm=float(params.get("tempo_bpm", 120.0)),
            numerator=int(params.get("numerator", 4)),
            denominator=int(params.get("denominator", 4)),
            quantized=body.quantized,
            semitones=body.semitones,
        )
        mime = "audio/midi"
        ext = "mid"
    export = Export(
        project_id=project.id,
        score_version_id=version.id,
        format=body.format,
        uri=f"projects/{project.id}/exports/{uuid.uuid4().hex}.{ext}",
        checksum=hashlib.sha256(data).hexdigest(),
    )
    await storage.put_bytes(export.uri, data, mime)
    session.add(export)
    await session.commit()
    await session.refresh(export)
    return export_response(export, await storage.presign_get(export.uri, filename=f"export.{ext}"))


@router.get("/projects/{project_id}/exports", response_model=list[ExportResponse])
async def list_exports(project: OwnedProject, session: SessionDep, storage: StorageDep):
    rows = await session.scalars(
        select(Export).where(Export.project_id == project.id).order_by(Export.created_at.desc())
    )
    out = []
    for e in rows:
        name = e.uri.rsplit("/", 1)[-1]
        out.append(export_response(e, await storage.presign_get(e.uri, filename=name)))
    return out
