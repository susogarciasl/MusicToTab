"""Arreglos de piano por la API: de la transcripción a una pista nueva."""

import io
import json
import uuid

import mido
import numpy as np
import pytest
import soundfile as sf
from httpx import AsyncClient
from mtt_core.db import create_sessionmaker
from mtt_core.models import AudioAsset, MusicalEventRow, ProcessingJob, Project, ScoreVersion, Track
from sqlalchemy import select
from test_projects_and_jobs import _enable_elastic_muscriptor

BEAT = 0.75
# Do, La menor, Fa, Sol: un compás cada uno, cuatro vueltas
PROGRESSION = [(48, (60, 64, 67)), (45, (60, 64, 69)), (41, (60, 65, 69)), (43, (59, 62, 67))] * 4


def _notes(kind: str) -> list[tuple[float, float, int]]:
    out = []
    for bar, (bass, chord) in enumerate(PROGRESSION):
        start = bar * 4 * BEAT
        if kind == "bass":
            out.append((start, 4 * BEAT, bass - 12))
            continue
        out.append((start, 4 * BEAT, bass))
        for half in range(8):
            pitch = chord[half % 3]
            out.append((start + half * BEAT / 2, BEAT / 2, pitch))
    return out


@pytest.fixture
async def song(client: AsyncClient, auth_headers, storage) -> dict[str, str]:
    """Proyecto transcrito (piano y bajo) con su análisis de pulsos y una pista de voz."""
    created = await client.post(
        "/v1/projects", headers=auth_headers, json={"title": "Song", "rights_confirmed": True}
    )
    pid = uuid.UUID(created.json()["id"])
    app = client._transport.app  # type: ignore[attr-defined]
    beats = [i * BEAT for i in range(65)]
    async with create_sessionmaker(app.state.engine)() as s:
        job = ProcessingJob(project_id=pid, kind="transcription", state="completed", params={})
        s.add(job)
        await s.flush()
        for instrument in ("acoustic_piano", "electric_bass"):
            track = Track(
                project_id=pid,
                instrument=instrument,
                source_instrument=instrument,
                source_type="transcription:muscriptor",
            )
            s.add(track)
            await s.flush()
            version = ScoreVersion(
                track_id=track.id, revision=1, created_by="system", parameters={}, job_id=job.id
            )
            s.add(version)
            await s.flush()
            s.add_all(
                MusicalEventRow(
                    score_version_id=version.id,
                    track_id=track.id,
                    key=f"{instrument}-{i}",
                    type="note",
                    time_seconds=t,
                    duration_seconds=d,
                    pitch_midi=p,
                    velocity=80,
                )
                for i, (t, d, p) in enumerate(_notes("bass" if "bass" in instrument else "piano"))
            )
        await s.commit()
        analysis = {
            "rhythm": {
                "beats": beats,
                "downbeats": beats[::4],
                "tempo_bpm": 80.0,
                "numerator": 4,
                "denominator": 4,
            },
            "key": {"tonic": "C", "mode": "major"},
        }
        await storage.put_bytes(
            f"projects/{pid}/jobs/{job.id}/analysis.json", json.dumps(analysis).encode()
        )
    return {"project": str(pid)}


async def _add_vocals(client: AsyncClient, storage, pid: str) -> None:
    """Voz sintética: mi-sol-la-sol en blancas, con armónicos para que tenga altura clara."""
    sr = 16000
    parts = []
    for bar in range(8):
        for pitch in (64, 67) if bar % 2 == 0 else (69, 67):
            t = np.arange(int(2 * BEAT * sr)) / sr
            f = 440 * 2 ** ((pitch - 69) / 12)
            tone = sum(np.sin(2 * np.pi * f * k * t) / k for k in range(1, 6))
            parts.append(tone * np.minimum(1, np.minimum(t, t[::-1]) / 0.05) * 0.2)
    buffer = io.BytesIO()
    sf.write(buffer, np.concatenate(parts), sr, format="WAV")
    key = f"projects/{pid}/assets/vocals.wav"
    await storage.put_bytes(key, buffer.getvalue(), "audio/wav")
    app = client._transport.app  # type: ignore[attr-defined]
    async with create_sessionmaker(app.state.engine)() as s:
        s.add(
            AudioAsset(
                project_id=uuid.UUID(pid),
                kind="stem",
                uri=key,
                status="ready",
                mime="audio/wav",
                stem_name="vocals",
            )
        )
        await s.commit()


