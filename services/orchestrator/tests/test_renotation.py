"""Cambiar el compás desde las notas guardadas da lo mismo que transcribir con ese compás."""

import json
import uuid

import pytest
from mtt_core.config import Settings
from mtt_core.db import Base, create_engine, create_sessionmaker
from mtt_core.jobs import JobState
from mtt_core.models import (
    MusicalEventRow,
    ProcessingJob,
    Project,
    ScoreVersion,
    StageArtifact,
    Track,
    User,
)
from mtt_core.storage import LocalStorage
from mtt_orchestrator.pipeline import run_stage
from mtt_orchestrator.stages import postprocess, publish  # noqa: F401 — registran las etapas
from sqlalchemy import delete, select

BEAT = 0.5
BARS = 16


class Chain:
    """Cola que solo apunta la etapa siguiente."""

    def __init__(self):
        self.stages: list[str] = []

    async def enqueue_stage(self, _job_id, stage, *_args, **_kwargs):
        self.stages.append(stage)


def _note(onset: float, length: float, pitch: int) -> dict:
    return {"onset": onset, "offset": onset + length, "pitch_midi": pitch, "velocity": 80}


def _raw(instrument: str) -> dict:
    """Doce negras por vuelta: caben justas en 4/4, 3/4 y 6/8."""
    notes, hits = [], []
    for beat in range(BARS * 3):
        t = round(beat * BEAT, 4)
        if instrument == "drums":
            kind = "kick" if beat % 3 == 0 else "snare"
            hits.append({"onset": t, "drum_class": kind, "velocity": 90, "confidence": 0.9})
        elif instrument == "electric_bass":
            if beat % 3 == 0:
                notes.append(_note(t, 3 * BEAT, 36 + (beat // 3) % 4))
        else:
            if beat % 3 == 0:
                notes.append(_note(t, 3 * BEAT, 48))
            notes += [_note(t, BEAT, 64), _note(t + BEAT / 2, BEAT / 2, 67)]
            # Demasiado corta: la limpieza la quita de la partitura, pero sigue en las crudas.
            notes.append(_note(t + 0.1, 0.02, 90))
    return {
        "model_name": "muscriptor-medium",
        "model_version": "1",
        "instrument": instrument,
        "notes": notes,
        "hits": hits,
        "parameters": {},
    }


@pytest.fixture
async def env(tmp_path):
    settings = Settings(
        environment="test",
        database_url="sqlite+aiosqlite:///:memory:",
        storage_backend="local",
        work_dir=str(tmp_path / "work"),
        _env_file=None,
    )
    engine = create_engine(settings.database_url)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = create_sessionmaker(engine)
    async with sessions() as session:
        user = User(email="u@example.com", password_hash="x")
        session.add(user)
        await session.flush()
        project = Project(owner_id=user.id, title="Waltz")
        session.add(project)
        await session.commit()
        project_id = project.id
    yield {
        "settings": settings,
        "sessions": sessions,
        "storage": LocalStorage(tmp_path / "storage"),
        "project": project_id,
    }
    await engine.dispose()


async def _run(env, job_id: uuid.UUID, first: str = "postprocess") -> list[str]:
    chain = Chain()
    stages = [first]
    while stages:
        await run_stage(
            str(job_id),
            stages.pop(0),
            sessionmaker=env["sessions"],
            storage=env["storage"],
            settings=env["settings"],
            enqueuer=chain,
        )
        stages, chain.stages = chain.stages, []
    async with env["sessions"]() as session:
        job = await session.get(ProcessingJob, job_id)
        assert job.state == JobState.COMPLETED, job.error
        return list(job.stage_results)


async def _transcribe(env, meter: str, instruments=("acoustic_piano", "electric_bass", "drums")):
    """Trabajo de transcripción con las etapas de los modelos ya hechas."""
    job_id = uuid.uuid4()
    base = f"projects/{env['project']}/jobs/{job_id}"
    beats = [round(i * BEAT, 4) for i in range(BARS * 3 + 1)]
    analysis = {
        "rhythm": {
            "beats": beats,
            "downbeats": beats[::4],
            "tempo_bpm": 120.0,
            "numerator": 4,
            "denominator": 4,
            "model_name": "beat_this",
        },
        "key": {"tonic": "C", "mode": "major"},
    }
    await env["storage"].put_bytes(f"{base}/analysis.json", json.dumps(analysis).encode())
    outputs = {}
    for name in instruments:
        key = f"{base}/raw_muscriptor_{name}.json"
        await env["storage"].put_bytes(key, json.dumps(_raw(name)).encode())
        outputs[name] = {"raw_key": key}
    async with env["sessions"]() as session:
        session.add(
            ProcessingJob(
                id=job_id,
                project_id=env["project"],
                kind="transcription",
                state=JobState.QUEUED,
                stage="postprocess",
                params={
                    "transcription_engine": "muscriptor",
                    "generation_id": str(job_id),
                    "notation": {"quantization": "adaptive", "meter": meter},
                },
                stage_results={
                    "preprocess": {},
                    "separate": {},
                    "analyze": {"analysis_key": f"{base}/analysis.json"},
                    "transcribe": {"instruments": outputs},
                },
            )
        )
        await session.commit()
    await _run(env, job_id)
    return job_id


async def _change_meter(env, meter: str) -> list[str]:
    async with env["sessions"]() as session:
        job = ProcessingJob(
            project_id=env["project"],
            kind="renotation",
            state=JobState.QUEUED,
            stage="postprocess",
            params={"notation": {"meter": meter}},
        )
        session.add(job)
        await session.commit()
        job_id = job.id
    return await _run(env, job_id)


async def _scores(env) -> dict[str, tuple[dict, list[tuple]]]:
    """Parámetros y eventos de la versión vigente de cada pista."""
    out = {}
    async with env["sessions"]() as session:
        for track in await session.scalars(select(Track)):
            versions = (
                await session.scalars(
                    select(ScoreVersion)
                    .where(ScoreVersion.track_id == track.id)
                    .order_by(ScoreVersion.revision.desc())
                )
            ).all()
            assert len(versions) <= 2
            version = versions[0]
            rows = await session.scalars(
                select(MusicalEventRow).where(MusicalEventRow.score_version_id == version.id)
            )
            events = sorted(
                (
                    r.type,
                    r.time_seconds,
                    r.duration_seconds,
                    r.measure,
                    r.beat,
                    r.pitch_midi or 0,
                    r.drum_class or "",
                    json.dumps(r.notation, sort_keys=True),
                    json.dumps(r.tablature, sort_keys=True),
                )
                for r in rows
            )
            out[track.source_instrument] = (version.parameters, events)
    return out


def _meter(params: dict) -> str:
    return f"{params['numerator']}/{params['denominator']}"


@pytest.mark.parametrize("meter", ["3/4", "6/8"])
async def test_same_score_as_transcribing_with_that_meter(env, meter: str):
    await _transcribe(env, meter)
    expected = await _scores(env)
    await _transcribe(env, "4/4")
    before = await _scores(env)
    assert {_meter(p) for p, _ in before.values()} == {"4/4"}

    assert await _change_meter(env, meter) == ["postprocess", "publish"]
    changed = await _scores(env)
    assert set(changed) == {"acoustic_piano", "electric_bass", "drums"}
    for name, (params, events) in changed.items():
        assert _meter(params) == meter
        assert params["notation"] == {"quantization": "adaptive", "meter": meter}
        assert events == expected[name][1], name

    # Y se puede deshacer: vuelve a salir la de antes.
    await _change_meter(env, "4/4")
    for name, (_, events) in (await _scores(env)).items():
        assert events == before[name][1], name


async def test_transcriptions_from_before_storing_their_sources(env):
    await _transcribe(env, "3/4")
    expected = await _scores(env)
    job_id = await _transcribe(env, "4/4")

    async def forget(*, job_too: bool):
        async with env["sessions"]() as session:
            for version in await session.scalars(select(ScoreVersion)):
                version.parameters = {
                    k: v for k, v in version.parameters.items() if k != "sources"
                }
                if job_too:
                    version.job_id = None
            if job_too:
                await session.execute(delete(StageArtifact))
                await session.execute(delete(ProcessingJob).where(ProcessingJob.id == job_id))
            await session.commit()

    await forget(job_too=False)
    await _change_meter(env, "3/4")
    for name, (_, events) in (await _scores(env)).items():
        assert events == expected[name][1], name

    # Con el trabajo borrado del historial quedan el análisis y las notas de la versión.
    await _transcribe(env, "4/4")
    async with env["sessions"]() as session:
        job_id = await session.scalar(select(ScoreVersion.job_id).limit(1))
    await forget(job_too=True)
    await _change_meter(env, "3/4")
    for name, (params, events) in (await _scores(env)).items():
        assert _meter(params) == "3/4"
        assert [e[1:6] for e in events] == [e[1:6] for e in expected[name][1]], name


async def test_keeps_what_was_edited_by_hand(env):
    await _transcribe(env, "4/4", instruments=("acoustic_piano",))
    async with env["sessions"]() as session:
        version = await session.scalar(select(ScoreVersion))
        version.parameters = {**version.parameters, "edit": {"base_revision": 1}}
        row = await session.scalar(
            select(MusicalEventRow).where(MusicalEventRow.pitch_midi == 64).limit(1)
        )
        row.pitch_midi = 61
        await session.commit()
    for meter in ("3/4", "6/8"):
        await _change_meter(env, meter)
        params, events = (await _scores(env))["acoustic_piano"]
        assert _meter(params) == meter and "edit" in params
        assert sum(1 for e in events if e[5] == 61) == 1


async def test_leaves_deleted_and_arranged_tracks_alone(env):
    await _transcribe(env, "4/4")
    async with env["sessions"]() as session:
        bass = await session.scalar(select(Track).where(Track.instrument == "electric_bass"))
        await session.execute(delete(MusicalEventRow).where(MusicalEventRow.track_id == bass.id))
        await session.execute(delete(ScoreVersion).where(ScoreVersion.track_id == bass.id))
        await session.delete(bass)
        piano = await session.scalar(select(Track).where(Track.instrument == "acoustic_piano"))
        piano.instrument = "oboe"
        arranged = Track(
            project_id=env["project"],
            instrument="piano",
            source_instrument="piano",
            source_type="arrangement",
        )
        session.add(arranged)
        await session.flush()
        version = ScoreVersion(track_id=arranged.id, revision=1, parameters={"numerator": 4})
        session.add(version)
        await session.commit()
        kept = version.id
    await _change_meter(env, "3/4")
    assert set(await _scores(env)) == {"acoustic_piano", "drums", "piano"}
    async with env["sessions"]() as session:
        assert await session.get(ScoreVersion, kept) is not None
        piano = await session.scalar(select(Track).where(Track.source_instrument.like("acoustic%")))
        assert piano.instrument == "oboe"


async def test_tracks_from_separate_transcriptions_end_in_the_same_meter(env):
    await _transcribe(env, "4/4", instruments=("electric_bass", "drums"))
    await _transcribe(env, "auto", instruments=("acoustic_piano",))
    await _change_meter(env, "3/4")
    scores = await _scores(env)
    assert len(scores) == 3
    assert {_meter(p) for p, _ in scores.values()} == {"3/4"}
