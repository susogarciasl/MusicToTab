"""Almacén de artefactos: Azure Blob, S3 o ficheros locales (tests y servidor único)."""

import asyncio
import hashlib
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlparse

import jwt

from mtt_core.config import Settings


@dataclass
class ObjectInfo:
    size: int
    content_type: str | None


class Storage(Protocol):
    async def put_bytes(self, key: str, data: bytes, content_type: str | None = None) -> None: ...
    async def get_bytes(self, key: str) -> bytes: ...
    async def read_range(self, key: str, start: int, end: int) -> bytes: ...
    async def upload_file(self, path: Path, key: str, content_type: str | None = None) -> None: ...
    async def download_file(self, key: str, path: Path) -> None: ...
    async def head(self, key: str) -> ObjectInfo | None: ...
    async def presign_put(self, key: str, content_type: str | None = None) -> str: ...
    async def presign_get(self, key: str, filename: str | None = None) -> str: ...
    async def delete_object(self, key: str) -> bool: ...
    async def delete_prefix(self, prefix: str) -> int: ...


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class LocalStorage:
    """Claves → ficheros bajo un directorio raíz.

    Con `public_base` sirve también a un despliegue de un solo servidor sin MinIO: las URLs
    firmadas apuntan a la propia API (`/v1/storage/{token}`) y son relativas, así que valen con
    cualquier nombre por el que se entre. Sin él (tests) devuelve `local://clave`.
    """

    def __init__(
        self,
        root: Path,
        public_base: str | None = None,
        secret: str = "",
        presign_expire: int = 3600,
    ):
        self.root = Path(root)
        self.public_base = public_base.rstrip("/") if public_base is not None else None
        self.secret = secret
        self.presign_expire = presign_expire
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        p = (self.root / key).resolve()
        if self.root.resolve() not in p.parents and p != self.root.resolve():
            raise ValueError(f"Clave fuera del almacén: {key}")
        return p

    async def put_bytes(self, key: str, data: bytes, content_type: str | None = None) -> None:
        p = self._path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    async def get_bytes(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    async def read_range(self, key: str, start: int, end: int) -> bytes:
        with self._path(key).open("rb") as fh:
            fh.seek(start)
            return fh.read(end - start + 1)

    async def upload_file(self, path: Path, key: str, content_type: str | None = None) -> None:
        p = self._path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, p)

    async def download_file(self, key: str, path: Path) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self._path(key), path)

    async def head(self, key: str) -> ObjectInfo | None:
        p = self._path(key)
        if not p.is_file():
            return None
        return ObjectInfo(size=p.stat().st_size, content_type=None)

    def _sign(self, key: str, method: str, filename: str | None = None) -> str:
        if self.public_base is None:
            return f"local://{key}"
        payload = {
            "aud": "mtt-storage",
            "key": key,
            "method": method,
            "filename": filename,
            "exp": datetime.now(UTC) + timedelta(seconds=self.presign_expire),
        }
        return f"{self.public_base}/{jwt.encode(payload, self.secret, algorithm='HS256')}"

    def resolve_signed(self, token: str, method: str) -> tuple[Path, str | None]:
        """Ruta y nombre de descarga de una URL firmada; `PermissionError` si no es válida."""
        try:
            data = jwt.decode(token, self.secret, algorithms=["HS256"], audience="mtt-storage")
        except jwt.PyJWTError as exc:
            raise PermissionError("Invalid or expired link") from exc
        if data.get("method") != method:
            raise PermissionError("The link does not allow this operation")
        return self._path(data["key"]), data.get("filename")

    async def presign_put(self, key: str, content_type: str | None = None) -> str:
        return self._sign(key, "PUT")

    async def presign_get(self, key: str, filename: str | None = None) -> str:
        return self._sign(key, "GET", filename)

    async def delete_object(self, key: str) -> bool:
        p = self._path(key)
        if p.is_file():
            p.unlink()
            return True
        return False

    async def delete_prefix(self, prefix: str) -> int:
        p = self._path(prefix)
        if not p.exists():
            return 0
        if p.is_file():
            p.unlink()
            return 1
        count = sum(1 for _ in p.rglob("*") if _.is_file())
        shutil.rmtree(p)
        return count


