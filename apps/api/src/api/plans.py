"""Encargos: de lo que se quiere conseguir a los pasos que faltan.

Un encargo son trabajos normales. Los que tienen que esperar a otro se guardan en estado `pending`,
sin entrar en ninguna cola, y `dispatch_plans` los pone en marcha de uno en uno por proyecto. Todo
está en la base de datos: sigue aunque se cierre la página o se reinicie la API.
"""

import asyncio
import contextlib
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from statistics import median
from typing import Any

from fastapi import FastAPI, HTTPException, status
from mtt_core.jobs import (
    ARRANGEMENT,
    RENOTATION,
    TERMINAL_STATES,
    JobState,
    stages_for_job,
)
from mtt_core.models import AudioAsset, ProcessingJob, Project, ScoreVersion, Track
from observability import current_trace_id, get_logger
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.queue import ensure_arq_pool
from api.routers.arrangements import write_arrangement
from api.routers.jobs import (
    job_label,
    never_started,
    restart_job,
    start_guitar_separation,
    start_renotation,
    start_separation,
    start_transcription,
)
from api.schemas import (
    ArrangementRequest,
    GuitarSeparationRequest,
    MeterRequest,
    NotationOptions,
    PlanResponse,
    PlanStep,
    SeparationRequest,
    TranscriptionRequest,
    WantRequest,
)

log = get_logger("api.plans")

BASE_STEMS = ("vocals", "piano", "bass", "drums", "guitar", "other")
SPLIT_STEMS = ("lead_guitar", "rhythm_guitar")
# Pistas de notas que sustituye transcribir una pista de audio.
STEM_FAMILY = {
    "vocals": ("voice", "vocals"),
    "piano": ("piano",),
    "bass": ("bass",),
    "drums": ("drums",),
    "guitar": ("guitar",),
    "lead_guitar": ("lead_guitar",),
    "rhythm_guitar": ("rhythm_guitar",),
}
# Nombre con el que el worker guarda las notas del modelo de piano.
PIANO_MODEL = "high-resolution-piano-crnn"
QUICK_SECONDS = 5
# Cargar los modelos cuesta lo mismo en una canción corta que en una larga.
STARTUP_SECONDS = 60
IDLE_SECONDS = 30.0
BUSY_SECONDS = 2.0
# El motor puede estar arrancando: se le espera antes de dar el paso por fallido.
ENGINE_PATIENCE = timedelta(minutes=15)
STALE_ARRANGEMENT = timedelta(minutes=10)


@dataclass
class Step:
    kind: str
    request: dict[str, Any] = field(default_factory=dict)
    done: bool = False
    # Trabajo ya pedido que va a dar lo mismo.
    job: ProcessingJob | None = None
    replaces: list[str] = field(default_factory=list)


@dataclass
class Song:
    """Lo que hay en un proyecto y lo que está en camino."""

    original: AudioAsset | None
    stems: set[str]
    notes: list[tuple[Track, ScoreVersion, str | None]]  # pista, versión vigente y su origen
    coming: list[ProcessingJob]

    def on_the_way(self, kind: str, source: str | None = None) -> ProcessingJob | None:
        for job in reversed(self.coming):
            if job.kind == kind and (source is None or job_source(job) == source):
                return job
        return None


def _same_coming(song: Song, kind: str, request: dict[str, Any]) -> ProcessingJob | None:
    """El mismo paso ya pedido, si después no hay nada que vaya a cambiar las notas."""
    for job in reversed(song.coming):
        asked = ((job.params or {}).get("plan") or {}).get("request")
        if job.kind == kind and asked == request:
            return job
        if job.kind in ("transcription", RENOTATION):
            return None
    return None


def job_source(job: ProcessingJob) -> str:
    params = job.params or {}
    request = (params.get("plan") or {}).get("request") or {}
    return str(params.get("source_stem_name") or request.get("source") or "mix")


