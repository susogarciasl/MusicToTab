"""Etapa 6 — Notación (§5.1, §6.5): limpieza, cuantización y persistencia de eventos."""

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

from mtt_core.jobs import RENOTATION, ModelOutputError
from mtt_core.models import MusicalEventRow, ProcessingJob, ScoreVersion, Track
from music_schema import EventType, MusicalEvent, Provenance
from notation_engine import (
    BeatGrid,
    clean_hits,
    clean_notes,
    estimate_key,
    fuse_repeated_bass,
    grid_events,
    notate_piano,
    quantize_hits,
    quantize_notes,
    refine_grid,
    stored_grid,
)
from notation_engine.tablature import attach_tablature, config_for, string_family
from sqlalchemy import select

from mtt_orchestrator.pipeline import StageContext, StageSpec, register_stage
from mtt_orchestrator.stages.common import get_json, object_key, requested_instruments
from mtt_orchestrator.stages.publish import load_version_events

NOTATION_VERSION = "notation-6-meter"

# Perfil conservador para que la partitura refleje las voces principales del detector sin
# convertir activaciones fugaces de baja energía en semicorcheas accesorias. Los tiempos que
# sobreviven continúan siendo los tiempos absolutos originales, usados también por el player.
READABLE_NOTE_CLEANUP = {
    "min_duration": 0.10,
    "min_confidence": 0.35,
    "merge_gap": 0.08,
    "rearticulation_confidence": 0.65,
    "short_note_duration": 0.18,
    "short_note_confidence": 0.42,
}


def note_cleanup_for(
    instrument: str, engine: str, model_name: str | None = None
) -> dict[str, float]:
    family = _instrument_family(instrument)
    if model_name == "high-resolution-piano-crnn":
        # El modelo especializado ya decide ataques y finales a 100 fps. Conservar sus notas
        # breves evita borrar rearticulaciones rápidas que se producen mientras sigue el pedal.
        return {
            "min_duration": 0.025,
            "min_confidence": 0.0,
            "merge_gap": 0.0,
            "rearticulation_confidence": 0.0,
            "short_note_duration": 0.0,
            "short_note_confidence": 0.0,
        }
    if family in {"piano", "guitar"}:
        cleanup = dict(READABLE_NOTE_CLEANUP)
        if engine == "muscriptor":
            cleanup["rearticulation_confidence"] = 0.0
        return cleanup
    return {}


def _instrument_family(instrument: str) -> str:
    if instrument in {"lead_guitar", "rhythm_guitar"}:
        return instrument
    if "piano" in instrument:
        return "piano"
    if "guitar" in instrument:
        return "guitar"
    if "bass" in instrument:
        return "bass"
    return instrument


async def key_inputs(ctx: StageContext) -> dict[str, Any]:
    if ctx.job.kind == RENOTATION:
        return {
            "notation": ctx.params.get("notation", {}),
            "version": NOTATION_VERSION,
            "job": str(ctx.job.id),
        }
    return {
        "transcribe": ctx.results["transcribe"],
        "analysis": ctx.results["analyze"]["analysis_key"],
        "notation": ctx.params.get("notation", {}),
        "version": NOTATION_VERSION,
        "job": str(ctx.job.id),  # cada trabajo produce su propia versión de partitura
    }


def _subdivisions(notation: dict[str, Any]) -> tuple[int, ...]:
    mode = notation.get("quantization", "adaptive")
    if mode == "straight":
        return (4,)
    if mode == "triplets":
        return (3,)
    return (4, 3)


async def _get_or_create_track(
    ctx: StageContext, instrument: str, tuning: Any, model: str
) -> Track:
    engine = str(ctx.params.get("transcription_engine") or "separation")
    source_type = f"transcription:{engine}"
    # La identidad detectada es estable aunque el usuario cambie el instrumento de reproducción.
    # También se reconocen pistas anteriores a source_instrument y variantes de la misma familia
    # (p. ej. acoustic_piano/electric_piano) para no crear duplicados entre ejecuciones.
    candidates = (
        await ctx.session.scalars(
            select(Track)
            .where(
                Track.project_id == ctx.project.id,
                Track.source_type.like("transcription%"),
            )
            .order_by(Track.created_at.desc())
        )
    ).all()
    track = next(
        (
            candidate
            for candidate in candidates
            if _instrument_family(candidate.source_instrument or candidate.instrument)
            == _instrument_family(instrument)
        ),
        None,
    )
    if track is None:
        track = Track(
            project_id=ctx.project.id,
            source_instrument=instrument,
            instrument=instrument,
            source_type=source_type,
            tuning=tuning,
            model_ref=model,
        )
        ctx.session.add(track)
        await ctx.session.flush()
    else:
        follows_detection = (
            track.source_instrument is None or track.instrument == track.source_instrument
        )
        track.source_instrument = instrument
        if follows_detection:
            track.instrument = instrument
        track.source_type = source_type
        if tuning is not None:
            track.tuning = tuning
        track.model_ref = model
    return track


