"""Trabajos de transcripción: creación idempotente, estado, SSE, cancelación y
reanudación (§9, §10)."""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from arq.connections import ArqRedis
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from mtt_core.compute_timeline import (
    COMPUTE_BOOT_ID_KEY,
    append_compute_event,
    compute_engine,
    compute_timeline,
    new_compute_event,
)
from mtt_core.jobs import (
    RENOTATION,
    RENOTATION_STAGES,
    STAGES,
    TERMINAL_STATES,
    JobState,
    stages_for_job,
)
from mtt_core.models import (
    AudioAsset,
    ProcessingJob,
    Project,
    ScoreVersion,
    Track,
)
from mtt_core.queues import stage_dispatch_id, stage_queue
from mtt_core.storage import Storage
from observability import current_trace_id, get_logger
from sqlalchemy import select, update

from api.compute_control import request_compute_for_job
from api.config import Settings
from api.deps import CurrentUser, SessionDep, SettingsDep
from api.muscriptor_probe import probe_muscriptor
from api.queue import get_arq_pool, purge_queued_stage_messages
from api.routers.projects import OwnedProject
from api.schemas import (
    GuitarSeparationRequest,
    JobResponse,
    MeterRequest,
    SeparationRequest,
    TranscriptionRequest,
)
from api.storage import get_storage
from api.track_audio import derived_keys
from api.worker_capabilities import quality_worker_available

router = APIRouter(prefix="/v1", tags=["jobs"])
log = get_logger("api.jobs")

ArqPoolDep = Annotated[ArqRedis, Depends(get_arq_pool)]
StorageDep = Annotated[Storage, Depends(get_storage)]
STAGE_TASK = "run_stage"


def _required_quality_device(settings) -> str | None:
    if settings.elastic_compute_enabled or settings.compute_backend == "cuda":
        return "cuda"
    return None


def _initial_compute_state(settings, *, worker_ready: bool) -> tuple[JobState, str | None]:
    if settings.elastic_compute_enabled and not worker_ready:
        return JobState.WAITING_FOR_COMPUTE, "GPU capacity requested…"
    return JobState.QUEUED, None


STEM_LABELS = {"lead_guitar": "lead guitar", "rhythm_guitar": "rhythm guitar"}


def job_label(job: ProcessingJob) -> str:
    """Qué hace el trabajo, dicho para quien lo pidió."""
    params = job.params or {}
    request = (params.get("plan") or {}).get("request") or {}
    if job.kind == "transcription":
        source = params.get("source_stem_name") or request.get("source") or "mix"
        if source == "mix":
            return "Get the notes · full mix"
        return f"Get the notes · {STEM_LABELS.get(source, source)} track"
    if job.kind == RENOTATION:
        notation = params.get("notation") or {}
        meter = notation.get("meter") or request.get("meter") or "auto"
        return f"Time signature · {'automatic' if meter == 'auto' else meter}"
    return {
        "separation": "Separate the audio tracks",
        "guitar_separation": "Split the guitars",
        "arrangement": "Update the piano version"
        if request.get("track_id")
        else "Write the piano version",
        "regeneration": "Redo a passage",
    }.get(job.kind, job.kind.replace("_", " ").capitalize())


def plan_info(job: ProcessingJob) -> dict[str, Any] | None:
    plan = (job.params or {}).get("plan")
    if not plan:
        return None
    return {
        "id": plan["id"],
        "goal": plan["goal"],
        "step": plan["step"],
        "total": plan["total"],
        "held": bool(plan.get("held_by")),
    }


def never_started(job: ProcessingJob) -> bool:
    """Paso de un encargo que no llegó a salir de la espera: no hay etapa que reanudar."""
    params = job.params or {}
    return "plan" in params and "dispatch_generation" not in params


def job_response(job: ProcessingJob) -> JobResponse:
    timeline = compute_timeline(job.params)
    return JobResponse(
        job_id=str(job.id),
        project_id=str(job.project_id),
        kind=job.kind,
        state=job.state,
        cancel_requested=job.cancel_requested,
        stage=job.stage,
        detail=job.detail,
        progress=job.progress,
        retries=job.retries,
        error=job.error,
        label=job_label(job),
        plan=plan_info(job),
        estimated_stages=list(stages_for_job(job.kind)),
        stage_results=job.stage_results or {},
        compute_boot_id=(job.params or {}).get(COMPUTE_BOOT_ID_KEY),
        compute_phase=str(timeline[-1]["name"]) if timeline else None,
        compute_timeline=timeline,
        events_url=f"/v1/jobs/{job.id}/events",
        created_at=job.created_at,
        updated_at=job.updated_at,
    )