def _job_makes(job: ProcessingJob, backend: str, meter: str) -> bool:
    """Si una transcripción en camino da lo que se pide. En automático vale cualquier compás."""
    params = job.params or {}
    request = (params.get("plan") or {}).get("request") or {}
    its_backend = params.get("transcription_backend") or request.get("backend") or "muscriptor"
    its_meter = (params.get("notation") or {}).get("meter") or request.get("meter") or "auto"
    return its_backend == backend and meter in ("auto", its_meter)


def _version_is(version: ScoreVersion, backend: str, meter: str) -> bool:
    params = version.parameters or {}
    special = params.get("model") == PIANO_MODEL
    its_meter = f"{params.get('numerator', 4)}/{params.get('denominator', 4)}"
    return special == (backend == "high_resolution_piano") and meter in ("auto", its_meter)


def _track_name(track: Track) -> str:
    return track.display_name or track.instrument.replace("_", " ").capitalize()


async def read_song(session: AsyncSession, project: Project) -> Song:
    original = await session.scalar(
        select(AudioAsset)
        .where(
            AudioAsset.project_id == project.id,
            AudioAsset.kind == "original",
            AudioAsset.status == "ready",
        )
        .order_by(AudioAsset.created_at, AudioAsset.id)
        .limit(1)
    )
    stems = await session.scalars(
        select(AudioAsset.stem_name).where(
            AudioAsset.project_id == project.id,
            AudioAsset.kind == "stem",
            AudioAsset.status == "ready",
        )
    )
    jobs = (
        await session.scalars(
            select(ProcessingJob)
            .where(ProcessingJob.project_id == project.id)
            .order_by(ProcessingJob.created_at)
        )
    ).all()
    by_id = {str(job.id): job for job in jobs}
    notes: list[tuple[Track, ScoreVersion, str | None]] = []
    tracks = await session.scalars(
        select(Track)
        .where(Track.project_id == project.id, Track.source_type.like("transcription%"))
        .order_by(Track.created_at)
    )
    for track in tracks.all():
        version = await session.scalar(
            select(ScoreVersion)
            .where(ScoreVersion.track_id == track.id)
            .order_by(ScoreVersion.revision.desc())
            .limit(1)
        )
        if version is None:
            continue
        params = version.parameters or {}
        source = params.get("source_stem")
        if source is None and (job := by_id.get(str(params.get("generation_id")))):
            source = job_source(job)
        notes.append((track, version, source))
    return Song(
        original=original,
        stems={str(name) for name in stems if name},
        notes=notes,
        coming=[job for job in jobs if job.state not in TERMINAL_STATES],
    )


def _separation(song: Song, redo: bool = False) -> Step:
    job = song.on_the_way("separation")
    done = set(BASE_STEMS) <= song.stems
    return Step(
        "separation",
        {"redo": True} if redo else {},
        done=done and not redo and job is None,
        job=job,
        replaces=["Audio tracks"] if redo and song.stems else [],
    )


def _transcription(song: Song, body: WantRequest, source: str, backend: str, redo: bool) -> Step:
    family = STEM_FAMILY.get(source, ())

    def matches(track: Track) -> bool:
        name = track.source_instrument or track.instrument
        if source == "guitar" and name in SPLIT_STEMS:
            return False
        return any(part in name for part in family)

    job = song.on_the_way("transcription", source)
    if job is not None and not _job_makes(job, backend, body.meter):
        job = None
    made = [
        origin
        for _, version, origin in song.notes
        if _version_is(version, backend, body.meter)
    ]
    if source == "mix":
        done = any(origin in (None, "mix") for origin in made)
        replaced = [_track_name(track) for track, _, _ in song.notes]
    else:
        done = source in made
        replaced = [_track_name(track) for track, _, _ in song.notes if matches(track)]
    done = done and not redo and job is None
    return Step(
        "transcription",
        {"source": source, "backend": backend, "meter": body.meter},
        done=done,
        job=job,
        replaces=[] if done or job else replaced,
    )


def _unavailable(message: str) -> HTTPException:
    return HTTPException(status.HTTP_409_CONFLICT, message)


