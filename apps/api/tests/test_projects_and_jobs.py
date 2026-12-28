import asyncio
import io
import json
import uuid

import numpy as np
import pytest
import soundfile as sf
from api.routers.jobs import enqueue_stage
from api.security import create_access_token
from httpx import AsyncClient
from mtt_core.db import create_sessionmaker
from mtt_core.jobs import JobState
from mtt_core.models import (
    AudioAsset,
    Export,
    MusicalEventRow,
    ProcessingJob,
    ScoreVersion,
    Track,
)
from sqlalchemy import select


def _wav_bytes(seconds: float = 1.0, sr: int = 8000) -> bytes:
    t = np.arange(int(seconds * sr)) / sr
    y = (0.5 * np.sin(2 * np.pi * 110 * t)).astype(np.float32)
    buf = io.BytesIO()
    sf.write(buf, y, sr, format="WAV")
    return buf.getvalue()


def _enable_elastic_muscriptor(settings) -> None:
    settings.quality_profile_enabled = True
    settings.compute_backend = "cuda"
    settings.compute_control_backend = "serverless"
    settings.compute_control_token = "test-compute-token-with-24-characters"
    settings.muscriptor_enabled = True
    settings.muscriptor_device = "cuda"


async def test_stage_dispatch_identifier_prevents_duplicate_delivery(fake_pool):
    job = ProcessingJob(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        kind="separation",
        stage="preprocess",
        params={
            "workflow": "separation",
            "execution_profile": "quality",
            "execution_target": "gpu",
            "dispatch_generation": 0,
        },
    )
    await enqueue_stage(fake_pool, job, "preprocess")
    await enqueue_stage(fake_pool, job, "preprocess")
    assert len(fake_pool.jobs) == 1


