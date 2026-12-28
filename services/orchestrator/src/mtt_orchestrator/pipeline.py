"""Orquestación de la canalización (§6.3, §10; decisión D-06: cola + máquina de estados).

Cada etapa se ejecuta como una tarea arq independiente (`run_stage`). Al terminar, encola la
siguiente. El estado vive en `processing_jobs`; los resultados de etapa se indexan por clave
de idempotencia en `stage_artifacts`, de modo que un mensaje duplicado o una reanudación
reutilizan el artefacto en lugar de recomputar (§10.1).
"""

import asyncio
import contextlib
import json
import math
import os
import re
import shutil
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from mtt_core.compute_timeline import (
    append_compute_event,
    compute_engine,
    new_compute_event,
)
from mtt_core.config import Settings
from mtt_core.jobs import (
    COMPUTE_PREPARATION_END_PROGRESS,
    STAGES,
    TERMINAL_STATES,
    JobState,
    backoff_seconds,
    classify_error,
    next_stage,
    stage_key,
    stage_progress,
    stages_for_job,
)
from mtt_core.models import ProcessingJob, Project, StageArtifact
from mtt_core.storage import Storage
from observability import bind_trace_id, clear_context, get_logger
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

log = get_logger("orchestrator")
WORKDIR_MARKER = ".mtt-active.json"
LEGACY_WORKDIR_GRACE_SECONDS = 60 * 60

# Texto por defecto del progreso de cada etapa (se muestra en la UI mientras corre).
STAGE_LABELS = {
    "preprocess": "Preparing audio…",
    "separate": "Separating sources (stems)…",
    "analyze": "Analyzing rhythm and key…",
    "transcribe": "Transcribing notes…",
    "postprocess": "Generating the score…",
    "publish": "Exporting…",
}


class CancelledByUser(Exception):
    pass


def _process_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
    except (OSError, ValueError):
        return False
    return True


def _write_workdir_marker(workdir: Path, job_id: str, stage: str) -> None:
    marker = workdir / WORKDIR_MARKER
    marker.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "job_id": job_id,
                "stage": stage,
                "created_at": time.time(),
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )


def purge_orphan_workdirs(
    work_dir: str | Path,
    *,
    legacy_grace_seconds: float = LEGACY_WORKDIR_GRACE_SECONDS,
    now: float | None = None,
) -> list[str]:
    """Elimina temporales cuyo proceso propietario ya no existe.

    Las carpetas nuevas llevan un marcador con PID y se conservan mientras ese proceso siga vivo.
    Para carpetas antiguas sin marcador se exige una hora de antigüedad, evitando borrar el breve
    intervalo entre `mkdtemp` y la escritura del marcador durante arranques concurrentes.
    """
    root = Path(work_dir)
    if not root.exists():
        return []
    current_time = time.time() if now is None else now
    removed: list[str] = []
    for candidate in root.glob("mtt-*"):
        if not candidate.is_dir():
            continue
        marker = candidate / WORKDIR_MARKER
        orphaned = False
        if marker.is_file():
            try:
                owner = json.loads(marker.read_text(encoding="utf-8"))
                orphaned = not _process_is_alive(int(owner["pid"]))
            except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
                orphaned = current_time - candidate.stat().st_mtime >= legacy_grace_seconds
        else:
            try:
                orphaned = current_time - candidate.stat().st_mtime >= legacy_grace_seconds
            except OSError:
                continue
        if not orphaned:
            continue
        shutil.rmtree(candidate, ignore_errors=True)
        if not candidate.exists():
            removed.append(candidate.name)
    return sorted(removed)


class Enqueuer(Protocol):
    async def enqueue_stage(
        self,
        job_id: str,
        stage: str,
        trace_id: str | None,
        defer_seconds: float = 0.0,
        dispatch_generation: int | None = None,
    ) -> None: ...