async def enqueue_stage(pool: ArqRedis, job: ProcessingJob, stage: str, delay: float = 0) -> None:
    await pool.enqueue_job(
        STAGE_TASK,
        str(job.id),
        stage,
        job.trace_id,
        _queue_name=stage_queue(
            job.params.get("execution_profile") or job.params.get("separation_profile"),
            stage,
            execution_target=job.params.get("execution_target"),
            engine=compute_engine(job.params),
        ),
        _job_id=stage_dispatch_id(
            str(job.id),
            stage,
            int((job.params or {}).get("dispatch_generation", 0)),
        ),
        _defer_by=timedelta(seconds=delay) if delay else None,
    )


async def replace_output_family(
    session: SessionDep,
    project: Project,
    fixed_original_id: uuid.UUID,
    family: str,
) -> tuple[list[str], list[str], dict[str, int]]:
    """Retira las salidas de audio que una generación completa va a sustituir.

    Los objetos se eliminan después del commit para que la sustitución de filas y la creación del
    nuevo trabajo sean atómicas en base de datos. Las transcripciones se conservan durante el
    proceso y se sustituyen por instrumento en ``publish``; así un fallo no destruye el resultado
    anterior y las pistas no afectadas permanecen disponibles.
    """
    object_keys: list[str] = []
    object_prefixes: list[str] = []
    removed = {
        "stems": 0,
        "stem_exports": 0,
        "mix_exports": 0,
        "versions": 0,
        "tracks": 0,
        "exports": 0,
    }

    if family == "separation":
        normalized = (
            await session.scalars(
                select(AudioAsset).where(
                    AudioAsset.project_id == project.id,
                    AudioAsset.kind == "normalized",
                    AudioAsset.parent_asset_id == fixed_original_id,
                )
            )
        ).all()
        normalized_ids = [asset.id for asset in normalized]
        lineage_ids = [fixed_original_id, *normalized_ids]
        stems = (
            await session.scalars(
                select(AudioAsset).where(
                    AudioAsset.project_id == project.id,
                    AudioAsset.kind == "stem",
                    AudioAsset.parent_asset_id.in_(lineage_ids),
                )
            )
        ).all()
        stem_ids = [stem.id for stem in stems]
        descendant_levels: list[list[AudioAsset]] = []
        frontier = stem_ids
        while frontier:
            children = (
                await session.scalars(
                    select(AudioAsset).where(
                        AudioAsset.project_id == project.id,
                        AudioAsset.parent_asset_id.in_(frontier),
                    )
                )
            ).all()
            if not children:
                break
            descendant_levels.append(list(children))
            frontier = [asset.id for asset in children]
        descendants = [asset for level in descendant_levels for asset in level]
        descendant_ids = [asset.id for asset in descendants]
        removed["stem_exports"] = sum(
            1 for asset in descendants if asset.kind == "stem_export"
        )
        mix_exports = (
            await session.scalars(
                select(AudioAsset).where(
                    AudioAsset.project_id == project.id,
                    AudioAsset.kind == "mix_export",
                    *(
                        (AudioAsset.id.not_in(descendant_ids),)
                        if descendant_ids
                        else ()
                    ),
                )
            )
        ).all()
        for mix_export in mix_exports:
            if mix_export.uri.startswith(f"projects/{project.id}/"):
                object_keys.append(mix_export.uri)
            await session.delete(mix_export)
        removed["mix_exports"] = len(mix_exports)
        if mix_exports:
            await session.flush()
        for level in reversed(descendant_levels):
            for descendant in level:
                if descendant.uri.startswith(f"projects/{project.id}/"):
                    object_keys.append(descendant.uri)
                object_keys.extend(derived_keys(descendant))
                await session.delete(descendant)
            await session.flush()
        for stem in stems:
            if stem.uri.startswith(f"projects/{project.id}/"):
                object_keys.append(stem.uri)
            object_keys.extend(derived_keys(stem))
            await session.delete(stem)
        removed["stems"] = len(stems) + sum(
            1 for asset in descendants if asset.kind == "stem"
        )

    return object_keys, object_prefixes, removed


async def delete_replaced_objects(
    storage: Storage, object_keys: list[str], object_prefixes: list[str]
) -> None:
    for key in set(object_keys):
        try:
            await storage.delete_object(key)
        except Exception as exc:  # noqa: BLE001 — una clave obsoleta no bloquea la regeneración
            log.warning("engine_output.object_delete_failed", key=key, error=str(exc))
    for prefix in set(object_prefixes):
        try:
            await storage.delete_prefix(prefix)
        except Exception as exc:  # noqa: BLE001
            log.warning("engine_output.prefix_delete_failed", prefix=prefix, error=str(exc))