def _row(event: MusicalEvent, version_id: uuid.UUID, track_id: uuid.UUID) -> MusicalEventRow:
    return MusicalEventRow(
        score_version_id=version_id,
        track_id=track_id,
        key=event.id,
        type=event.type.value,
        time_seconds=event.time_seconds,
        duration_seconds=event.duration_seconds,
        measure=event.measure,
        beat=event.beat,
        pitch_midi=event.pitch_midi,
        velocity=event.velocity,
        drum_class=event.drum_class.value if event.drum_class else None,
        bpm=event.bpm,
        numerator=event.numerator,
        denominator=event.denominator,
        confidence=event.confidence.model_dump(exclude_none=True) if event.confidence else None,
        notation=event.notation.model_dump(exclude_none=True) if event.notation else None,
        tablature=event.tablature.model_dump(exclude_none=True) if event.tablature else None,
        provenance=event.provenance.model_dump(mode="json", exclude_none=True)
        if event.provenance
        else None,
    )


MIN_NOTES_FOR_KEY = 50


async def _heard(
    ctx: StageContext, raw_keys: list[str]
) -> tuple[list[dict[str, Any]], list[float]]:
    """Todas las notas de una transcripción y los golpes de caja, para ajustar la rejilla."""
    notes: list[dict[str, Any]] = []
    snares: list[float] = []
    for raw_key in raw_keys:
        raw = await get_json(ctx, raw_key)
        notes += raw.get("notes") or []
        snares += [h["onset"] for h in raw.get("hits") or [] if h["drum_class"] == "snare"]
    return notes, snares


def _detected_grid(rhythm: dict[str, Any]) -> tuple[BeatGrid, bool]:
    """Pulsos tal como los dio el detector, y si sus principios de compás son de fiar."""
    grid = BeatGrid(
        beats=rhythm["beats"],
        downbeats=rhythm["downbeats"],
        tempo_bpm=rhythm["tempo_bpm"],
        numerator=rhythm["numerator"],
        denominator=rhythm["denominator"],
    )
    return grid, str(rhythm.get("model_name", "")).startswith("beat_this")


def _song_key(heard: list[dict[str, Any]], analysis: dict[str, Any]) -> dict[str, Any]:
    if len(heard) >= MIN_NOTES_FOR_KEY and (key := estimate_key(heard)):
        return {"tonic": key[0], "mode": key[1], "confidence": None}
    return analysis.get("key") or {}


def _write_notes(
    instrument: str,
    notes: list[dict[str, Any]],
    grid: BeatGrid,
    track_id: str,
    prov: Provenance,
    notation: dict[str, Any],
    inst_cfg: dict[str, Any],
) -> tuple[list[MusicalEvent], dict[str, Any] | None]:
    """Notas ya limpias escritas en la rejilla, con tablatura si el instrumento es de cuerda."""
    subdivisions = _subdivisions(notation)
    preserve_microtiming = bool(notation.get("preserve_microtiming", False))
    family = _instrument_family(instrument)
    if family == "piano":
        notes = fuse_repeated_bass(notes, grid)
    # Con la cuantización forzada por el usuario se respeta su rejilla nota a nota.
    if family == "piano" and subdivisions == (4, 3):
        events = notate_piano(
            notes, grid, track_id, prov, preserve_microtiming=preserve_microtiming
        )
    else:
        events = quantize_notes(
            notes,
            grid,
            track_id,
            prov,
            subdivisions,
            preserve_microtiming=preserve_microtiming,
        )
    # Digitación / tablatura para instrumentos de cuerda (F3.3, F3.5, F3.7)
    if not string_family(instrument):
        return events, None
    config = config_for(
        instrument,
        tuning_names=inst_cfg.get("tuning"),
        capo=int(inst_cfg.get("capo", 0)),
        max_fret=int(inst_cfg.get("max_fret", 24)),
        prefer=inst_cfg.get("fingering", "compact"),
    )
    return events, attach_tablature(events, config)


