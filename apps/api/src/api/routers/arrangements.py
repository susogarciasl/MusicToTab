"""Arreglos de piano: qué toca cada mano, de dónde sale la melodía y con qué dificultad."""

import asyncio
import json
import tempfile
import uuid
from pathlib import Path
from typing import Annotated, Any

import soundfile as sf
from fastapi import APIRouter, Depends, HTTPException, status
from mtt_core.models import (
    AudioAsset,
    Export,
    MusicalEventRow,
    Project,
    ScoreVersion,
    Track,
)
from mtt_core.storage import Storage
from music_schema import EventType
from notation_engine import (
    ArrangementError,
    ArrangeOptions,
    BeatGrid,
    Sources,
    arrange,
    detect_chords,
    estimate_key,
    fuse_repeated_bass,
    refine_grid,
    stored_grid,
    transpose_events,
    transpose_key,
)
from observability import get_logger
from sqlalchemy import delete, select, update

from api.deps import SessionDep
from api.exporting import load_version_events, transpose_symbols
from api.routers.projects import OwnedProject
from api.routers.tracks import event_row
from api.schemas import ArrangementRequest, ScoreVersionResponse, TrackResponse
from api.storage import get_storage

router = APIRouter(prefix="/v1", tags=["arrangements"])
log = get_logger("api.arrangements")
StorageDep = Annotated[Storage, Depends(get_storage)]

LEFT_NAMES = {
    "original": "original",
    "bass": "bass line",
    "root": "roots",
    "octaves": "octaves",
    "octaves_chords": "octaves + chords",
    "arpeggio": "arpeggio",
}
RIGHT_NAMES = {
    "original": "original",
    "melody": "melody",
    "melody_chords": "melody + chords",
    "chords": "chords",
}


def _family(instrument: str) -> str | None:
    if instrument in ("lead_guitar", "voice", "vocals", "drums"):
        return {"lead_guitar": "lead", "vocals": "voice"}.get(instrument, instrument)
    return next((f for f in ("piano", "guitar", "bass") if f in instrument), None)


async def _read_tracks(
    session: SessionDep, project_id: uuid.UUID
) -> tuple[dict[str, list[dict[str, Any]]], list[float], list[ScoreVersion]]:
    """Notas de la última versión de cada instrumento, golpes de caja y versiones leídas."""
    notes: dict[str, list[dict[str, Any]]] = {}
    snares: list[float] = []
    versions: list[ScoreVersion] = []
    tracks = await session.scalars(
        select(Track)
        .where(Track.project_id == project_id, Track.source_type.like("transcription%"))
        .order_by(Track.created_at)
    )
    for track in tracks.all():
        family = _family(track.source_instrument or track.instrument)
        version = await session.scalar(
            select(ScoreVersion)
            .where(ScoreVersion.track_id == track.id)
            .order_by(ScoreVersion.revision.desc())
        )
        if family is None or version is None:
            continue
        # El piano primero: su análisis es el que manda si hay varios.
        versions.insert(0 if family == "piano" else len(versions), version)
        for event in await load_version_events(session, version.id):
            if event.type == EventType.DRUM_HIT and event.drum_class == "snare":
                snares.append(event.time_seconds)
            elif event.type == EventType.NOTE and event.pitch_midi is not None:
                notes.setdefault(family, []).append(
                    {
                        "onset": event.time_seconds,
                        "offset": event.time_seconds + max(0.02, event.duration_seconds),
                        "pitch_midi": event.pitch_midi,
                        "velocity": event.velocity or 80,
                    }
                )
    return notes, snares, versions


async def _read_analysis(
    session: SessionDep, storage: Storage, project_id: uuid.UUID, versions: list[ScoreVersion]
) -> dict[str, Any]:
    """Pulsos del trabajo que creó alguna de las versiones (las editadas heredan de su base)."""
    for start in versions:
        version: ScoreVersion | None = start
        while version is not None:
            key = ((version.parameters or {}).get("sources") or {}).get("analysis_key")
            if key and await storage.head(key) is not None:
                return dict(json.loads(await storage.get_bytes(key)))
            if version.job_id is not None:
                key = f"projects/{project_id}/jobs/{version.job_id}/analysis.json"
                if await storage.head(key) is not None:
                    return dict(json.loads(await storage.get_bytes(key)))
            version = (
                await session.get(ScoreVersion, version.parent_id) if version.parent_id else None
            )
    raise HTTPException(
        status.HTTP_409_CONFLICT, "The beat analysis is missing: transcribe the song again"
    )


