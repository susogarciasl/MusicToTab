from functools import lru_cache
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

MUSCRIPTOR_MODEL = "medium"


class Settings(BaseSettings):
    """Configuración compartida por API y workers. Prefijo de entorno: MTT_."""

    model_config = SettingsConfigDict(env_prefix="MTT_", env_file=".env", extra="ignore")

    environment: str = "local"
    database_url: str = "postgresql+asyncpg://mtt:mtt@localhost:5432/mtt"
    # Local conserva Redis/ARQ. El despliegue Azure de una sola GPU puede usar PostgreSQL como
    # cola autoritativa y evitar un Redis Enterprise desproporcionado para pruebas preliminares.
    queue_backend: Literal["redis", "database"] = "redis"
    redis_url: str = "redis://localhost:6379/0"
    jwt_secret: str = "dev-secret-change-me-in-any-real-environment"
    # La sesión web dura un día completo; la cookie y el JWT comparten esta caducidad.
    jwt_expire_minutes: int = 24 * 60
    auth_cookie_name: str = "mtt_session"
    csrf_cookie_name: str = "mtt_csrf"
    # Bypass reversible sólo para pruebas locales. Las rutas siguen usando un propietario técnico
    # único para conservar integridad referencial, pero no exigen cookie, token ni CSRF.
    auth_disabled: bool = False
    auth_disabled_user_email: str = "dev@example.com"
    # Google Identity Services entrega un ID token al navegador; la API valida su firma,
    # audiencia y correo verificado antes de crear la sesión propia de MusicToTab.
    google_client_id: str | None = None
    # El acceso al panel de actividad exige además una identidad Google vinculada.
    admin_google_email: str = "jgarciasanluis@gmail.com"
    cookie_secure: bool = False
    cookie_samesite: Literal["lax", "strict", "none"] = "lax"
    log_level: str = "INFO"
    cors_origins: list[str] = ["http://localhost:3000"]

    # Almacenamiento de artefactos (ADR-0004)
    storage_backend: Literal["s3", "local", "azure_blob"] = "s3"
    local_storage_dir: str = "./data/storage"
    # Ruta pública de `/v1/storage` vista por el navegador (p. ej. "/api/v1/storage").
    local_storage_public_base: str | None = None
    s3_endpoint: str = "http://localhost:9000"
    s3_public_endpoint: str | None = None  # host que verá el navegador en URLs firmadas
    s3_access_key: str = "minio"
    s3_secret_key: str = "minio12345"
    s3_bucket: str = "mtt-artifacts"
    s3_region: str = "us-east-1"
    presign_expire_seconds: int = 3600
    s3_server_side_encryption: str | None = None  # p. ej. "AES256" (SSE-S3) para cifrado en reposo
    # Azure Blob: en Azure se usa identidad administrada; la cadena de conexión sólo facilita
    # pruebas con Azurite o una migración controlada. Nunca es obligatoria en producción.
    azure_storage_account_url: str | None = None
    azure_storage_container: str = "mtt-artifacts"
    azure_storage_connection_string: str | None = None

    # Retención y privacidad (§13.2, §13.4)
    retention_derived_days: int = 0  # 0 = sin caducidad; >0 caduca stems/previews/exports
    retention_original_days: int = 0  # 0 = conservar el audio original mientras exista el proyecto
    allow_training_default: bool = False  # el audio no se usa para entrenar salvo consentimiento

    # Límites de ingesta (§13.1)
    max_upload_bytes: int = 200 * 1024 * 1024
    max_duration_seconds: float = 15 * 60
    allowed_mime_types: list[str] = ["audio/mpeg", "audio/wav", "audio/x-wav", "audio/flac"]

    # Procesamiento
    default_separation_profile: str = "fast"  # "fast" (pruebas) | "quality" (BS-RoFormer)
    # Debe activarse únicamente cuando el despliegue tiene un worker quality precalentado.
    # El fallback sigue siendo una decisión explícita de cada petición.
    quality_profile_enabled: bool = False
    compute_backend: Literal["cpu", "cuda", "auto"] = "cpu"
    # `webhook` activa una VM mediante un controlador. `serverless` deja la activación al
    # escalador de la plataforma (por ejemplo KEDA en Azure Container Apps), pero conserva
    # WAITING_FOR_COMPUTE y los callbacks de progreso. `none` mantiene el perfil CPU local.
    compute_control_backend: Literal["none", "webhook", "serverless"] = "none"
    compute_control_url: str | None = None
    compute_control_token: str | None = None
    # URL del callback protegido de la API. El worker GPU informa aquí del arranque y precarga.
    # Es opcional para el perfil local; Azure lo configura en la VM acelerada.
    compute_status_url: str | None = None
    compute_control_timeout_seconds: float = Field(default=5.0, gt=0.0, le=30.0)
    compute_reconcile_interval_seconds: float = Field(default=30.0, ge=5.0, le=300.0)
    compute_idle_seconds: int = Field(default=300, ge=60, le=3600)
    cpu_threads: int = Field(default=0, ge=0)  # 0 = todos los cores asignados al proceso
    job_max_retries: int = 3
    worker_job_timeout_seconds: int = Field(default=7500, ge=60, le=24 * 60 * 60)
    worker_stage_stale_seconds: int = Field(default=180, ge=60, le=3600)
    work_dir: str = "./data/work"

    # Transcripción directa multipista (ADR-0015). MuScriptor vive en un proceso aislado para
    # no mezclar su grafo de dependencias/pesos con el worker principal. En este equipo se
    # ejecuta en CPU local y CUDA en el despliegue. Se usa únicamente el modelo medium para
    # ofrecer un comportamiento y un coste predecibles en ambos entornos.
    muscriptor_enabled: bool = False
    muscriptor_base_url: str = "http://127.0.0.1:8222"
    muscriptor_device: Literal["cpu", "cuda", "auto"] = "cpu"
    # Evita que una lectura de capacidades despierte una GPU serverless sólo para sondearla.
    # El coordinador que procesa MuScriptor sigue esperando explícitamente su endpoint.
    muscriptor_capability_probe_enabled: bool = True
    muscriptor_timeout_seconds: float = Field(default=7200.0, gt=0.0)
    muscriptor_startup_timeout_seconds: float = Field(default=900.0, ge=30.0, le=3600.0)

    # Inferencia GPU remota. El coordinador conserva PostgreSQL y Azure Blob; únicamente envía
    # el WAV normalizado al servicio acelerado y recibe sus resultados. Vacío mantiene el flujo
    # local/VM existente, por lo que el desarrollo CPU no depende de Google Cloud.
    remote_separation_base_url: str | None = None
    remote_gpu_token: str | None = None

    @property
    def elastic_compute_enabled(self) -> bool:
        return self.compute_control_backend != "none"

    @model_validator(mode="after")
    def validate_deployed_security(self) -> "Settings":
        """Falla pronto si un entorno real arranca con secretos o transporte de desarrollo."""
        if self.environment.lower() in {"local", "test", "dev", "development"}:
            return self

        errors: list[str] = []
        if self.auth_disabled:
            errors.append("MTT_AUTH_DISABLED sólo se permite en entornos locales o de prueba")
        if self.jwt_secret == "dev-secret-change-me-in-any-real-environment" or len(
            self.jwt_secret
        ) < 32:
            errors.append("MTT_JWT_SECRET debe ser único y tener al menos 32 caracteres")
        if not self.cookie_secure:
            errors.append("MTT_COOKIE_SECURE debe estar activado")
        if any(not origin.startswith("https://") for origin in self.cors_origins):
            errors.append("todos los MTT_CORS_ORIGINS deben usar HTTPS")
        if self.queue_backend == "redis" and not self.redis_url.startswith("rediss://"):
            errors.append("MTT_REDIS_URL debe usar rediss://")
        if "ssl=" not in self.database_url and "sslmode=" not in self.database_url:
            errors.append("MTT_DATABASE_URL debe exigir TLS mediante ssl/sslmode")
        if self.retention_derived_days <= 0:
            errors.append("MTT_RETENTION_DERIVED_DAYS debe definir una caducidad positiva")
        if self.storage_backend == "s3":
            if not self.s3_endpoint.startswith("https://"):
                errors.append("MTT_S3_ENDPOINT debe usar HTTPS")
            if (self.s3_access_key, self.s3_secret_key) == ("minio", "minio12345"):
                errors.append("las credenciales S3 de desarrollo no son válidas")
            if not self.s3_server_side_encryption:
                errors.append("MTT_S3_SERVER_SIDE_ENCRYPTION debe estar configurado")
        if self.storage_backend == "azure_blob":
            if not self.azure_storage_account_url or not self.azure_storage_account_url.startswith(
                "https://"
            ):
                errors.append("MTT_AZURE_STORAGE_ACCOUNT_URL debe usar HTTPS")
            if not self.azure_storage_container:
                errors.append("MTT_AZURE_STORAGE_CONTAINER debe estar configurado")
            if self.azure_storage_connection_string:
                errors.append(
                    "MTT_AZURE_STORAGE_CONNECTION_STRING no se admite en producción; "
                    "usa identidad administrada"
                )
        if self.compute_control_backend in {"webhook", "serverless"}:
            if self.compute_control_backend == "webhook" and (
                not self.compute_control_url or not self.compute_control_url.startswith("https://")
            ):
                errors.append("MTT_COMPUTE_CONTROL_URL debe usar HTTPS")
            if not self.compute_control_token or len(self.compute_control_token) < 24:
                errors.append(
                    "MTT_COMPUTE_CONTROL_TOKEN debe ser un secreto de al menos 24 caracteres"
                )
            if not self.quality_profile_enabled:
                errors.append("el cómputo elástico requiere MTT_QUALITY_PROFILE_ENABLED")
            if self.compute_backend != "cuda":
                errors.append("el cómputo elástico de Azure requiere MTT_COMPUTE_BACKEND=cuda")
        if self.compute_status_url and not self.compute_status_url.startswith("https://"):
            errors.append("MTT_COMPUTE_STATUS_URL debe usar HTTPS")
        if self.remote_separation_base_url:
            if not self.remote_separation_base_url.startswith("https://"):
                errors.append("MTT_REMOTE_SEPARATION_BASE_URL debe usar HTTPS")
            if not self.remote_gpu_token or len(self.remote_gpu_token) < 24:
                errors.append("MTT_REMOTE_GPU_TOKEN debe ser un secreto de al menos 24 caracteres")
        if self.compute_backend == "cuda" and self.muscriptor_enabled:
            if self.muscriptor_device == "cpu":
                errors.append("MuScriptor debe usar cuda o auto en un despliegue CUDA")
        if errors:
            raise ValueError("Configuración insegura para entorno desplegado: " + "; ".join(errors))
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