async def build_steps(session: AsyncSession, project: Project, body: WantRequest) -> list[Step]:
    """Pasos del encargo en orden. Cada uno necesita todos los anteriores."""
    song = await read_song(session, project)
    if song.original is None:
        raise _unavailable("The project does not have a ready original audio file")
    steps: list[Step] = []

    if body.goal == "stems":
        separation = _separation(song, body.redo and not body.split_guitars)
        steps.append(separation)
        if body.split_guitars:
            job = song.on_the_way("guitar_separation")
            split = set(SPLIT_STEMS) <= song.stems
            fresh = not separation.done
            steps.append(
                Step(
                    "guitar_separation",
                    {"redo": True} if body.redo else {},
                    done=split and not body.redo and not fresh and job is None,
                    job=job,
                    replaces=["Lead and rhythm guitars"] if split else [],
                )
            )
        return steps

    if body.goal == "notes":
        if body.backend == "high_resolution_piano" and body.source != "piano":
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "The specialized piano model can only transcribe a separated Piano track",
            )
        if body.source != "mix":
            if body.source not in song.stems:
                steps.append(_separation(song))
                if body.source in SPLIT_STEMS:
                    steps.append(
                        Step("guitar_separation", job=song.on_the_way("guitar_separation"))
                    )
            elif song.on_the_way("separation"):
                steps.append(_separation(song))
        steps.append(_transcription(song, body, body.source, body.backend, body.redo))
        return steps

    has_notes = bool(song.notes)
    pending_notes = song.on_the_way("transcription")

    if body.goal == "meter":
        if not has_notes and pending_notes is None:
            raise _unavailable("Transcribe the song first")
        if pending_notes is not None:
            steps.append(
                Step("transcription", {"source": job_source(pending_notes)}, job=pending_notes)
            )
        request = {"meter": body.meter}
        steps.append(Step(RENOTATION, request, job=_same_coming(song, RENOTATION, request)))
        return steps

    # Versión para piano
    options = body.arrangement or ArrangementRequest()
    if body.track_id is not None:
        track = await arrangement_track(session, project, body.track_id)
        if track is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Piano version not found")
    sings = options.right in ("melody", "melody_chords") and options.melody.startswith("voice")
    if (sings and body.use_vocals) or body.piano_source == "stem":
        steps.append(_separation(song))
    if has_notes or pending_notes is not None:
        steps.append(
            Step(
                "transcription",
                {"source": job_source(pending_notes) if pending_notes else "mix"},
                done=pending_notes is None,
                job=pending_notes,
            )
        )
    else:
        steps.append(_transcription(song, body, "mix", "muscriptor", False))
    if body.piano_source == "stem":
        steps.append(_transcription(song, body, "piano", body.backend, False))
    if (job := song.on_the_way(RENOTATION)) is not None:
        steps.append(Step(RENOTATION, job=job))
    wanted: dict[str, Any] = {"options": options.model_dump(mode="json")}
    if body.track_id:
        wanted["track_id"] = body.track_id
    steps.append(Step(ARRANGEMENT, wanted, job=_same_coming(song, ARRANGEMENT, wanted)))
    return steps


async def arrangement_track(
    session: AsyncSession, project: Project, track_id: str
) -> Track | None:
    try:
        track = await session.get(Track, uuid.UUID(track_id))
    except ValueError:
        return None
    if track is None or track.project_id != project.id or track.source_type != "arrangement":
        return None
    return track


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def _pace(session: AsyncSession, project: Project) -> dict[tuple[str, str], float]:
    """Segundos de trabajo por segundo de canción, aparte del arranque, según los anteriores."""
    rows = (
        await session.execute(
            select(ProcessingJob, AudioAsset.duration_seconds)
            .join(Project, Project.id == ProcessingJob.project_id)
            .join(
                AudioAsset,
                (AudioAsset.project_id == Project.id) & (AudioAsset.kind == "original"),
            )
            .where(
                Project.owner_id == project.owner_id,
                ProcessingJob.state == JobState.COMPLETED,
                ProcessingJob.kind.in_(("separation", "guitar_separation", "transcription")),
            )
            .order_by(ProcessingJob.created_at.desc())
            .limit(60)
        )
    ).all()
    found: dict[tuple[str, str], list[float]] = {}
    for job, duration in rows:
        took = (_utc(job.updated_at) - _utc(job.created_at)).total_seconds()
        if not duration or duration < 1 or took <= 0:
            continue
        backend = str((job.params or {}).get("transcription_backend") or "")
        found.setdefault((job.kind, backend), []).append(
            max(0.0, took - STARTUP_SECONDS) / duration
        )
    return {key: median(values[:8]) for key, values in found.items()}