@dataclass
class StageContext:
    session: AsyncSession
    storage: Storage
    settings: Settings
    job: ProcessingJob
    project: Project
    workdir: Path
    log: Any
    sessionmaker: async_sessionmaker[AsyncSession] | None = None
    results: dict[str, Any] = field(default_factory=dict)

    @property
    def params(self) -> dict[str, Any]:
        return self.job.params

    async def check_cancelled(self) -> None:
        await self.session.refresh(self.job, attribute_names=["cancel_requested"])
        if self.job.cancel_requested:
            raise CancelledByUser()

    async def report(self, detail: str, progress: int | None = None) -> None:
        """Actualiza el progreso legible de la etapa en una sesión aparte (visible al instante en
        la UI vía SSE), sin interferir con la transacción de la etapa. Para operaciones largas
        (separación, transcripción) da señal de que el proceso avanza y no está colgado."""
        self.log.info("stage.progress", detail=detail, progress=progress)
        if self.sessionmaker is None:
            return
        try:  # best-effort: el progreso nunca debe romper la etapa
            async with self.sessionmaker() as s:
                job = await s.get(ProcessingJob, self.job.id)
                if job is None:
                    return
                job.detail = detail[:256]
                if progress is not None:
                    job.progress = max(job.progress, min(99, progress))
                await s.commit()
        except Exception:  # noqa: BLE001
            pass

    async def record_compute_event(
        self,
        name: str,
        *,
        source: str = "pipeline",
        details: dict[str, Any] | None = None,
    ) -> None:
        if self.sessionmaker is None:
            return
        await record_job_compute_event(
            self.sessionmaker,
            str(self.job.id),
            name,
            source=source,
            details=details,
        )


async def record_job_compute_event(
    sessionmaker: async_sessionmaker[AsyncSession],
    job_id: str,
    name: str,
    *,
    source: str,
    details: dict[str, Any] | None = None,
) -> bool:
    """Añade un hito técnico al trabajo GPU sin interferir con la etapa principal."""
    try:
        async with sessionmaker() as session:
            job = await session.scalar(
                select(ProcessingJob).where(ProcessingJob.id == uuid.UUID(job_id)).with_for_update()
            )
            if job is None or (job.params or {}).get("execution_target") != "gpu":
                return False
            engine = compute_engine(job.params)
            event = new_compute_event(
                name,
                source=source,
                boot_id=(job.params or {}).get("compute_boot_id"),
                engine=engine,
                details=details,
            )
            job.params, added = append_compute_event(job.params, event, once_per_boot=True)
            if added:
                await session.commit()
            return added
    except Exception as exc:  # noqa: BLE001 - observabilidad best effort
        log.warning(
            "compute_timeline.write_failed", job_id=job_id, compute_event=name, error=str(exc)
        )
        return False


StageHandler = Callable[[StageContext], Awaitable[tuple[dict[str, Any], dict[str, Any]]]]
"""Un handler devuelve (inputs_para_idempotencia, salida)."""

StageKeyFn = Callable[[StageContext], Awaitable[dict[str, Any]]]


@dataclass
class StageSpec:
    name: str
    key_inputs: StageKeyFn
    run: Callable[[StageContext], Awaitable[dict[str, Any]]]


_REGISTRY: dict[str, StageSpec] = {}


def register_stage(spec: StageSpec) -> None:
    _REGISTRY[spec.name] = spec


def get_stage(name: str) -> StageSpec:
    if name not in _REGISTRY:
        raise KeyError(f"Unregistered stage: {name}")
    return _REGISTRY[name]


def registered_stages() -> list[str]:
    return list(_REGISTRY)


async def _load_job(session: AsyncSession, job_id: str) -> ProcessingJob | None:
    return await session.get(ProcessingJob, uuid.UUID(job_id))


def _job_stage_progress(job: ProcessingJob, stage: str) -> int:
    """La separación independiente reserva el porcentaje global a las ventanas del modelo."""
    if job.kind == "separation" and stage == "preprocess":
        return (
            COMPUTE_PREPARATION_END_PROGRESS
            if (job.params or {}).get("execution_target") == "gpu"
            else 0
        )
    return stage_progress(stage, stages_for_job(job.kind))


