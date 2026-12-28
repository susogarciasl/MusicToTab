"""Compara la partitura generada desde una interpretación MIDI con la partitura real (ASAP).

Uso: python tests/notation-evaluation/evaluate.py RUTA_ASAP [--split dev|test] [--limit N]

Entrada del sistema: las notas tal como se tocaron y los pulsos anotados. Se genera el MusicXML
completo y se lee con el mismo lector que la partitura real, así que mide lo que ve el músico.
Las obras (no las interpretaciones) se reparten en dev/test: los umbrales se ajustan sólo con dev.
"""

import argparse
import json
import sys
import zlib
from collections import Counter, defaultdict
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path

import mido
from music_schema import Provenance
from notation_engine import BeatGrid, PartSpec, events_to_musicxml, grid_events, quantize_notes

sys.path.insert(0, str(Path(__file__).parent))
from score_reader import ScoreMeasure, read_score  # noqa: E402

PROV = Provenance(model="asap", model_version="1", generated_at=datetime(2026, 1, 1, tzinfo=UTC))


def read_midi(path: Path) -> list[dict]:
    notes, active, now = [], defaultdict(list), 0.0
    for msg in mido.MidiFile(path):
        now += msg.time
        if msg.type == "note_on" and msg.velocity:
            active[msg.note].append((now, msg.velocity))
        elif msg.type in ("note_off", "note_on") and active[msg.note]:
            start, vel = active[msg.note].pop(0)
            end = max(now, start + 0.01)
            notes.append({"onset": start, "offset": end, "pitch_midi": msg.note, "velocity": vel})
    return sorted(notes, key=lambda n: (n["onset"], n["pitch_midi"]))


def generate(notes: list[dict], beats: list[float], downbeats: list[float], num: int) -> str:
    gaps = sorted(b - a for a, b in zip(beats, beats[1:], strict=False))
    grid = BeatGrid(beats, downbeats, 60.0 / gaps[len(gaps) // 2], num, 4)
    try:
        from notation_engine import notate_piano
    except ImportError:
        events = quantize_notes(notes, grid, "t", PROV)
    else:
        events = notate_piano(notes, grid, "t", PROV)
    return events_to_musicxml([PartSpec("piano", grid_events(grid, "t", PROV) + events)])


def compare(real: ScoreMeasure, made: ScoreMeasure, c: Counter) -> None:
    pool = [n for n in made.notes]
    for n in real.notes:
        near = [m for m in pool if m.pitch == n.pitch and abs(m.onset - n.onset) <= Fraction(1, 2)]
        if not near:
            continue
        m = min(near, key=lambda m: abs(m.onset - n.onset))
        pool.remove(m)
        c["pares"] += 1
        c["ataque"] += abs(m.onset - n.onset) < Fraction(1, 48)
        c["duracion"] += abs(m.duration - n.duration) < Fraction(1, 48)
        c["mano"] += min(m.staff, 2) == min(n.staff, 2)
    for side, s in (("real", real), ("gen", made)):
        c[f"{side}_compases"] += 1
        c[f"{side}_silencios"] += s.rests
        c[f"{side}_ligaduras"] += s.ties
        c[f"{side}_notas"] += len(s.notes)
        c[f"{side}_tresillos"] += sum(n.tuplet for n in s.notes)
        c[f"{side}_pentagramas"] += len(s.voices)
        c[f"{side}_voces"] += sum(len(v) for v in s.voices.values())


def evaluate_piece(root: Path, name: str, ann: dict, c: Counter) -> bool:
    sigs = {tuple(v)[0] for v in ann["perf_time_signatures"].values()}
    if len(sigs) != 1 or not ann.get("score_and_performance_aligned"):
        return False
    num, den = next(iter(sigs)).split("/")
    downs = ann["performance_downbeats"]
    if den != "4" or len(downs) < 8 or not isinstance(ann["downbeats_score_map"], list):
        return False
    beats = [b for b in ann["performance_beats"] if b >= downs[0] - 1e-6]
    notes = [n for n in read_midi(root / name) if n["onset"] >= downs[0] - 0.08]
    made = read_score(generate(notes, beats, downs, int(num)))
    real = read_score(str(root / Path(name).parent / "xml_score.musicxml"))
    # BeatGrid extrapola compases hacia el segundo cero: se compensa el desfase.
    period = sorted(b - a for a, b in zip(beats, beats[1:], strict=False))[len(beats) // 2]
    shift = -int(-max(0.0, downs[0]) // (period * int(num)))
    for i, number in enumerate(ann["downbeats_score_map"][: len(downs) - 1]):
        if isinstance(number, int) and number < len(real) and i + shift < len(made):
            compare(real[number], made[i + shift], c)
    return True


def report(c: Counter) -> dict[str, float]:
    out = {k: round(c[k] / max(1, c["pares"]), 3) for k in ("ataque", "duracion", "mano")}
    out["emparejadas"] = round(c["pares"] / max(1, c["real_notas"]), 3)
    for s in ("real", "gen"):
        m = max(1, c[f"{s}_compases"])
        out[f"{s}: silencios/compás"] = round(c[f"{s}_silencios"] / m, 2)
        out[f"{s}: ligaduras/compás"] = round(c[f"{s}_ligaduras"] / m, 2)
        out[f"{s}: voces/pentagrama"] = round(c[f"{s}_voces"] / max(1, c[f"{s}_pentagramas"]), 2)
        out[f"{s}: % tresillo"] = round(100 * c[f"{s}_tresillos"] / max(1, c[f"{s}_notas"]), 1)
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("asap", type=Path)
    ap.add_argument("--split", choices=("dev", "test"), default="dev")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    annotations = json.loads((args.asap / "asap_annotations.json").read_text())
    done, total, failed = set(), Counter(), 0
    for name, ann in sorted(annotations.items()):
        work = str(Path(name).parent)
        # Una interpretación por obra, para que no pese más la más grabada.
        if work in done or (zlib.crc32(work.encode()) % 2 == 0) != (args.split == "dev"):
            continue
        piece: Counter = Counter()
        try:
            if not evaluate_piece(args.asap, name, ann, piece):
                continue
        except (ValueError, IndexError) as error:
            failed += 1
            print(f"FALLO {name}: {error}", file=sys.stderr)
            continue
        if piece["pares"] < 0.5 * piece["real_notas"]:
            continue  # mapa de compases que no corresponde al MusicXML
        done.add(work)
        total.update(piece)
        if args.limit and len(done) >= args.limit:
            break
    print(f"obras: {len(done)}  fallos: {failed}  notas: {total['pares']}")
    for key, value in report(total).items():
        print(f"  {key:26} {value}")


if __name__ == "__main__":
    main()
