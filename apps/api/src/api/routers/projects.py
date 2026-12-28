"""Proyectos, subidas firmadas y assets (§9.1, F1.2, F1.3)."""

import asyncio
import hashlib
import json
import tempfile
import uuid
from contextlib import ExitStack
from pathlib import Path
from typing import Annotated

import numpy as np
import soundfile as sf
from arq.connections import ArqRedis
from fastapi import APIRouter, Depends, HTTPException, status
from mtt_core.jobs import TERMINAL_STATES, JobState
from mtt_core.models import (
    AudioAsset,
    ProcessingJob,
    ProductEvent,
    Project,
    ScoreVersion,
    Track,
)
from mtt_core.storage import Storage
from notation_engine import MAX_SEMITONES
from observability import get_logger
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from api.audio_pitch import mix_transposed
from api.deps import CurrentUser, SessionDep, SettingsDep
from api.queue import get_arq_pool, purge_queued_stage_messages
from api.schemas import (
    AssetResponse,
    ProductEventRequest,
    ProjectCreate,
    ProjectResponse,
    ProjectUpdate,
    RenditionRequest,
    RenditionResponse,
    UploadRequest,
    UploadResponse,
    WaveformResponse,
)
from api.storage import get_storage, sniff_audio_mime
from api.track_audio import (
    KEPT_RENDITIONS,
    derived_keys,
    kept_renditions,
    preparing,
    render_file,
    rendition_key,
    waveform_key,
)

router = APIRouter(prefix="/v1", tags=["projects"])
log = get_logger("api.projects")

StorageDep = Annotated[Storage, Depends(get_storage)]
ArqPoolDep = Annotated[ArqRedis, Depends(get_arq_pool)]


class MixTrackRequest(BaseModel):
    audio_asset_id: uuid.UUID
    volume: float = Field(ge=0.0, le=1.0)


class MixExportRequest(BaseModel):
    tracks: list[MixTrackRequest] = Field(min_length=1, max_length=16)
    semitones: int = Field(default=0, ge=-MAX_SEMITONES, le=MAX_SEMITONES)


async def get_owned_project(project_id: str, user: CurrentUser, session: SessionDep) -> Project:
    try:
        pid = uuid.UUID(project_id)
    except ValueError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Project not found") from exc
    project = await session.get(Project, pid)
    if (
        project is None
        or project.owner_id != user.id
        or project.status == "deleted"
        or project.is_demo_template
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Project not found")
    return project


OwnedProject = Annotated[Project, Depends(get_owned_project)]


def project_response(p: Project) -> ProjectResponse:
    return ProjectResponse(
        id=str(p.id),
        title=p.title,
        status=p.status,
        is_demo=p.demo_source_project_id is not None,
        settings=p.settings,
        created_at=p.created_at,
    )


async def asset_response(a: AudioAsset, storage: Storage | None = None) -> AssetResponse:
    url = None
    if storage is not None and a.status == "ready":
        url = await storage.presign_get(a.uri, filename=a.original_filename)
    return AssetResponse(
        id=str(a.id),
        kind=a.kind,
        status=a.status,
        original_filename=a.original_filename,
        mime=a.mime,
        size_bytes=a.size_bytes,
        hash=a.hash,
        duration_seconds=a.duration_seconds,
        sample_rate=a.sample_rate,
        channels=a.channels,
        stem_name=a.stem_name,
        parent_asset_id=str(a.parent_asset_id) if a.parent_asset_id else None,
        meta=a.meta or {},
        download_url=url,
    )


@router.post("/projects", status_code=status.HTTP_201_CREATED, response_model=ProjectResponse)
async def create_project(body: ProjectCreate, user: CurrentUser, session: SessionDep):
    if not body.rights_confirmed:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "You must confirm that you are authorized to process the audio",
        )
    settings = {key: value for key, value in body.settings.items() if key != "project_type"}
    project = Project(
        owner_id=user.id,
        title=body.title,
        settings={
            **settings,
            "rights_confirmed": True,
            "training_consent": body.training_consent,
            "analytics_consent": body.analytics_consent,
        },
    )
    session.add(project)
    await session.commit()
    await session.refresh(project)
    return project_response(project)


