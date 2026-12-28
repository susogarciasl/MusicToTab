"""Edición optimista, MusicXML bajo demanda y regeneración (F2.4, F2.9, F2.13)."""

import io

import mido
import pytest
from httpx import AsyncClient
from mtt_core.db import create_sessionmaker
from mtt_core.models import (
    AudioAsset,
    MusicalEventRow,
    Project,
    ScoreVersion,
    Track,
    User,
)
from sqlalchemy import select


async def _seed_score(app_engine) -> dict:
    """Crea un usuario, proyecto, pista y una versión con tres notas de bajo."""
    sm = create_sessionmaker(app_engine)
    async with sm() as s:
        user = await s.scalar(select(User))
        project = Project(owner_id=user.id, title="Edit", settings={"rights_confirmed": True})
        s.add(project)
        await s.flush()
        asset = AudioAsset(
            project_id=project.id,
            kind="original",
            uri="x",
            status="ready",
            original_filename="a.wav",
            mime="audio/wav",
        )
        track = Track(
            project_id=project.id,
            instrument="bass",
            source_type="transcription",
            tuning=["E1", "A1", "D2", "G2"],
            model_ref="pyin-bass",
        )
        s.add_all([asset, track])
        await s.flush()
        version = ScoreVersion(
            track_id=track.id,
            revision=1,
            created_by="system",
            parameters={
                "tempo_bpm": 120.0,
                "numerator": 4,
                "denominator": 4,
                "key": {"tonic": "E", "mode": "minor"},
            },
        )
        s.add(version)
        await s.flush()
        rows = [
            MusicalEventRow(
                score_version_id=version.id,
                track_id=track.id,
                key="evt_tempo",
                type="tempo",
                time_seconds=0.0,
                bpm=120.0,
                measure=1,
                beat=1.0,
            ),
            MusicalEventRow(
                score_version_id=version.id,
                track_id=track.id,
                key="evt_ts",
                type="time_signature",
                time_seconds=0.0,
                numerator=4,
                denominator=4,
                measure=1,
                beat=1.0,
            ),
            MusicalEventRow(
                score_version_id=version.id,
                track_id=track.id,
                key="evt_n1",
                type="note",
                time_seconds=0.0,
                duration_seconds=0.5,
                measure=1,
                beat=1.0,
                pitch_midi=40,
                velocity=90,
                confidence={"pitch": 0.9},
                notation={"duration_beats": 1.0},
            ),
            MusicalEventRow(
                score_version_id=version.id,
                track_id=track.id,
                key="evt_n2",
                type="note",
                time_seconds=1.0,
                duration_seconds=0.5,
                measure=1,
                beat=3.0,
                pitch_midi=45,
                velocity=80,
                confidence={"pitch": 0.5},
                notation={"duration_beats": 1.0},
            ),
        ]
        s.add_all(rows)
        await s.commit()
        return {"project": str(project.id), "track": str(track.id), "version": str(version.id)}


@pytest.fixture
async def scored(client: AsyncClient, auth_headers):
    # El engine vive en la app creada por el fixture client; lo tomamos de la primera request
    app = client._transport.app  # type: ignore[attr-defined]
    ids = await _seed_score(app.state.engine)
    return ids


async def test_musicxml_endpoint(client: AsyncClient, auth_headers, scored):
    r = await client.get(f"/v1/score-versions/{scored['version']}/musicxml", headers=auth_headers)
    assert r.status_code == 200
    assert "recordare.musicxml" in r.headers["content-type"]
    assert "<score-partwise" in r.text and "<clef" in r.text
    # coloreado por confianza opcional
    r = await client.get(
        f"/v1/score-versions/{scored['version']}/musicxml?color_by_confidence=true",
        headers=auth_headers,
    )
    assert "color=" in r.text


async def test_edit_update_creates_new_revision(client: AsyncClient, auth_headers, scored):
    v = scored["version"]
    r = await client.patch(
        f"/v1/score-versions/{v}/events",
        headers=auth_headers,
        json={
            "base_revision": 1,
            "operations": [
                {"op": "update", "key": "evt_n1", "fields": {"pitch_midi": 43}},
                {"op": "delete", "key": "evt_n2"},
            ],
        },
    )
    assert r.status_code == 200, r.text
    new = r.json()
    assert new["revision"] == 2 and new["created_by"] == "dev@example.com"
    # snapshot inmutable: nueva id hija; la base sigue recuperable
    assert new["id"] != v
    assert new["parent_id"] == v

    # la versión (única) refleja los cambios aplicados
    events = (
        await client.get(f"/v1/score-versions/{new['id']}/events", headers=auth_headers)
    ).json()
    notes = {e.get("pitch_midi") for e in events["events"] if e["type"] == "note"}
    assert notes == {43}  # n1 editada, n2 borrada
    base_events = (
        await client.get(f"/v1/score-versions/{v}/events", headers=auth_headers)
    ).json()
    base_notes = {e.get("pitch_midi") for e in base_events["events"] if e["type"] == "note"}
    assert base_events["revision"] == 1
    assert base_notes == {40, 45}

    restored_response = await client.post(
        f"/v1/score-versions/{v}/restore", headers=auth_headers
    )
    assert restored_response.status_code == 200, restored_response.text
    restored = restored_response.json()
    assert restored["revision"] == 3
    assert restored["parent_id"] == new["id"]
    restored_events = (
        await client.get(f"/v1/score-versions/{restored['id']}/events", headers=auth_headers)
    ).json()
    restored_notes = {
        e.get("pitch_midi") for e in restored_events["events"] if e["type"] == "note"
    }
    assert restored_notes == {40, 45}


