"""«Ahora quiero…»: qué pasos faltan, en qué orden se hacen y qué pasa cuando algo cambia."""

import random
import uuid
from datetime import UTC, datetime

import pytest
from api.plans import PIANO_MODEL, Step, _seconds, dispatch_plans
from httpx import AsyncClient
from mtt_core.models import AudioAsset, ProcessingJob, Project, ScoreVersion, Track
from mtt_orchestrator.muscriptor_client import PIANO_TRANSCRIPTION_MODEL
from sqlalchemy import select
from test_arrangements import _add_vocals, song  # noqa: F401 — `song` es un fixture
from test_projects_and_jobs import _create_project, _enable_elastic_muscriptor, _upload_ready_asset

STEMS = ("vocals", "piano", "bass", "drums", "guitar", "other")


@pytest.fixture
async def env(client: AsyncClient, auth_headers, storage, fake_pool, test_settings):
    """Proyecto recién subido, con motores disponibles."""
    _enable_elastic_muscriptor(test_settings)
    app = client._transport.app  # type: ignore[attr-defined]
    app.state.arq_pool = fake_pool
    pid = await _create_project(client, auth_headers)
    await _upload_ready_asset(client, auth_headers, pid, storage)
    return Env(client, auth_headers, app, pid)


class Env:
    def __init__(self, client, headers, app, pid):
        self.client, self.headers, self.app, self.pid = client, headers, app, pid
        self.order: list[str] = []

    async def post(self, path: str, expected: int = 200, **body):
        r = await self.client.post(path, headers=self.headers, json=body)
        assert r.status_code == expected, r.text
        return r.json()

    async def plan(self, **body):
        return await self.post(f"/v1/projects/{self.pid}/plan", **body)

    async def want(self, **body):
        jobs = (await self.post(f"/v1/projects/{self.pid}/requests", 202, **body))["jobs"]
        self.order += [job["job_id"] for job in jobs]
        return jobs

    async def jobs(self) -> list[tuple[str, str]]:
        """Los pedidos con `want`, en el orden en que se pidieron."""
        return [(j["kind"], j["state"]) for j in await self.details()]

    async def details(self) -> list[dict]:
        r = await self.client.get(f"/v1/projects/{self.pid}/jobs", headers=self.headers)
        by_id = {j["job_id"]: j for j in r.json()}
        return [by_id[job_id] for job_id in self.order]

    async def dispatch(self):
        await dispatch_plans(self.app)
        return await self.jobs()

    async def finish(self, state: str = "completed", stems: tuple[str, ...] = ()):
        """Lo que haría el worker con el trabajo en marcha."""
        async with self.app.state.sessionmaker() as s:
            jobs = await s.scalars(
                select(ProcessingJob).where(
                    ProcessingJob.project_id == uuid.UUID(self.pid),
                    ProcessingJob.state.not_in(("pending", "completed", "failed", "cancelled")),
                )
            )
            job = jobs.one()
            job.state = state
            original = await s.scalar(
                select(AudioAsset).where(
                    AudioAsset.project_id == job.project_id, AudioAsset.kind == "original"
                )
            )
            for name in stems:
                s.add(
                    AudioAsset(
                        project_id=job.project_id,
                        kind="stem",
                        uri=f"{name}.wav",
                        status="ready",
                        stem_name=name,
                        parent_asset_id=original.id,
                        meta={"transcription_engine": "separation"},
                    )
                )
            await s.commit()

    async def add_notes(self, instrument: str, source: str | None = "mix"):
        async with self.app.state.sessionmaker() as s:
            track = Track(
                project_id=uuid.UUID(self.pid),
                instrument=instrument,
                source_instrument=instrument,
                source_type="transcription:muscriptor",
            )
            s.add(track)
            await s.flush()
            params = {"source_stem": source} if source else {}
            s.add(ScoreVersion(track_id=track.id, revision=1, parameters=params))
            await s.commit()