@router.post("/projects/{project_id}/product-events", status_code=status.HTTP_202_ACCEPTED)
async def record_product_event(
    body: ProductEventRequest,
    project: OwnedProject,
    session: SessionDep,
) -> dict[str, bool]:
    """Registra sólo una medida agregable cuando existe consentimiento explícito (IM-305).

    El proyecto se usa para autorizar y comprobar pertenencia, pero su identificador no se
    persiste en el evento. Instrumento y perfil se derivan en servidor para impedir etiquetas
    manipuladas; no se admiten audio, texto libre, tiempo musical ni claves de evento.
    """
    if not project.settings.get("analytics_consent", False):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Anonymous metrics are not enabled for this project",
        )

    instrument = "unknown"
    effective_profile = "unknown"
    if body.score_version_id:
        try:
            version_id = uuid.UUID(body.score_version_id)
        except ValueError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Version not found") from exc
        owned_version = await session.execute(
            select(ScoreVersion, Track)
            .join(Track, ScoreVersion.track_id == Track.id)
            .where(ScoreVersion.id == version_id, Track.project_id == project.id)
        )
        row = owned_version.one_or_none()
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Version not found")
        version, track = row
        instrument = track.instrument
        effective_profile = str((version.parameters or {}).get("effective_profile") or "unknown")

    session.add(
        ProductEvent(
            name=body.name,
            instrument=instrument,
            effective_profile=effective_profile,
            value=body.value,
        )
    )
    await session.commit()
    return {"accepted": True}


@router.get("/projects", response_model=list[ProjectResponse])
async def list_projects(user: CurrentUser, session: SessionDep):
    rows = await session.scalars(
        select(Project)
        .where(
            Project.owner_id == user.id,
            Project.status != "deleted",
            Project.is_demo_template.is_(False),
        )
        .order_by(Project.created_at.desc())
    )
    return [project_response(p) for p in rows]


@router.get("/projects/{project_id}", response_model=ProjectResponse)
async def get_project(project: OwnedProject):
    return project_response(project)


@router.patch("/projects/{project_id}", response_model=ProjectResponse)
async def update_project(body: ProjectUpdate, project: OwnedProject, session: SessionDep):
    """Renombra o actualiza los ajustes de un proyecto."""
    if body.title is not None:
        project.title = body.title
    if body.settings is not None:
        settings = {key: value for key, value in body.settings.items() if key != "project_type"}
        # conserva la declaración de derechos aunque el cliente no la reenvíe
        project.settings = {
            **{
                key: value
                for key, value in (project.settings or {}).items()
                if key != "project_type"
            },
            **settings,
            "rights_confirmed": True,
        }
    await session.commit()
    await session.refresh(project)
    return project_response(project)