async def run(ctx: StageContext) -> dict[str, Any]:
    if ctx.job.kind == RENOTATION:
        return await _renotate(ctx)
    analysis_key = ctx.results["analyze"]["analysis_key"]
    analysis = await get_json(ctx, analysis_key)
    grid, trusted = _detected_grid(analysis["rhythm"])
    regen = ctx.params.get("regenerate")  # {"base_version_id", "start_seconds", "end_seconds"}
    transcribed = ctx.results["transcribe"]["instruments"]
    heard_keys = [info["raw_key"] for info in transcribed.values()]
    heard, snares = await _heard(ctx, heard_keys)
    refined = True
    if regen:
        # Un trozo suelto sigue en la rejilla de su versión base: se ajusta con las notas de ella.
        base_id = uuid.UUID(regen["base_version_id"])
        base = await ctx.session.get(ScoreVersion, base_id)
        refined = bool(base and (base.parameters or {}).get("refined_grid"))
        heard = [
            {
                "onset": e.time_seconds,
                "offset": e.time_seconds + max(0.02, e.duration_seconds),
                "pitch_midi": e.pitch_midi,
                "velocity": e.velocity or 80,
            }
            for e in await load_version_events(ctx.session, base_id)
            if e.type == EventType.NOTE and e.pitch_midi is not None
        ]
    notation = ctx.params.get("notation", {})
    if refined:
        # Un trozo suelto conserva el compás de su versión base.
        meter = str(notation.get("meter") or "auto")
        if regen and base is not None:
            params = base.parameters or {}
            meter = f"{params.get('numerator', 4)}/{params.get('denominator', 4)}"
        grid = refine_grid(grid, heard, snares, meter=meter, trust_downbeats=trusted)
    subdivisions = _subdivisions(notation)
    preserve_microtiming = bool(notation.get("preserve_microtiming", False))
    requested = {i["type"]: i for i in requested_instruments(ctx)}
    key_info = _song_key(heard, analysis)

    versions: dict[str, Any] = {}
    for instrument, info in transcribed.items():
        family = _instrument_family(instrument)
        raw = await get_json(ctx, info["raw_key"])
        note_cleanup = note_cleanup_for(
            instrument,
            str(ctx.params.get("transcription_engine") or "separation"),
            str(raw.get("model_name") or ""),
        )
        prov = Provenance(
            model=raw["model_name"],
            model_version=raw["model_version"],
            requested_profile=raw.get("requested_profile"),
            effective_profile=raw.get("effective_profile"),
            weights_sha256=raw.get("weights_sha256"),
            device=raw.get("device"),
            parameters=raw.get("parameters"),
            source_asset_id=raw.get("source_asset_id"),
            generated_at=datetime.now(UTC),
        )
        base_version = None
        if regen:
            base_version = await ctx.session.get(ScoreVersion, uuid.UUID(regen["base_version_id"]))
        if base_version is not None:
            track = await ctx.session.get(Track, base_version.track_id)
            assert track is not None
        else:
            track = await _get_or_create_track(
                ctx, instrument, requested.get(instrument, {}).get("tuning"), raw["model_name"]
            )
        latest = await ctx.session.scalar(
            select(ScoreVersion)
            .where(ScoreVersion.track_id == track.id)
            .order_by(ScoreVersion.revision.desc())
        )
        version = ScoreVersion(
            track_id=track.id,
            parent_id=base_version.id if base_version else (latest.id if latest else None),
            revision=(latest.revision + 1) if latest else 1,
            created_by="system",
            parameters={
                "notation": notation,
                "note_cleanup": note_cleanup,
                "model": raw["model_name"],
                "model_version": raw["model_version"],
                "requested_profile": raw.get("requested_profile"),
                "effective_profile": raw.get("effective_profile"),
                "weights_sha256": raw.get("weights_sha256"),
                "device": raw.get("device"),
                "model_parameters": raw.get("parameters", {}),
                "transcription_engine": ctx.params.get("transcription_engine", "separation"),
                "generation_id": ctx.params.get("generation_id"),
                "source_stem": ctx.params.get("source_stem_name") or "mix",
                "separation": {
                    key: ctx.results["separate"].get(key)
                    for key in (
                        "model",
                        "model_version",
                        "weights_sha256",
                        "requested_profile",
                        "effective_profile",
                        "device",
                        "parameters",
                        "stems",
                        "derivations",
                        "quality_checks",
                    )
                },
                "refined_grid": refined,
                "grid": stored_grid(grid),
                "tempo_bpm": grid.tempo_bpm,
                "numerator": grid.numerator,
                "denominator": grid.denominator,
                "key": {k: key_info.get(k) for k in ("tonic", "mode", "confidence")},
                # De dónde salió, para reescribirla con otro compás sin volver a transcribir.
                "sources": {
                    "analysis_key": analysis_key,
                    "raw_key": info["raw_key"],
                    "heard_keys": heard_keys,
                    "instrument": requested.get(instrument, {}),
                },
                **({"regenerate": regen} if regen else {}),
            },
            job_id=ctx.job.id,
        )
        ctx.session.add(version)
        await ctx.session.flush()

        track_id = str(track.id)
        events: list[MusicalEvent] = grid_events(grid, track_id, prov)
        if instrument == "drums":
            hits = clean_hits(raw["hits"])
            events += quantize_hits(
                hits,
                grid,
                track_id,
                prov,
                subdivisions,
                preserve_microtiming=preserve_microtiming,
            )
        else:
            notes = clean_notes(
                raw["notes"],
                monophonic=family == "bass",
                **note_cleanup,
            )
            note_events, tab_metrics = _write_notes(
                instrument, notes, grid, track_id, prov, notation, requested.get(instrument, {})
            )
            if tab_metrics is not None:
                version.parameters = {**version.parameters, "tablature_metrics": tab_metrics}
            events += note_events
        if base_version is not None and regen:
            # Regeneración parcial (§5.2): conserva los eventos de la versión base fuera del
            # intervalo y sustituye solo los del intervalo por los recién inferidos.
            start, end = float(regen["start_seconds"]), float(regen["end_seconds"])
            base_events = await load_version_events(ctx.session, base_version.id)
            kept = [
                e
                for e in base_events
                if e.type not in (EventType.TEMPO, EventType.TIME_SIGNATURE)
                and not (start <= e.time_seconds < end)
            ]
            regenerated = [
                e
                for e in events
                if e.type in (EventType.TEMPO, EventType.TIME_SIGNATURE)
                or start <= e.time_seconds < end
            ]
            events = sorted(kept + regenerated, key=lambda e: e.time_seconds)
        ctx.session.add_all(_row(e, version.id, track.id) for e in events)
        await ctx.session.flush()
        versions[instrument] = {
            "track_id": track_id,
            "score_version_id": str(version.id),
            "revision": version.revision,
            "n_events": len(events),
            # Se purgan únicamente después de que los nuevos MIDI/MusicXML se hayan publicado.
            "replaced_score_version_ids": (
                [str(latest.id)] if latest is not None and base_version is None else []
            ),
        }
        ctx.log.info(
            "postprocess.version_created",
            instrument=instrument,
            revision=version.revision,
            n_events=len(events),
        )
    return {
        "versions": versions,
        "tempo_bpm": grid.tempo_bpm,
        "numerator": grid.numerator,
        "denominator": grid.denominator,
    }