async def get_fixed_original(
    session: SessionDep, project: Project, audio_asset_id: str
) -> tuple[AudioAsset, uuid.UUID]:
    try:
        asset = await session.get(AudioAsset, uuid.UUID(audio_asset_id))
    except ValueError:
        asset = None
    if asset is None or asset.project_id != project.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Audio asset not found")
    if asset.status != "ready":
        raise HTTPException(
            status.HTTP_409_CONFLICT, "The asset is not ready (upload and complete it)"
        )
    configured_fixed_id = (project.settings or {}).get("fixed_audio_asset_id")
    fixed_original_id: uuid.UUID | None
    try:
        fixed_original_id = uuid.UUID(str(configured_fixed_id))
    except (TypeError, ValueError, AttributeError):
        fixed_original_id = await session.scalar(
            select(AudioAsset.id)
            .where(
                AudioAsset.project_id == project.id,
                AudioAsset.kind == "original",
                AudioAsset.status == "ready",
            )
            .order_by(AudioAsset.created_at, AudioAsset.id)
            .limit(1)
        )
    if asset.kind != "original" or asset.id != fixed_original_id:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Processing can only use the original audio fixed when the project was created",
        )
    return asset, fixed_original_id


async def get_transcription_source(
    session: SessionDep, project: Project, audio_asset_id: str
) -> tuple[AudioAsset, uuid.UUID]:
    """Acepta el audio fijo o uno de los stems vigentes del proyecto."""
    try:
        asset = await session.get(AudioAsset, uuid.UUID(audio_asset_id))
    except ValueError:
        asset = None
    if asset is None or asset.project_id != project.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Audio track not found")
    if asset.status != "ready":
        raise HTTPException(status.HTTP_409_CONFLICT, "The audio track is not ready yet")

    configured_fixed_id = (project.settings or {}).get("fixed_audio_asset_id")
    fixed_original_id: uuid.UUID | None
    try:
        fixed_original_id = uuid.UUID(str(configured_fixed_id))
    except (TypeError, ValueError, AttributeError):
        fixed_original_id = await session.scalar(
            select(AudioAsset.id)
            .where(
                AudioAsset.project_id == project.id,
                AudioAsset.kind == "original",
                AudioAsset.status == "ready",
            )
            .order_by(AudioAsset.created_at, AudioAsset.id)
            .limit(1)
        )
    if fixed_original_id is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "The project does not have a ready original audio file"
        )
    if asset.kind == "original" and asset.id != fixed_original_id:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Only the fixed original audio or one of its stems can be transcribed",
        )
    if asset.kind not in {"original", "stem"}:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Only the fixed original audio or one of its stems can be transcribed",
        )
    return asset, fixed_original_id


async def replace_guitar_instance_outputs(
    session: SessionDep, source_guitar: AudioAsset
) -> list[str]:
    """Retira sólo una separación Lead/Rhythm anterior de esta pista de guitarra."""
    outputs = (
        await session.scalars(
            select(AudioAsset).where(
                AudioAsset.project_id == source_guitar.project_id,
                AudioAsset.kind == "stem",
                AudioAsset.parent_asset_id == source_guitar.id,
                AudioAsset.stem_name.in_(("lead_guitar", "rhythm_guitar")),
            )
        )
    ).all()
    output_ids = [asset.id for asset in outputs]
    descendant_levels: list[list[AudioAsset]] = []
    frontier = output_ids
    while frontier:
        children = (
            await session.scalars(
                select(AudioAsset).where(
                    AudioAsset.project_id == source_guitar.project_id,
                    AudioAsset.parent_asset_id.in_(frontier),
                )
            )
        ).all()
        if not children:
            break
        descendant_levels.append(list(children))
        frontier = [asset.id for asset in children]
    descendants = [asset for level in descendant_levels for asset in level]
    keys = [key for asset in [*descendants, *outputs] for key in (asset.uri, *derived_keys(asset))]
    for level in reversed(descendant_levels):
        for asset in level:
            await session.delete(asset)
        await session.flush()
    for asset in outputs:
        await session.delete(asset)
    return keys