@router.delete("/projects/{project_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_project(
    project: OwnedProject,
    session: SessionDep,
    storage: StorageDep,
    pool: ArqPoolDep,
):
    """Cancela el cómputo y borra el acceso a originales y derivados (§13.2, A7)."""
    jobs = list(
        await session.scalars(select(ProcessingJob).where(ProcessingJob.project_id == project.id))
    )
    active_jobs: list[ProcessingJob] = []
    queued_states = {
        JobState.CREATED,
        JobState.PENDING,
        JobState.QUEUED,
        JobState.WAITING_FOR_COMPUTE,
        JobState.RETRYING,
    }
    for job in jobs:
        if job.state in TERMINAL_STATES:
            continue
        job.cancel_requested = True
        if job.state in queued_states:
            job.state = JobState.CANCELLED
            job.detail = "Cancelled when the project was deleted"
        else:
            job.detail = "Project deleted; stopping the process…"
        active_jobs.append(job)

    # El flag se confirma antes de tocar los assets: una etapa ya en ejecución lo observa y
    # cancela inmediatamente el stream de MuScriptor o la inferencia por ventanas.
    await session.commit()
    for job in active_jobs:
        try:
            purged = await purge_queued_stage_messages(pool, str(job.id))
            log.info("project.job_queue_purged", job_id=str(job.id), messages=purged)
        except Exception as exc:  # noqa: BLE001 — el flag en base de datos sigue siendo autoritativo
            log.warning("project.job_queue_purge_failed", job_id=str(job.id), error=str(exc))

    deleted = await storage.delete_prefix(f"projects/{project.id}/")
    project.status = "deleted"
    assets = await session.scalars(select(AudioAsset).where(AudioAsset.project_id == project.id))
    for a in assets:
        a.status = "deleted"
    await session.commit()
    log.info("project.deleted", project_id=str(project.id), objects_deleted=deleted)


@router.post(
    "/projects/{project_id}/uploads",
    status_code=status.HTTP_201_CREATED,
    response_model=UploadResponse,
)
async def create_upload(
    body: UploadRequest,
    project: OwnedProject,
    session: SessionDep,
    settings: SettingsDep,
    storage: StorageDep,
):
    """Crea el único audio original del proyecto y devuelve su URL firmada (§9.1, §13.1)."""
    if body.size_bytes > settings.max_upload_bytes:
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE,
            f"The file exceeds the {settings.max_upload_bytes // (1024 * 1024)} MB limit",
        )
    if body.content_type not in settings.allowed_mime_types:
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            f"Unsupported type: {body.content_type}. Accepted formats are MP3, WAV, and FLAC.",
        )
    existing_original = await session.scalar(
        select(func.count())
        .select_from(AudioAsset)
        .where(
            AudioAsset.project_id == project.id,
            AudioAsset.kind == "original",
            AudioAsset.status.in_(("pending", "ready")),
        )
    )
    if existing_original:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "The original audio is fixed when the project is created and cannot be replaced",
        )
    asset = AudioAsset(
        project_id=project.id,
        kind="original",
        uri="",
        status="pending",
        original_filename=body.filename,
        mime=body.content_type,
        size_bytes=body.size_bytes,
    )
    session.add(asset)
    await session.flush()
    project.settings = {**(project.settings or {}), "fixed_audio_asset_id": str(asset.id)}
    ext = body.filename.rsplit(".", 1)[-1].lower() if "." in body.filename else "bin"
    asset.uri = f"projects/{project.id}/assets/{asset.id}/original.{ext}"
    await session.commit()
    url = await storage.presign_put(asset.uri, content_type=body.content_type)
    upload_headers = {"Content-Type": body.content_type}
    if settings.storage_backend == "azure_blob":
        # Azure Put Blob no infiere el tipo de blob. Sin esta cabecera el
        # preflight puede completarse, pero la carga termina en
        # MissingRequiredHeader antes de escribir el audio.
        upload_headers["x-ms-blob-type"] = "BlockBlob"
    return UploadResponse(
        asset_id=str(asset.id),
        upload_url=url,
        headers=upload_headers,
        expires_in=settings.presign_expire_seconds,
    )


@router.post("/projects/{project_id}/uploads/{asset_id}/complete", response_model=AssetResponse)
async def complete_upload(
    asset_id: str,
    project: OwnedProject,
    session: SessionDep,
    settings: SettingsDep,
    storage: StorageDep,
):
    """Valida el objeto subido: existe, tamaño dentro de límites y firma de formato real."""
    asset = await session.get(AudioAsset, uuid.UUID(asset_id))
    if asset is None or asset.project_id != project.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Asset not found")
    info = await storage.head(asset.uri)
    if info is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "The file has not been uploaded yet")
    if info.size > settings.max_upload_bytes:
        asset.status = "failed"
        await session.commit()
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "File is too large")
    head = await storage.read_range(asset.uri, 0, 15)
    real_mime = sniff_audio_mime(head)
    if real_mime is None:
        asset.status = "failed"
        await session.commit()
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            "The content is not MP3, WAV, or FLAC (unrecognized file signature)",
        )
    asset.mime = real_mime
    asset.size_bytes = info.size
    asset.status = "ready"
    await session.commit()
    return await asset_response(asset, storage)


