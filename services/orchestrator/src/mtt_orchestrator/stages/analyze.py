"""Etapa 4 — Rejilla musical (§5.1): pulsos, downbeats, tempo, compás, tonalidad, afinación."""

import asyncio
from typing import Any

from model_adapters.analysis import neural_beats
from model_adapters.analysis.harmony import estimate_key
from model_adapters.analysis.rhythm import MODEL_VERSION, analyze_rhythm
from model_adapters.audio import load_audio
from mtt_core.jobs import InvalidInputError
from observability import get_logger

from mtt_orchestrator.pipeline import StageContext, StageSpec, register_stage
from mtt_orchestrator.stages.common import download_asset, get_asset, object_key, put_json

log = get_logger("orchestrator.analyze")

ANALYSIS_SR = 22050
MIN_RHYTHM_STEM_ENERGY_RATIO = 0.001
MIN_RHYTHM_STEM_RMS = 0.0005
RHYTHM_STEM_PRIORITY = ("drums", "piano", "guitar", "bass")


async def key_inputs(ctx: StageContext) -> dict[str, Any]:
    # Clave sobre el audio original + perfil de separación (independiente de IDs de trabajo, F2.14).
    from mtt_orchestrator.stages.common import separation_profile, transcription_engine

    return {
        "original": ctx.params["audio_asset_id"],
        "transcription_engine": transcription_engine(ctx),
        "separation_profile": separation_profile(ctx),
        "model_version": MODEL_VERSION,
        "beats": neural_beats.MODEL_NAME if neural_beats.available() else "librosa",
        "version": "analyze-3-meter",
    }


def select_rhythm_source(separation: dict[str, Any]) -> str | None:
    """Elige un stem rítmico con señal real; ``None`` significa usar la mezcla."""
    stems = separation.get("stems", {})
    metrics = separation.get("metrics", {})
    for stem_name in RHYTHM_STEM_PRIORITY:
        stem_metrics = metrics.get(stem_name, {})
        energy_ratio = stem_metrics.get("energy_ratio")
        rms = stem_metrics.get("rms")
        if (
            stem_name in stems
            and isinstance(energy_ratio, (int, float))
            and isinstance(rms, (int, float))
            and float(energy_ratio) > MIN_RHYTHM_STEM_ENERGY_RATIO
            and float(rms) > MIN_RHYTHM_STEM_RMS
        ):
            return stem_name
    return None


def _analyze(mix_path: str, rhythm_path: str | None, rhythm_source: str) -> dict[str, Any]:
    mix, sr = load_audio(mix_path, target_sr=ANALYSIS_SR, mono=True)
    rhythm_audio = None
    if rhythm_path:
        rhythm_audio, _ = load_audio(rhythm_path, target_sr=ANALYSIS_SR, mono=True)
    rhythm = None
    if neural_beats.available():
        try:
            rhythm = neural_beats.analyze_beats(mix[0], sr)
            rhythm_source = "mix"
        except Exception as exc:  # sin compás detectado, pero la transcripción sigue
            log.warning("analyze.neural_beats_failed", error=str(exc))
    if rhythm is None:
        rhythm = analyze_rhythm(
            mix[0], sr, percussive=rhythm_audio[0] if rhythm_audio is not None else None
        )
    if len(rhythm.beats) < 2:
        raise InvalidInputError("No beats were detected: the audio has no analyzable rhythm")
    key = estimate_key(mix[0], sr)
    return {
        "rhythm": rhythm.to_dict(),
        "rhythm_source": rhythm_source,
        "key": key.to_dict(),
    }


async def run(ctx: StageContext) -> dict[str, Any]:
    normalized = await get_asset(ctx, ctx.results["preprocess"]["normalized_asset_id"])
    mix_path = await download_asset(ctx, normalized, "normalized.wav")
    separation = ctx.results["separate"]
    selected_source = select_rhythm_source(separation)
    rhythm_path = None
    if selected_source:
        stem_id = separation["stems"][selected_source]
        rhythm_path = await download_asset(
            ctx, await get_asset(ctx, stem_id), f"rhythm-{selected_source}.wav"
        )
    await ctx.check_cancelled()
    analysis = await asyncio.to_thread(
        _analyze,
        str(mix_path),
        str(rhythm_path) if rhythm_path else None,
        selected_source or "mix",
    )
    key = await put_json(
        ctx, object_key(ctx.project.id, "jobs", str(ctx.job.id), "analysis.json"), analysis
    )
    rhythm = analysis["rhythm"]
    return {
        "analysis_key": key,
        "tempo_bpm": rhythm["tempo_bpm"],
        "numerator": rhythm["numerator"],
        "denominator": rhythm["denominator"],
        "n_beats": len(rhythm["beats"]),
        "beat_confidence": rhythm["beat_confidence"],
        "rhythm_source": analysis["rhythm_source"],
        "key": analysis["key"],
    }


register_stage(StageSpec("analyze", key_inputs, run))