async def _create(client: AsyncClient, headers, song, **body):
    return await client.post(
        f"/v1/projects/{song['project']}/arrangements", headers=headers, json=body
    )


@pytest.mark.parametrize(("meter", "beats", "unit"), [("3/4", "3", "4"), ("6/8", "6", "8")])
async def test_time_signature_can_be_chosen(
    client: AsyncClient, auth_headers, song, meter: str, beats: str, unit: str
):
    r = await _create(client, auth_headers, song, right="chords", melody="none", meter=meter)
    assert r.status_code == 201, r.text
    version = r.json()["versions"][0]
    assert f"{version['parameters']['numerator']}/{version['parameters']['denominator']}" == meter
    xml = (
        await client.get(f"/v1/score-versions/{version['id']}/musicxml", headers=auth_headers)
    ).text
    assert f"<beats>{beats}</beats>" in xml and f"<beat-type>{unit}</beat-type>" in xml


async def test_unknown_time_signature_is_rejected(client: AsyncClient, auth_headers, song):
    r = await _create(client, auth_headers, song, right="chords", melody="none", meter="9/2")
    assert r.status_code == 422


async def test_accompaniment_becomes_a_new_track(client: AsyncClient, auth_headers, song):
    r = await _create(client, auth_headers, song, right="chords", melody="none", left="octaves")
    assert r.status_code == 201, r.text
    track = r.json()
    assert track["source_type"] == "arrangement" and track["instrument"] == "piano"
    params = track["versions"][0]["parameters"]
    assert params["key"] == {"tonic": "C", "mode": "major"}
    assert [c["root"] for c in params["chords"][:4]] == [0, 9, 5, 7]
    xml = (
        await client.get(
            f"/v1/score-versions/{track['versions'][0]['id']}/musicxml", headers=auth_headers
        )
    ).text
    assert "<staves>2</staves>" in xml and "<root-step>A</root-step>" in xml
    tracks = (
        await client.get(f"/v1/projects/{song['project']}/tracks", headers=auth_headers)
    ).json()
    assert len(tracks) == 3  # las dos transcripciones siguen ahí


async def test_melody_comes_from_the_vocal_track_and_is_cached(
    client: AsyncClient, auth_headers, song, storage
):
    await _add_vocals(client, storage, song["project"])
    r = await _create(client, auth_headers, song, right="melody", left="root")
    assert r.status_code == 201, r.text
    version = r.json()["versions"][0]["id"]
    events = (
        await client.get(f"/v1/score-versions/{version}/events", headers=auth_headers)
    ).json()["events"]
    right = [e["pitch_midi"] for e in events if e["type"] == "note" and e["notation"]["staff"] == 1]
    assert right[:4] == [64, 67, 69, 67]
    cached = list((storage.root / "projects" / song["project"] / "melody").iterdir())
    assert len(cached) == 1


async def test_arrangement_can_be_created_transposed(
    client: AsyncClient, auth_headers, song, storage
):
    options = {"right": "chords", "melody": "none", "left": "root", "level": "easy"}
    plain = (await _create(client, auth_headers, song, **options)).json()["versions"][0]
    lower = (await _create(client, auth_headers, song, **options, semitones=-4)).json()["versions"][
        0
    ]
    assert lower["parameters"]["key"]["tonic"] == "G#"

    async def pitches(version: str) -> list[int]:
        made = await client.post(
            f"/v1/score-versions/{version}/exports", headers=auth_headers, json={"format": "midi"}
        )
        data = await storage.get_bytes(made.json()["download_url"].removeprefix("local://"))
        midi = mido.MidiFile(file=io.BytesIO(data))
        return [m.note for t in midi.tracks for m in t if m.type == "note_on"]

    assert [p - 4 for p in await pitches(plain["id"])] == await pitches(lower["id"])
    xml = (
        await client.get(f"/v1/score-versions/{lower['id']}/musicxml", headers=auth_headers)
    ).text
    assert "<fifths>-4</fifths>" in xml