def _steps(plan) -> list[tuple[str, str]]:
    return [(step["kind"], step["status"]) for step in plan["steps"]]


async def test_piano_from_a_new_song_needs_every_step_in_order(env):
    plan = await env.plan(goal="piano")
    assert _steps(plan) == [
        ("separation", "todo"),
        ("transcription", "todo"),
        ("arrangement", "todo"),
    ]
    assert plan["seconds"] is None and not plan["complete"] and not plan["waits"]
    assert await env.jobs() == []  # mirar el plan no pide nada

    jobs = await env.want(goal="piano")
    assert [(j["plan"]["step"], j["plan"]["total"]) for j in jobs] == [(1, 3), (2, 3), (3, 3)]
    assert all(j["label"] for j in jobs)
    assert await env.dispatch() == [
        ("separation", "waiting_for_compute"),
        ("transcription", "pending"),
        ("arrangement", "pending"),
    ]
    assert (await env.dispatch())[1] == ("transcription", "pending")  # de uno en uno
    await env.finish(stems=STEMS)
    assert (await env.dispatch())[1] == ("transcription", "waiting_for_compute")


async def test_piano_without_vocals_skips_the_separation(env):
    chords = {"right": "chords", "melody": "none"}
    assert _steps(await env.plan(goal="piano", arrangement=chords)) == [
        ("transcription", "todo"),
        ("arrangement", "todo"),
    ]
    assert _steps(await env.plan(goal="piano", use_vocals=False))[0][0] == "transcription"


async def test_requests_share_the_steps_already_asked_for(env):
    await env.want(goal="stems")
    await env.dispatch()
    plan = await env.plan(goal="piano")
    assert _steps(plan)[0] == ("separation", "queued") and plan["waits"]
    jobs = await env.want(goal="piano")
    assert [j["kind"] for j in jobs] == ["transcription", "arrangement"]
    again = await env.want(goal="stems")
    assert again == []
    assert [kind for kind, _ in await env.jobs()].count("separation") == 1


async def test_what_is_done_is_not_repeated_unless_asked(env):
    await env.want(goal="stems")
    await env.dispatch()
    await env.finish(stems=STEMS)
    await env.add_notes("acoustic_piano")
    assert (await env.plan(goal="stems"))["complete"]
    assert (await env.plan(goal="notes"))["complete"]
    assert await env.want(goal="notes") == []
    again = await env.plan(goal="notes", redo=True)
    assert again["steps"][0]["replaces"] == ["Acoustic piano"]
    assert (await env.plan(goal="stems", redo=True))["steps"][0]["replaces"] == ["Audio tracks"]
    # Otra fuente es otro resultado, y avisa de lo que sustituye.
    piano = await env.plan(goal="notes", source="piano")
    assert _steps(piano) == [("transcription", "todo")]
    assert piano["steps"][0]["replaces"] == ["Acoustic piano"]
    vocals = await env.plan(goal="notes", source="vocals")
    assert vocals["steps"][0]["replaces"] == []


async def test_a_track_that_is_missing_is_separated_first(env):
    assert _steps(await env.plan(goal="notes", source="lead_guitar")) == [
        ("separation", "todo"),
        ("guitar_separation", "todo"),
        ("transcription", "todo"),
    ]
    await env.want(goal="notes", source="bass")
    await env.dispatch()
    await env.finish(stems=STEMS)
    await env.dispatch()
    async with env.app.state.sessionmaker() as s:
        job = await s.scalar(select(ProcessingJob).where(ProcessingJob.kind == "transcription"))
        assert job.params["source_stem_name"] == "bass" and job.params["plan"]["goal"] == "notes"


async def test_a_failure_stops_what_depends_on_it_and_resuming_brings_it_back(env):
    await env.want(goal="piano")
    await env.dispatch()
    await env.finish("failed")
    assert [state for _, state in await env.dispatch()] == ["failed", "cancelled", "cancelled"]
    jobs = await env.details()
    assert [j["plan"]["held"] for j in jobs] == [False, True, True]
    await env.post(f"/v1/jobs/{jobs[0]['job_id']}/resume")
    states = [state for _, state in await env.dispatch()]
    assert states[0] not in ("failed", "cancelled") and states[1:] == ["pending", "pending"]


