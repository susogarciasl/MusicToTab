from mtt_core.config import Settings
from mtt_core.db import Base
from mtt_core.models import (
    Export,
    MusicalEventRow,
    ProcessingJob,
    Project,
    ScoreVersion,
    Track,
    User,
)
from mtt_core.storage import LocalStorage
from mtt_orchestrator.pipeline import StageContext
from mtt_orchestrator.stages.postprocess import _get_or_create_track
from mtt_orchestrator.stages.publish import run as publish
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


class _Log:
    def info(self, *_args, **_kwargs):
        return None

    def warning(self, *_args, **_kwargs):
        return None


async def test_publish_replaces_only_matching_detected_instrument(tmp_path):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    storage = LocalStorage(tmp_path / "storage")

    async with sessions() as session:
        user = User(email="test@example.com", password_hash="x")
        session.add(user)
        await session.flush()
        project = Project(owner_id=user.id, title="Replacement test")
        session.add(project)
        await session.flush()
        job = ProcessingJob(
            project_id=project.id,
            kind="transcription",
            params={"transcription_engine": "muscriptor"},
        )
        piano = Track(
            project_id=project.id,
            source_instrument="acoustic_piano",
            instrument="oboe",
            display_name="Woodwind lead",
            source_type="transcription:muscriptor",
        )
        guitar = Track(
            project_id=project.id,
            source_instrument="guitar",
            instrument="guitar",
            source_type="transcription:muscriptor",
        )
        session.add_all([job, piano, guitar])
        await session.flush()

        oldest_piano = ScoreVersion(track_id=piano.id, revision=1)
        old_piano = ScoreVersion(track_id=piano.id, revision=2)
        guitar_version = ScoreVersion(track_id=guitar.id, revision=1)
        session.add_all([oldest_piano, old_piano, guitar_version])
        await session.flush()
        session.add_all(
            [
                MusicalEventRow(
                    score_version_id=old_piano.id,
                    track_id=piano.id,
                    key="old-piano",
                    type="note",
                    time_seconds=0,
                    duration_seconds=1,
                    pitch_midi=60,
                    velocity=80,
                ),
                MusicalEventRow(
                    score_version_id=guitar_version.id,
                    track_id=guitar.id,
                    key="guitar",
                    type="note",
                    time_seconds=0,
                    duration_seconds=1,
                    pitch_midi=52,
                    velocity=75,
                ),
            ]
        )
        old_key = f"projects/{project.id}/jobs/old/exports/piano.mid"
        oldest_key = f"projects/{project.id}/jobs/oldest/exports/piano.mid"
        old_combined_key = f"projects/{project.id}/jobs/old/exports/all.mid"
        session.add_all(
            [
                Export(
                    project_id=project.id,
                    score_version_id=oldest_piano.id,
                    format="midi",
                    uri=oldest_key,
                ),
                Export(
                    project_id=project.id,
                    score_version_id=old_piano.id,
                    format="midi",
                    uri=old_key,
                ),
                Export(
                    project_id=project.id,
                    score_version_id=None,
                    format="midi",
                    uri=old_combined_key,
                ),
            ]
        )
        await session.flush()

        ctx = StageContext(
            session=session,
            storage=storage,
            settings=Settings(environment="test", storage_backend="local", _env_file=None),
            job=job,
            project=project,
            workdir=tmp_path,
            log=_Log(),
        )
        matched = await _get_or_create_track(ctx, "electric_piano", None, "muscriptor-medium")
        assert matched.id == piano.id
        assert matched.instrument == "oboe"
        assert matched.source_instrument == "electric_piano"
        current = ScoreVersion(
            track_id=piano.id,
            parent_id=old_piano.id,
            revision=3,
            parameters={"tempo_bpm": 120, "numerator": 4, "denominator": 4},
            job_id=job.id,
        )
        session.add(current)
        await session.flush()
        session.add(
            MusicalEventRow(
                score_version_id=current.id,
                track_id=piano.id,
                key="new-piano",
                type="note",
                time_seconds=0,
                duration_seconds=1,
                pitch_midi=64,
                velocity=90,
            )
        )
        await session.flush()
        await storage.put_bytes(oldest_key, b"oldest")
        await storage.put_bytes(old_key, b"old")
        await storage.put_bytes(old_combined_key, b"old-all")
        ctx.results = {
            "postprocess": {
                "tempo_bpm": 120,
                "numerator": 4,
                "denominator": 4,
                "versions": {
                    "electric_piano": {
                        "track_id": str(piano.id),
                        "score_version_id": str(current.id),
                        "revision": 3,
                        "n_events": 1,
                    }
                },
            }
        }

        result = await publish(ctx)
        await session.commit()

        assert "electric_piano" in result["exports"]
        assert "all" in result["exports"]
        # La anterior se queda para poder volver a ella; las de antes, no.
        assert await session.get(ScoreVersion, oldest_piano.id) is None
        assert await session.get(ScoreVersion, old_piano.id) is not None
        assert await session.get(ScoreVersion, current.id) is not None
        assert await session.get(ScoreVersion, guitar_version.id) is not None
        assert current.parent_id == old_piano.id
        assert await storage.head(old_key) is not None
        assert await storage.head(oldest_key) is None
        assert await storage.head(old_combined_key) is None
        version_count = await session.scalar(
            select(func.count()).select_from(ScoreVersion).where(ScoreVersion.track_id == piano.id)
        )
        assert version_count == 2

    await engine.dispose()