async def test_arrangement_explains_what_is_missing(client: AsyncClient, auth_headers, song):
    r = await _create(client, auth_headers, song, right="melody", melody="none")
    assert r.status_code == 422
    r = await _create(client, auth_headers, song)  # ni pista de voz ni voz transcrita
    assert r.status_code == 422 and "voice" in r.json()["detail"]
    r = await _create(client, auth_headers, song, melody="guitar")
    assert r.status_code == 422 and "guitar" in r.json()["detail"]
    empty = await client.post(
        "/v1/projects", headers=auth_headers, json={"title": "Empty", "rights_confirmed": True}
    )
    r = await _create(client, auth_headers, {"project": empty.json()["id"]})
    assert r.status_code == 409
    # Un intento fallido no deja una pista vacía
    app = client._transport.app  # type: ignore[attr-defined]
    async with create_sessionmaker(app.state.engine)() as s:
        made = await s.scalars(select(Track).where(Track.source_type == "arrangement"))
        assert not made.all()
        assert await s.scalar(select(Project).where(Project.title == "Empty"))


async def test_arrangement_needs_owner(client: AsyncClient, auth_headers, song):
    client.cookies.clear()
    creds = {"email": "other@example.com", "password": "devpassword"}
    await client.post("/v1/auth/register", json=creds)
    await client.post("/v1/auth/login", json=creds)
    headers = {"X-CSRF-Token": client.cookies.get("mtt_csrf")}
    assert (await _create(client, headers, song)).status_code == 404


async def test_meter_change_creates_a_short_job(
    client: AsyncClient, auth_headers, song, fake_pool
):
    url = f"/v1/projects/{song['project']}/meter"
    bad = await client.post(url, headers=auth_headers, json={"meter": "9/8"})
    assert bad.status_code == 422
    r = await client.post(url, headers=auth_headers, json={"meter": "3/4"})
    assert r.status_code == 202, r.text
    assert r.json()["kind"] == "renotation"
    assert r.json()["estimated_stages"] == ["postprocess", "publish"]
    assert fake_pool.jobs[-1][0][2] == "postprocess"
    again = await client.post(url, headers=auth_headers, json={"meter": "4/4"})
    assert again.status_code == 409


async def test_meter_change_goes_to_the_gpu_worker_with_elastic_compute(
    client: AsyncClient, auth_headers, song, test_settings
):
    """Con cómputo elástico no hay otro worker que lo coja."""
    _enable_elastic_muscriptor(test_settings)
    url = f"/v1/projects/{song['project']}/meter"
    r = await client.post(url, headers=auth_headers, json={"meter": "3/4"})
    assert r.status_code == 202, r.text
    assert r.json()["state"] == "waiting_for_compute"
    app = client._transport.app  # type: ignore[attr-defined]
    async with create_sessionmaker(app.state.engine)() as s:
        job = await s.get(ProcessingJob, uuid.UUID(r.json()["job_id"]))
    assert job.params["execution_target"] == "gpu"


async def test_meter_change_needs_a_transcription(client: AsyncClient, auth_headers):
    created = await client.post(
        "/v1/projects", headers=auth_headers, json={"title": "Empty", "rights_confirmed": True}
    )
    r = await client.post(
        f"/v1/projects/{created.json()['id']}/meter", headers=auth_headers, json={"meter": "3/4"}
    )
    assert r.status_code == 409


async def test_arranges_after_changing_the_meter(client: AsyncClient, auth_headers, song):
    """Las versiones reescritas son de un trabajo sin análisis propio: lo llevan apuntado."""
    app = client._transport.app  # type: ignore[attr-defined]
    async with create_sessionmaker(app.state.engine)() as s:
        job = ProcessingJob(
            project_id=uuid.UUID(song["project"]), kind="renotation", state="completed", params={}
        )
        s.add(job)
        await s.flush()
        for version in await s.scalars(select(ScoreVersion)):
            key = f"projects/{song['project']}/jobs/{version.job_id}/analysis.json"
            version.parameters = {"sources": {"analysis_key": key}}
            version.job_id = job.id
        await s.commit()
    r = await _create(client, auth_headers, song, right="chords", melody="none")
    assert r.status_code == 201, r.text