async def _stage_heartbeat(
    sessionmaker: async_sessionmaker[AsyncSession],
    job_id: uuid.UUID,
    stage: str,
    band_start: int,
    band_end: int,
    advance_progress: bool = True,
    interval: float = 2.0,
    tau: float = 25.0,
) -> None:
    """Refresca actividad y, salvo en etapas con métrica real, estima avance dentro de su banda."""
    default_label = STAGE_LABELS.get(stage, f"{stage}…")
    span = max(0, band_end - band_start - 1)
    elapsed = 0.0
    try:
        while True:
            await asyncio.sleep(interval)
            elapsed += interval
            frac = 1.0 - math.exp(-elapsed / tau)  # 0→1 asintótico
            progress = band_start + int(span * frac)
            secs = int(elapsed)
            try:
                async with sessionmaker() as s:
                    job = await s.get(ProcessingJob, job_id)
                    if job is None or job.stage != stage:
                        return
                    # conserva el mensaje que la etapa haya fijado (separación, instrumento…) y solo
                    # le refresca el contador de segundos para señalar actividad.
                    base = re.sub(r"\s*\(\d+s\)$", "", job.detail or "") or default_label
                    if advance_progress and progress > job.progress:
                        job.progress = progress
                    job.detail = f"{base} ({secs}s)"
                    await s.commit()
            except Exception:  # noqa: BLE001 — best-effort
                pass
    except asyncio.CancelledError:
        return


