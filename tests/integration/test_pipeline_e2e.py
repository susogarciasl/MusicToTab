"""E2E de la canalización (F1.23): audio sintético → stems → rejilla → eventos → MIDI.

Ejecuta las etapas reales en proceso con SQLite y almacén local; no requiere Docker.
"""

import io
from pathlib import Path

import mido
import pytest
from model_adapters.audio import save_wav
from model_adapters.synth import synth_song
from mtt_core.config import Settings
from mtt_core.db import Base, create_engine, create_sessionmaker
from mtt_core.jobs import STAGES, JobState
from mtt_core.models import (
    AudioAsset,
    Export,
    MusicalEventRow,
    ProcessingJob,
    Project,
    ScoreVersion,
    Track,
    User,
)
from mtt_core.storage import LocalStorage
from mtt_orchestrator.muscriptor_client import collect_muscriptor_events
from mtt_orchestrator.pipeline import run_stage
from mtt_orchestrator.stages import register_all_stages, transcribe
from sqlalchemy import select

register_all_stages()

DRUM_PITCH = {"kick": 36, "snare": 38, "hihat_closed": 42, "hihat_open": 46}


def _muscriptor_events(ann, instruments):
    """Lo que enviaría MuScriptor de la canción sintética: las notas que de verdad suenan."""
    notes = [("electric_bass", on, off, midi) for on, off, midi in ann.bass_notes]
    notes += [("drums", on, on + 0.05, DRUM_PITCH[name]) for on, name in ann.hits]
    for index, (instrument, on, off, pitch) in enumerate(notes):
        if instruments and instrument not in instruments:
            continue
        start = {"instrument": instrument, "pitch": pitch, "start_time": on}
        yield {"type": "start", "index": index, **start}
        yield {"type": "end", "start_event_index": index, "end_time": off}
    yield {"type": "transcription_complete", "beat_grid": None}


class QueueSim:
    def __init__(self):
        self.pending: list[str] = []

    async def enqueue_stage(
        self,
        job_id,
        stage,
        trace_id,
        defer_seconds=0.0,
        dispatch_generation=None,
    ):
        self.pending.append(stage)


