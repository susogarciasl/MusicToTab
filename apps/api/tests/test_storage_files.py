import httpx
import pytest
from api.main import create_app
from mtt_core.config import Settings
from mtt_core.storage import LocalStorage

SECRET = "x" * 40


@pytest.fixture
def app(tmp_path):
    settings = Settings(
        database_url="sqlite+aiosqlite:///:memory:", jwt_secret=SECRET, max_upload_bytes=100
    )
    return create_app(settings, LocalStorage(tmp_path, "/v1/storage", SECRET))


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_signed_upload_download_and_range(app):
    storage = app.state.storage
    async with _client(app) as client:
        put = await storage.presign_put("projects/a/song.mp3")
        assert (await client.put(put, content=b"0123456789")).status_code == 200
        get = await storage.presign_get("projects/a/song.mp3", filename="song.mp3")
        full = await client.get(get)
        assert full.content == b"0123456789"
        assert full.headers["content-type"] == "audio/mpeg"
        part = await client.get(get, headers={"Range": "bytes=2-4"})
        assert (part.status_code, part.content) == (206, b"234")


async def test_links_are_limited_to_their_operation_and_size(app):
    storage = app.state.storage
    async with _client(app) as client:
        get = await storage.presign_get("projects/a/song.mp3")
        assert (await client.put(get, content=b"x")).status_code == 403
        assert (await client.get(get + "x")).status_code == 403
        put = await storage.presign_put("projects/a/big.mp3")
        assert (await client.put(put, content=b"x" * 101)).status_code == 413
        assert await storage.head("projects/a/big.mp3") is None
        outside = await storage.presign_get("../../etc/passwd")
        assert (await client.get(outside)).status_code == 403


async def test_without_public_base_there_is_no_route(tmp_path):
    app = create_app(Settings(jwt_secret=SECRET), LocalStorage(tmp_path))
    async with _client(app) as client:
        assert (await client.get("/v1/storage/abc")).status_code == 404