class S3Storage:
    """MinIO / S3 mediante boto3 (síncrono) ejecutado en hilos."""

    def __init__(
        self,
        endpoint: str,
        access_key: str,
        secret_key: str,
        bucket: str,
        region: str = "us-east-1",
        public_endpoint: str | None = None,
        presign_expire: int = 3600,
        server_side_encryption: str | None = None,
    ):
        import boto3
        from botocore.config import Config

        cfg = Config(signature_version="s3v4", s3={"addressing_style": "path"})
        self.bucket = bucket
        self.presign_expire = presign_expire
        self.sse = server_side_encryption  # cifrado en reposo (SSE-S3), p. ej. "AES256"
        self._client: Any = boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name=region,
            config=cfg,
        )
        # Las URLs firmadas llevan el host en la firma: hace falta un cliente con el host público.
        self._public: Any = (
            boto3.client(
                "s3",
                endpoint_url=public_endpoint,
                aws_access_key_id=access_key,
                aws_secret_access_key=secret_key,
                region_name=region,
                config=cfg,
            )
            if public_endpoint and public_endpoint != endpoint
            else self._client
        )

    def ensure_bucket(self) -> None:
        try:
            self._client.head_bucket(Bucket=self.bucket)
        except Exception:
            self._client.create_bucket(Bucket=self.bucket)

    async def put_bytes(self, key: str, data: bytes, content_type: str | None = None) -> None:
        extra = {"ContentType": content_type} if content_type else {}
        if self.sse:
            extra["ServerSideEncryption"] = self.sse
        await asyncio.to_thread(
            self._client.put_object, Bucket=self.bucket, Key=key, Body=data, **extra
        )

    async def get_bytes(self, key: str) -> bytes:
        def _get() -> bytes:
            return self._client.get_object(Bucket=self.bucket, Key=key)["Body"].read()

        return await asyncio.to_thread(_get)

    async def read_range(self, key: str, start: int, end: int) -> bytes:
        def _get() -> bytes:
            obj = self._client.get_object(Bucket=self.bucket, Key=key, Range=f"bytes={start}-{end}")
            return obj["Body"].read()

        return await asyncio.to_thread(_get)

    async def upload_file(self, path: Path, key: str, content_type: str | None = None) -> None:
        args: dict[str, str] = {}
        if content_type:
            args["ContentType"] = content_type
        if self.sse:
            args["ServerSideEncryption"] = self.sse
        extra = {"ExtraArgs": args} if args else {}
        await asyncio.to_thread(self._client.upload_file, str(path), self.bucket, key, **extra)

    async def download_file(self, key: str, path: Path) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(self._client.download_file, self.bucket, key, str(path))

    async def head(self, key: str) -> ObjectInfo | None:
        def _head() -> ObjectInfo | None:
            try:
                r = self._client.head_object(Bucket=self.bucket, Key=key)
            except self._client.exceptions.ClientError as exc:
                if exc.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                    return None
                raise
            return ObjectInfo(size=int(r["ContentLength"]), content_type=r.get("ContentType"))

        return await asyncio.to_thread(_head)

    async def presign_put(self, key: str, content_type: str | None = None) -> str:
        params: dict[str, Any] = {"Bucket": self.bucket, "Key": key}
        if content_type:
            params["ContentType"] = content_type
        return await asyncio.to_thread(
            self._public.generate_presigned_url,
            "put_object",
            Params=params,
            ExpiresIn=self.presign_expire,
        )

    async def presign_get(self, key: str, filename: str | None = None) -> str:
        params: dict[str, Any] = {"Bucket": self.bucket, "Key": key}
        if filename:
            params["ResponseContentDisposition"] = f'attachment; filename="{filename}"'
        return await asyncio.to_thread(
            self._public.generate_presigned_url,
            "get_object",
            Params=params,
            ExpiresIn=self.presign_expire,
        )

    async def delete_object(self, key: str) -> bool:
        def _delete() -> bool:
            self._client.delete_object(Bucket=self.bucket, Key=key)
            return True

        return await asyncio.to_thread(_delete)

    async def delete_prefix(self, prefix: str) -> int:
        def _delete() -> int:
            deleted = 0
            paginator = self._client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix):
                keys = [{"Key": o["Key"]} for o in page.get("Contents", [])]
                if keys:
                    self._client.delete_objects(Bucket=self.bucket, Delete={"Objects": keys})
                    deleted += len(keys)
            return deleted

        return await asyncio.to_thread(_delete)