def _was_edited(version: ScoreVersion) -> bool:
    """Lo cambiado a mano o por trozos no está en las notas crudas: hay que partir de la versión."""
    params = version.parameters or {}
    return "edit" in params or "regenerate" in params


async def _version_sources(
    ctx: StageContext, track: Track, version: ScoreVersion
) -> dict[str, Any] | None:
    """Análisis y notas crudas de los que salió una versión.

    Las de antes de guardar `sources` lo sacan del trabajo que las creó. Si las notas crudas ya no
    están, `raw_key` va a None y se reescribe a partir de las notas de la propia versión.
    """
    params = version.parameters or {}
    sources = params.get("sources")
    if not sources:
        for job_id in (params.get("generation_id"), version.job_id):
            job = await ctx.session.get(ProcessingJob, uuid.UUID(str(job_id))) if job_id else None
            if job is None or job.project_id != ctx.project.id:
                continue
            results = job.stage_results or {}
            if "analyze" not in results or "transcribe" not in results:
                continue
            instruments = results["transcribe"]["instruments"]
            name = track.source_instrument or track.instrument
            requested = {i["type"]: i for i in (job.params or {}).get("instruments", [])}
            sources = {
                "analysis_key": results["analyze"]["analysis_key"],
                "raw_key": instruments.get(name, {}).get("raw_key"),
                "heard_keys": [info["raw_key"] for info in instruments.values()],
                "instrument": requested.get(name, {}),
            }
            break
    if not sources and params.get("generation_id"):
        # Trabajo borrado del historial: sus ficheros siguen en el almacén.
        key = object_key(ctx.project.id, "jobs", str(params["generation_id"]), "analysis.json")
        sources = {"analysis_key": key, "raw_key": None, "heard_keys": [], "instrument": {}}
    if not sources or await ctx.storage.head(sources["analysis_key"]) is None:
        return None
    keys = [k for k in (sources["raw_key"], *sources["heard_keys"]) if k]
    for key in keys:
        if await ctx.storage.head(key) is None:
            return {**sources, "raw_key": None, "heard_keys": []}
    return dict(sources)