def _wav_to_mp3(source: Path, target: Path) -> None:
    """Codifica por bloques para no cargar una canción completa en memoria."""
    with sf.SoundFile(source) as reader:
        with sf.SoundFile(
            target,
            mode="w",
            samplerate=reader.samplerate,
            channels=reader.channels,
            format="MP3",
            subtype="MPEG_LAYER_III",
        ) as writer:
            for block in reader.blocks(blocksize=reader.samplerate * 10, dtype="float32"):
                writer.write(block)


def _mix_wavs_to_mp3(sources: list[tuple[Path, float]], target: Path) -> tuple[float, int, int]:
    """Mezcla stems alineados por bloques, conservando sus niveles relativos."""
    with ExitStack() as stack:
        readers = [(stack.enter_context(sf.SoundFile(path)), volume) for path, volume in sources]
        sample_rates = {reader.samplerate for reader, _volume in readers}
        if len(sample_rates) != 1:
            raise ValueError("The selected tracks do not have the same sample rate")
        sample_rate = sample_rates.pop()
        channels = max(reader.channels for reader, _volume in readers)
        total_frames = max(reader.frames for reader, _volume in readers)
        block_size = sample_rate * 10
        with sf.SoundFile(
            target,
            mode="w",
            samplerate=sample_rate,
            channels=channels,
            format="MP3",
            subtype="MPEG_LAYER_III",
        ) as writer:
            for offset in range(0, total_frames, block_size):
                frame_count = min(block_size, total_frames - offset)
                mixed = np.zeros((frame_count, channels), dtype=np.float32)
                for reader, volume in readers:
                    block = reader.read(frame_count, dtype="float32", always_2d=True)
                    if block.shape[1] == 1 and channels > 1:
                        block = np.repeat(block, channels, axis=1)
                    elif block.shape[1] < channels:
                        block = np.pad(block, ((0, 0), (0, channels - block.shape[1])))
                    mixed[: len(block)] += block * volume
                # Web Audio también limita su salida al rango PCM. Se conserva la relación
                # entre volúmenes y sólo se impide que la suma produzca clipping fuera del rango.
                np.clip(mixed, -1.0, 1.0, out=mixed)
                writer.write(mixed)
    return total_frames / sample_rate, sample_rate, channels


