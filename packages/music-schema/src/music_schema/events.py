"""Esquema interno de eventos musicales (§8 del documento de diseño).

Es la fuente de verdad durante la edición: conserva tiempo absoluto,
confianza por dimensión y procedencia del modelo. MusicXML y MIDI son
formatos de exportación derivados, nunca la base operacional.
"""

from datetime import datetime
from enum import StrEnum
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class EventType(StrEnum):
    NOTE = "note"
    DRUM_HIT = "drum_hit"
    CHORD = "chord"
    TEMPO = "tempo"
    TIME_SIGNATURE = "time_signature"
    SECTION = "section"


class DrumClass(StrEnum):
    """Clases mínimas de batería (§7.4)."""

    KICK = "kick"
    SNARE = "snare"
    HIHAT_CLOSED = "hihat_closed"
    HIHAT_OPEN = "hihat_open"
    TOM_LOW = "tom_low"
    TOM_MID = "tom_mid"
    TOM_HIGH = "tom_high"
    CRASH = "crash"
    RIDE = "ride"


class WrittenDuration(StrEnum):
    WHOLE = "whole"
    HALF = "half"
    QUARTER = "quarter"
    EIGHTH = "eighth"
    SIXTEENTH = "sixteenth"
    THIRTY_SECOND = "thirty_second"


class Confidence(BaseModel):
    """Confianza por dimensión, en [0, 1]. Se muestra al usuario (§12.4)."""

    model_config = ConfigDict(extra="forbid")

    onset: float | None = Field(default=None, ge=0.0, le=1.0)
    pitch: float | None = Field(default=None, ge=0.0, le=1.0)
    duration: float | None = Field(default=None, ge=0.0, le=1.0)
    classification: float | None = Field(default=None, ge=0.0, le=1.0)


class NotationInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    voice: int = Field(default=1, ge=1)
    staff: int | None = Field(default=None, ge=1, le=2, description="Piano: 1 derecha, 2 izquierda")
    written_duration: WrittenDuration | None = None
    dots: int = Field(default=0, ge=0, le=2)
    tuplet: str | None = None
    duration_beats: float | None = Field(default=None, ge=0.0, description="Duración cuantizada")
    microtiming_offset_seconds: float | None = Field(
        default=None,
        ge=-2.0,
        le=2.0,
        description="Desplazamiento respecto al onset cuantizado; se conserva sólo si se solicita",
    )
    technique: str | None = None  # articulación: ghost, slide, hammer, pull… (§7.3, hipótesis)
    tie_start: bool = False
    tie_stop: bool = False


class TablatureInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    string: int = Field(ge=1, description="1 = cuerda más aguda")
    fret: int = Field(ge=0, description="0 = cuerda al aire")
    technique: str | None = None


class Provenance(BaseModel):
    """Qué modelo y artefacto generaron el evento (§14.2)."""

    model_config = ConfigDict(extra="forbid", protected_namespaces=())

    model: str
    model_version: str
    requested_profile: str | None = None
    effective_profile: str | None = None
    model_revision: str | None = None
    weights_sha256: str | None = None
    device: str | None = None
    parameters: dict[str, Any] | None = None
    source_asset_id: str | None = None
    generated_at: datetime | None = None


class MusicalEvent(BaseModel):
    """Nota, golpe, acorde, tempo o compás, alineado con el audio (§8.2)."""

    model_config = ConfigDict(extra="forbid")

    id: str
    track_id: str
    type: EventType
    time_seconds: float = Field(ge=0.0)
    duration_seconds: float = Field(default=0.0, ge=0.0)
    measure: int | None = Field(default=None, ge=0, description="0 = anacrusa (compás de entrada)")
    beat: float | None = Field(default=None, ge=0.0)

    # Notas y acordes
    pitch_midi: int | None = Field(default=None, ge=0, le=127)
    pitches_midi: list[int] | None = Field(default=None, description="Acordes: varias alturas")
    velocity: int | None = Field(default=None, ge=0, le=127)

    # Batería
    drum_class: DrumClass | None = None

    # Tempo y compás
    bpm: float | None = Field(default=None, gt=0.0)
    numerator: int | None = Field(default=None, ge=1)
    denominator: int | None = Field(default=None, ge=1)

    confidence: Confidence | None = None
    notation: NotationInfo | None = None
    tablature: TablatureInfo | None = None
    provenance: Provenance | None = None

    @model_validator(mode="after")
    def _validate_by_type(self) -> Self:
        match self.type:
            case EventType.NOTE:
                if self.pitch_midi is None:
                    raise ValueError("Un evento 'note' requiere pitch_midi")
            case EventType.CHORD:
                if not self.pitches_midi:
                    raise ValueError("Un evento 'chord' requiere pitches_midi")
                for p in self.pitches_midi:
                    if not 0 <= p <= 127:
                        raise ValueError(f"Altura MIDI fuera de rango: {p}")
            case EventType.DRUM_HIT:
                if self.drum_class is None:
                    raise ValueError("Un evento 'drum_hit' requiere drum_class")
            case EventType.TEMPO:
                if self.bpm is None:
                    raise ValueError("Un evento 'tempo' requiere bpm")
            case EventType.TIME_SIGNATURE:
                if self.numerator is None or self.denominator is None:
                    raise ValueError("Un evento 'time_signature' requiere numerator y denominator")
        return self