def _seconds(step: Step, pace: dict[tuple[str, str], float], duration: float) -> int | None:
    if step.done:
        return 0
    if step.kind in (ARRANGEMENT, RENOTATION):
        return QUICK_SECONDS
    backend = ""
    if step.kind == "transcription":
        backend = str(step.request.get("backend") or "muscriptor")
        if step.job is not None:
            backend = str((step.job.params or {}).get("transcription_backend") or backend)
    rate = pace.get((step.kind, backend))
    if rate is None:
        return None
    total = STARTUP_SECONDS + rate * duration
    if step.job is not None and step.job.state != JobState.PENDING:
        spent = (datetime.now(UTC) - _utc(step.job.created_at)).total_seconds()
        total = max(QUICK_SECONDS, total - spent)
    return max(1, round(total))


def _step_label(step: Step) -> str:
    if step.job is not None:
        return job_label(step.job)
    return job_label(ProcessingJob(kind=step.kind, params={"plan": {"request": step.request}}))


async def describe_plan(
    session: AsyncSession, project: Project, body: WantRequest
) -> PlanResponse:
    steps = await build_steps(session, project, body)
    song = await read_song(session, project)
    pace = await _pace(session, project)
    duration = float((song.original.duration_seconds if song.original else None) or 0.0)
    items = [
        PlanStep(
            kind=step.kind,
            label=_step_label(step),
            status="done" if step.done else "queued" if step.job is not None else "todo",
            seconds=_seconds(step, pace, duration),
            replaces=step.replaces,
        )
        for step in steps
    ]
    times = [item.seconds for item in items if item.status != "done"]
    known = [seconds for seconds in times if seconds is not None]
    return PlanResponse(
        steps=items,
        complete=all(step.done for step in steps),
        seconds=sum(known) if len(known) == len(times) else None,
        waits=bool(song.coming),
    )


async def create_plan(
    session: AsyncSession, project: Project, body: WantRequest
) -> tuple[str | None, list[ProcessingJob]]:
    """Apunta los pasos que faltan. Lo que ya está hecho o pedido no se repite."""
    # Dos encargos a la vez (dos pestañas, doble toque) no pueden apuntar el mismo paso.
    await session.execute(select(Project.id).where(Project.id == project.id).with_for_update())
    steps = [step for step in await build_steps(session, project, body) if not step.done]
    plan_id = str(uuid.uuid4())
    needs: list[str] = []
    total = sum(step.job is None for step in steps)
    now = datetime.now(UTC)
    created: list[ProcessingJob] = []
    for step in steps:
        if step.job is not None:
            needs.append(str(step.job.id))
            continue
        index = len(created)
        job = ProcessingJob(
            id=uuid.uuid4(),
            project_id=project.id,
            kind=step.kind,
            state=JobState.PENDING,
            stage=stages_for_job(step.kind)[0],
            params={
                "plan": {
                    "id": plan_id,
                    "goal": body.goal,
                    "step": index + 1,
                    "total": total,
                    "needs": list(needs),
                    "request": step.request,
                }
            },
            trace_id=current_trace_id(),
            # El orden de la cola es el de creación, también dentro del encargo.
            created_at=now + timedelta(milliseconds=index),
        )
        session.add(job)
        needs.append(str(job.id))
        created.append(job)
    await session.commit()
    log.info("plan.created", plan=plan_id, goal=body.goal, steps=[job.kind for job in created])
    return (plan_id if created else None), created


# --- reparto ------------------------------------------------------------------------------------