async def _create_project(client: AsyncClient, headers: dict) -> str:
    r = await client.post(
        "/v1/projects",
        json={"title": "Demo", "rights_confirmed": True},
        headers=headers,
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def _upload_ready_asset(client: AsyncClient, headers: dict, project_id: str, storage) -> str:
    r = await client.post(
        f"/v1/projects/{project_id}/uploads",
        json={"filename": "song.wav", "content_type": "audio/wav", "size_bytes": 1000},
        headers=headers,
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["upload_url"].startswith("local://")
    assert body["headers"] == {"Content-Type": "audio/wav"}
    key = body["upload_url"].removeprefix("local://")
    await storage.put_bytes(key, _wav_bytes(), "audio/wav")
    r = await client.post(
        f"/v1/projects/{project_id}/uploads/{body['asset_id']}/complete", headers=headers
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "ready" and r.json()["mime"] == "audio/wav"
    return body["asset_id"]


async def test_project_requires_rights_confirmation(client: AsyncClient, auth_headers):
    r = await client.post(
        "/v1/projects", json={"title": "X", "rights_confirmed": False}, headers=auth_headers
    )
    assert r.status_code == 422


async def test_project_is_an_audio_workspace_without_a_fixed_operation(
    client: AsyncClient, auth_headers
):
    created = await client.post(
        "/v1/projects", json={"title": "Sin tipo", "rights_confirmed": True}, headers=auth_headers
    )
    assert created.status_code == 201
    assert "project_type" not in created.json()["settings"]
    pid = created.json()["id"]
    changed = await client.patch(
        f"/v1/projects/{pid}",
        json={"settings": {"project_type": "transcription"}},
        headers=auth_headers,
    )
    assert changed.status_code == 200
    assert "project_type" not in changed.json()["settings"]


async def test_separation_is_a_two_stage_job_and_exports_stem_mp3(
    client: AsyncClient, auth_headers, storage, fake_pool, test_settings
):
    test_settings.quality_profile_enabled = True
    fake_pool.values["mtt:worker-capabilities:quality-separation"] = json.dumps(
        {
            "schema_version": 1,
            "worker_id": "quality-separation",
            "queue_name": "mtt:queue:quality",
            "capabilities": {"profiles": {"quality": {"available": True}}},
        }
    )
    pid = await _create_project(client, auth_headers)
    asset_id = await _upload_ready_asset(client, auth_headers, pid, storage)
    created = await client.post(
        f"/v1/projects/{pid}/separations",
        json={
            "audio_asset_id": asset_id,
            "separation_options": {"overlap": 0.25},
        },
        headers=auth_headers,
    )
    assert created.status_code == 202, created.text
    assert created.json()["kind"] == "separation"
    assert created.json()["estimated_stages"] == ["preprocess", "separate"]
    assert fake_pool.jobs[-1][1]["_queue_name"] == "mtt:queue:quality"

    app = client._transport.app  # type: ignore[attr-defined]
    sm = create_sessionmaker(app.state.engine)
    async with sm() as session:
        job = await session.get(ProcessingJob, uuid.UUID(created.json()["job_id"]))
        assert job is not None
        assert job.params["separation_options"]["overlap"] == 0.25
    stem_key = f"projects/{pid}/assets/piano.wav"
    await storage.put_bytes(stem_key, _wav_bytes(), "audio/wav")
    async with sm() as session:
        stem = AudioAsset(
            project_id=uuid.UUID(pid),
            kind="stem",
            uri=stem_key,
            status="ready",
            mime="audio/wav",
            stem_name="piano",
            parent_asset_id=uuid.UUID(asset_id),
            duration_seconds=1.0,
            sample_rate=8000,
            channels=1,
        )
        session.add(stem)
        await session.commit()
        stem_id = str(stem.id)

    exported = await client.post(
        f"/v1/projects/{pid}/assets/{stem_id}/exports/mp3", headers=auth_headers
    )
    assert exported.status_code == 200, exported.text
    assert exported.json()["mime"] == "audio/mpeg"
    export_key = exported.json()["download_url"].removeprefix("local://")
    mp3 = await storage.get_bytes(export_key)
    assert sf.info(io.BytesIO(mp3)).format == "MP3"


async def test_waveform_says_when_a_track_sounds(client: AsyncClient, auth_headers, storage):
    pid = await _create_project(client, auth_headers)
    asset_id = await _upload_ready_asset(client, auth_headers, pid, storage)
    sm = create_sessionmaker(client._transport.app.state.engine)  # type: ignore[attr-defined]
    song = np.concatenate([np.zeros(16_000), 0.5 * np.ones(8_100)]).astype(np.float32)
    buffer = io.BytesIO()
    sf.write(buffer, np.stack([song, song], axis=1), 8_000, format="WAV")
    async with sm() as session:
        stem = AudioAsset(
            project_id=uuid.UUID(pid),
            kind="stem",
            uri=f"projects/{pid}/assets/drums.wav",
            status="ready",
            stem_name="drums",
            parent_asset_id=uuid.UUID(asset_id),
        )
        session.add(stem)
        await session.commit()
        stem_id, stem_key = str(stem.id), stem.uri
    await storage.put_bytes(stem_key, buffer.getvalue(), "audio/wav")
    url = f"/v1/projects/{pid}/assets/{stem_id}/waveform"
    first = await client.get(url, headers=auth_headers)
    assert first.status_code == 200, first.text
    assert first.json() == {"step_seconds": 0.25, "levels": [-90] * 8 + [-6] * 5}

    # Queda guardada, y se va con la pista.
    await storage.put_bytes(stem_key, b"", "audio/wav")
    assert (await client.get(url, headers=auth_headers)).json() == first.json()
    deleted = await client.delete(f"/v1/projects/{pid}/assets/{stem_id}", headers=auth_headers)
    assert deleted.status_code == 204
    assert (await client.get(url, headers=auth_headers)).status_code == 404
    assert await storage.delete_prefix(f"projects/{pid}/waveforms/") == 0
    # El original también, y con lo que no se puede leer no se inventa nada.
    original = f"/v1/projects/{pid}/assets/{asset_id}/waveform"
    assert (await client.get(original, headers=auth_headers)).status_code in (200, 422)
    missing = f"/v1/projects/{pid}/assets/{uuid.uuid4()}/waveform"
    assert (await client.get(missing, headers=auth_headers)).status_code == 404


async def test_tracks_are_prepared_in_another_key_and_tempo(
    client: AsyncClient, auth_headers, storage
):
    pid = await _create_project(client, auth_headers)
    original_id = await _upload_ready_asset(client, auth_headers, pid, storage)
    sm = create_sessionmaker(client._transport.app.state.engine)  # type: ignore[attr-defined]
    ids: dict[str, str] = {}
    async with sm() as session:
        for name in ("piano", "drums"):
            stem = AudioAsset(
                project_id=uuid.UUID(pid),
                kind="stem",
                uri=f"projects/{pid}/assets/{name}.wav",
                status="ready",
                stem_name=name,
                parent_asset_id=uuid.UUID(original_id),
            )
            session.add(stem)
            await session.flush()
            ids[name] = str(stem.id)
            await storage.put_bytes(stem.uri, _wav_bytes(3.0, 44_100), "audio/wav")
        await session.commit()

    async def ask(name: str, semitones: int, tempo: int = 100) -> str:
        answer = await client.post(
            f"/v1/projects/{pid}/assets/{ids[name]}/renditions",
            json={"semitones": semitones, "tempo_percent": tempo},
            headers=auth_headers,
        )
        assert answer.status_code == 200, answer.text
        return answer.json()["download_url"].removeprefix("local://")

    # A la vez, como las pide la web: se hace una sola vez.
    first, second = await asyncio.gather(ask("piano", -2), ask("piano", -2))
    assert first == second
    audio, rate = sf.read(io.BytesIO(await storage.get_bytes(first)))
    assert (rate, len(audio)) == (44_100, 3 * 44_100)
    spectrum = np.abs(np.fft.rfft(audio if audio.ndim == 1 else audio[:, 0]))
    heard = np.argmax(spectrum) * rate / len(audio)
    assert heard == pytest.approx(110 * 2 ** (-2 / 12), abs=1.5)

    # La batería, y todo sin cambio de tono, es la pista de siempre.
    assert await ask("drums", -2) == f"projects/{pid}/assets/drums.wav"
    assert await ask("piano", 0) == f"projects/{pid}/assets/piano.wav"

    # Más despacio dura más y suena en el mismo tono; la batería también se frena.
    half = await ask("piano", 0, 50)
    slow, rate = sf.read(io.BytesIO(await storage.get_bytes(half)))
    assert len(slow) == 6 * 44_100
    spectrum = np.abs(np.fft.rfft(slow if slow.ndim == 1 else slow[:, 0]))
    assert np.argmax(spectrum) * rate / len(slow) == pytest.approx(110, abs=1)
    assert await ask("drums", -2, 50) == await ask("drums", 0, 50)

    # Se guardan las tres últimas.
    await ask("piano", -2)
    third = await ask("piano", 1)
    await ask("piano", -2)
    fourth = await ask("piano", 3)
    assert await storage.head(half) is None
    for kept in (first, third, fourth):
        assert await storage.head(kept) is not None

    url = f"/v1/projects/{pid}/assets/{ids['piano']}"
    assert (await client.delete(url, headers=auth_headers)).status_code == 204
    assert await storage.delete_prefix(f"projects/{pid}/renditions/{ids['piano']}/") == 0


async def test_guitar_stem_can_be_split_into_lead_and_rhythm_job(
    client: AsyncClient, auth_headers, storage, fake_pool, test_settings
):
    test_settings.quality_profile_enabled = True
    fake_pool.values["mtt:worker-capabilities:quality-separation"] = json.dumps(
        {
            "schema_version": 1,
            "worker_id": "quality-separation",
            "queue_name": "mtt:queue:quality",
            "capabilities": {"profiles": {"quality": {"available": True}}},
        }
    )
    pid = await _create_project(client, auth_headers)
    original_id = await _upload_ready_asset(client, auth_headers, pid, storage)
    app = client._transport.app  # type: ignore[attr-defined]
    sm = create_sessionmaker(app.state.engine)
    guitar_key = f"projects/{pid}/assets/guitar.wav"
    old_lead_key = f"projects/{pid}/assets/lead-old.wav"
    await storage.put_bytes(guitar_key, _wav_bytes(), "audio/wav")
    await storage.put_bytes(old_lead_key, _wav_bytes(), "audio/wav")
    async with sm() as session:
        guitar = AudioAsset(
            project_id=uuid.UUID(pid),
            kind="stem",
            uri=guitar_key,
            status="ready",
            mime="audio/wav",
            stem_name="guitar",
            parent_asset_id=uuid.UUID(original_id),
            duration_seconds=1.0,
            sample_rate=8000,
            channels=1,
        )
        session.add(guitar)
        await session.flush()
        old_lead = AudioAsset(
            project_id=uuid.UUID(pid),
            kind="stem",
            uri=old_lead_key,
            status="ready",
            mime="audio/wav",
            stem_name="lead_guitar",
            parent_asset_id=guitar.id,
            duration_seconds=1.0,
            sample_rate=8000,
            channels=1,
        )
        session.add(old_lead)
        await session.commit()
        guitar_id = str(guitar.id)
        old_lead_id = old_lead.id

    created = await client.post(
        f"/v1/projects/{pid}/guitar-separations",
        json={"audio_asset_id": guitar_id},
        headers=auth_headers,
    )

    assert created.status_code == 202, created.text
    assert created.json()["kind"] == "guitar_separation"
    assert created.json()["estimated_stages"] == ["preprocess", "separate"]
    assert fake_pool.jobs[-1][1]["_queue_name"] == "mtt:queue:quality"
    async with sm() as session:
        assert await session.get(AudioAsset, old_lead_id) is None
        job = await session.get(ProcessingJob, uuid.UUID(created.json()["job_id"]))
        assert job is not None
        assert job.params["separation_variant"] == "lead_rhythm_guitar"
        assert job.params["audio_asset_id"] == guitar_id
    assert await storage.head(old_lead_key) is None


async def test_guitar_instance_split_rejects_non_guitar_stem(
    client: AsyncClient, auth_headers, storage, test_settings
):
    test_settings.quality_profile_enabled = True
    pid = await _create_project(client, auth_headers)
    original_id = await _upload_ready_asset(client, auth_headers, pid, storage)
    app = client._transport.app  # type: ignore[attr-defined]
    sm = create_sessionmaker(app.state.engine)
    async with sm() as session:
        piano = AudioAsset(
            project_id=uuid.UUID(pid),
            kind="stem",
            uri=f"projects/{pid}/assets/piano.wav",
            status="ready",
            mime="audio/wav",
            stem_name="piano",
            parent_asset_id=uuid.UUID(original_id),
        )
        session.add(piano)
        await session.commit()
        piano_id = str(piano.id)

    response = await client.post(
        f"/v1/projects/{pid}/guitar-separations",
        json={"audio_asset_id": piano_id},
        headers=auth_headers,
    )
    assert response.status_code == 409
    assert "Guitar audio track" in response.json()["detail"]


async def test_exports_selected_stems_with_their_mix_volumes(
    client: AsyncClient, auth_headers, storage
):
    pid = await _create_project(client, auth_headers)
    original_id = await _upload_ready_asset(client, auth_headers, pid, storage)
    app = client._transport.app  # type: ignore[attr-defined]
    sm = create_sessionmaker(app.state.engine)
    stem_ids: list[str] = []
    async with sm() as session:
        for stem_name in ("piano", "vocals"):
            key = f"projects/{pid}/assets/{stem_name}.wav"
            await storage.put_bytes(key, _wav_bytes(), "audio/wav")
            stem = AudioAsset(
                project_id=uuid.UUID(pid),
                kind="stem",
                uri=key,
                status="ready",
                mime="audio/wav",
                stem_name=stem_name,
                parent_asset_id=uuid.UUID(original_id),
                duration_seconds=1.0,
                sample_rate=8000,
                channels=1,
            )
            session.add(stem)
            await session.flush()
            stem_ids.append(str(stem.id))
        await session.commit()

    request = {
        "tracks": [
            {"audio_asset_id": stem_ids[0], "volume": 0.25},
            {"audio_asset_id": stem_ids[1], "volume": 0.75},
        ]
    }
    exported = await client.post(
        f"/v1/projects/{pid}/exports/audio-mix/mp3",
        json=request,
        headers=auth_headers,
    )
    assert exported.status_code == 200, exported.text
    payload = exported.json()
    assert payload["kind"] == "mix_export"
    assert {track["audio_asset_id"]: track["volume"] for track in payload["meta"]["tracks"]} == {
        stem_ids[0]: 0.25,
        stem_ids[1]: 0.75,
    }
    export_key = payload["download_url"].removeprefix("local://")
    mixed_mp3 = await storage.get_bytes(export_key)
    info = sf.info(io.BytesIO(mixed_mp3))
    assert info.format == "MP3"
    assert info.samplerate == 8000

    cached = await client.post(
        f"/v1/projects/{pid}/exports/audio-mix/mp3",
        json=request,
        headers=auth_headers,
    )
    assert cached.status_code == 200
    assert cached.json()["id"] == payload["id"]

    invalid = await client.post(
        f"/v1/projects/{pid}/exports/audio-mix/mp3",
        json={
            "tracks": [
                {"audio_asset_id": original_id, "volume": 1.0},
                {"audio_asset_id": stem_ids[0], "volume": 1.0},
            ]
        },
        headers=auth_headers,
    )
    assert invalid.status_code == 404  # el original ya contiene los stems: sólo se exporta solo

    lower = await client.post(
        f"/v1/projects/{pid}/exports/audio-mix/mp3",
        json={**request, "semitones": -4},
        headers=auth_headers,
    )
    assert lower.status_code == 200, lower.text
    assert lower.json()["id"] != payload["id"]  # otra exportación, no la de tono original
    assert lower.json()["meta"]["semitones"] == -4
    too_far = await client.post(
        f"/v1/projects/{pid}/exports/audio-mix/mp3",
        json={**request, "semitones": 13},
        headers=auth_headers,
    )
    assert too_far.status_code == 422


async def test_new_separation_replaces_audio_stems_but_keeps_midi(
    client: AsyncClient, auth_headers, storage, fake_pool, test_settings
):
    test_settings.quality_profile_enabled = True
    fake_pool.values["mtt:worker-capabilities:quality-replace"] = json.dumps(
        {
            "schema_version": 1,
            "worker_id": "quality-replace",
            "queue_name": "mtt:queue:quality",
            "capabilities": {"profiles": {"quality": {"available": True}}},
        }
    )
    pid = await _create_project(client, auth_headers)
    original_id = await _upload_ready_asset(client, auth_headers, pid, storage)
    project_uuid = uuid.UUID(pid)
    original_uuid = uuid.UUID(original_id)
    app = client._transport.app  # type: ignore[attr-defined]
    sm = create_sessionmaker(app.state.engine)
    async with sm() as session:
        normalized = AudioAsset(
            project_id=project_uuid,
            kind="normalized",
            uri=f"projects/{pid}/assets/normalized.wav",
            status="ready",
            parent_asset_id=original_uuid,
        )
        session.add(normalized)
        await session.flush()
        stem = AudioAsset(
            project_id=project_uuid,
            kind="stem",
            uri=f"projects/{pid}/assets/piano.wav",
            status="ready",
            stem_name="piano",
            parent_asset_id=normalized.id,
        )
        session.add(stem)
        await session.flush()
        stem_export = AudioAsset(
            project_id=project_uuid,
            kind="stem_export",
            uri=f"projects/{pid}/assets/piano.mp3",
            status="ready",
            parent_asset_id=stem.id,
        )
        mix_export = AudioAsset(
            project_id=project_uuid,
            kind="mix_export",
            uri=f"projects/{pid}/assets/selected-mix.mp3",
            status="ready",
            parent_asset_id=stem.id,
        )
        track = Track(project_id=project_uuid, instrument="piano", source_type="transcription")
        session.add_all([stem_export, mix_export, track])
        await session.flush()
        version = ScoreVersion(
            track_id=track.id,
            parameters={"transcription_engine": "legacy"},
        )
        session.add(version)
        await session.flush()
        midi_export = Export(
            project_id=project_uuid,
            score_version_id=version.id,
            format="midi",
            uri=f"projects/{pid}/exports/piano.mid",
        )
        session.add(midi_export)
        await session.commit()
        normalized_id = normalized.id
        stem_id = stem.id
        stem_export_id = stem_export.id
        mix_export_id = mix_export.id
        track_id = track.id
        version_id = version.id

    for key in (
        f"projects/{pid}/assets/normalized.wav",
        f"projects/{pid}/assets/piano.wav",
        f"projects/{pid}/assets/piano.mp3",
        f"projects/{pid}/assets/selected-mix.mp3",
        f"projects/{pid}/exports/piano.mid",
    ):
        await storage.put_bytes(key, b"result")

    response = await client.post(
        f"/v1/projects/{pid}/separations",
        json={"audio_asset_id": original_id},
        headers=auth_headers,
    )
    assert response.status_code == 202, response.text

    async with sm() as session:
        assert await session.get(AudioAsset, normalized_id) is not None
        assert await session.get(AudioAsset, stem_id) is None
        assert await session.get(AudioAsset, stem_export_id) is None
        assert await session.get(AudioAsset, mix_export_id) is None
        assert await session.get(Track, track_id) is not None
        assert await session.get(ScoreVersion, version_id) is not None
    assert await storage.head(f"projects/{pid}/assets/piano.wav") is None
    assert await storage.head(f"projects/{pid}/assets/piano.mp3") is None
    assert await storage.head(f"projects/{pid}/assets/selected-mix.mp3") is None
    assert await storage.head(f"projects/{pid}/exports/piano.mid") is not None


async def test_same_project_supports_muscriptor_transcription_and_separation(
    client: AsyncClient, auth_headers, storage, fake_pool, test_settings
):
    _enable_elastic_muscriptor(test_settings)
    pid = await _create_project(client, auth_headers)
    asset_id = await _upload_ready_asset(client, auth_headers, pid, storage)
    transcription = await client.post(
        f"/v1/projects/{pid}/transcriptions",
        json={
            "audio_asset_id": asset_id,
            "transcription_engine": "muscriptor",
            "instruments": [],
        },
        headers=auth_headers,
    )
    assert transcription.status_code == 202, transcription.text
    assert transcription.json()["kind"] == "transcription"
    assert fake_pool.jobs[-1][1]["_queue_name"] == "mtt:queue:gpu:muscriptor"
    cancelled = await client.post(
        f"/v1/jobs/{transcription.json()['job_id']}/cancel", headers=auth_headers
    )
    assert cancelled.status_code == 200
    separation = await client.post(
        f"/v1/projects/{pid}/separations",
        json={"audio_asset_id": asset_id},
        headers=auth_headers,
    )
    assert separation.status_code == 202, separation.text


async def test_elastic_gpu_job_reports_machine_preparation_and_can_be_cancelled(
    client: AsyncClient,
    auth_headers,
    storage,
    fake_pool,
    test_settings,
    monkeypatch,
):
    async def accepted_activation(_settings, _job):
        return True

    monkeypatch.setattr(
        "api.routers.jobs.request_compute_for_job",
        accepted_activation,
    )
    test_settings.quality_profile_enabled = True
    test_settings.compute_control_backend = "webhook"
    test_settings.compute_control_url = "http://controller.test/activate"
    test_settings.compute_control_token = "test-compute-token-with-24-characters"

    pid = await _create_project(client, auth_headers)
    asset_id = await _upload_ready_asset(client, auth_headers, pid, storage)
    created = await client.post(
        f"/v1/projects/{pid}/separations",
        json={"audio_asset_id": asset_id},
        headers=auth_headers,
    )
    assert created.status_code == 202, created.text
    job = created.json()
    assert job["state"] == "waiting_for_compute"
    assert job["progress"] == 1
    assert job["compute_phase"] == "job_committed"
    assert job["compute_boot_id"] is None
    assert fake_pool.jobs[-1][1]["_queue_name"] == "mtt:queue:gpu:separation"

    token = {"Authorization": f"Bearer {test_settings.compute_control_token}"}
    boot_id = "e3c1be13-12d4-4bfb-9e14-128e3fc60dd5"
    status_update = await client.post(
        "/v1/system/compute-status",
        json={
            "state": "preparing_models",
            "phase_progress": 0.5,
            "job_ids": [job["job_id"]],
            "event": "model_load_started",
            "boot_id": boot_id,
            "source": "worker",
            "engine": "separation",
            "details": {"model": "bs-roformer", "audio_filename": "must-not-persist.mp3"},
        },
        headers=token,
    )
    assert status_update.status_code == 200, status_update.text
    refreshed = await client.get(f"/v1/jobs/{job['job_id']}", headers=auth_headers)
    assert refreshed.json()["progress"] == 13
    assert "Tuning the workspace" in refreshed.json()["detail"]
    assert refreshed.json()["compute_boot_id"] == boot_id
    assert refreshed.json()["compute_phase"] == "model_load_started"
    timeline = refreshed.json()["compute_timeline"]
    assert [event["name"] for event in timeline] == ["job_committed", "model_load_started"]
    assert timeline[0]["boot_id"] == boot_id
    assert timeline[-1]["details"] == {"model": "bs-roformer"}

    duplicate = await client.post(
        "/v1/system/compute-status",
        json={
            "state": "preparing_models",
            "job_ids": [job["job_id"]],
            "event": "model_load_started",
            "boot_id": boot_id,
            "source": "worker",
            "engine": "separation",
        },
        headers=token,
    )
    assert duplicate.status_code == 200
    deduplicated = await client.get(f"/v1/jobs/{job['job_id']}", headers=auth_headers)
    assert len(deduplicated.json()["compute_timeline"]) == 2

    demand = await client.get("/v1/system/compute-demand", headers=token)
    assert demand.json()["demanded"] is True
    assert demand.json()["idle_after_seconds"] == 300
    assert demand.json()["boot_id"] == boot_id
    assert demand.json()["job_ids"] == [job["job_id"]]
    assert demand.json()["schema_version"] == 2
    assert demand.json()["required_engine"] == "separation"
    assert demand.json()["engine_class"] == "separation"
    assert demand.json()["queue"] == "mtt:queue:gpu:separation"
    assert demand.json()["engines"] == ["separation"]

    cancelled = await client.post(
        f"/v1/jobs/{job['job_id']}/cancel",
        headers=auth_headers,
    )
    assert cancelled.json()["state"] == "cancelled"
    no_demand = await client.get("/v1/system/compute-demand", headers=token)
    assert no_demand.json()["safe_to_deallocate"] is True


async def test_compute_status_rejects_wrong_token(client: AsyncClient, test_settings):
    test_settings.compute_control_backend = "webhook"
    test_settings.compute_control_url = "http://controller.test/activate"
    test_settings.compute_control_token = "test-compute-token-with-24-characters"

    response = await client.post(
        "/v1/system/compute-status",
        json={"state": "booting"},
        headers={"Authorization": "Bearer wrong"},
    )
    assert response.status_code == 401


async def test_projects_are_private_per_user(client: AsyncClient, auth_headers, test_settings):
    pid = await _create_project(client, auth_headers)
    listed = (await client.get("/v1/projects", headers=auth_headers)).json()
    assert [p["id"] for p in listed] == [pid]
    other = {"email": "other@example.com", "password": "otherpassword"}
    registered = await client.post("/v1/auth/register", json=other)
    token = create_access_token(
        registered.json()["id"], test_settings.jwt_secret, test_settings.jwt_expire_minutes
    )
    r = await client.get(f"/v1/projects/{pid}", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 404
    # La sesión original sigue autenticada por cookie; el bearer puntual no la reemplaza.
    assert [p["id"] for p in (await client.get("/v1/projects")).json()] == [pid]


async def test_upload_validation(client: AsyncClient, auth_headers, storage, test_settings):
    pid = await _create_project(client, auth_headers)
    # Tipo no permitido
    r = await client.post(
        f"/v1/projects/{pid}/uploads",
        json={"filename": "x.exe", "content_type": "application/octet-stream", "size_bytes": 10},
        headers=auth_headers,
    )
    assert r.status_code == 415
    # Demasiado grande
    r = await client.post(
        f"/v1/projects/{pid}/uploads",
        json={
            "filename": "x.mp3",
            "content_type": "audio/mpeg",
            "size_bytes": test_settings.max_upload_bytes + 1,
        },
        headers=auth_headers,
    )
    assert r.status_code == 413
    # Completar sin haber subido
    r = await client.post(
        f"/v1/projects/{pid}/uploads",
        json={"filename": "x.mp3", "content_type": "audio/mpeg", "size_bytes": 10},
        headers=auth_headers,
    )
    asset_id, key = r.json()["asset_id"], r.json()["upload_url"].removeprefix("local://")
    r = await client.post(f"/v1/projects/{pid}/uploads/{asset_id}/complete", headers=auth_headers)
    assert r.status_code == 409
    # Contenido que no es audio (firma de formato inválida)
    await storage.put_bytes(key, b"esto no es un mp3 " * 10)
    r = await client.post(f"/v1/projects/{pid}/uploads/{asset_id}/complete", headers=auth_headers)
    assert r.status_code == 415
    # Subida válida: sniffing del tipo real
    await _upload_ready_asset(client, auth_headers, pid, storage)
    assets = (await client.get(f"/v1/projects/{pid}/assets", headers=auth_headers)).json()
    assert len(assets) == 1 and assets[0]["kind"] == "original"


async def test_azure_upload_includes_required_blob_type_header(
    client: AsyncClient, auth_headers, test_settings
):
    project_id = await _create_project(client, auth_headers)
    # El almacenamiento de la fixture sigue siendo local; sólo comprobamos el
    # contrato HTTP que recibe el navegador cuando el despliegue usa Azure Blob.
    test_settings.storage_backend = "azure_blob"
    response = await client.post(
        f"/v1/projects/{project_id}/uploads",
        json={"filename": "song.mp3", "content_type": "audio/mpeg", "size_bytes": 1024},
        headers=auth_headers,
    )
    assert response.status_code == 201, response.text
    assert response.json()["headers"] == {
        "Content-Type": "audio/mpeg",
        "x-ms-blob-type": "BlockBlob",
    }


async def test_project_accepts_only_one_original_audio(client: AsyncClient, auth_headers, storage):
    pid = await _create_project(client, auth_headers)
    await _upload_ready_asset(client, auth_headers, pid, storage)

    r = await client.post(
        f"/v1/projects/{pid}/uploads",
        json={"filename": "other.wav", "content_type": "audio/wav", "size_bytes": 1000},
        headers=auth_headers,
    )

    assert r.status_code == 409
    assert "is fixed" in r.json()["detail"]


async def test_transcription_rejects_a_legacy_secondary_original(
    client: AsyncClient, auth_headers, storage, fake_pool
):
    pid = await _create_project(client, auth_headers)
    await _upload_ready_asset(client, auth_headers, pid, storage)
    app = client._transport.app  # type: ignore[attr-defined]
    sm = create_sessionmaker(app.state.engine)
    async with sm() as session:
        legacy_secondary = AudioAsset(
            project_id=uuid.UUID(pid),
            kind="original",
            uri=f"projects/{pid}/legacy-secondary.wav",
            status="ready",
            original_filename="legacy-secondary.wav",
            mime="audio/wav",
        )
        session.add(legacy_secondary)
        await session.commit()
        secondary_id = str(legacy_secondary.id)

    r = await client.post(
        f"/v1/projects/{pid}/transcriptions",
        json={"audio_asset_id": secondary_id, "instruments": [{"type": "piano"}]},
        headers=auth_headers,
    )

    assert r.status_code == 409
    assert "fixed original audio" in r.json()["detail"]
    assert fake_pool.jobs == []


@pytest.mark.parametrize(
    ("stem_name", "requested_backend", "expected_status", "expected_backend"),
    [
        ("guitar", None, 202, "muscriptor"),
        ("piano", None, 202, "muscriptor"),
        ("piano", "high_resolution_piano", 202, "high_resolution_piano"),
        ("guitar", "high_resolution_piano", 422, None),
    ],
)
async def test_transcription_selects_the_backend_for_a_ready_audio_stem(
    client: AsyncClient,
    auth_headers,
    storage,
    fake_pool,
    test_settings,
    stem_name,
    requested_backend,
    expected_status,
    expected_backend,
):
    _enable_elastic_muscriptor(test_settings)
    pid = await _create_project(client, auth_headers)
    original_id = await _upload_ready_asset(client, auth_headers, pid, storage)
    stem_key = f"projects/{pid}/assets/{stem_name}.wav"
    await storage.put_bytes(stem_key, _wav_bytes(), "audio/wav")
    app = client._transport.app  # type: ignore[attr-defined]
    sm = create_sessionmaker(app.state.engine)
    async with sm() as session:
        stem = AudioAsset(
            project_id=uuid.UUID(pid),
            kind="stem",
            uri=stem_key,
            status="ready",
            mime="audio/wav",
            stem_name=stem_name,
            parent_asset_id=uuid.UUID(original_id),
        )
        session.add(stem)
        await session.commit()
        stem_id = str(stem.id)

    payload = {
        "audio_asset_id": stem_id,
        "transcription_engine": "muscriptor",
        "instruments": [],
    }
    if requested_backend is not None:
        payload["transcription_backend"] = requested_backend
    response = await client.post(
        f"/v1/projects/{pid}/transcriptions",
        json=payload,
        headers=auth_headers,
    )

    assert response.status_code == expected_status, response.text
    if expected_backend is None:
        assert "only transcribe a separated Piano track" in response.json()["detail"]
        return
    async with sm() as session:
        job = await session.get(ProcessingJob, uuid.UUID(response.json()["job_id"]))
        assert job is not None
        assert job.params["audio_asset_id"] == stem_id
        assert job.params["source_audio_kind"] == "stem"
        assert job.params["source_stem_name"] == stem_name
        assert job.params["transcription_backend"] == expected_backend


async def test_transcription_job_lifecycle(
    client: AsyncClient, auth_headers, storage, fake_pool, test_settings
):
    _enable_elastic_muscriptor(test_settings)
    pid = await _create_project(client, auth_headers)
    asset_id = await _upload_ready_asset(client, auth_headers, pid, storage)
    body = {
        "audio_asset_id": asset_id,
        "mode": "literal",
        "transcription_engine": "muscriptor",
        "instruments": [],
        "notation": {"quantization": "adaptive", "preserve_microtiming": False},
    }
    headers = {**auth_headers, "Idempotency-Key": "8d9ad63d"}
    r = await client.post(f"/v1/projects/{pid}/transcriptions", json=body, headers=headers)
    assert r.status_code == 202, r.text
    job = r.json()
    assert (
        job["state"] == "waiting_for_compute"
        and job["stage"] == "preprocess"
        and job["progress"] == 1
    )
    assert job["estimated_stages"] == [
        "preprocess",
        "separate",
        "analyze",
        "transcribe",
        "postprocess",
        "publish",
    ]
    assert job["events_url"] == f"/v1/jobs/{job['job_id']}/events"
    # Encolado en la cola con trace_id
    args, kwargs = fake_pool.jobs[-1]
    assert args[0] == "run_stage" and args[1] == job["job_id"] and args[2] == "preprocess"
    assert args[3]  # trace_id
    assert kwargs["_queue_name"] == "mtt:queue:gpu:muscriptor"

    # Misma Idempotency-Key → mismo trabajo, sin encolar de nuevo
    r = await client.post(f"/v1/projects/{pid}/transcriptions", json=body, headers=headers)
    assert r.status_code == 202 and r.json()["job_id"] == job["job_id"]
    assert len(fake_pool.jobs) == 1

    r = await client.get(f"/v1/jobs/{job['job_id']}", headers=auth_headers)
    assert r.status_code == 200 and r.json()["state"] == "waiting_for_compute"
    assert len((await client.get(f"/v1/projects/{pid}/jobs", headers=auth_headers)).json()) == 1

    # Cancelar un trabajo que espera capacidad lo termina de inmediato
    queued_arq_id = fake_pool.jobs[-1][1].get("_job_id") or "arq-1"
    assert f"arq:job:{queued_arq_id}" in fake_pool.values
    r = await client.post(f"/v1/jobs/{job['job_id']}/cancel", headers=auth_headers)
    assert r.status_code == 200 and r.json()["state"] == "cancelled"
    assert r.json()["cancel_requested"] is True
    assert r.json()["detail"] == "Cancelled by the user"
    assert f"arq:job:{queued_arq_id}" not in fake_pool.values
    assert queued_arq_id not in fake_pool.queue_members["mtt:queue:gpu:muscriptor"]
    r = await client.post(f"/v1/jobs/{job['job_id']}/cancel", headers=auth_headers)
    assert r.status_code == 409

    # SSE: un trabajo terminal emite su estado y cierra
    r = await client.get(f"/v1/jobs/{job['job_id']}/events", headers=auth_headers)
    assert r.status_code == 200
    assert "event: progress" in r.text and '"state": "cancelled"' in r.text
    assert "event: end" in r.text

    # Reanudar vuelve a encolar desde la primera etapa sin resultado
    r = await client.post(f"/v1/jobs/{job['job_id']}/resume", headers=auth_headers)
    assert r.status_code == 200 and r.json()["state"] == "waiting_for_compute"
    assert fake_pool.jobs[-1][0][2] == "preprocess"

    # Sin asset listo no se crea trabajo
    r = await client.post(
        f"/v1/projects/{pid}/transcriptions",
        json={**body, "audio_asset_id": pid},
        headers=auth_headers,
    )
    assert r.status_code == 404

    # Pistas y exportaciones vacías hasta que corra el worker
    assert (await client.get(f"/v1/projects/{pid}/tracks", headers=auth_headers)).json() == []
    assert (await client.get(f"/v1/projects/{pid}/exports", headers=auth_headers)).json() == []


async def test_new_transcription_keeps_existing_midi_until_replacement_is_published(
    client: AsyncClient, auth_headers, storage, fake_pool, test_settings
):
    _enable_elastic_muscriptor(test_settings)
    pid = await _create_project(client, auth_headers)
    asset_id = await _upload_ready_asset(client, auth_headers, pid, storage)
    project_uuid = uuid.UUID(pid)
    original_uuid = uuid.UUID(asset_id)
    app = client._transport.app  # type: ignore[attr-defined]
    sm = create_sessionmaker(app.state.engine)

    async with sm() as session:
        normalized = AudioAsset(
            project_id=project_uuid,
            kind="normalized",
            uri=f"projects/{pid}/assets/normalized.wav",
            status="ready",
            parent_asset_id=original_uuid,
        )
        session.add(normalized)
        await session.flush()
        stem = AudioAsset(
            project_id=project_uuid,
            kind="stem",
            uri=f"projects/{pid}/assets/piano.wav",
            status="ready",
            stem_name="piano",
            parent_asset_id=normalized.id,
            meta={"model": "bs_roformer_sw_6s"},
        )
        separation_job = ProcessingJob(
            project_id=project_uuid,
            kind="transcription",
            state=JobState.COMPLETED,
            params={"transcription_engine": "legacy"},
        )
        muscriptor_job = ProcessingJob(
            project_id=project_uuid,
            kind="transcription",
            state=JobState.COMPLETED,
            params={"transcription_engine": "muscriptor"},
        )
        track = Track(
            project_id=project_uuid,
            instrument="piano",
            source_type="transcription",
        )
        session.add_all([stem, separation_job, muscriptor_job, track])
        await session.flush()
        legacy_version = ScoreVersion(
            track_id=track.id,
            revision=1,
            parameters={},
            job_id=separation_job.id,
        )
        session.add(legacy_version)
        await session.flush()
        muscriptor = ScoreVersion(
            track_id=track.id,
            revision=2,
            parent_id=legacy_version.id,
            parameters={"transcription_engine": "muscriptor"},
            job_id=muscriptor_job.id,
        )
        session.add(muscriptor)
        await session.flush()
        session.add_all(
            [
                MusicalEventRow(
                    score_version_id=legacy_version.id,
                    track_id=track.id,
                    type="note",
                    time_seconds=0,
                    duration_seconds=1,
                    pitch_midi=60,
                ),
                MusicalEventRow(
                    score_version_id=muscriptor.id,
                    track_id=track.id,
                    type="note",
                    time_seconds=0,
                    duration_seconds=1,
                    pitch_midi=64,
                ),
            ]
        )
        legacy_key = f"projects/{pid}/jobs/{separation_job.id}/exports/piano.mid"
        muscriptor_key = f"projects/{pid}/jobs/{muscriptor_job.id}/exports/piano.mid"
        legacy_export = Export(
            project_id=project_uuid,
            score_version_id=legacy_version.id,
            format="midi",
            uri=legacy_key,
        )
        muscriptor_export = Export(
            project_id=project_uuid,
            score_version_id=muscriptor.id,
            format="midi",
            uri=muscriptor_key,
        )
        session.add_all([legacy_export, muscriptor_export])
        await session.commit()
        stem_id = stem.id
        legacy_version_id = legacy_version.id
        muscriptor_version_id = muscriptor.id
        track_id = track.id

    await storage.put_bytes(f"projects/{pid}/assets/piano.wav", b"stem", "audio/wav")
    await storage.put_bytes(legacy_key, b"legacy", "audio/midi")
    await storage.put_bytes(muscriptor_key, b"muscriptor", "audio/midi")

    response = await client.post(
        f"/v1/projects/{pid}/transcriptions",
        json={
            "audio_asset_id": asset_id,
            "transcription_engine": "muscriptor",
            "instruments": [],
        },
        headers=auth_headers,
    )
    assert response.status_code == 202, response.text
    assert response.json()["state"] == "waiting_for_compute"

    async with sm() as session:
        assert await session.get(AudioAsset, stem_id) is not None
        assert await session.get(ScoreVersion, legacy_version_id) is not None
        assert await session.get(ScoreVersion, muscriptor_version_id) is not None
        assert await session.get(Track, track_id) is not None
        remaining_exports = (
            await session.scalars(select(Export).where(Export.project_id == project_uuid))
        ).all()
        assert len(remaining_exports) == 2
        created = await session.get(ProcessingJob, uuid.UUID(response.json()["job_id"]))
        assert created is not None
        assert created.params["generation_id"] == str(created.id)

    assert await storage.head(f"projects/{pid}/assets/piano.wav") is not None
    assert await storage.head(legacy_key) is not None
    assert await storage.head(muscriptor_key) is not None

    duplicate_engine = await client.post(
        f"/v1/projects/{pid}/transcriptions",
        json={
            "audio_asset_id": asset_id,
            "transcription_engine": "muscriptor",
            "instruments": [],
        },
        headers=auth_headers,
    )
    assert duplicate_engine.status_code == 409
    assert "active generation" in duplicate_engine.json()["detail"]


async def test_muscriptor_job_is_rejected_until_local_service_is_enabled(
    client: AsyncClient, auth_headers, storage, fake_pool
):
    pid = await _create_project(client, auth_headers)
    asset_id = await _upload_ready_asset(client, auth_headers, pid, storage)
    response = await client.post(
        f"/v1/projects/{pid}/transcriptions",
        json={
            "audio_asset_id": asset_id,
            "transcription_engine": "muscriptor",
            "instruments": [],
        },
        headers=auth_headers,
    )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "muscriptor_unavailable"
    assert fake_pool.jobs == []


async def test_muscriptor_uses_the_single_configured_model(
    client: AsyncClient, auth_headers, storage, test_settings
):
    test_settings.quality_profile_enabled = True
    test_settings.compute_backend = "cuda"
    test_settings.compute_control_backend = "serverless"
    test_settings.compute_control_token = "test-compute-token-with-24-characters"
    test_settings.muscriptor_enabled = True
    test_settings.muscriptor_device = "cuda"

    pid = await _create_project(client, auth_headers)
    asset_id = await _upload_ready_asset(client, auth_headers, pid, storage)
    response = await client.post(
        f"/v1/projects/{pid}/transcriptions",
        json={
            "audio_asset_id": asset_id,
            "transcription_engine": "muscriptor",
            "instruments": [],
        },
        headers=auth_headers,
    )

    assert response.status_code == 202, response.text
    assert response.json()["state"] == "waiting_for_compute"
    app = client._transport.app  # type: ignore[attr-defined]
    sm = create_sessionmaker(app.state.engine)
    async with sm() as session:
        job = await session.get(ProcessingJob, uuid.UUID(response.json()["job_id"]))
        assert job is not None
        assert "muscriptor_model" not in job.params
    token = {"Authorization": f"Bearer {test_settings.compute_control_token}"}
    demand = await client.get("/v1/system/compute-demand", headers=token)
    assert demand.status_code == 200
    assert demand.json()["required_engine"] == "muscriptor"
    assert "required_model" not in demand.json()


async def test_delete_project_removes_access_and_objects(
    client: AsyncClient, auth_headers, storage
):
    pid = await _create_project(client, auth_headers)
    await _upload_ready_asset(client, auth_headers, pid, storage)
    assert await storage.head(f"projects/{pid}") is None  # es un prefijo, no un objeto
    r = await client.delete(f"/v1/projects/{pid}", headers=auth_headers)
    assert r.status_code == 204
    assert (await client.get(f"/v1/projects/{pid}", headers=auth_headers)).status_code == 404
    assert (await client.get("/v1/projects", headers=auth_headers)).json() == []
    assert await storage.delete_prefix(f"projects/{pid}/") == 0  # ya no quedaban objetos


async def test_delete_project_cancels_running_job_and_purges_delivery(
    client: AsyncClient, auth_headers, storage, fake_pool, test_settings
):
    _enable_elastic_muscriptor(test_settings)
    pid = await _create_project(client, auth_headers)
    asset_id = await _upload_ready_asset(client, auth_headers, pid, storage)
    created = await client.post(
        f"/v1/projects/{pid}/transcriptions",
        json={
            "audio_asset_id": asset_id,
            "transcription_engine": "muscriptor",
            "instruments": [],
        },
        headers={**auth_headers, "Idempotency-Key": "delete-running-project"},
    )
    assert created.status_code == 202, created.text
    job_id = created.json()["job_id"]
    arq_id = fake_pool.jobs[-1][1]["_job_id"]

    app = client._transport.app  # type: ignore[attr-defined]
    sm = create_sessionmaker(app.state.engine)
    async with sm() as session:
        job = await session.get(ProcessingJob, uuid.UUID(job_id))
        assert job is not None
        job.state = JobState.RUNNING
        job.stage = "transcribe"
        await session.commit()

    response = await client.delete(f"/v1/projects/{pid}", headers=auth_headers)

    assert response.status_code == 204
    cancelled = (await client.get(f"/v1/jobs/{job_id}", headers=auth_headers)).json()
    assert cancelled["state"] == "running"
    assert cancelled["cancel_requested"] is True
    assert cancelled["detail"] == "Project deleted; stopping the process…"
    assert f"arq:job:{arq_id}" not in fake_pool.values
    assert arq_id not in fake_pool.queue_members["mtt:queue:fast"]