@pytest.fixture
async def pipeline_env(tmp_path: Path, monkeypatch):
    settings = Settings(
        database_url="sqlite+aiosqlite:///:memory:",
        storage_backend="local",
        local_storage_dir=str(tmp_path / "storage"),
        work_dir=str(tmp_path / "work"),
        _env_file=None,
    )
    engine = create_engine(settings.database_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessionmaker = create_sessionmaker(engine)
    storage = LocalStorage(tmp_path / "storage")

    mix, _, _, ann = synth_song(bpm=120.0, bars=4, sr=22050, seed=3)
    wav = tmp_path / "song.wav"
    save_wav(wav, mix, ann.sr)

    async def fake_muscriptor(path, *, instruments=None, **_):
        return collect_muscriptor_events(_muscriptor_events(ann, instruments))

    monkeypatch.setattr(transcribe, "transcribe_with_muscriptor", fake_muscriptor)

    async with sessionmaker() as session:
        user = User(email="e2e@example.com", password_hash="x")
        session.add(user)
        await session.flush()
        project = Project(owner_id=user.id, title="E2E")
        session.add(project)
        await session.flush()
        asset = AudioAsset(
            project_id=project.id,
            kind="original",
            uri=f"projects/{project.id}/assets/original.wav",
            status="ready",
            original_filename="song.wav",
            mime="audio/wav",
            size_bytes=wav.stat().st_size,
        )
        session.add(asset)
        await session.flush()
        await storage.upload_file(wav, asset.uri, "audio/wav")
        job = ProcessingJob(
            project_id=project.id,
            state=JobState.QUEUED,
            stage=STAGES[0],
            params={
                "audio_asset_id": str(asset.id),
                "mode": "literal",
                "instruments": [{"type": "bass"}, {"type": "drums"}],
                "separation_profile": "fast",
                "notation": {"quantization": "adaptive"},
            },
        )
        session.add(job)
        await session.commit()
        ids = {"project": project.id, "asset": asset.id, "job": job.id}

    yield {
        "settings": settings,
        "sessionmaker": sessionmaker,
        "storage": storage,
        "ids": ids,
        "annotations": ann,
    }
    await engine.dispose()


async def _run_all(env) -> ProcessingJob:
    queue = QueueSim()
    queue.pending.append(STAGES[0])
    while queue.pending:
        stage = queue.pending.pop(0)
        await run_stage(
            str(env["ids"]["job"]),
            stage,
            sessionmaker=env["sessionmaker"],
            storage=env["storage"],
            settings=env["settings"],
            enqueuer=queue,
            trace_id="e2e",
        )
    async with env["sessionmaker"]() as session:
        job = await session.get(ProcessingJob, env["ids"]["job"])
        assert job is not None
        return job


async def test_full_pipeline_on_synthetic_song(pipeline_env):
    env = pipeline_env
    job = await _run_all(env)
    assert job.state == JobState.COMPLETED, job.error
    assert set(job.stage_results) == set(STAGES)

    pre = job.stage_results["preprocess"]
    assert pre["hash"] and pre["duration"] > 8.0
    # La selección decide qué se transcribe, no qué salidas materializa el separador.
    # El perfil fast de diagnóstico conserva su contrato histórico de cuatro stems.
    assert set(job.stage_results["separate"]["stems"]) == {
        "vocals",
        "bass",
        "drums",
        "other",
    }
    assert abs(job.stage_results["analyze"]["tempo_bpm"] - 120.0) < 3.0

    async with env["sessionmaker"]() as session:
        # Assets derivados con procedencia
        stems = (await session.scalars(select(AudioAsset).where(AudioAsset.kind == "stem"))).all()
        assert len(stems) == 4 and all(s.meta.get("model") == "hpss-fast" for s in stems)
        assert {s.stem_name for s in stems} == {"vocals", "bass", "drums", "other"}
        original = await session.get(AudioAsset, env["ids"]["asset"])
        assert original.hash == pre["hash"] and original.duration_seconds is not None

        # Pistas y versiones inmutables
        tracks = {t.instrument: t for t in (await session.scalars(select(Track))).all()}
        assert set(tracks) == {"electric_bass", "drums"}
        versions = (await session.scalars(select(ScoreVersion))).all()
        assert len(versions) == 2 and all(v.revision == 1 for v in versions)

        # Eventos: procedencia en todos los automáticos (criterio A4)
        bass_events = (
            await session.scalars(
                select(MusicalEventRow).where(
                    MusicalEventRow.track_id == tracks["electric_bass"].id
                )
            )
        ).all()
        notes = [e for e in bass_events if e.type == "note"]
        assert len(notes) >= 12
        for e in notes:
            assert not e.confidence  # MuScriptor no la da: no se inventa
            assert e.provenance and e.provenance["model"] == "muscriptor-medium"
            assert e.measure is not None and e.beat is not None
        detected = {(round(e.time_seconds, 1), e.pitch_midi) for e in notes}
        ref = env["annotations"].bass_notes
        matched = sum(
            1
            for onset, _, midi in ref
            if any(abs(t - onset) <= 0.12 and p == midi for t, p in detected)
        )
        assert matched / len(ref) >= 0.75

        drum_events = (
            await session.scalars(
                select(MusicalEventRow).where(MusicalEventRow.track_id == tracks["drums"].id)
            )
        ).all()
        classes = {e.drum_class for e in drum_events if e.type == "drum_hit"}
        assert {"kick", "snare"} <= classes
        assert any(e.type == "tempo" for e in drum_events)

        # Exportaciones MIDI y MusicXML por pista y combinadas, con checksum
        exports = (await session.scalars(select(Export))).all()
        names = {e.uri.rsplit("/", 1)[-1] for e in exports}
        assert names == {
            "electric_bass.mid",
            "drums.mid",
            "all.mid",
            "electric_bass.musicxml",
            "drums.musicxml",
            "all.musicxml",
        }
        for e in exports:
            data = await env["storage"].get_bytes(e.uri)
            assert e.checksum and len(e.checksum) == 64
            if e.format == "midi":
                mid = mido.MidiFile(file=io.BytesIO(data))
                assert mid.length > 5.0
            else:
                from lxml import etree

                doc = etree.fromstring(data)
                assert etree.QName(doc).localname == "score-partwise"
                assert doc.findall(".//{*}part")  # tiene al menos una parte con compases

        # Los eventos conservan una clave estable entre versiones (para ediciones, F2.9)
        assert all(r.key and r.key.startswith("evt_") for r in bass_events)

        # El bajo obtiene tablatura por el optimizador de digitación (F3.7)
        tabbed = [e for e in notes if e.tablature is not None]
        assert len(tabbed) >= len(notes) * 0.8
        for e in tabbed:
            assert 1 <= e.tablature["string"] <= 4  # bajo de 4 cuerdas
            assert e.tablature["fret"] >= 0
        bass_track = tracks["electric_bass"]
        bass_version = (
            await session.scalars(
                select(ScoreVersion).where(ScoreVersion.track_id == bass_track.id)
            )
        ).first()
        assert "tablature_metrics" in bass_version.parameters
        assert bass_version.parameters["tablature_metrics"]["realizable_ratio"] >= 0.8


async def test_rerun_reuses_artifacts_and_creates_new_version(pipeline_env):
    """Regeneración: un segundo trabajo con los mismos parámetros reutiliza preproceso,
    separación y análisis (idempotencia) y sustituye cada pista por su revisión 2."""
    env = pipeline_env
    first = await _run_all(env)
    assert first.state == JobState.COMPLETED

    async with env["sessionmaker"]() as session:
        job2 = ProcessingJob(
            project_id=env["ids"]["project"],
            state=JobState.QUEUED,
            stage=STAGES[0],
            params=first.params,
        )
        session.add(job2)
        await session.commit()
        env["ids"]["job"] = job2.id
        stems_before = len(
            (await session.scalars(select(AudioAsset).where(AudioAsset.kind == "stem"))).all()
        )

    second = await _run_all(env)
    assert second.state == JobState.COMPLETED
    assert second.stage_results["separate"] == first.stage_results["separate"]
    async with env["sessionmaker"]() as session:
        stems_after = len(
            (await session.scalars(select(AudioAsset).where(AudioAsset.kind == "stem"))).all()
        )
        assert stems_after == stems_before  # no se volvió a separar
        # volver a transcribir sustituye las pistas; la versión anterior se puede recuperar
        all_versions = (await session.scalars(select(ScoreVersion))).all()
        assert sorted(v.revision for v in all_versions) == [1, 1, 2, 2]
        assert len((await session.scalars(select(Track))).all()) == 2


async def test_regeneration_of_interval_says_it_is_not_available(pipeline_env):
    """MuScriptor transcribe la pista entera: pedir un intervalo falla con el motivo y no toca
    las versiones que ya había."""
    env = pipeline_env
    first = await _run_all(env)
    assert first.state == JobState.COMPLETED
    async with env["sessionmaker"]() as session:
        bass_track = (
            await session.scalars(select(Track).where(Track.instrument == "electric_bass"))
        ).first()
        base_version = (
            await session.scalars(
                select(ScoreVersion).where(ScoreVersion.track_id == bass_track.id)
            )
        ).first()
        stems_before = len(
            (await session.scalars(select(AudioAsset).where(AudioAsset.kind == "stem"))).all()
        )
        # trabajo de regeneración: solo bajo, un intervalo, sobre la versión base
        regen_job = ProcessingJob(
            project_id=env["ids"]["project"],
            state=JobState.QUEUED,
            stage=STAGES[0],
            params={
                **first.params,
                "instruments": [{"type": "bass"}],
                "segment": [2.0, 6.0],
                "regenerate": {
                    "base_version_id": str(base_version.id),
                    "start_seconds": 2.0,
                    "end_seconds": 6.0,
                },
            },
        )
        session.add(regen_job)
        await session.commit()
        env["ids"]["job"] = regen_job.id

    regen = await _run_all(env)
    assert regen.state == JobState.FAILED
    assert "Partial regeneration is not yet available" in str(regen.error)
    async with env["sessionmaker"]() as session:
        assert (
            len((await session.scalars(select(AudioAsset).where(AudioAsset.kind == "stem"))).all())
            == stems_before
        )
        versions = (
            await session.scalars(
                select(ScoreVersion).where(ScoreVersion.track_id == bass_track.id)
            )
        ).all()
        assert [v.id for v in versions] == [base_version.id]


async def test_edited_version_is_exported(pipeline_env):
    """Canalización → edición humana (revisión nueva) → MusicXML válido con la nota cambiada."""
    from lxml import etree
    from mtt_orchestrator.stages.publish import build_musicxml_export, load_version_events

    env = pipeline_env
    first = await _run_all(env)
    assert first.state == JobState.COMPLETED

    async with env["sessionmaker"]() as session:
        bass = (
            await session.scalars(select(Track).where(Track.instrument == "electric_bass"))
        ).first()
        rev1 = (
            await session.scalars(select(ScoreVersion).where(ScoreVersion.track_id == bass.id))
        ).first()
        # Edición humana inmutable: crea una revisión hija y conserva la base.
        events = await load_version_events(session, rev1.id)
        rev2 = ScoreVersion(
            track_id=bass.id,
            parent_id=rev1.id,
            revision=2,
            created_by="human",
            parameters={"edit": {"base_version_id": str(rev1.id)}},
        )
        session.add(rev2)
        await session.flush()
        edited = 0
        for e in events:
            new_pitch = e.pitch_midi
            if e.type.value == "note" and edited == 0:
                new_pitch = (e.pitch_midi or 40) + 2  # sube un tono la primera nota
                edited = 1
            session.add(
                MusicalEventRow(
                    score_version_id=rev2.id,
                    track_id=bass.id,
                    key=e.id,
                    type=e.type.value,
                    time_seconds=e.time_seconds,
                    duration_seconds=e.duration_seconds,
                    measure=e.measure,
                    beat=e.beat,
                    pitch_midi=new_pitch,
                    velocity=e.velocity,
                    drum_class=e.drum_class.value if e.drum_class else None,
                    bpm=e.bpm,
                    numerator=e.numerator,
                    denominator=e.denominator,
                    notation=e.notation.model_dump(exclude_none=True) if e.notation else None,
                )
            )
        await session.commit()
        rev2_id = rev2.id

    async with env["sessionmaker"]() as session:
        assert edited == 1
        original = await build_musicxml_export(session, [rev1.id], title="Cadena")
        # Exportar MusicXML de la versión final y validar
        xml = await build_musicxml_export(session, [rev2_id], title="Cadena")
        doc = etree.fromstring(xml.encode("utf-8"))
        assert etree.QName(doc).localname == "score-partwise"
        assert doc.findall(".//{*}measure")
        assert xml != original