async def run_stage(
    job_id: str,
    stage: str,
    *,
    sessionmaker: async_sessionmaker[AsyncSession],
    storage: Storage,
    settings: Settings,
    enqueuer: Enqueuer,
    trace_id: str | None = None,
) -> dict[str, Any]:
    """Ejecuta una etapa de un trabajo con idempotencia, reintentos y cancelación."""
    clear_context()
    if trace_id:
        bind_trace_id(trace_id)
    stage_log = log.bind(job_id=job_id, stage=stage)

    async with sessionmaker() as session:
        job = await _load_job(session, job_id)
        if job is None:
            stage_log.warning("stage.job_missing")
            return {"skipped": "missing"}
        project = await session.get(Project, job.project_id)
        assert project is not None

        if job.state in TERMINAL_STATES:
            stage_log.info("stage.skipped_terminal", state=job.state)
            return {"skipped": job.state}
        if job.cancel_requested:
            job.state = JobState.CANCELLED
            await session.commit()
            stage_log.info("stage.cancelled_before_start")
            return {"skipped": "cancelled"}
        if stage in job.stage_results:
            # Mensaje duplicado: la etapa ya terminó; solo reencadenamos.
            stage_log.info("stage.duplicate_delivery")
            await _advance(job, stage, session, enqueuer, trace_id)
            return {"skipped": "already_done"}

        job.state = JobState.RUNNING
        job.stage = stage
        job.detail = STAGE_LABELS.get(stage)
        if job.kind == "separation" and stage == "separate":
            # Una reanudación reinicia la inferencia por ventanas; conservar el porcentaje de un
            # intento anterior daría una cifra falsa hasta volver a alcanzar aquella ventana.
            job.progress = (
                COMPUTE_PREPARATION_END_PROGRESS
                if (job.params or {}).get("execution_target") == "gpu"
                else 0
            )
        job.trace_id = job.trace_id or trace_id
        await session.commit()
        stage_log.info("stage.start", attempt=job.retries + 1)

        workdir = Path(tempfile.mkdtemp(prefix=f"mtt-{stage}-", dir=_ensure_workdir(settings)))
        _write_workdir_marker(workdir, job_id, stage)
        band_start = int(job.progress)
        ctx = StageContext(
            session=session,
            storage=storage,
            settings=settings,
            job=job,
            project=project,
            workdir=workdir,
            log=stage_log,
            sessionmaker=sessionmaker,
            results=dict(job.stage_results),
        )
        try:
            spec = get_stage(stage)
            inputs = await spec.key_inputs(ctx)
            key = stage_key(stage, inputs)
            existing = await session.scalar(
                select(StageArtifact).where(StageArtifact.idem_key == key)
            )
            if existing is not None:
                output = dict(existing.output)
                stage_log.info("stage.reused_artifact", idem_key=key[:12])
            else:
                # Latido: durante la etapa larga (separación/transcripción) avanza el % de forma
                # asintótica dentro de su banda y refresca el detalle, para que la UI muestre que
                # el proceso sigue vivo aunque el cómputo tarde minutos (audio real en CPU).
                heartbeat = asyncio.create_task(
                    _stage_heartbeat(
                        sessionmaker,
                        job.id,
                        stage,
                        band_start,
                        _job_stage_progress(job, stage),
                        advance_progress=not (job.kind == "separation" and stage == "separate"),
                    )
                )
                try:
                    output = await spec.run(ctx)
                finally:
                    heartbeat.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await heartbeat
                session.add(
                    StageArtifact(project_id=project.id, stage=stage, idem_key=key, output=output)
                )
            job.stage_results = {**job.stage_results, stage: output}
            job.progress = _job_stage_progress(job, stage)
            job.error = None
            try:
                await session.commit()
            except IntegrityError:
                # Carrera de idempotencia: otro trabajo insertó el mismo artefacto de etapa
                # entre el select y el commit. Se adopta el suyo y se descarta el nuestro.
                await session.rollback()
                winner = await session.scalar(
                    select(StageArtifact).where(StageArtifact.idem_key == key)
                )
                if winner is None:
                    raise
                job = await _load_job(session, job_id)
                assert job is not None
                job.stage_results = {**job.stage_results, stage: dict(winner.output)}
                job.progress = _job_stage_progress(job, stage)
                job.error = None
                output = dict(winner.output)
                await session.commit()
                stage_log.info("stage.reused_artifact_after_race", idem_key=key[:12])
            stage_log.info("stage.done", progress=job.progress)
            await _advance(job, stage, session, enqueuer, trace_id)
            return output
        except CancelledByUser:
            await session.rollback()
            job = await _load_job(session, job_id)
            if job is not None:
                job.state = JobState.CANCELLED
                await session.commit()
            stage_log.info("stage.cancelled")
            return {"skipped": "cancelled"}
        except Exception as exc:  # noqa: BLE001 — clasificamos cualquier error de etapa
            await session.rollback()
            job = await _load_job(session, job_id)
            if job is None:
                raise
            retryable, kind = classify_error(exc)
            message = f"{kind}: {type(exc).__name__}: {exc}"[:2000]
            if retryable and job.retries < job.max_retries:
                job.retries += 1
                job.state = JobState.RETRYING
                job.error = message
                if kind == "resource_exhausted":
                    seg = float(job.params.get("segment_seconds", 120.0))
                    job.params = {**job.params, "segment_seconds": max(10.0, seg / 2)}
                delay = backoff_seconds(job.retries)
                await session.commit()
                stage_log.warning(
                    "stage.retry", error=message, retries=job.retries, delay_seconds=delay
                )
                await enqueuer.enqueue_stage(job_id, stage, trace_id, defer_seconds=delay)
            else:
                job.state = JobState.FAILED
                job.error = message
                await session.commit()
                stage_log.error("stage.failed", error=message, retryable=retryable)
            return {"error": message}
        finally:
            shutil.rmtree(workdir, ignore_errors=True)


async def _advance(
    job: ProcessingJob,
    stage: str,
    session: AsyncSession,
    enqueuer: Enqueuer,
    trace_id: str | None,
) -> None:
    job_stages = stages_for_job(job.kind)
    following = next_stage(stage, job_stages)
    if following is None:
        job.state = JobState.COMPLETED
        job.stage = None
        job.detail = None
        job.progress = 100
        await session.commit()
        return
    if stage == "postprocess":
        job.state = JobState.REVIEWABLE  # borrador listo; la publicación lo cierra
    else:
        job.state = JobState.QUEUED
    job.stage = following
    await session.commit()
    await enqueuer.enqueue_stage(
        str(job.id),
        following,
        trace_id,
        dispatch_generation=int((job.params or {}).get("dispatch_generation", 0)),
    )


def _ensure_workdir(settings: Settings) -> str:
    path = Path(settings.work_dir)
    path.mkdir(parents=True, exist_ok=True)
    return str(path)


def first_stage() -> str:
    return STAGES[0]