async def active_generation(
    session: SessionDep, project: Project, starting: ProcessingJob | None = None
) -> ProcessingJob | None:
    """`starting`: el paso que sale de la espera; los demás que siguen esperando no cuentan."""
    return await session.scalar(
        select(ProcessingJob).where(
            ProcessingJob.project_id == project.id,
            *(
                (ProcessingJob.id != starting.id, ProcessingJob.state != JobState.PENDING)
                if starting is not None
                else ()
            ),
            ProcessingJob.kind.in_(
                ("separation", "guitar_separation", "transcription", RENOTATION)
            ),
            ProcessingJob.state.not_in(TERMINAL_STATES),
        ).limit(1)
    )


async def reject_active_generation(
    session: SessionDep, project: Project, starting: ProcessingJob | None = None
) -> None:
    if await active_generation(session, project, starting) is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This project already has an active generation; cancel it or wait",
        )


def _store_job(
    session: SessionDep,
    project: Project,
    settings: Settings,
    job: ProcessingJob | None,
    *,
    job_id: uuid.UUID,
    kind: str,
    params: dict[str, Any],
    state: JobState = JobState.QUEUED,
    detail: str | None = None,
    idempotency_key: str | None = None,
) -> ProcessingJob:
    """Crea el trabajo, o pone en marcha el que esperaba su turno en un encargo."""
    progress = 1 if state == JobState.WAITING_FOR_COMPUTE else 0
    stage = stages_for_job(kind)[0]
    if job is None:
        job = ProcessingJob(
            id=job_id,
            project_id=project.id,
            kind=kind,
            state=state,
            stage=stage,
            detail=detail,
            progress=progress,
            params=params,
            max_retries=settings.job_max_retries,
            idempotency_key=f"{project.id}:{idempotency_key}" if idempotency_key else None,
            trace_id=current_trace_id(),
        )
        session.add(job)
        return job
    job.params = {**params, "plan": (job.params or {})["plan"]}
    job.state = state
    job.stage = stage
    job.detail = detail
    job.progress = progress
    job.error = None
    # La duración se cuenta desde que empieza, no desde que se pidió.
    job.created_at = datetime.now(UTC)
    return job


async def start_separation(
    session: SessionDep,
    project: Project,
    settings: Settings,
    pool: ArqRedis,
    storage: Storage,
    body: SeparationRequest,
    *,
    job: ProcessingJob | None = None,
    idempotency_key: str | None = None,
) -> ProcessingJob:
    _, fixed_original_id = await get_fixed_original(session, project, body.audio_asset_id)
    await reject_active_generation(session, project, job)
    quality_ready = await quality_worker_available(
        pool,
        quality_configured=settings.quality_profile_enabled,
        required_device=_required_quality_device(settings),
        required_engine="separation",
    )
    if not settings.quality_profile_enabled or (
        not quality_ready and not settings.elastic_compute_enabled
    ):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "code": "quality_unavailable",
                "message": "No BS-RoFormer quality worker is enabled",
                "capabilities_url": "/v1/system/capabilities",
            },
        )
    job_id = job.id if job is not None else uuid.uuid4()
    initial_state, initial_detail = _initial_compute_state(settings, worker_ready=quality_ready)
    params = {
        **body.model_dump(mode="json"),
        "workflow": "separation",
        "transcription_engine": "separation",
        "engine_class": "separation",
        "execution_profile": "quality",
        "execution_target": "gpu" if settings.elastic_compute_enabled else "cpu",
        "required_compute": "gpu" if settings.elastic_compute_enabled else "cpu",
        "generation_id": str(job_id),
        "dispatch_generation": 0,
    }
    if settings.elastic_compute_enabled:
        params, _ = append_compute_event(
            params,
            new_compute_event("job_committed", source="api", engine="separation"),
        )
    object_keys, object_prefixes, removed = await replace_output_family(
        session, project, fixed_original_id, "separation"
    )
    job = _store_job(
        session,
        project,
        settings,
        job,
        job_id=job_id,
        kind="separation",
        params=params,
        state=initial_state,
        detail=initial_detail,
        idempotency_key=idempotency_key,
    )
    await session.commit()
    await session.refresh(job)
    await delete_replaced_objects(storage, object_keys, object_prefixes)
    await enqueue_stage(pool, job, STAGES[0])
    await request_compute_for_job(settings, job)
    log.info(
        "separation.created",
        job_id=str(job.id),
        project_id=str(project.id),
        model="bs-roformer",
        replaced=removed,
    )
    return job