@router.post(
    "/projects/{project_id}/assets/{asset_id}/exports/mp3",
    response_model=AssetResponse,
)
async def export_stem_mp3(
    asset_id: str,
    project: OwnedProject,
    session: SessionDep,
    storage: StorageDep,
):
    """Materializa y cachea una descarga MP3 para un stem de BS-RoFormer."""
    try:
        stem = await session.get(AudioAsset, uuid.UUID(asset_id))
    except ValueError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Track not found") from exc
    if (
        stem is None
        or stem.project_id != project.id
        or stem.kind != "stem"
        or stem.status != "ready"
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Audio track not found")
    existing = await session.scalar(
        select(AudioAsset).where(
            AudioAsset.project_id == project.id,
            AudioAsset.kind == "stem_export",
            AudioAsset.parent_asset_id == stem.id,
            AudioAsset.status == "ready",
            AudioAsset.mime == "audio/mpeg",
        )
    )
    if existing is not None and await storage.head(existing.uri) is not None:
        return await asset_response(existing, storage)

    with tempfile.TemporaryDirectory(prefix="mtt-mp3-") as tmp:
        source = Path(tmp) / "stem.wav"
        target = Path(tmp) / "stem.mp3"
        await storage.download_file(stem.uri, source)
        try:
            await asyncio.to_thread(_wav_to_mp3, source, target)
        except Exception as exc:  # noqa: BLE001 — se traduce a un diagnóstico HTTP legible
            raise HTTPException(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                f"Could not encode the track as MP3: {exc}",
            ) from exc
        export = AudioAsset(
            project_id=project.id,
            kind="stem_export",
            uri=f"projects/{project.id}/assets/{stem.id}/exports/{stem.stem_name or 'stem'}.mp3",
            status="ready",
            original_filename=f"{stem.stem_name or 'track'}.mp3",
            mime="audio/mpeg",
            size_bytes=target.stat().st_size,
            duration_seconds=stem.duration_seconds,
            sample_rate=stem.sample_rate,
            channels=stem.channels,
            stem_name=stem.stem_name,
            parent_asset_id=stem.id,
            meta={"export_format": "mp3", "source_asset_id": str(stem.id)},
        )
        await storage.upload_file(target, export.uri, "audio/mpeg")
        session.add(export)
        await session.commit()
        await session.refresh(export)
    return await asset_response(export, storage)


@router.post(
    "/projects/{project_id}/exports/audio-mix/mp3",
    response_model=AssetResponse,
)
async def export_audio_mix_mp3(
    body: MixExportRequest,
    project: OwnedProject,
    session: SessionDep,
    storage: StorageDep,
):
    """Exporta la mezcla audible de los stems seleccionados, con sus volúmenes y transportada.

    El audio original también vale, pero solo: ya contiene todo lo demás."""
    requested_ids = [item.audio_asset_id for item in body.tracks]
    if len(set(requested_ids)) != len(requested_ids):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Each audio track can appear only once in the mix",
        )
    rows = (
        await session.scalars(
            select(AudioAsset).where(
                AudioAsset.project_id == project.id,
                AudioAsset.id.in_(requested_ids),
                AudioAsset.kind.in_(("stem", "original") if len(requested_ids) == 1 else ("stem",)),
                AudioAsset.status == "ready",
            )
        )
    ).all()
    stems = {asset.id: asset for asset in rows}
    if len(stems) != len(requested_ids):
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "One or more selected audio tracks are not available",
        )

    normalized_mix = sorted(
        (
            {
                "audio_asset_id": str(item.audio_asset_id),
                "volume": round(item.volume, 6),
            }
            for item in body.tracks
        ),
        key=lambda item: str(item["audio_asset_id"]),
    )
    signed: object = normalized_mix
    if body.semitones:
        signed = {"tracks": normalized_mix, "semitones": body.semitones}
    signature = hashlib.sha256(
        json.dumps(signed, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    existing_rows = (
        await session.scalars(
            select(AudioAsset).where(
                AudioAsset.project_id == project.id,
                AudioAsset.kind == "mix_export",
                AudioAsset.status == "ready",
                AudioAsset.mime == "audio/mpeg",
            )
        )
    ).all()
    for existing in existing_rows:
        if (existing.meta or {}).get("mix_signature") != signature:
            continue
        if await storage.head(existing.uri) is not None:
            return await asset_response(existing, storage)
        await session.delete(existing)
        await session.flush()

    with tempfile.TemporaryDirectory(prefix="mtt-mix-") as tmp:
        tmp_path = Path(tmp)
        sources: list[tuple[Path, float]] = []
        fixed: list[bool] = []  # la batería no tiene tono que transportar
        for index, item in enumerate(body.tracks):
            stem = stems[item.audio_asset_id]
            source = tmp_path / f"stem-{index}{Path(stem.uri).suffix or '.wav'}"
            await storage.download_file(stem.uri, source)
            sources.append((source, item.volume))
            fixed.append(stem.stem_name == "drums")
        target = tmp_path / "selected-stems-mix.mp3"
        try:
            if body.semitones:
                duration, sample_rate, channels = await asyncio.to_thread(
                    mix_transposed, sources, fixed, body.semitones, target
                )
            else:
                duration, sample_rate, channels = await asyncio.to_thread(
                    _mix_wavs_to_mp3, sources, target
                )
        except Exception as exc:  # noqa: BLE001 — se traduce a un diagnóstico HTTP legible
            raise HTTPException(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                f"Could not create the selected audio mix: {exc}",
            ) from exc
        export = AudioAsset(
            project_id=project.id,
            kind="mix_export",
            uri=f"projects/{project.id}/exports/audio-mixes/{signature}.mp3",
            status="ready",
            original_filename="selected-stems-mix.mp3",
            mime="audio/mpeg",
            size_bytes=target.stat().st_size,
            duration_seconds=duration,
            sample_rate=sample_rate,
            channels=channels,
            parent_asset_id=requested_ids[0],
            meta={
                "export_format": "mp3",
                "mix_signature": signature,
                "tracks": normalized_mix,
                "semitones": body.semitones,
            },
        )
        await storage.upload_file(target, export.uri, "audio/mpeg")
        session.add(export)
        await session.commit()
        await session.refresh(export)
    return await asset_response(export, storage)


@router.get("/projects/{project_id}/assets", response_model=list[AssetResponse])
async def list_assets(
    project: OwnedProject, session: SessionDep, storage: StorageDep, kind: str | None = None
):
    query = select(AudioAsset).where(
        AudioAsset.project_id == project.id, AudioAsset.status == "ready"
    )
    if kind:
        query = query.where(AudioAsset.kind == kind)
    rows = await session.scalars(query.order_by(AudioAsset.created_at))
    return [await asset_response(a, storage) for a in rows]


@router.get("/projects/{project_id}/assets/{asset_id}", response_model=AssetResponse)
async def get_asset(
    asset_id: str,
    project: OwnedProject,
    user: CurrentUser,
    session: SessionDep,
    storage: StorageDep,
):
    asset = await session.get(AudioAsset, uuid.UUID(asset_id))
    if asset is None or asset.project_id != project.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Asset not found")
    if asset.kind == "original":
        # Registro de acceso a material sensible (§13.1, T7)
        log.info(
            "access.original_download_url_issued",
            asset_id=asset_id,
            project_id=str(project.id),
            user_id=str(user.id),
        )
    return await asset_response(asset, storage)


WAVEFORM_STEP = 0.25
WAVEFORM_FLOOR = -90


def _waveform_levels(path: Path) -> list[int]:
    """Volumen (dBFS, RMS) de cada tramo de la pista, sin cargarla entera en memoria."""
    with sf.SoundFile(path) as audio:
        size = max(1, round(audio.samplerate * WAVEFORM_STEP))
        levels: list[int] = []
        for block in audio.blocks(blocksize=size, dtype="float32", always_2d=True):
            rms = float(np.sqrt(np.mean(np.square(block)))) if len(block) else 0.0
            level = 20 * np.log10(rms) if rms > 0 else WAVEFORM_FLOOR
            levels.append(max(WAVEFORM_FLOOR, round(level)))
    return levels


async def _song_track(session: SessionDep, project: Project, asset_id: uuid.UUID) -> AudioAsset:
    """El original o una pista separada, lista para oírse."""
    asset = await session.get(AudioAsset, asset_id)
    if (
        asset is None
        or asset.project_id != project.id
        or asset.kind not in ("original", "stem")
        or asset.status != "ready"
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Audio track not found")
    return asset


@router.post(
    "/projects/{project_id}/assets/{asset_id}/renditions", response_model=RenditionResponse
)
async def prepare_rendition(
    asset_id: uuid.UUID,
    body: RenditionRequest,
    project: OwnedProject,
    session: SessionDep,
    storage: StorageDep,
):
    """La pista en otro tono o más despacio, para tocar encima. La batería no se transporta."""
    asset = await _song_track(session, project, asset_id)
    wanted = (0 if asset.stem_name == "drums" else body.semitones, body.tempo_percent)
    if wanted == (0, 100):
        return RenditionResponse(download_url=await storage.presign_get(asset.uri))
    key = rendition_key(asset, *wanted)
    async with preparing(key):
        if await storage.head(key) is None:
            with tempfile.TemporaryDirectory(prefix="mtt-rendition-") as tmp:
                source, target = Path(tmp) / "audio", Path(tmp) / "rendition.wav"
                await storage.download_file(asset.uri, source)
                try:
                    seconds = (await asyncio.to_thread(sf.info, str(source))).duration
                    await render_file(source, target, *wanted, seconds)
                except (RuntimeError, sf.LibsndfileError) as exc:
                    log.error("asset.rendition_failed", asset_id=str(asset_id), error=str(exc))
                    raise HTTPException(
                        status.HTTP_500_INTERNAL_SERVER_ERROR,
                        "Could not change the key or the tempo of the audio track",
                    ) from exc
                await storage.upload_file(target, key, "audio/wav")
        # Se guardan las últimas usadas; las demás se vuelven a hacer si hacen falta.
        await session.refresh(asset, with_for_update=True)
        used = [wanted, *(value for value in kept_renditions(asset) if value != wanted)]
        asset.meta = {
            **(asset.meta or {}),
            "renditions": [list(value) for value in used[:KEPT_RENDITIONS]],
        }
        await session.commit()
        for value in used[KEPT_RENDITIONS:]:
            await storage.delete_object(rendition_key(asset, *value))
    return RenditionResponse(download_url=await storage.presign_get(key))


@router.get("/projects/{project_id}/assets/{asset_id}/waveform", response_model=WaveformResponse)
async def get_waveform(
    asset_id: uuid.UUID, project: OwnedProject, session: SessionDep, storage: StorageDep
):
    """Cuánto suena una pista a lo largo de la canción. Se calcula una vez y queda guardado."""
    asset = await _song_track(session, project, asset_id)
    key = waveform_key(asset)
    if await storage.head(key) is not None:
        return json.loads(await storage.get_bytes(key))
    with tempfile.TemporaryDirectory(prefix="mtt-waveform-") as tmp:
        source = Path(tmp) / "audio"
        await storage.download_file(asset.uri, source)
        try:
            levels = await asyncio.to_thread(_waveform_levels, source)
        except sf.LibsndfileError as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY, "Could not read the audio track"
            ) from exc
    waveform = {"step_seconds": WAVEFORM_STEP, "levels": levels}
    await storage.put_bytes(key, json.dumps(waveform).encode(), "application/json")
    return waveform


@router.delete("/projects/{project_id}/assets/{asset_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_asset(
    asset_id: str, project: OwnedProject, session: SessionDep, storage: StorageDep
):
    """Borra un derivado. El audio original sólo desaparece al borrar el proyecto entero."""
    try:
        asset = await session.get(AudioAsset, uuid.UUID(asset_id))
    except ValueError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Asset not found") from exc
    if asset is None or asset.project_id != project.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Asset not found")
    if asset.kind == "original":
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "The original audio is fixed; delete the entire project to remove it",
        )
    if asset.uri.startswith(f"projects/{project.id}/") and not (asset.meta or {}).get(
        "shared_demo_asset"
    ):
        try:
            await storage.delete_object(asset.uri)
        except Exception as exc:  # noqa: BLE001 — el objeto puede no existir ya
            log.warning("asset.delete_object_failed", uri=asset.uri, error=str(exc))
    for key in derived_keys(asset):
        try:
            await storage.delete_object(key)
        except Exception as exc:  # noqa: BLE001 — puede no haberse calculado nunca
            log.warning("asset.delete_derived_failed", key=key, error=str(exc))
    await session.delete(asset)
    await session.commit()
    log.info("asset.deleted", asset_id=asset_id, kind=asset.kind)