async def _stem_id(session: AsyncSession, project: Project, name: str) -> str:
    asset = await session.scalar(
        select(AudioAsset)
        .where(
            AudioAsset.project_id == project.id,
            AudioAsset.kind == "stem",
            AudioAsset.stem_name == name,
            AudioAsset.status == "ready",
        )
        .order_by(AudioAsset.created_at.desc())
        .limit(1)
    )
    if asset is None:
        raise _unavailable(f"The separated {name.replace('_', ' ')} track is missing")
    return str(asset.id)


async def _start(app: FastAPI, session: AsyncSession, project: Project, job: ProcessingJob) -> None:
    settings, storage = app.state.settings, app.state.storage
    request = dict(job.params["plan"]["request"])
    if job.kind == ARRANGEMENT:
        job.state = JobState.RUNNING
        job.detail = "Writing the piano version…"
        job.created_at = datetime.now(UTC)
        await session.commit()
        track = None
        if request.get("track_id"):
            track = await arrangement_track(session, project, request["track_id"])
            if track is None:
                raise _unavailable("The piano version was deleted")
        track, version, n_notes = await write_arrangement(
            session, storage, project, ArrangementRequest(**request["options"]), track
        )
        await session.refresh(job, attribute_names=["cancel_requested"])
        if job.cancel_requested:
            await session.rollback()
            await session.refresh(job)
            job.state = JobState.CANCELLED
            await session.commit()
            return
        job.state = JobState.COMPLETED
        job.stage = None
        job.detail = None
        job.progress = 100
        job.stage_results = {
            "arrange": {
                "track_id": str(track.id),
                "score_version_id": str(version.id),
                "n_notes": n_notes,
            }
        }
        await session.commit()
        return

    pool: Any = await ensure_arq_pool(app)
    if not never_started(job):
        await restart_job(session, settings, pool, job)
        return
    song = await read_song(session, project)
    if song.original is None:
        raise _unavailable("The project does not have a ready original audio file")
    made = {"separation": BASE_STEMS, "guitar_separation": SPLIT_STEMS}.get(job.kind)
    if made and set(made) <= song.stems and not request.get("redo"):
        # Lo hizo otro encargo mientras este esperaba.
        job.state = JobState.COMPLETED
        job.stage = None
        job.detail = None
        job.progress = 100
        await session.commit()
        return
    if job.kind == "separation":
        await start_separation(
            session,
            project,
            settings,
            pool,
            storage,
            SeparationRequest(audio_asset_id=str(song.original.id)),
            job=job,
        )
    elif job.kind == "guitar_separation":
        await start_guitar_separation(
            session,
            project,
            settings,
            pool,
            storage,
            GuitarSeparationRequest(audio_asset_id=await _stem_id(session, project, "guitar")),
            job=job,
        )
    elif job.kind == "transcription":
        source = request["source"]
        asset_id = (
            str(song.original.id)
            if source == "mix"
            else await _stem_id(session, project, source)
        )
        await start_transcription(
            session,
            project,
            settings,
            pool,
            storage,
            TranscriptionRequest(
                audio_asset_id=asset_id,
                transcription_backend=request.get("backend") or "muscriptor",
                notation=NotationOptions(meter=request.get("meter") or "auto"),
            ),
            job=job,
        )
    elif job.kind == RENOTATION:
        await start_renotation(
            session, project, settings, pool, MeterRequest(meter=request["meter"]), job=job
        )
    else:
        raise RuntimeError(f"Unknown step: {job.kind}")


def _message(exc: HTTPException) -> tuple[str, bool]:
    """Texto del error y si es que el motor aún no está listo."""
    detail: Any = exc.detail
    if isinstance(detail, dict):
        return str(detail.get("message") or detail), str(detail.get("code", "")).endswith(
            "_unavailable"
        )
    return str(detail), exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