@router.post(
    "/projects/{project_id}/separations",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=JobResponse,
)
async def create_separation(
    body: SeparationRequest,
    project: OwnedProject,
    session: SessionDep,
    settings: SettingsDep,
    pool: ArqPoolDep,
    storage: StorageDep,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    """Separa el audio original fijo en seis pistas con BS-RoFormer."""
    if idempotency_key:
        existing = await session.scalar(
            select(ProcessingJob).where(
                ProcessingJob.idempotency_key == f"{project.id}:{idempotency_key}"
            )
        )
        if existing is not None:
            await request_compute_for_job(settings, existing)
            return job_response(existing)

    job = await start_separation(
        session, project, settings, pool, storage, body, idempotency_key=idempotency_key
    )
    return job_response(job)


async def start_guitar_separation(
    session: SessionDep,
    project: Project,
    settings: Settings,
    pool: ArqRedis,
    storage: Storage,
    body: GuitarSeparationRequest,
    *,
    job: ProcessingJob | None = None,
    idempotency_key: str | None = None,
) -> ProcessingJob:
    source_guitar, _ = await get_transcription_source(
        session, project, body.audio_asset_id
    )
    if source_guitar.kind != "stem" or source_guitar.stem_name != "guitar":
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Lead/Rhythm separation can only use the separated Guitar audio track",
        )
    await reject_active_generation(session, project, job)
    quality_ready = await quality_worker_available(
        pool,
        quality_configured=settings.quality_profile_enabled,
        required_device=_required_quality_device(settings),
        required_engine="separation",
    )
    if not settings.quality_profile_enabled or (
        not quality_ready and not settings.elastic_compute_enabled
    ):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "code": "quality_unavailable",
                "message": "No Mel-Band RoFormer quality worker is enabled",
                "capabilities_url": "/v1/system/capabilities",
            },
        )

    job_id = job.id if job is not None else uuid.uuid4()
    initial_state, initial_detail = _initial_compute_state(settings, worker_ready=quality_ready)
    params = {
        **body.model_dump(mode="json"),
        "workflow": "guitar_separation",
        "separation_variant": "lead_rhythm_guitar",
        "transcription_engine": "separation",
        "engine_class": "separation",
        "separation_profile": "quality",
        "execution_profile": "quality",
        "execution_target": "gpu" if settings.elastic_compute_enabled else "cpu",
        "required_compute": "gpu" if settings.elastic_compute_enabled else "cpu",
        "generation_id": str(job_id),
        "dispatch_generation": 0,
    }
    if settings.elastic_compute_enabled:
        params, _ = append_compute_event(
            params,
            new_compute_event("job_committed", source="api", engine="separation"),
        )
    object_keys = await replace_guitar_instance_outputs(session, source_guitar)
    job = _store_job(
        session,
        project,
        settings,
        job,
        job_id=job_id,
        kind="guitar_separation",
        params=params,
        state=initial_state,
        detail=initial_detail,
        idempotency_key=idempotency_key,
    )
    await session.commit()
    await session.refresh(job)
    await delete_replaced_objects(storage, object_keys, [])
    await enqueue_stage(pool, job, STAGES[0])
    await request_compute_for_job(settings, job)
    log.info(
        "guitar_separation.created",
        job_id=str(job.id),
        project_id=str(project.id),
        source_asset_id=str(source_guitar.id),
        model="mel-band-roformer-lead-rhythm",
    )
    return job