async def test_edit_insert_event(client: AsyncClient, auth_headers, scored):
    v = scored["version"]
    r = await client.patch(
        f"/v1/score-versions/{v}/events",
        headers=auth_headers,
        json={
            "base_revision": 1,
            "operations": [
                {
                    "op": "insert",
                    "fields": {
                        "type": "note",
                        "time_seconds": 2.0,
                        "measure": 2,
                        "beat": 1.0,
                        "pitch_midi": 47,
                        "notation": {"duration_beats": 1.0},
                    },
                },
            ],
        },
    )
    assert r.status_code == 200
    events = (
        await client.get(f"/v1/score-versions/{r.json()['id']}/events", headers=auth_headers)
    ).json()
    assert 47 in {e.get("pitch_midi") for e in events["events"] if e["type"] == "note"}


async def test_edit_optimistic_conflict(client: AsyncClient, auth_headers, scored):
    v = scored["version"]
    # primera edición: base 1 -> crea revisión 2
    r = await client.patch(
        f"/v1/score-versions/{v}/events",
        headers=auth_headers,
        json={
            "base_revision": 1,
            "operations": [{"op": "update", "key": "evt_n1", "fields": {"velocity": 100}}],
        },
    )
    assert r.status_code == 200
    # segunda edición contra la MISMA base (1): ya hay revisión 2 -> conflicto
    r = await client.patch(
        f"/v1/score-versions/{v}/events",
        headers=auth_headers,
        json={
            "base_revision": 1,
            "operations": [{"op": "update", "key": "evt_n1", "fields": {"velocity": 50}}],
        },
    )
    assert r.status_code == 409


async def test_edit_rejects_non_editable_field(client: AsyncClient, auth_headers, scored):
    r = await client.patch(
        f"/v1/score-versions/{scored['version']}/events",
        headers=auth_headers,
        json={
            "base_revision": 1,
            "operations": [{"op": "update", "key": "evt_n1", "fields": {"provenance": {}}}],
        },
    )
    assert r.status_code == 422


async def test_export_musicxml_on_demand(client: AsyncClient, auth_headers, scored):
    r = await client.post(
        f"/v1/score-versions/{scored['version']}/exports",
        headers=auth_headers,
        json={"format": "musicxml"},
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["format"] == "musicxml" and body["download_url"] and body["checksum"]


async def test_regenerate_enqueues_job(client: AsyncClient, auth_headers, scored, fake_pool):
    r = await client.post(
        f"/v1/score-versions/{scored['version']}/regenerate",
        headers=auth_headers,
        json={"start_seconds": 4.0, "end_seconds": 8.0},
    )
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["state"] == "queued" and body["events_url"].endswith("/events")
    # se encoló desde la primera etapa con los parámetros de regeneración
    args, kwargs = fake_pool.jobs[-1]
    assert args[0] == "run_stage" and args[2] == "preprocess"
    assert kwargs["_queue_name"] == "mtt:queue:fast"
    # el trabajo lleva segment y regenerate en params
    app = client._transport.app  # type: ignore[attr-defined]
    sm = create_sessionmaker(app.state.engine)
    async with sm() as s:
        from mtt_core.models import ProcessingJob

        job = await s.scalar(select(ProcessingJob).where(ProcessingJob.kind == "regeneration"))
        assert job.params["segment"] == [4.0, 8.0]
        assert job.params["regenerate"]["base_version_id"] == scored["version"]
        assert job.params["instruments"][0]["type"] == "bass"


async def test_regenerate_rejects_empty_interval(client: AsyncClient, auth_headers, scored):
    r = await client.post(
        f"/v1/score-versions/{scored['version']}/regenerate",
        headers=auth_headers,
        json={"start_seconds": 8.0, "end_seconds": 4.0},
    )
    assert r.status_code == 422


async def test_exports_can_be_transposed(client: AsyncClient, auth_headers, scored, storage):
    """MIDI y partitura dos tonos más bajos, sin tocar la versión guardada."""
    v = scored["version"]
    made = await client.post(
        f"/v1/score-versions/{v}/exports",
        headers=auth_headers,
        json={"format": "midi", "semitones": -4},
    )
    assert made.status_code == 201, made.text
    data = await storage.get_bytes(made.json()["download_url"].removeprefix("local://"))
    midi = mido.MidiFile(file=io.BytesIO(data))
    assert {m.note for t in midi.tracks for m in t if m.type == "note_on"} == {36, 41}
    plain = (await client.get(f"/v1/score-versions/{v}/musicxml", headers=auth_headers)).text
    lower = (
        await client.get(f"/v1/score-versions/{v}/musicxml?semitones=-4", headers=auth_headers)
    ).text
    assert plain != lower
    far = await client.get(f"/v1/score-versions/{v}/musicxml?semitones=20", headers=auth_headers)
    assert far.status_code == 422
    events = (await client.get(f"/v1/score-versions/{v}/events", headers=auth_headers)).json()
    assert {e["pitch_midi"] for e in events["events"] if e["type"] == "note"} == {40, 45}