async def test_cancelling_keeps_what_was_finished(env):
    jobs = await env.want(goal="piano")
    await env.dispatch()
    await env.finish(stems=STEMS)
    await env.dispatch()
    await env.post(f"/v1/jobs/{jobs[1]['job_id']}/cancel")
    async with env.app.state.sessionmaker() as s:
        job = await s.get(ProcessingJob, uuid.UUID(jobs[1]["job_id"]))
        job.state = "cancelled"
        await s.commit()
    assert [state for _, state in await env.dispatch()] == ["completed", "cancelled", "cancelled"]
    # Un paso que no ha empezado se quita sin más.
    waiting = await env.want(goal="notes", source="bass")
    await env.post(f"/v1/jobs/{waiting[0]['job_id']}/cancel")
    assert (await env.jobs())[-1] == ("transcription", "cancelled")


async def test_an_engine_that_is_not_ready_is_waited_for(env, test_settings):
    test_settings.compute_control_backend = "none"
    test_settings.muscriptor_enabled = False
    (job,) = await env.want(goal="notes")
    assert await env.dispatch() == [("transcription", "pending")]
    async with env.app.state.sessionmaker() as s:
        row = await s.get(ProcessingJob, uuid.UUID(job["job_id"]))
        plan = {**row.params["plan"], "waiting_since": "2020-01-01T00:00:00+00:00"}
        row.params = {**row.params, "plan": plan}
        await s.commit()
    assert await env.dispatch() == [("transcription", "failed")]


async def test_invalid_requests(env):
    await env.post(f"/v1/projects/{env.pid}/plan", 409, goal="meter", meter="3/4")
    await env.post(
        f"/v1/projects/{env.pid}/plan", 422, goal="notes", backend="high_resolution_piano"
    )
    await env.post(f"/v1/projects/{env.pid}/plan", 404, goal="piano", track_id=str(uuid.uuid4()))


# --- versiones para piano sobre una canción ya transcrita ----------------------------------------


@pytest.fixture
async def played(client, auth_headers, storage, fake_pool, song):  # noqa: F811
    app = client._transport.app  # type: ignore[attr-defined]
    app.state.arq_pool = fake_pool
    pid = song["project"]
    await _add_vocals(client, storage, pid)
    async with app.state.sessionmaker() as s:
        s.add(
            AudioAsset(
                project_id=uuid.UUID(pid),
                kind="original",
                uri="song.wav",
                status="ready",
                mime="audio/wav",
                duration_seconds=48.0,
            )
        )
        await s.commit()
    return Env(client, auth_headers, app, pid)


async def _tracks(env) -> list[dict]:
    r = await env.client.get(f"/v1/projects/{env.pid}/tracks", headers=env.headers)
    return r.json()


async def _piano(env) -> dict:
    (track,) = [t for t in await _tracks(env) if t["source_type"] == "arrangement"]
    return track


CHORDS = {"right": "chords", "melody": "none", "level": "easy"}


async def test_piano_version_is_written_and_changed_in_place(env, played):
    env = played
    assert _steps(await env.plan(goal="piano", arrangement=CHORDS)) == [
        ("transcription", "done"),
        ("arrangement", "todo"),
    ]
    assert (await env.plan(goal="piano", arrangement=CHORDS))["seconds"] == 5
    await env.want(goal="piano", arrangement=CHORDS)
    assert (await env.dispatch())[-1] == ("arrangement", "completed")
    first = await _piano(env)
    assert not first["outdated"] and "grid" not in first["versions"][0]["parameters"]

    changes = [{**CHORDS, "level": level} for level in ("medium", "hard")]
    for options in changes:
        await env.want(goal="piano", arrangement=options, track_id=first["id"])
        await env.dispatch()
    changed = await _piano(env)
    assert changed["id"] == first["id"]
    assert [v["parameters"]["arrangement"]["level"] for v in changed["versions"]] == [
        "medium",
        "hard",
    ]
    assert changed["display_name"] != first["display_name"]  # el nombre automático la sigue

    await env.post(f"/v1/score-versions/{changed['versions'][0]['id']}/restore")
    assert (await _piano(env))["versions"][-1]["parameters"]["arrangement"]["level"] == "medium"