@router.post(
    "/projects/{project_id}/guitar-separations",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=JobResponse,
)
async def create_guitar_separation(
    body: GuitarSeparationRequest,
    project: OwnedProject,
    session: SessionDep,
    settings: SettingsDep,
    pool: ArqPoolDep,
    storage: StorageDep,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    """Separa el stem agregado de guitarra en guitarra solista y rítmica."""
    if idempotency_key:
        existing = await session.scalar(
            select(ProcessingJob).where(
                ProcessingJob.idempotency_key == f"{project.id}:{idempotency_key}"
            )
        )
        if existing is not None:
            await request_compute_for_job(settings, existing)
            return job_response(existing)

    job = await start_guitar_separation(
        session, project, settings, pool, storage, body, idempotency_key=idempotency_key
    )
    return job_response(job)


async def start_transcription(
    session: SessionDep,
    project: Project,
    settings: Settings,
    pool: ArqRedis,
    storage: Storage,
    body: TranscriptionRequest,
    *,
    job: ProcessingJob | None = None,
    idempotency_key: str | None = None,
) -> ProcessingJob:
    source_asset, fixed_original_id = await get_transcription_source(
        session, project, body.audio_asset_id
    )
    await reject_active_generation(session, project, job)

    params = body.model_dump(mode="json")
    compute_ready = True
    execution_target = "gpu" if settings.elastic_compute_enabled else "cpu"
    if not settings.muscriptor_enabled:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "code": "muscriptor_unavailable",
                "message": "MuScriptor is not enabled in this deployment",
                "capabilities_url": "/v1/system/capabilities",
            },
        )
    capability = await probe_muscriptor(settings.muscriptor_base_url)
    if not capability.available and not settings.elastic_compute_enabled:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "code": "muscriptor_unavailable",
                "message": capability.reason or "The MuScriptor service is not ready",
                "capabilities_url": "/v1/system/capabilities",
            },
        )
    quality_ready = True
    if settings.elastic_compute_enabled:
        quality_ready = await quality_worker_available(
            pool,
            quality_configured=settings.quality_profile_enabled,
            required_device=_required_quality_device(settings),
            required_engine="muscriptor",
        )
        if not settings.quality_profile_enabled:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail={
                    "code": "gpu_unavailable",
                    "message": "The deployment has not configured the GPU worker",
                    "capabilities_url": "/v1/system/capabilities",
                },
            )
    compute_ready = capability.available and quality_ready
    params["separation_profile"] = "direct"
    params["execution_profile"] = "quality" if settings.elastic_compute_enabled else "fast"
    params["muscriptor_device"] = settings.muscriptor_device
    params["execution_target"] = execution_target
    params["required_compute"] = "gpu" if execution_target == "gpu" else "cpu"
    params["source_audio_asset_id"] = str(source_asset.id)
    params["source_audio_kind"] = source_asset.kind
    if source_asset.stem_name:
        params["source_stem_name"] = source_asset.stem_name
    if body.transcription_backend == "high_resolution_piano" and not (
        source_asset.kind == "stem" and source_asset.stem_name == "piano"
    ):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "The specialized piano model can only transcribe a separated Piano track"
            ),
        )
    params["transcription_backend"] = body.transcription_backend
    job_id = job.id if job is not None else uuid.uuid4()
    initial_state, initial_detail = _initial_compute_state(settings, worker_ready=compute_ready)
    params["generation_id"] = str(job_id)
    params["dispatch_generation"] = 0
    params["engine_class"] = "muscriptor"
    if settings.elastic_compute_enabled:
        params, _ = append_compute_event(
            params, new_compute_event("job_committed", source="api", engine="muscriptor")
        )
    object_keys, object_prefixes, removed = await replace_output_family(
        session, project, fixed_original_id, "transcription"
    )
    job = _store_job(
        session,
        project,
        settings,
        job,
        job_id=job_id,
        kind="transcription",
        params=params,
        state=initial_state,
        detail=initial_detail,
        idempotency_key=idempotency_key,
    )
    await session.commit()
    await session.refresh(job)
    await delete_replaced_objects(storage, object_keys, object_prefixes)
    await enqueue_stage(pool, job, STAGES[0])
    await request_compute_for_job(settings, job)
    log.info(
        "job.created",
        job_id=str(job.id),
        project_id=str(project.id),
        requested_profile=params["separation_profile"],
        execution_profile=params["execution_profile"],
        transcription_engine=body.transcription_engine,
        transcription_backend=params["transcription_backend"],
        replaced=removed,
        allow_fallback=body.allow_fallback,
    )
    return job


