"""Esquemas de entrada/salida de la API (§9)."""

from datetime import datetime
from typing import Annotated, Any, Literal

from notation_engine import MAX_SEMITONES
from pydantic import BaseModel, ConfigDict, Field, field_validator


class ProjectCreate(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    settings: dict[str, Any] = Field(default_factory=dict)
    rights_confirmed: bool = Field(
        description="The user confirms that they are authorized to process the audio (§13.3)"
    )
    training_consent: bool = Field(
        default=False,
        description="Explicit consent to use the audio for model improvement (§13.4). "
        "Defaults to False: the audio is not used for training.",
    )
    analytics_consent: bool = Field(
        default=False,
        description=(
            "Explicit consent for anonymous usage metrics. This excludes audio, text, "
            "musical positions, and user or project identifiers."
        ),
    )


class ProjectUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=255)
    settings: dict[str, Any] | None = None


class ProjectResponse(BaseModel):
    id: str
    title: str
    status: str
    is_demo: bool = False
    settings: dict[str, Any]
    created_at: datetime | None = None


class ProductEventRequest(BaseModel):
    name: Literal[
        "editor_opened",
        "first_useful_seconds",
        "events_edited",
        "measure_accepted",
        "review_item_accepted",
        "review_item_ignored",
    ]
    value: float = Field(default=1.0, ge=0.0, le=86400.0)
    score_version_id: str | None = None


class UploadRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=512)
    content_type: str
    size_bytes: int = Field(gt=0)


class UploadResponse(BaseModel):
    asset_id: str
    upload_url: str
    method: Literal["PUT"] = "PUT"
    headers: dict[str, str]
    expires_in: int


class RenditionRequest(BaseModel):
    # La versión para piano puede estar transportada y el reproductor sumar lo suyo.
    semitones: int = Field(default=0, ge=-2 * MAX_SEMITONES, le=2 * MAX_SEMITONES)
    tempo_percent: int = Field(default=100, ge=40, le=120)


class RenditionResponse(BaseModel):
    download_url: str


class WaveformResponse(BaseModel):
    step_seconds: float
    # dBFS de cada tramo.
    levels: list[int]


class AssetResponse(BaseModel):
    id: str
    kind: str
    status: str
    original_filename: str | None = None
    mime: str | None = None
    size_bytes: int | None = None
    hash: str | None = None
    duration_seconds: float | None = None
    sample_rate: int | None = None
    channels: int | None = None
    stem_name: str | None = None
    parent_asset_id: str | None = None
    meta: dict[str, Any] = Field(default_factory=dict)
    download_url: str | None = None


class InstrumentRequest(BaseModel):
    type: Literal["bass", "drums", "guitar", "piano"]
    tuning: list[str] | None = None
    capo: int = Field(default=0, ge=0, le=12)
    max_fret: int = Field(default=24, ge=1, le=30)
    fingering: Literal["compact", "timbre"] = "compact"
    difficulty: Literal["basic", "intermediate", "literal"] = "literal"
    detail: str | None = None
    options: dict[str, Any] = Field(default_factory=dict)
    min_stem_energy_ratio: float = Field(default=0.001, ge=0.0, le=1.0)
    min_stem_rms: float = Field(default=0.0005, ge=0.0, le=1.0)
    force_transcription: bool = False


class SeparationOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    overlap: float = Field(default=0.25, ge=0.1, le=0.5)


class SeparationRequest(BaseModel):
    audio_asset_id: str
    separation_profile: Literal["quality"] = "quality"
    allow_fallback: Literal[False] = False
    separation_options: SeparationOptions = Field(default_factory=SeparationOptions)


class GuitarSeparationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    audio_asset_id: str


Meter = Literal["auto", "4/4", "3/4", "6/8", "5/4", "7/4"]


class NotationOptions(BaseModel):
    quantization: Literal["adaptive", "straight", "triplets"] = "adaptive"
    preserve_microtiming: bool = False
    meter: Meter = "auto"


class MeterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    meter: Meter


class TranscriptionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    audio_asset_id: str
    mode: Literal["literal", "arrangement"] = "literal"
    transcription_engine: Literal["muscriptor"] = "muscriptor"
    transcription_backend: Literal["muscriptor", "high_resolution_piano"] = "muscriptor"
    instruments: list[InstrumentRequest] = Field(default_factory=list)
    separation_profile: Literal["fast", "quality"] | None = None
    allow_fallback: bool = Field(
        default=False,
        description=(
            "Explicitly allows falling back to fast when the requested profile is unavailable"
        ),
    )
    separation_options: SeparationOptions = Field(default_factory=SeparationOptions)
    notation: NotationOptions = Field(default_factory=NotationOptions)
    segment: tuple[float, float] | None = None


class JobResponse(BaseModel):
    job_id: str
    project_id: str
    kind: str
    state: str
    cancel_requested: bool = False
    stage: str | None
    detail: str | None = None
    progress: int
    retries: int
    error: str | None
    label: str = ""
    plan: dict[str, Any] | None = None
    estimated_stages: list[str]
    stage_results: dict[str, Any]
    compute_boot_id: str | None = None
    compute_phase: str | None = None
    compute_timeline: list[dict[str, Any]] = Field(default_factory=list)
    events_url: str
    created_at: datetime | None = None
    updated_at: datetime | None = None