async def test_piano_version_is_outdated_when_the_notes_change(env, played):
    env = played
    await env.want(goal="piano", arrangement=CHORDS)
    await env.dispatch()
    async with env.app.state.sessionmaker() as s:
        # SQLite solo guarda segundos: se separa lo de antes de lo de ahora.
        for written in await s.scalars(select(ScoreVersion)):
            written.created_at = datetime(2020, 1, 1, tzinfo=UTC)
        await s.commit()
        track = await s.scalar(select(Track).where(Track.instrument == "acoustic_piano"))
        version = await s.scalar(select(ScoreVersion).where(ScoreVersion.track_id == track.id))
        assert version is not None
    await env.post(f"/v1/score-versions/{version.id}/restore")
    assert (await _piano(env))["outdated"]
    track_id = (await _piano(env))["id"]
    await env.want(goal="piano", arrangement=CHORDS, track_id=track_id)
    await env.dispatch()
    assert not (await _piano(env))["outdated"]


async def test_arrangement_that_cannot_be_written_fails_with_its_reason(env, played):
    env = played
    async with env.app.state.sessionmaker() as s:
        project = await s.get(Project, uuid.UUID(env.pid))
        assert project is not None
        for version in await s.scalars(select(ScoreVersion)):
            version.job_id = None
            version.parameters = {}
        await s.commit()
    await env.want(goal="piano", arrangement=CHORDS)
    await env.dispatch()
    (job,) = await env.details()
    assert job["state"] == "failed" and job["error"]


async def test_timeline_says_when_each_printed_bar_sounds(env, played):
    env = played
    await env.want(goal="piano", arrangement=CHORDS)
    await env.dispatch()
    version = (await _piano(env))["versions"][-1]["id"]
    timeline = (
        await env.client.get(f"/v1/score-versions/{version}/timeline", headers=env.headers)
    ).json()
    xml = (
        await env.client.get(f"/v1/score-versions/{version}/musicxml", headers=env.headers)
    ).text
    assert len(timeline["bars"]) == xml.count("<measure ")
    for index, bar in enumerate(timeline["bars"]):
        assert bar["points"][0] == [0, pytest.approx(index * 3.0, abs=0.02)]
        assert bar["points"][-1] == [4, pytest.approx((index + 1) * 3.0, abs=0.02)]


def test_estimate_counts_the_start_of_the_engine():
    step = Step(kind="separation", request={}, done=False)
    pace = {("separation", ""): 1.0}
    assert _seconds(step, pace, 30.0) == 90
    assert _seconds(step, pace, 240.0) == 300


async def test_a_piano_version_left_halfway_by_a_restart_is_written_again(env, played):
    env = played
    (job,) = await env.want(goal="piano", arrangement=CHORDS)
    async with env.app.state.sessionmaker() as s:
        row = await s.get(ProcessingJob, uuid.UUID(job["job_id"]))
        row.state = "running"
        row.updated_at = datetime(2020, 1, 1, tzinfo=UTC)
        await s.commit()
    await env.dispatch()
    assert await env.dispatch() == [("arrangement", "completed")]