def _version_notes(events: list[MusicalEvent]) -> list[dict[str, Any]]:
    """Notas de una versión con el formato de las crudas: el tiempo es el que se oye."""
    return [
        {
            "onset": e.time_seconds,
            "offset": e.time_seconds + max(0.02, e.duration_seconds),
            "pitch_midi": e.pitch_midi,
            "velocity": e.velocity or 80,
            "onset_confidence": e.confidence.onset if e.confidence else None,
            "pitch_confidence": e.confidence.pitch if e.confidence else None,
            "duration_confidence": e.confidence.duration if e.confidence else None,
            "technique": e.notation.technique if e.notation else None,
        }
        for e in events
        if e.type == EventType.NOTE and e.pitch_midi is not None
    ]


def _version_hits(events: list[MusicalEvent]) -> list[dict[str, Any]]:
    return [
        {
            "onset": e.time_seconds,
            "drum_class": e.drum_class.value,
            "velocity": e.velocity or 80,
            "confidence": e.confidence.onset if e.confidence else None,
        }
        for e in events
        if e.type == EventType.DRUM_HIT and e.drum_class is not None
    ]


async def _renotate(ctx: StageContext) -> dict[str, Any]:
    """Reescribe las transcripciones con otro compás a partir de las notas guardadas.

    Es el mismo camino que al transcribir (rejilla, limpieza y notación), sin los modelos. Las
    pistas que salieron juntas de una transcripción comparten rejilla.
    """
    meter = str(ctx.params["notation"]["meter"])
    tracks = (
        await ctx.session.scalars(
            select(Track)
            .where(Track.project_id == ctx.project.id, Track.source_type.like("transcription%"))
            .order_by(Track.created_at)
        )
    ).all()
    groups: dict[str, list[tuple[Track, ScoreVersion, dict[str, Any]]]] = {}
    for track in tracks:
        latest = await ctx.session.scalar(
            select(ScoreVersion)
            .where(ScoreVersion.track_id == track.id)
            .order_by(ScoreVersion.revision.desc())
        )
        if latest is None:
            continue
        sources = await _version_sources(ctx, track, latest)
        if sources is None:
            raise ModelOutputError(
                "The beat analysis of this transcription is missing: transcribe the song again"
            )
        groups.setdefault(sources["analysis_key"] + "|".join(sources["heard_keys"]), []).append(
            (track, latest, sources)
        )
    if not groups:
        raise ModelOutputError("There are no transcriptions to rewrite")

    versions: dict[str, Any] = {}
    first_grid: BeatGrid | None = None
    for members in groups.values():
        await ctx.check_cancelled()
        stored = {t.id: await load_version_events(ctx.session, v.id) for t, v, _ in members}
        shared = members[0][2]
        if shared["heard_keys"]:
            heard, snares = await _heard(ctx, shared["heard_keys"])
        else:
            events_heard = [e for events in stored.values() for e in events]
            heard = _version_notes(events_heard)
            hits_heard = _version_hits(events_heard)
            snares = [h["onset"] for h in hits_heard if h["drum_class"] == "snare"]
        analysis = await get_json(ctx, shared["analysis_key"])
        detected, trusted = _detected_grid(analysis["rhythm"])
        grid = await asyncio.to_thread(
            refine_grid, detected, heard, snares, meter=meter, trust_downbeats=trusted
        )
        first_grid = first_grid or grid
        key_info = _song_key(heard, analysis)
        for track, latest, sources in members:
            name = await _rewrite_track(
                ctx, track, latest, sources, stored[track.id], grid, key_info, meter, versions
            )
            ctx.log.info("postprocess.version_rewritten", instrument=name, meter=meter)
    assert first_grid is not None
    return {
        "versions": versions,
        "tempo_bpm": first_grid.tempo_bpm,
        "numerator": first_grid.numerator,
        "denominator": first_grid.denominator,
    }


