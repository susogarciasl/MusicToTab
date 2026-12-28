"""Lector mínimo de MusicXML para comparar partituras (reales y generadas) con la misma vara.

Devuelve, por número de compás, las notas con ataque y duración en negras (ligaduras ya sumadas),
el pentagrama (1 = derecha, 2 = izquierda) y recuentos de grafía: silencios, ligaduras, voces.
"""

from collections import defaultdict
from dataclasses import dataclass, field
from fractions import Fraction
from xml.etree import ElementTree as ET

STEP = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}


@dataclass
class ScoreNote:
    onset: Fraction  # negras desde el inicio del compás
    duration: Fraction  # negras, sumando ligaduras
    pitch: int
    staff: int
    voice: str
    tuplet: bool


@dataclass
class ScoreMeasure:
    index: int
    length: Fraction = Fraction(0)
    nominal: Fraction = Fraction(4)
    notes: list[ScoreNote] = field(default_factory=list)
    rests: int = 0
    rest_types: list[str] = field(default_factory=list)
    ties: int = 0
    heads: int = 0
    types: list[str] = field(default_factory=list)
    voices: dict[int, set[str]] = field(default_factory=lambda: defaultdict(set))


def _pitch(note: ET.Element) -> int:
    p = note.find("pitch")
    assert p is not None
    alter = int(float(p.findtext("alter") or 0))
    return 12 * (int(p.findtext("octave") or 4) + 1) + STEP[p.findtext("step") or "C"] + alter


def read_score(source: str) -> list[ScoreMeasure]:
    """`source`: ruta o texto XML. Varias partes de un pentagrama cuentan como pentagramas."""
    root = ET.fromstring(source) if source.lstrip().startswith("<") else ET.parse(source).getroot()
    measures: list[ScoreMeasure] = []
    staff_base = 0
    for part in root.findall("part"):
        divisions, nominal, staves = 1, Fraction(4), 1
        open_ties: dict[tuple[int, int], ScoreNote] = {}
        for index, m in enumerate(part.findall("measure")):
            while len(measures) <= index:
                measures.append(ScoreMeasure(len(measures)))
            out = measures[index]
            cursor = onset = longest = Fraction(0)
            for el in m:
                if el.tag == "attributes":
                    divisions = int(el.findtext("divisions") or divisions)
                    staves = int(el.findtext("staves") or staves)
                    if (t := el.find("time")) is not None and t.findtext("beats"):
                        beats = sum(int(b) for b in (t.findtext("beats") or "4").split("+"))
                        nominal = Fraction(beats * 4, int(t.findtext("beat-type") or 4))
                elif el.tag in ("backup", "forward"):
                    step = Fraction(el.findtext("duration") or "0") / divisions
                    cursor += -step if el.tag == "backup" else step
                elif el.tag == "note" and el.find("grace") is None:
                    dur = Fraction(el.findtext("duration") or "0") / divisions
                    if el.find("chord") is None:
                        onset = cursor
                        cursor += dur
                    longest = max(longest, cursor)
                    staff = staff_base + int(el.findtext("staff") or 1)
                    if el.get("print-object") == "no":
                        continue
                    if (rest := el.find("rest")) is not None:
                        if rest.get("measure") != "yes" and el.findtext("type"):
                            out.rests += 1
                            out.rest_types.append(el.findtext("type") or "")
                        continue
                    if el.find("pitch") is None:
                        continue
                    voice = el.findtext("voice") or "1"
                    out.voices[staff].add(voice)
                    out.heads += 1
                    out.types.append((el.findtext("type") or "") + "." * len(el.findall("dot")))
                    ties = {t.get("type") for t in el.findall("tie")}
                    pitch = _pitch(el)
                    key = (staff, pitch)
                    if "stop" in ties and key in open_ties:
                        out.ties += 1
                        open_ties[key].duration += dur
                        if "start" not in ties:
                            del open_ties[key]
                        continue
                    tuplet = el.find("time-modification") is not None
                    note = ScoreNote(onset, dur, pitch, staff, voice, tuplet)
                    out.notes.append(note)
                    if "start" in ties:
                        open_ties[key] = note
            out.length = max(out.length, longest)
            out.nominal = nominal
        staff_base += staves
    return measures