async def test_a_different_model_or_meter_is_a_different_result(env):
    await env.want(goal="stems")
    await env.dispatch()
    await env.finish(stems=STEMS)
    special = {"source": "piano", "backend": "high_resolution_piano"}
    await env.want(goal="notes", source="piano")
    assert _steps(await env.plan(goal="notes", source="piano")) == [("transcription", "queued")]
    # Lo que está en camino no es lo que se pide: se hace después, no en su lugar.
    assert _steps(await env.plan(goal="notes", **special)) == [("transcription", "todo")]
    assert _steps(await env.plan(goal="notes", source="piano", meter="3/4")) == [
        ("transcription", "todo")
    ]
    (job,) = await env.want(goal="notes", **special)
    assert job["plan"]["total"] == 1
    # Y para una versión de piano se espera a las últimas notas.
    await env.want(goal="piano", arrangement=CHORDS)
    async with env.app.state.sessionmaker() as s:
        last = await s.get(ProcessingJob, uuid.UUID(env.order[-1]))
        assert job["job_id"] in last.params["plan"]["needs"]


async def test_notes_already_made_with_another_model_are_not_the_same(env):
    await env.want(goal="stems")
    await env.dispatch()
    await env.finish(stems=STEMS)
    await env.add_notes("acoustic_piano", "piano")
    assert PIANO_MODEL == PIANO_TRANSCRIPTION_MODEL
    assert (await env.plan(goal="notes", source="piano"))["complete"]
    special = await env.plan(goal="notes", source="piano", backend="high_resolution_piano")
    assert _steps(special) == [("transcription", "todo")]
    assert special["steps"][0]["replaces"] == ["Acoustic piano"]
    assert _steps(await env.plan(goal="notes", source="piano", meter="3/4")) == [
        ("transcription", "todo")
    ]


@pytest.mark.parametrize("seed", range(8))
async def test_any_sequence_of_requests_ends_and_goes_one_by_one(env, seed):
    """Pedir, cancelar, fallar, reanudar y borrar en cualquier orden: nada se queda atascado."""
    rng = random.Random(seed)
    goals = [
        {"goal": "stems"},
        {"goal": "stems", "redo": True},
        {"goal": "stems", "split_guitars": True},
        {"goal": "notes"},
        {"goal": "notes", "redo": True},
        {"goal": "notes", "source": "bass"},
        {"goal": "notes", "source": "lead_guitar", "meter": "3/4"},
        {"goal": "notes", "source": "piano", "backend": "high_resolution_piano"},
        {"goal": "piano", "arrangement": CHORDS},
        {"goal": "piano"},
        {"goal": "meter", "meter": "3/4"},
    ]
    active = ("queued", "running", "waiting_for_compute")

    async def everything():
        r = await env.client.get(f"/v1/projects/{env.pid}/jobs", headers=env.headers)
        return r.json()

    async def finish_one(state):
        jobs = [j for j in await everything() if j["state"] in active]
        assert len(jobs) <= 1, jobs
        if not jobs:
            return
        made = {"separation": STEMS, "guitar_separation": ("lead_guitar", "rhythm_guitar")}
        ok = state == "completed"
        await env.finish(state, stems=made.get(jobs[0]["kind"], ()) if ok else ())
        if ok and jobs[0]["kind"] == "transcription":
            await env.add_notes("acoustic_piano")

    async def call(method, path):
        r = await env.client.request(method, path, headers=env.headers)
        assert r.status_code < 500, r.text

    for _ in range(8):
        move = rng.random()
        if move < 0.35:
            r = await env.client.post(
                f"/v1/projects/{env.pid}/requests", headers=env.headers, json=rng.choice(goals)
            )
            assert r.status_code in (202, 409), r.text
        elif move < 0.65:
            await finish_one("completed")
        elif move < 0.72:
            await finish_one("failed")
        elif (jobs := await everything()) and move < 0.92:
            job = rng.choice(jobs)
            action = "resume" if job["state"] in ("failed", "cancelled") else "cancel"
            if job["state"] in active:
                continue  # cancelar lo que está en marcha lo decide el worker
            await call("POST", f"/v1/jobs/{job['job_id']}/{action}")
        elif jobs:
            job = rng.choice(jobs)
            if job["state"] in ("failed", "cancelled", "completed"):
                await call("DELETE", f"/v1/jobs/{job['job_id']}")
        await dispatch_plans(env.app)
        assert len([j for j in await everything() if j["state"] in active]) <= 1
    for _ in range(120):
        if not any(j["state"] in (*active, "pending") for j in await everything()):
            break
        await finish_one("completed")
        await dispatch_plans(env.app)
    left = [j for j in await everything() if j["state"] in (*active, "pending")]
    assert left == []


