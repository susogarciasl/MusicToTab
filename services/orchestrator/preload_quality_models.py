"""Precarga y valida los pesos fijados del perfil quality durante el build de imagen."""

import argparse
import hashlib
import json
from importlib.metadata import version
from pathlib import Path
from urllib.request import Request, urlopen


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_pinned_asset(url: str, destination: Path, *, size: int, sha256: str) -> None:
    """Descarga atómica con tamaño y hash obligatorios; nunca acepta un fichero parcial."""
    if destination.is_file():
        if destination.stat().st_size == size and sha256_file(destination) == sha256:
            return
        destination.unlink()
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(destination.suffix + ".part")
    temporary.unlink(missing_ok=True)
    request = Request(url, headers={"User-Agent": "MusicToTab-model-preloader/1.0"})
    try:
        with urlopen(request, timeout=120) as response, temporary.open("wb") as output:
            while chunk := response.read(1024 * 1024):
                output.write(chunk)
        if temporary.stat().st_size != size:
            raise SystemExit(
                f"Tamaño inválido para {destination.name}: {temporary.stat().st_size} != {size}"
            )
        actual = sha256_file(temporary)
        if actual != sha256:
            raise SystemExit(f"Checksum inválido para {destination.name}: {actual} != {sha256}")
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--engine",
        choices=("all", "separation"),
        default="all",
    )
    args = parser.parse_args()

    lock = json.loads((Path(__file__).with_name("quality-models.lock.json")).read_text())
    resolved: dict[str, str] = {}
    if args.engine in {"all", "separation"}:
        from bs_roformer import ensure_model_assets

        roformer = lock["bs_roformer"]
        model_root = Path("/opt/mtt/models/bs-roformer")
        checkpoint, config = ensure_model_assets(roformer["slug"], models_dir=model_root)
        if checkpoint.stat().st_size != roformer["checkpoint_size"]:
            raise SystemExit(f"Tamaño inválido para {checkpoint.name}")
        for path, expected in (
            (checkpoint, roformer["checkpoint_sha256"]),
            (config, roformer["config_sha256"]),
        ):
            actual = sha256_file(path)
            if actual != expected:
                raise SystemExit(f"Checksum inválido para {path.name}: {actual} != {expected}")
        resolved.update(
            {
                "bs_roformer": version("bs-roformer-infer"),
                "torch": version("torch"),
                "checkpoint": str(checkpoint),
                "config": str(config),
            }
        )

        lead_rhythm = lock["lead_rhythm_guitar"]
        lead_rhythm_root = (
            Path("/opt/mtt/models/lead-rhythm-guitar") / lead_rhythm["slug"]
        )
        lead_rhythm_checkpoint = lead_rhythm_root / lead_rhythm["checkpoint"]
        lead_rhythm_config = lead_rhythm_root / lead_rhythm["config"]
        download_pinned_asset(
            lead_rhythm["checkpoint_url"],
            lead_rhythm_checkpoint,
            size=lead_rhythm["checkpoint_size"],
            sha256=lead_rhythm["checkpoint_sha256"],
        )
        download_pinned_asset(
            lead_rhythm["config_url"],
            lead_rhythm_config,
            size=lead_rhythm["config_size"],
            sha256=lead_rhythm["config_sha256"],
        )
        resolved.update(
            {
                "lead_rhythm_guitar": version("melband-roformer-infer"),
                "lead_rhythm_checkpoint": str(lead_rhythm_checkpoint),
                "lead_rhythm_config": str(lead_rhythm_config),
            }
        )

    if args.engine == "all":
        beats = lock["beat_this"]
        beats_checkpoint = Path("/opt/mtt/models/beat-this") / beats["checkpoint"]
        download_pinned_asset(
            beats["checkpoint_url"],
            beats_checkpoint,
            size=beats["checkpoint_size"],
            sha256=beats["checkpoint_sha256"],
        )
        resolved.update(
            {"beat_this": version("beat-this"), "beat_this_checkpoint": str(beats_checkpoint)}
        )

    manifest = {
        "lock": lock,
        "engine": args.engine,
        "resolved": resolved,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(manifest, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