async def _rewrite_track(
    ctx: StageContext,
    track: Track,
    latest: ScoreVersion,
    sources: dict[str, Any],
    stored: list[MusicalEvent],
    grid: BeatGrid,
    key_info: dict[str, Any],
    meter: str,
    versions: dict[str, Any],
) -> str:
    params = dict(latest.parameters or {})
    notation = {**(params.get("notation") or {}), "meter": meter}
    instrument = track.source_instrument or track.instrument
    raw = None
    if sources["raw_key"] and not _was_edited(latest):
        raw = await get_json(ctx, sources["raw_key"])
    origin = raw or {}
    prov = Provenance(
        model=str(origin.get("model_name") or params.get("model") or track.model_ref or "unknown"),
        model_version=str(origin.get("model_version") or params.get("model_version") or "unknown"),
        requested_profile=origin.get("requested_profile") or params.get("requested_profile"),
        effective_profile=origin.get("effective_profile") or params.get("effective_profile"),
        weights_sha256=origin.get("weights_sha256") or params.get("weights_sha256"),
        device=origin.get("device") or params.get("device"),
        parameters=origin.get("parameters") or params.get("model_parameters"),
        source_asset_id=origin.get("source_asset_id"),
        generated_at=datetime.now(UTC),
    )
    params.pop("tablature_metrics", None)
    params.update(
        notation=notation,
        sources=sources,
        refined_grid=True,
        grid=stored_grid(grid),
        tempo_bpm=grid.tempo_bpm,
        numerator=grid.numerator,
        denominator=grid.denominator,
        key={k: key_info.get(k) for k in ("tonic", "mode", "confidence")},
    )
    version = ScoreVersion(
        track_id=track.id,
        parent_id=latest.id,
        revision=latest.revision + 1,
        created_by="system",
        parameters=params,
        job_id=ctx.job.id,
    )
    ctx.session.add(version)
    await ctx.session.flush()

    track_id = str(track.id)
    events: list[MusicalEvent] = grid_events(grid, track_id, prov)
    if instrument == "drums":
        events += quantize_hits(
            clean_hits(raw["hits"]) if raw else _version_hits(stored),
            grid,
            track_id,
            prov,
            _subdivisions(notation),
            preserve_microtiming=bool(notation.get("preserve_microtiming", False)),
        )
    else:
        if raw:
            cleanup = note_cleanup_for(
                instrument,
                str(params.get("transcription_engine") or "separation"),
                str(raw.get("model_name") or ""),
            )
            notes = clean_notes(
                raw["notes"], monophonic=_instrument_family(instrument) == "bass", **cleanup
            )
        else:
            notes = _version_notes(stored)
        inst_cfg = dict(sources.get("instrument") or {})
        if track.tuning is not None:
            inst_cfg["tuning"] = track.tuning
        written, tab_metrics = await asyncio.to_thread(
            _write_notes, instrument, notes, grid, track_id, prov, notation, inst_cfg
        )
        if tab_metrics is not None:
            version.parameters = {**version.parameters, "tablature_metrics": tab_metrics}
        events += written
    ctx.session.add_all(_row(e, version.id, track.id) for e in events)
    await ctx.session.flush()

    # Dos pistas pueden compartir instrumento; el nombre es también el del fichero exportado.
    name = instrument if instrument not in versions else f"{instrument}-{track_id[:8]}"
    versions[name] = {
        "track_id": track_id,
        "score_version_id": str(version.id),
        "revision": version.revision,
        "n_events": len(events),
        "tempo_bpm": grid.tempo_bpm,
        "numerator": grid.numerator,
        "denominator": grid.denominator,
        "replaced_score_version_ids": [str(latest.id)],
    }
    return name


register_stage(StageSpec("postprocess", key_inputs, run))