def _sing(path: Path, key: tuple[str, str] | None) -> list[dict[str, Any]]:
    from model_adapters.analysis.melody import extract_melody

    audio, sample_rate = sf.read(str(path), dtype="float32", always_2d=True)
    return extract_melody(audio.mean(axis=1), int(sample_rate), key)


async def _vocal_melody(
    session: SessionDep, storage: Storage, project_id: uuid.UUID, key: tuple[str, str] | None
) -> list[dict[str, Any]] | None:
    """Melodía de la pista de voz separada. Se calcula una vez por pista (unos segundos)."""
    try:
        from model_adapters.analysis.melody import MODEL_VERSION
    except ImportError:  # API sin las dependencias de audio: queda la voz transcrita
        return None
    stem = await session.scalar(
        select(AudioAsset)
        .where(
            AudioAsset.project_id == project_id,
            AudioAsset.kind == "stem",
            AudioAsset.stem_name == "vocals",
            AudioAsset.status == "ready",
        )
        .order_by(AudioAsset.created_at.desc())
    )
    if stem is None:
        return None
    cache = f"projects/{project_id}/melody/{stem.id}-{MODEL_VERSION}.json"
    if await storage.head(cache) is not None:
        return list(json.loads(await storage.get_bytes(cache)))
    with tempfile.TemporaryDirectory(prefix="mtt-melody-") as tmp:
        path = Path(tmp) / "vocals.wav"
        await storage.download_file(stem.uri, path)
        melody = await asyncio.to_thread(_sing, path, key)
    await storage.put_bytes(cache, json.dumps(melody).encode(), "application/json")
    return melody


def notes_meter(versions: list[ScoreVersion]) -> str:
    """Compás elegido a mano para las transcripciones, o `auto`."""
    for version in versions:
        meter = ((version.parameters or {}).get("notation") or {}).get("meter")
        if meter and meter != "auto":
            return str(meter)
    return "auto"


async def drop_old_versions(session: SessionDep, storage: Storage, track_id: uuid.UUID) -> None:
    """Deja la versión vigente y la anterior, que es la que se puede recuperar."""
    versions = (
        await session.scalars(
            select(ScoreVersion.id)
            .where(ScoreVersion.track_id == track_id)
            .order_by(ScoreVersion.revision.desc())
        )
    ).all()
    old = list(versions[2:])
    if not old:
        return
    for export in await session.scalars(select(Export).where(Export.score_version_id.in_(old))):
        try:
            await storage.delete_object(export.uri)
        except Exception as exc:  # noqa: BLE001 — un fichero obsoleto no bloquea el cambio
            log.warning("arrangement.export_delete_failed", uri=export.uri, error=str(exc))
        await session.delete(export)
    await session.execute(
        update(ScoreVersion).where(ScoreVersion.parent_id.in_(old)).values(parent_id=None)
    )
    await session.execute(delete(MusicalEventRow).where(MusicalEventRow.score_version_id.in_(old)))
    await session.execute(delete(ScoreVersion).where(ScoreVersion.id.in_(old)))