async def test_asking_twice_for_the_same_does_it_once(env):
    await env.want(goal="piano", arrangement=CHORDS)
    assert await env.want(goal="piano", arrangement=CHORDS) == []
    other = await env.want(goal="piano", arrangement={**CHORDS, "level": "hard"})
    assert [j["kind"] for j in other] == ["arrangement"]
    assert [j["kind"] for j in await env.want(goal="meter", meter="3/4")] == ["renotation"]
    assert await env.want(goal="meter", meter="3/4") == []
    assert [j["kind"] for j in await env.want(goal="meter", meter="4/4")] == ["renotation"]
    # Con otro compás de por medio, la misma versión sale distinta: se hace también.
    assert [j["kind"] for j in await env.want(goal="piano", arrangement=CHORDS)] == ["arrangement"]


async def test_resuming_with_something_else_running_waits_its_turn(env):
    (first,) = await env.want(goal="notes")
    await env.dispatch()
    await env.finish("failed")
    await env.want(goal="stems")
    await env.dispatch()
    resumed = await env.post(f"/v1/jobs/{first['job_id']}/resume")
    assert resumed["state"] == "pending" and not resumed["cancel_requested"]
    assert await env.dispatch() == [
        ("transcription", "pending"),
        ("separation", "waiting_for_compute"),
    ]
    await env.finish(stems=STEMS)
    assert (await env.dispatch())[0] == ("transcription", "waiting_for_compute")
    async with env.app.state.sessionmaker() as s:
        job = await s.get(ProcessingJob, uuid.UUID(first["job_id"]))
        # Otro número de intento: con el mismo, la cola lo tomaría por repetido.
        assert job.params["dispatch_generation"] == 1


async def test_a_step_only_waits_for_the_ones_before_it(env):
    (notes,) = await env.want(goal="notes")
    await env.dispatch()
    await env.want(goal="piano")  # separar, las notas ya pedidas y escribir la versión
    await env.finish("cancelled")
    # Separar va antes que las notas: que se cancelen no la para.
    assert await env.dispatch() == [
        ("transcription", "cancelled"),
        ("separation", "waiting_for_compute"),
        ("arrangement", "cancelled"),
    ]


async def test_what_another_request_did_meanwhile_is_not_repeated(env):
    await env.want(goal="notes", source="bass")
    await env.dispatch()
    await env.finish("failed")
    await env.dispatch()
    await env.want(goal="piano")
    await env.post(f"/v1/jobs/{env.order[0]}/cancel", 409)
    async with env.app.state.sessionmaker() as s:
        waiting = await s.get(ProcessingJob, uuid.UUID(env.order[2]))
        assert waiting.kind == "separation" and waiting.state == "pending"
        project = await s.get(Project, waiting.project_id)
        original = await s.scalar(
            select(AudioAsset).where(
                AudioAsset.project_id == project.id, AudioAsset.kind == "original"
            )
        )
        for name in STEMS:
            s.add(
                AudioAsset(
                    project_id=project.id,
                    kind="stem",
                    uri=f"{name}.wav",
                    status="ready",
                    stem_name=name,
                    parent_asset_id=original.id,
                )
            )
        await s.commit()
    assert (await env.dispatch())[2] == ("separation", "completed")
    assert (await env.dispatch())[3] == ("transcription", "waiting_for_compute")
    await env.finish()
    # Si se pide repetirla, sí se hace.
    (again,) = await env.want(goal="stems", redo=True)
    await env.dispatch()
    await env.dispatch()
    states = {j["job_id"]: j["state"] for j in await env.details()}
    assert states[again["job_id"]] == "waiting_for_compute"