class AzureBlobStorage:
    """Azure Blob Storage con identidad administrada y SAS de delegación de usuario.

    El SDK se importa de forma perezosa: el perfil local CPU no necesita instalar dependencias
    Azure. Una cadena de conexión se admite para Azurite; en Azure real se usa
    ``DefaultAzureCredential`` y no se almacenan claves de cuenta.
    """

    def __init__(
        self,
        *,
        account_url: str | None,
        container: str,
        connection_string: str | None = None,
        presign_expire: int = 3600,
    ):
        try:
            from azure.identity.aio import DefaultAzureCredential
            from azure.storage.blob.aio import BlobServiceClient
        except ImportError as exc:  # pragma: no cover - sólo en el perfil cloud
            raise RuntimeError(
                "Azure Blob requiere azure-identity y azure-storage-blob; "
                "instala el grupo de dependencias 'azure'"
            ) from exc

        if not container:
            raise ValueError("El contenedor de Azure Blob no puede estar vacío")
        self.container = container
        self.presign_expire = presign_expire
        self._credential: Any | None = None
        self._account_key: str | None = None
        self._delegation_key: Any | None = None
        self._delegation_expiry: datetime | None = None
        self._delegation_lock = asyncio.Lock()

        if connection_string:
            self._service: Any = BlobServiceClient.from_connection_string(connection_string)
            fields = dict(
                part.split("=", 1)
                for part in connection_string.split(";")
                if "=" in part
            )
            self._account_key = fields.get("AccountKey")
            resolved_account_name = fields.get("AccountName") or self._service.account_name
        else:
            if not account_url:
                raise ValueError("Azure Blob requiere account_url o connection_string")
            self._credential = DefaultAzureCredential()
            self._service = BlobServiceClient(account_url=account_url, credential=self._credential)
            resolved_account_name = (
                self._service.account_name or urlparse(account_url).netloc.split(".")[0]
            )
        if not resolved_account_name:
            raise ValueError("No se pudo determinar el nombre de la cuenta de Azure Blob")
        self.account_name = str(resolved_account_name)
        self._container = self._service.get_container_client(container)

    async def ensure_ready(self) -> None:
        from azure.core.exceptions import ResourceExistsError

        try:
            await self._container.create_container()
        except ResourceExistsError:
            pass

    async def close(self) -> None:
        await self._service.close()
        if self._credential is not None:
            await self._credential.close()

    def _blob(self, key: str) -> Any:
        return self._container.get_blob_client(key)

    async def put_bytes(self, key: str, data: bytes, content_type: str | None = None) -> None:
        from azure.storage.blob import ContentSettings

        settings = ContentSettings(content_type=content_type) if content_type else None
        await self._blob(key).upload_blob(data, overwrite=True, content_settings=settings)

    async def get_bytes(self, key: str) -> bytes:
        stream = await self._blob(key).download_blob()
        return bytes(await stream.readall())

    async def read_range(self, key: str, start: int, end: int) -> bytes:
        stream = await self._blob(key).download_blob(offset=start, length=end - start + 1)
        return bytes(await stream.readall())

    async def upload_file(self, path: Path, key: str, content_type: str | None = None) -> None:
        from azure.storage.blob import ContentSettings

        settings = ContentSettings(content_type=content_type) if content_type else None
        with Path(path).open("rb") as data:
            await self._blob(key).upload_blob(data, overwrite=True, content_settings=settings)

    async def download_file(self, key: str, path: Path) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        stream = await self._blob(key).download_blob()
        with target.open("wb") as output:
            async for chunk in stream.chunks():
                output.write(chunk)

    async def head(self, key: str) -> ObjectInfo | None:
        from azure.core.exceptions import ResourceNotFoundError

        try:
            properties = await self._blob(key).get_blob_properties()
        except ResourceNotFoundError:
            return None
        content_type = getattr(properties.content_settings, "content_type", None)
        return ObjectInfo(size=int(properties.size), content_type=content_type)

    async def _user_delegation_key(self, expiry: datetime) -> Any:
        if self._account_key:
            return None
        async with self._delegation_lock:
            now = datetime.now(UTC)
            if (
                self._delegation_key is None
                or self._delegation_expiry is None
                or self._delegation_expiry <= now + timedelta(minutes=5)
            ):
                self._delegation_expiry = max(expiry, now + timedelta(hours=1))
                self._delegation_key = await self._service.get_user_delegation_key(
                    now - timedelta(minutes=5), self._delegation_expiry
                )
            return self._delegation_key

    async def _presign(
        self,
        key: str,
        *,
        write: bool,
        filename: str | None = None,
    ) -> str:
        from azure.storage.blob import BlobSasPermissions, generate_blob_sas

        expiry = datetime.now(UTC) + timedelta(seconds=self.presign_expire)
        delegation_key = await self._user_delegation_key(expiry)
        token = generate_blob_sas(
            account_name=self.account_name,
            container_name=self.container,
            blob_name=key,
            account_key=self._account_key,
            user_delegation_key=delegation_key,
            permission=(
                BlobSasPermissions(write=True, create=True)
                if write
                else BlobSasPermissions(read=True)
            ),
            expiry=expiry,
            content_disposition=f'attachment; filename="{filename}"' if filename else None,
        )
        return f"{self._blob(key).url}?{token}"

    async def presign_put(self, key: str, content_type: str | None = None) -> str:
        return await self._presign(key, write=True)

    async def presign_get(self, key: str, filename: str | None = None) -> str:
        return await self._presign(key, write=False, filename=filename)

    async def delete_object(self, key: str) -> bool:
        from azure.core.exceptions import ResourceNotFoundError

        try:
            await self._blob(key).delete_blob(delete_snapshots="include")
        except ResourceNotFoundError:
            return False
        return True

    async def delete_prefix(self, prefix: str) -> int:
        names = [blob.name async for blob in self._container.list_blobs(name_starts_with=prefix)]
        for offset in range(0, len(names), 32):
            batch = names[offset : offset + 32]
            await asyncio.gather(
                *(self._blob(name).delete_blob(delete_snapshots="include") for name in batch)
            )
        return len(names)