@router.post(
    "/projects/{project_id}/transcriptions",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=JobResponse,
)
async def create_transcription(
    body: TranscriptionRequest,
    project: OwnedProject,
    session: SessionDep,
    settings: SettingsDep,
    pool: ArqPoolDep,
    storage: StorageDep,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    """Crea el trabajo (§9.2). Con la misma Idempotency-Key devuelve el trabajo existente."""
    if idempotency_key:
        existing = await session.scalar(
            select(ProcessingJob).where(
                ProcessingJob.idempotency_key == f"{project.id}:{idempotency_key}"
            )
        )
        if existing is not None:
            await request_compute_for_job(settings, existing)
            return job_response(existing)

    job = await start_transcription(
        session, project, settings, pool, storage, body, idempotency_key=idempotency_key
    )
    return job_response(job)


async def start_renotation(
    session: SessionDep,
    project: Project,
    settings: Settings,
    pool: ArqRedis,
    body: MeterRequest,
    *,
    job: ProcessingJob | None = None,
) -> ProcessingJob:
    await reject_active_generation(session, project, job)
    transcribed = await session.scalar(
        select(ScoreVersion.id)
        .join(Track, Track.id == ScoreVersion.track_id)
        .where(Track.project_id == project.id, Track.source_type.like("transcription%"))
        .limit(1)
    )
    if transcribed is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Transcribe the song first")
    # No usa modelos, pero con cómputo elástico el único worker es el de la GPU.
    elastic = settings.elastic_compute_enabled
    ready = not elastic or await quality_worker_available(
        pool,
        quality_configured=settings.quality_profile_enabled,
        required_device=_required_quality_device(settings),
        required_engine="muscriptor",
    )
    initial_state, initial_detail = _initial_compute_state(settings, worker_ready=ready)
    target = "gpu" if elastic else "cpu"
    job = _store_job(
        session,
        project,
        settings,
        job,
        job_id=job.id if job is not None else uuid.uuid4(),
        kind=RENOTATION,
        params={
            "notation": {"meter": body.meter},
            "execution_profile": "quality" if elastic else "fast",
            "execution_target": target,
            "required_compute": target,
            "engine_class": "muscriptor",
            "dispatch_generation": 0,
        },
        state=initial_state,
        detail=initial_detail,
    )
    await session.commit()
    await session.refresh(job)
    await enqueue_stage(pool, job, RENOTATION_STAGES[0])
    await request_compute_for_job(settings, job)
    log.info("job.created", job_id=str(job.id), project_id=str(project.id), meter=body.meter)
    return job


@router.post(
    "/projects/{project_id}/meter",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=JobResponse,
)
async def change_meter(
    body: MeterRequest,
    project: OwnedProject,
    session: SessionDep,
    settings: SettingsDep,
    pool: ArqPoolDep,
):
    """Reescribe las transcripciones con otro compás desde las notas guardadas, sin modelos."""
    return job_response(await start_renotation(session, project, settings, pool, body))


def wake_plans(app: FastAPI) -> None:
    """Despierta al que reparte los encargos, sin esperar a su siguiente vuelta."""
    event = getattr(app.state, "plan_wakeup", None)
    if event is not None:
        event.set()


async def release_held(session: SessionDep, job: ProcessingJob) -> None:
    """Devuelve a la espera los pasos que se pararon porque este falló o se canceló."""
    stopped = await session.scalars(
        select(ProcessingJob).where(
            ProcessingJob.project_id == job.project_id, ProcessingJob.state == JobState.CANCELLED
        )
    )
    held: dict[str, list[ProcessingJob]] = {}
    for other in stopped:
        by = ((other.params or {}).get("plan") or {}).get("held_by")
        if by:
            held.setdefault(by, []).append(other)
    queue = [str(job.id)]
    while queue:
        for other in held.pop(queue.pop(), []):
            plan = {k: v for k, v in other.params["plan"].items() if k != "held_by"}
            other.params = {**other.params, "plan": plan}
            other.state = JobState.PENDING
            other.detail = None
            queue.append(str(other.id))


async def get_owned_job(job_id: str, user: CurrentUser, session: SessionDep) -> ProcessingJob:
    try:
        jid = uuid.UUID(job_id)
    except ValueError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Job not found") from exc
    job = await session.get(ProcessingJob, jid)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Job not found")
    project = await session.get(Project, job.project_id)
    if (
        project is None
        or project.owner_id != user.id
        or project.is_demo_template
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Job not found")
    return job


OwnedJob = Annotated[ProcessingJob, Depends(get_owned_job)]


@router.get("/jobs/{job_id}", response_model=JobResponse)
async def get_job(job: OwnedJob):
    return job_response(job)


@router.get("/projects/{project_id}/jobs", response_model=list[JobResponse])
async def list_jobs(project: OwnedProject, session: SessionDep):
    rows = await session.scalars(
        select(ProcessingJob)
        .where(ProcessingJob.project_id == project.id)
        .order_by(ProcessingJob.created_at.desc())
    )
    return [job_response(j) for j in rows]


@router.post("/jobs/{job_id}/cancel", response_model=JobResponse)
async def cancel_job(job: OwnedJob, session: SessionDep, pool: ArqPoolDep):
    if job.state in TERMINAL_STATES:
        raise HTTPException(status.HTTP_409_CONFLICT, f"The job is already in state {job.state}")
    queued = job.state in (
        JobState.CREATED,
        JobState.PENDING,
        JobState.QUEUED,
        JobState.WAITING_FOR_COMPUTE,
        JobState.RETRYING,
    )
    job.cancel_requested = True
    if queued:
        job.state = JobState.CANCELLED
        job.detail = "Cancelled by the user"
    else:
        job.detail = "Cancellation requested; stopping the process…"
    await session.commit()
    await session.refresh(job)
    if queued:
        try:
            purged = await purge_queued_stage_messages(pool, str(job.id))
            log.info("job.queue_purged", job_id=str(job.id), messages=purged)
        except Exception as exc:  # noqa: BLE001 — el estado cancelado sigue siendo autoritativo
            log.warning("job.queue_purge_failed", job_id=str(job.id), error=str(exc))
    return job_response(job)


@router.delete("/jobs/{job_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_job(job: OwnedJob, session: SessionDep):
    """Elimina un trabajo terminado del historial. Un trabajo en curso debe cancelarse antes.

    Las versiones de partitura que generó se conservan (solo se desliga la referencia al
    trabajo); el material musical no se pierde al limpiar el historial."""
    if job.state not in TERMINAL_STATES:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Cancel the job before deleting it (it is still running)"
        )
    await session.execute(
        update(ScoreVersion).where(ScoreVersion.job_id == job.id).values(job_id=None)
    )
    await session.delete(job)
    await session.commit()
    log.info("job.deleted", job_id=str(job.id))


@router.post("/jobs/{job_id}/resume", response_model=JobResponse)
async def resume_job(
    job: OwnedJob,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    pool: ArqPoolDep,
):
    """Reanuda desde la última etapa válida sin volver a subir el audio (§3.2, F1.10)."""
    if job.state not in (JobState.FAILED, JobState.CANCELLED):
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Solo se pueden reanudar trabajos fallidos o cancelados"
        )
    project = await session.get(Project, job.project_id)
    assert project is not None
    if never_started(job) or await active_generation(session, project, job) is not None:
        # Con otra cosa en marcha se pone a la cola, y seguirá por la etapa en la que se quedó.
        if "plan" not in (job.params or {}):
            alone = {"id": str(job.id), "step": 1, "total": 1, "needs": [], "request": {}}
            job.params = {**(job.params or {}), "plan": alone}
        job.state = JobState.PENDING
        job.detail = None
        job.error = None
        job.cancel_requested = False
        await release_held(session, job)
        await session.commit()
        await session.refresh(job)
        wake_plans(request.app)
        return job_response(job)
    await restart_job(session, settings, pool, job)
    return job_response(job)


async def restart_job(
    session: SessionDep, settings: Settings, pool: ArqRedis, job: ProcessingJob
) -> None:
    """Vuelve a la primera etapa sin hacer de un trabajo que ya había empezado."""
    done = set(job.stage_results or {})
    stage = next((s for s in stages_for_job(job.kind) if s not in done), None)
    if stage is None:
        job.state = JobState.COMPLETED
        job.progress = 100
        await session.commit()
        return
    worker_ready = True
    if (job.params or {}).get("execution_target") == "gpu":
        worker_ready = await quality_worker_available(
            pool,
            quality_configured=settings.quality_profile_enabled,
            required_device=_required_quality_device(settings),
            required_engine=compute_engine(job.params),
        )
    job.state, job.detail = _initial_compute_state(settings, worker_ready=worker_ready)
    job.stage = stage
    job.cancel_requested = False
    job.retries = 0
    job.error = None
    job.params = {
        **(job.params or {}),
        "dispatch_generation": int((job.params or {}).get("dispatch_generation", 0)) + 1,
    }
    await release_held(session, job)
    await session.commit()
    await session.refresh(job)
    await enqueue_stage(pool, job, stage)
    await request_compute_for_job(settings, job)
    log.info("job.resumed", job_id=str(job.id), stage=stage)


@router.get("/jobs/{job_id}/events")
async def job_events(
    job_id: str,
    request: Request,
    user: CurrentUser,
    session: SessionDep,
):
    """Progreso SSE autenticado por cookie HttpOnly; nunca acepta credenciales en la URL."""
    job = await get_owned_job(job_id, user, session)

    sessionmaker = request.app.state.sessionmaker

    async def stream() -> AsyncIterator[str]:
        last: tuple | None = None
        jid = job.id
        while True:
            if await request.is_disconnected():
                break
            async with sessionmaker() as s:
                current = await s.get(ProcessingJob, jid)
            if current is None:
                break
            snapshot = (
                current.state,
                current.stage,
                current.detail,
                current.progress,
                current.error,
            )
            if snapshot != last:
                last = snapshot
                payload = job_response(current).model_dump(mode="json")
                yield f"event: progress\ndata: {json.dumps(payload)}\n\n"
            if current.state in TERMINAL_STATES:
                yield "event: end\ndata: {}\n\n"
                break
            await asyncio.sleep(1.0)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
