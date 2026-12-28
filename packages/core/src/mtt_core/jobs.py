"""Máquina de estados, etapas y clasificación de errores de los trabajos (§10)."""

import hashlib
import json
from enum import StrEnum
from typing import Any


class JobState(StrEnum):
    CREATED = "created"
    # Paso de un encargo que espera a que acabe el anterior; aún no está en ninguna cola.
    PENDING = "pending"
    QUEUED = "queued"
    WAITING_FOR_COMPUTE = "waiting_for_compute"
    RUNNING = "running"
    RETRYING = "retrying"
    REVIEWABLE = "reviewable"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_STATES = {JobState.COMPLETED, JobState.FAILED, JobState.CANCELLED}

# Banda reservada al arranque y precarga de la capacidad elástica.
COMPUTE_PREPARATION_END_PROGRESS = 15

STAGES: tuple[str, ...] = (
    "preprocess",
    "separate",
    "analyze",
    "transcribe",
    "postprocess",
    "publish",
)

SEPARATION_STAGES: tuple[str, ...] = (
    "preprocess",
    "separate",
)

GUITAR_SEPARATION_STAGES: tuple[str, ...] = (
    "preprocess",
    "separate",
)


# Reescribir las transcripciones con otro compás desde las notas guardadas.
RENOTATION = "renotation"
RENOTATION_STAGES: tuple[str, ...] = (
    "postprocess",
    "publish",
)


# Escribir una versión para piano. Lo hace la API en segundos, no pasa por los workers.
ARRANGEMENT = "arrangement"
ARRANGEMENT_STAGES: tuple[str, ...] = ("arrange",)


def stages_for_job(kind: str) -> tuple[str, ...]:
    """Etapas visibles y ejecutables para cada funcionalidad de producto."""
    if kind == RENOTATION:
        return RENOTATION_STAGES
    if kind == ARRANGEMENT:
        return ARRANGEMENT_STAGES
    return SEPARATION_STAGES if kind in {"separation", "guitar_separation"} else STAGES


def next_stage(stage: str, stages: tuple[str, ...] = STAGES) -> str | None:
    idx = stages.index(stage)
    return stages[idx + 1] if idx + 1 < len(stages) else None


def stage_progress(stage: str, stages: tuple[str, ...] = STAGES) -> int:
    """Progreso (0-100) al completar la etapa dada."""
    return int(round((stages.index(stage) + 1) * 100 / len(stages)))


class PipelineError(Exception):
    retryable: bool = False
    kind: str = "pipeline_error"


class RetryableError(PipelineError):
    """Error transitorio (red, infraestructura): reintento exponencial (§10.2)."""

    retryable = True
    kind = "transient"


class ResourceExhaustedError(RetryableError):
    """Falta de memoria: reprogramar con segmentación menor (§10.2)."""

    kind = "resource_exhausted"


class InvalidInputError(PipelineError):
    """Audio corrupto o sin señal útil: fallo no recuperable con diagnóstico (§10.2)."""

    kind = "invalid_input"


class ModelOutputError(PipelineError):
    """Salida inválida del modelo: conservar diagnóstico (§10.2)."""

    kind = "model_output"


class ModelUnavailablePipelineError(PipelineError):
    """El perfil solicitado no está desplegado; no es un error transitorio ni de datos."""

    kind = "model_unavailable"


def classify_error(exc: BaseException) -> tuple[bool, str]:
    """Devuelve (reintentable, tipo) para cualquier excepción de una etapa."""
    if isinstance(exc, PipelineError):
        return exc.retryable, exc.kind
    if isinstance(exc, MemoryError):
        return True, "resource_exhausted"
    if isinstance(exc, ConnectionError | TimeoutError):
        return True, "transient"
    if isinstance(exc, OSError):
        # Errores de red/almacenamiento suelen ser transitorios; ficheros corruptos no.
        return True, "transient"
    return False, "unexpected"


def backoff_seconds(retries: int, base: float = 5.0, cap: float = 300.0) -> float:
    return float(min(cap, base * (2 ** max(0, retries - 1))))


def stage_key(stage: str, inputs: dict[str, Any]) -> str:
    """Clave de idempotencia: artefacto de entrada + modelo + versión + parámetros (§10.1)."""
    canonical = json.dumps({"stage": stage, **inputs}, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