class ScoreVersionResponse(BaseModel):
    id: str
    revision: int
    parent_id: str | None
    created_by: str
    parameters: dict[str, Any]
    job_id: str | None
    created_at: datetime | None = None
    n_events: int = 0


class TrackUpdate(BaseModel):
    tuning: list[str] | None = None
    instrument: (
        Literal[
            "piano",
            "acoustic_piano",
            "electric_piano",
            "chromatic_percussion",
            "organ",
            "guitar",
            "acoustic_guitar",
            "clean_electric_guitar",
            "distorted_electric_guitar",
            "bass",
            "acoustic_bass",
            "electric_bass",
            "violin",
            "viola",
            "cello",
            "contrabass",
            "orchestral_harp",
            "timpani",
            "string_ensemble",
            "synth_strings",
            "voice",
            "orchestra_hit",
            "trumpet",
            "trombone",
            "tuba",
            "french_horn",
            "brass_section",
            "soprano_sax",
            "alto_sax",
            "tenor_sax",
            "baritone_sax",
            "oboe",
            "english_horn",
            "bassoon",
            "clarinet",
            "flutes",
            "synth_lead",
            "synth_pad",
            "drums",
        ]
        | None
    ) = None
    display_name: str | None = Field(default=None, min_length=1, max_length=255)

    @field_validator("display_name")
    @classmethod
    def normalize_display_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("The track name cannot be empty")
        return normalized


class TrackResponse(BaseModel):
    id: str
    source_instrument: str | None
    instrument: str
    display_name: str | None
    source_type: str
    tuning: list[str] | None
    model_ref: str | None
    versions: list[ScoreVersionResponse]
    # Versión para piano hecha con unas notas que ya se han cambiado.
    outdated: bool = False


class EventEdit(BaseModel):
    """Operación de edición sobre un evento, identificada por su clave estable (§8.3, F2.9)."""

    op: Literal["update", "insert", "delete"]
    key: str | None = None  # requerido en update/delete; opcional en insert (se genera)
    fields: dict[str, Any] = Field(default_factory=dict)


class EditEventsRequest(BaseModel):
    base_revision: int = Field(description="Revisión sobre la que se edita (control optimista)")
    operations: list[EventEdit] = Field(min_length=1)
    author: str | None = None


class RegenerateRequest(BaseModel):
    start_seconds: float = Field(ge=0.0)
    end_seconds: float = Field(gt=0.0)
    separation_profile: Literal["fast", "quality"] | None = None
    allow_fallback: bool = False
    separation_options: SeparationOptions = Field(default_factory=SeparationOptions)
    notation: NotationOptions | None = None


Semitones = Annotated[int, Field(ge=-MAX_SEMITONES, le=MAX_SEMITONES)]


class ArrangementRequest(BaseModel):
    """Qué toca cada mano, de dónde sale la melodía y con qué dificultad."""

    left: Literal["original", "bass", "root", "octaves", "octaves_chords", "arpeggio"] = (
        "octaves_chords"
    )
    right: Literal["original", "melody", "melody_chords", "chords"] = "melody_chords"
    chords: Literal["original", "standard", "simple"] = "standard"
    melody: Literal["none", "voice", "guitar", "voice_guitar"] = "voice"
    level: Literal["easy", "medium", "hard", "original"] = "medium"
    semitones: Semitones = 0
    tempo: Literal["auto", "keep", "half"] = "auto"
    meter: Meter = "auto"
    name: str | None = Field(default=None, max_length=200)


NoteSource = Literal[
    "mix", "vocals", "piano", "bass", "drums", "guitar", "lead_guitar", "rhythm_guitar", "other"
]


class WantRequest(BaseModel):
    """Lo que se quiere conseguir. Los pasos que faltan los calcula la API."""

    model_config = ConfigDict(extra="forbid")

    goal: Literal["piano", "notes", "stems", "meter"]
    # notes: de dónde salen; de la mezcla vienen todos los instrumentos a la vez.
    source: NoteSource = "mix"
    backend: Literal["muscriptor", "high_resolution_piano"] = "muscriptor"
    meter: Meter = "auto"
    # stems
    split_guitars: bool = False
    # piano
    arrangement: ArrangementRequest | None = None
    track_id: str | None = Field(default=None, description="Versión para piano que se cambia")
    use_vocals: bool = Field(default=True, description="Separar la voz para sacar la melodía")
    piano_source: Literal["mix", "stem"] = "mix"
    redo: bool = Field(default=False, description="Repetirlo aunque ya esté hecho")


class PlanStep(BaseModel):
    kind: str
    label: str
    status: Literal["done", "queued", "todo"]
    seconds: int | None = None
    replaces: list[str] = Field(default_factory=list)


class PlanResponse(BaseModel):
    steps: list[PlanStep]
    # Ya está todo: solo se haría algo con `redo`.
    complete: bool
    # Suma de lo que falta, incluida la cola; None si no hay historial con el que calcularla.
    seconds: int | None
    # Con otra cosa en marcha, empieza cuando acabe.
    waits: bool


class WantResponse(BaseModel):
    plan_id: str | None
    jobs: list[JobResponse]


class ExportRequest(BaseModel):
    format: Literal["midi", "musicxml"] = "midi"
    quantized: bool = True
    color_by_confidence: bool = False
    include_tab: bool = True
    semitones: Semitones = 0


class ExportResponse(BaseModel):
    id: str
    format: str
    status: str
    score_version_id: str | None
    checksum: str | None
    download_url: str | None = None
    created_at: datetime | None = None