async def _dispatch_job(app: FastAPI, job_id: uuid.UUID) -> None:
    async with app.state.sessionmaker() as session:
        job = await session.scalar(
            select(ProcessingJob)
            .where(ProcessingJob.id == job_id, ProcessingJob.state == JobState.PENDING)
            .with_for_update(skip_locked=True)
        )
        if job is None:
            return
        project = await session.get(Project, job.project_id)
        if project is None or project.status == "deleted":
            job.state = JobState.CANCELLED
            await session.commit()
            return
        try:
            await _start(app, session, project, job)
            log.info("plan.step_started", job_id=str(job_id), kind=job.kind)
            return
        except HTTPException as exc:
            error, waiting = _message(exc)
        except Exception as exc:  # noqa: BLE001 — un paso roto no puede parar el reparto
            error, waiting = f"{type(exc).__name__}: {exc}", False
            log.warning("plan.step_crashed", job_id=str(job_id), error=error)
        await session.rollback()
        job = await session.get(ProcessingJob, job_id, populate_existing=True)
        if job is None or job.state in TERMINAL_STATES:
            return
        plan = dict(job.params["plan"])
        now = datetime.now(UTC)
        since = datetime.fromisoformat(plan.setdefault("waiting_since", now.isoformat()))
        if waiting and now - since < ENGINE_PATIENCE:
            job.detail = "Waiting for the engine to be ready…"
        else:
            plan.pop("waiting_since")
            job.state = JobState.FAILED
            job.error = error[:2000]
            job.detail = None
        job.params = {**job.params, "plan": plan}
        await session.commit()


async def dispatch_plans(app: FastAPI) -> bool:
    """Una vuelta: pone en marcha lo que puede empezar. Devuelve si queda algo esperando."""
    async with app.state.sessionmaker() as session:
        pending = (
            await session.scalars(
                select(ProcessingJob)
                .where(
                    or_(
                        ProcessingJob.state == JobState.PENDING,
                        # La API se pudo reiniciar mientras escribía una versión para piano.
                        and_(
                            ProcessingJob.kind == ARRANGEMENT,
                            ProcessingJob.state == JobState.RUNNING,
                        ),
                    )
                )
                .order_by(ProcessingJob.created_at)
            )
        ).all()
        if not pending:
            return False
        projects = {job.project_id for job in pending}
        others = (
            await session.scalars(
                select(ProcessingJob).where(ProcessingJob.project_id.in_(projects))
            )
        ).all()
        states = {str(job.id): job.state for job in others}
        now = datetime.now(UTC)
        busy: set[uuid.UUID] = set()
        for job in others:
            if job.state in TERMINAL_STATES or job.state == JobState.PENDING:
                continue
            if job.kind == ARRANGEMENT and now - _utc(job.updated_at) > STALE_ARRANGEMENT:
                job.state = JobState.PENDING
                states[str(job.id)] = JobState.PENDING
                continue
            busy.add(job.project_id)
        ready: list[uuid.UUID] = []
        for job in pending:
            if job.state != JobState.PENDING:
                continue
            plan = job.params["plan"]
            # Un trabajo borrado del historial ya había acabado.
            needs = {need: states.get(need, JobState.COMPLETED) for need in plan["needs"]}
            stopped = next(
                (n for n, s in needs.items() if s in (JobState.FAILED, JobState.CANCELLED)), None
            )
            if stopped is not None:
                job.state = JobState.CANCELLED
                job.detail = "Stopped because an earlier step did not finish"
                job.params = {**job.params, "plan": {**plan, "held_by": stopped}}
                states[str(job.id)] = JobState.CANCELLED
                continue
            if job.project_id in busy or any(s != JobState.COMPLETED for s in needs.values()):
                continue
            busy.add(job.project_id)
            ready.append(job.id)
        await session.commit()
    for job_id in ready:
        await _dispatch_job(app, job_id)
    return True


async def run_plans(app: FastAPI) -> None:
    """Bucle de la API. En reposo casi no consulta; un encargo nuevo lo despierta."""
    event = app.state.plan_wakeup = asyncio.Event()
    while True:
        waiting = True
        try:
            waiting = await dispatch_plans(app)
        except Exception as exc:  # noqa: BLE001 — p. ej. base de datos reiniciándose
            log.warning("plan.dispatch_failed", error=str(exc))
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(event.wait(), BUSY_SECONDS if waiting else IDLE_SECONDS)
        event.clear()
