"""Provisiona copias privadas de las plantillas demo para cada usuario.

La metadata musical se duplica por completo. Los objetos binarios existentes se comparten como
fuentes inmutables y se marcan explícitamente; cualquier salida posterior se escribe bajo el
prefijo del nuevo proyecto. Esto hace que el alta sea rápida y evita multiplicar el coste de Blob.
"""

import copy
import uuid
from typing import Any

from mtt_core.jobs import TERMINAL_STATES
from mtt_core.models import (
    AudioAsset,
    MusicalEventRow,
    ProcessingJob,
    Project,
    ScoreVersion,
    Track,
    User,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


def _remap(value: Any, id_map: dict[str, str]) -> Any:
    if isinstance(value, dict):
        return {key: _remap(item, id_map) for key, item in value.items()}
    if isinstance(value, list):
        return [_remap(item, id_map) for item in value]
    if isinstance(value, str):
        return id_map.get(value, value)
    return copy.deepcopy(value)


async def provision_demo_projects(session: AsyncSession, user: User) -> int:
    """Crea una única copia privada de cada plantilla para ``user``.

    La restricción ``(owner_id, demo_source_project_id)`` completa la idempotencia ante dos
    inicios de sesión concurrentes. Esta función se invoca en cada login para que usuarios ya
    creados también reciban las demos que todavía no tengan.
    """

    templates = (
        await session.scalars(
            select(Project)
            .where(Project.is_demo_template.is_(True), Project.status != "deleted")
            .order_by(Project.created_at)
        )
    ).all()
    if not templates:
        return 0

    existing_sources = set(
        await session.scalars(
            select(Project.demo_source_project_id).where(
                Project.owner_id == user.id,
                Project.demo_source_project_id.is_not(None),
            )
        )
    )
    created = 0
    for template in templates:
        if template.id in existing_sources:
            continue
        await _clone_template(session, template, user)
        created += 1
    return created


async def _clone_template(session: AsyncSession, template: Project, user: User) -> Project:
    clone_id = uuid.uuid4()
    id_map: dict[str, str] = {str(template.id): str(clone_id)}

    source_assets = (
        await session.scalars(
            select(AudioAsset)
            .where(
                AudioAsset.project_id == template.id,
                AudioAsset.status == "ready",
                AudioAsset.kind.not_in(("stem_export", "mix_export")),
            )
            .order_by(AudioAsset.created_at)
        )
    ).all()
    asset_ids = {asset.id: uuid.uuid4() for asset in source_assets}
    id_map.update({str(source): str(target) for source, target in asset_ids.items()})

    source_jobs = (
        await session.scalars(
            select(ProcessingJob)
            .where(ProcessingJob.project_id == template.id)
            .order_by(ProcessingJob.created_at)
        )
    ).all()
    source_jobs = [job for job in source_jobs if job.state in TERMINAL_STATES]
    job_ids = {job.id: uuid.uuid4() for job in source_jobs}
    id_map.update({str(source): str(target) for source, target in job_ids.items()})

    source_tracks = (
        await session.scalars(
            select(Track).where(Track.project_id == template.id).order_by(Track.created_at)
        )
    ).all()
    track_ids = {track.id: uuid.uuid4() for track in source_tracks}
    id_map.update({str(source): str(target) for source, target in track_ids.items()})

    source_versions = (
        await session.scalars(
            select(ScoreVersion)
            .where(ScoreVersion.track_id.in_(list(track_ids)))
            .order_by(ScoreVersion.created_at)
        )
    ).all()
    version_ids = {version.id: uuid.uuid4() for version in source_versions}
    id_map.update({str(source): str(target) for source, target in version_ids.items()})

    clone = Project(
        id=clone_id,
        owner_id=user.id,
        title=template.title,
        status="active",
        settings={
            **_remap(template.settings or {}, id_map),
            "demo": True,
        },
        is_demo_template=False,
        demo_source_project_id=template.id,
    )
    session.add(clone)
    # La copia no usa relaciones ORM para no cargar el grafo completo. PostgreSQL necesita que
    # la fila padre exista antes del INSERT por lotes de assets; un flush explícito evita que un
    # autoflush posterior intente insertar primero las filas hijas.
    await session.flush()

    for asset in source_assets:
        meta = _remap(asset.meta or {}, id_map)
        meta.update(
            {
                "shared_demo_asset": True,
                "demo_source_project_id": str(template.id),
            }
        )
        session.add(
            AudioAsset(
                id=asset_ids[asset.id],
                project_id=clone_id,
                kind=asset.kind,
                uri=asset.uri,
                status="ready",
                original_filename=asset.original_filename,
                mime=asset.mime,
                size_bytes=asset.size_bytes,
                hash=asset.hash,
                duration_seconds=asset.duration_seconds,
                sample_rate=asset.sample_rate,
                channels=asset.channels,
                stem_name=asset.stem_name,
                parent_asset_id=asset_ids.get(asset.parent_asset_id)
                if asset.parent_asset_id
                else None,
                meta=meta,
            )
        )

    for job in source_jobs:
        session.add(
            ProcessingJob(
                id=job_ids[job.id],
                project_id=clone_id,
                kind=job.kind,
                state=job.state,
                stage=job.stage,
                detail=job.detail,
                progress=job.progress,
                retries=job.retries,
                max_retries=job.max_retries,
                error=job.error,
                params=_remap(job.params or {}, id_map),
                stage_results=_remap(job.stage_results or {}, id_map),
                idempotency_key=None,
                cancel_requested=False,
                trace_id=None,
            )
        )

    for track in source_tracks:
        session.add(
            Track(
                id=track_ids[track.id],
                project_id=clone_id,
                source_instrument=track.source_instrument,
                instrument=track.instrument,
                display_name=track.display_name,
                source_type=track.source_type,
                tuning=copy.deepcopy(track.tuning),
                model_ref=track.model_ref,
            )
        )

    for version in source_versions:
        session.add(
            ScoreVersion(
                id=version_ids[version.id],
                track_id=track_ids[version.track_id],
                parent_id=version_ids.get(version.parent_id) if version.parent_id else None,
                revision=version.revision,
                created_by="demo",
                parameters=_remap(version.parameters or {}, id_map),
                job_id=job_ids.get(version.job_id) if version.job_id else None,
            )
        )

    if version_ids:
        source_events = (
            await session.scalars(
                select(MusicalEventRow).where(
                    MusicalEventRow.score_version_id.in_(list(version_ids))
                )
            )
        ).all()
        for event in source_events:
            session.add(
                MusicalEventRow(
                    id=uuid.uuid4(),
                    score_version_id=version_ids[event.score_version_id],
                    track_id=track_ids[event.track_id],
                    key=event.key,
                    type=event.type,
                    time_seconds=event.time_seconds,
                    duration_seconds=event.duration_seconds,
                    measure=event.measure,
                    beat=event.beat,
                    pitch_midi=event.pitch_midi,
                    velocity=event.velocity,
                    drum_class=event.drum_class,
                    bpm=event.bpm,
                    numerator=event.numerator,
                    denominator=event.denominator,
                    confidence=copy.deepcopy(event.confidence),
                    notation=copy.deepcopy(event.notation),
                    tablature=copy.deepcopy(event.tablature),
                    provenance=copy.deepcopy(event.provenance),
                )
            )

    await session.flush()
    return clone