async def write_arrangement(
    session: SessionDep,
    storage: Storage,
    project: Project,
    body: ArrangementRequest,
    track: Track | None = None,
) -> tuple[Track, ScoreVersion, int]:
    """Escribe una versión para piano sin confirmar la transacción.

    Sin `track` crea una pista nueva; con ella la cambia, y la versión de antes se puede recuperar.
    """
    try:
        options = ArrangeOptions(body.left, body.right, body.chords, body.melody, body.level)
    except ArrangementError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    notes, snares, versions = await _read_tracks(session, project.id)
    sources = Sources(
        piano=notes.get("piano", []),
        guitar=notes.get("guitar", []),
        bass=notes.get("bass", []),
        voice=notes.get("voice", []),
        lead=notes.get("lead", []),
    )
    harmony = sources.harmony()
    if not harmony:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Transcribe the song (or its piano) before arranging it"
        )
    analysis = await _read_analysis(session, storage, project.id, versions)
    rhythm = analysis["rhythm"]
    detected = BeatGrid(
        rhythm["beats"],
        rhythm["downbeats"],
        rhythm["tempo_bpm"],
        rhythm["numerator"],
        rhythm["denominator"],
    )

    trusted = str(rhythm.get("model_name", "")).startswith("beat_this")
    # Si se corrigió el compás de las transcripciones, la versión para piano lo sigue.
    meter = notes_meter(versions) if body.meter == "auto" else body.meter

    def prepare() -> tuple[BeatGrid, list, tuple[str, str] | None]:
        grid = refine_grid(detected, harmony, snares, body.tempo, meter, trusted)
        sources.piano = fuse_repeated_bass(sources.piano, grid)
        key = estimate_key(sources.harmony())
        chords = detect_chords(sources.harmony(), grid, key)
        return grid, chords, estimate_key(sources.harmony(), chords)

    grid, chords, key = await asyncio.to_thread(prepare)
    if options.melody in ("voice", "voice_guitar"):
        sources.voice = (await _vocal_melody(session, storage, project.id, key)) or sources.voice

    name = (body.name or "").strip()
    latest: ScoreVersion | None = None
    if track is None:
        track = Track(
            project_id=project.id,
            source_instrument="piano",
            instrument="piano",
            display_name=name or _default_name(body),
            source_type="arrangement",
            model_ref="piano-arranger",
        )
        session.add(track)
        await session.flush()
    else:
        latest = await session.scalar(
            select(ScoreVersion)
            .where(ScoreVersion.track_id == track.id)
            .order_by(ScoreVersion.revision.desc())
        )
        before = ((latest.parameters if latest else None) or {}).get("arrangement")
        # El nombre puesto a mano se respeta; el automático describe las opciones y las sigue.
        if name:
            track.display_name = name
        elif before and track.display_name == _default_name(ArrangementRequest(**before)):
            track.display_name = _default_name(body)
    try:
        result = await asyncio.to_thread(
            arrange, sources, options, grid, str(track.id), key, chords
        )
    except ArrangementError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    events = transpose_events(result.events, body.semitones)
    written = transpose_key(key, body.semitones)
    version = ScoreVersion(
        track_id=track.id,
        parent_id=latest.id if latest else None,
        revision=latest.revision + 1 if latest else 1,
        created_by="system",
        parameters={
            "source": "arrangement",
            "arrangement": body.model_dump(exclude={"name"}),
            "tempo_bpm": grid.tempo_bpm,
            "numerator": grid.numerator,
            "denominator": grid.denominator,
            "key": {"tonic": written[0], "mode": written[1]} if written else {},
            "chords": transpose_symbols(result.chords, body.semitones),
            "grid": stored_grid(grid, result.skip),
        },
    )
    session.add(version)
    await session.flush()
    session.add_all(event_row(event, version.id, track.id) for event in events)
    await session.flush()
    await drop_old_versions(session, storage, track.id)
    return track, version, result.n_notes


@router.post(
    "/projects/{project_id}/arrangements",
    status_code=status.HTTP_201_CREATED,
    response_model=TrackResponse,
)
async def create_arrangement(
    body: ArrangementRequest, project: OwnedProject, session: SessionDep, storage: StorageDep
):
    """Crea una pista de piano nueva con las opciones pedidas. No toca ninguna de las existentes."""
    track, version, n_notes = await write_arrangement(session, storage, project, body)
    await session.commit()
    await session.refresh(track)
    log.info("arrangement.created", track=str(track.id), notes=n_notes, **body.model_dump())
    return TrackResponse(
        id=str(track.id),
        source_instrument=track.source_instrument,
        instrument=track.instrument,
        display_name=track.display_name,
        source_type=track.source_type,
        tuning=None,
        model_ref=track.model_ref,
        versions=[
            ScoreVersionResponse(
                id=str(version.id),
                revision=1,
                parent_id=None,
                created_by="system",
                parameters=version.parameters,
                job_id=None,
                created_at=version.created_at,
                n_events=n_notes,
            )
        ],
    )


def _default_name(body: ArrangementRequest) -> str:
    if body.left == body.right == "original" and body.melody == "none":
        name = "Original piano"
    else:
        name = f"{RIGHT_NAMES[body.right]} / {LEFT_NAMES[body.left]}"
        name = name[0].upper() + name[1:]
    name += f" · {body.level}" if body.level != "original" else " · as played"
    return name + (f" · {body.semitones:+d}" if body.semitones else "")
