"""Subida y descarga por URL firmada cuando los artefactos están en disco (sin MinIO/S3/Azure)."""

import mimetypes
import uuid
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.responses import FileResponse
from mtt_core.storage import LocalStorage

router = APIRouter(prefix="/v1/storage", tags=["storage"])


def _resolve(request: Request, token: str, method: str) -> tuple[Path, str | None]:
    storage = request.app.state.storage
    if not isinstance(storage, LocalStorage) or storage.public_base is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    try:
        return storage.resolve_signed(token, method)
    except (PermissionError, ValueError) as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc


@router.get("/{token}")
async def download(request: Request, token: str) -> FileResponse:
    path, filename = _resolve(request, token, "GET")
    if not path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "The file no longer exists")
    media_type = mimetypes.guess_type(filename or path.name)[0] or "application/octet-stream"
    return FileResponse(path, media_type=media_type, filename=filename)


@router.put("/{token}")
async def upload(request: Request, token: str) -> Response:
    path, _ = _resolve(request, token, "PUT")
    limit = request.app.state.settings.max_upload_bytes
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f"{path.name}.{uuid.uuid4().hex}.part")
    size = 0
    try:
        with partial.open("wb") as output:
            async for chunk in request.stream():
                size += len(chunk)
                if size > limit:
                    raise HTTPException(
                        status.HTTP_413_CONTENT_TOO_LARGE, "The file exceeds the size limit"
                    )
                output.write(chunk)
        partial.replace(path)
    finally:
        partial.unlink(missing_ok=True)
    return Response(status_code=status.HTTP_200_OK)