async def ensure_storage_ready(storage: Storage) -> None:
    ensure_ready = getattr(storage, "ensure_ready", None)
    if ensure_ready is not None:
        await ensure_ready()
        return
    ensure_bucket = getattr(storage, "ensure_bucket", None)
    if ensure_bucket is not None:
        await asyncio.to_thread(ensure_bucket)


async def close_storage(storage: Storage) -> None:
    close = getattr(storage, "close", None)
    if close is not None:
        result = close()
        if asyncio.iscoroutine(result):
            await result


def build_storage(settings: Settings) -> Storage:
    if settings.storage_backend == "local":
        return LocalStorage(
            Path(settings.local_storage_dir),
            public_base=settings.local_storage_public_base,
            secret=settings.jwt_secret,
            presign_expire=settings.presign_expire_seconds,
        )
    if settings.storage_backend == "azure_blob":
        return AzureBlobStorage(
            account_url=settings.azure_storage_account_url,
            container=settings.azure_storage_container,
            connection_string=settings.azure_storage_connection_string,
            presign_expire=settings.presign_expire_seconds,
        )
    storage = S3Storage(
        endpoint=settings.s3_endpoint,
        access_key=settings.s3_access_key,
        secret_key=settings.s3_secret_key,
        bucket=settings.s3_bucket,
        region=settings.s3_region,
        public_endpoint=settings.s3_public_endpoint,
        presign_expire=settings.presign_expire_seconds,
        server_side_encryption=settings.s3_server_side_encryption,
    )
    return storage
