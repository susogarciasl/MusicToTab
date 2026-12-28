"""Tests del generador de MusicXML (F2.4) y de la partición en compases (F2.1-F2.3).

Valida bien-formación con lxml, estructura mínima, y compatibilidad real cargando el XML con
Verovio (grabador independiente) y comprobando que produce páginas SVG.
"""

from xml.etree import ElementTree as ET

import pytest
from music_schema import MusicalEvent, Provenance
from notation_engine import BeatGrid, grid_events, quantize_hits, quantize_notes
from notation_engine.measures import (
    NoteToken,
    build_measures,
    tokens_from_events,
    validate_measures,
)
from notation_engine.musicxml import PartSpec, confidence_color, events_to_musicxml

PROV = Provenance(model="test", model_version="0")


def _grid(bpm=120.0, bars=4):
    period = 60 / bpm
    beats = [i * period for i in range(bars * 4)]
    return BeatGrid(beats=beats, downbeats=beats[::4], tempo_bpm=bpm)


def _bass_events(grid, pattern):
    notes = [
        {
            "onset": on,
            "offset": off,
            "pitch_midi": m,
            "velocity": 90,
            "onset_confidence": 0.9,
            "pitch_confidence": 0.85,
            "duration_confidence": 0.8,
        }
        for on, off, m in pattern
    ]
    return grid_events(grid, "bass", PROV) + quantize_notes(notes, grid, "bass", PROV)


def test_measure_partition_sums_to_length():
    grid = _grid(bars=3)
    events = _bass_events(grid, [(0.0, 0.5, 40), (0.5, 1.0, 40), (1.0, 2.0, 45), (2.5, 4.0, 47)])
    tokens = tokens_from_events(events, 4, 1, 0.0)
    measures = build_measures(tokens, 4, 3)
    assert validate_measures(measures) == []  # cada voz suma exactamente la longitud del compás
    # incluye tresillos y semicorcheas mezclados sin deriva
    events2 = _bass_events(
        grid, [(0.0, 1 / 3, 40), (1 / 3, 2 / 3, 41), (2 / 3, 1.0, 42), (1.0, 1.25, 43)]
    )
    measures2 = build_measures(tokens_from_events(events2, 4, 1, 0.0), 4, 3)
    assert validate_measures(measures2) == []


def test_decompose_never_overshoots():
    from notation_engine.measures import decompose_duration

    for ticks in range(1, 200):
        assert sum(decompose_duration(ticks)) == ticks, f"desborde en {ticks} ticks"


def test_measures_exact_with_mixed_triplets_and_binary():
    """Caso del bug real (Toto): mezcla de posiciones de tresillo y duraciones binarias que
    dejaban huecos no estándar y hacían que un compás sumara 97 ≠ 96 ticks."""
    grid = _grid(bars=4)
    # onsets deliberadamente en rejillas mezcladas (tresillos y semicorcheas) con huecos
    pattern = [
        (0.0, 1 / 3, 40),
        (1 / 3, 0.5, 41),
        (0.75, 1.0, 42),
        (1.0, 1.1667, 43),
        (2.0, 2.25, 45),
        (2.5, 2.833, 47),
        (3.0, 3.5, 43),
        (3.5, 4.0, 40),
    ]
    notes = [
        {
            "onset": on,
            "offset": off,
            "pitch_midi": m,
            "velocity": 90,
            "pitch_confidence": 0.8,
            "onset_confidence": 0.8,
            "duration_confidence": 0.8,
        }
        for on, off, m in pattern
    ]
    events = grid_events(grid, "bass", PROV) + quantize_notes(notes, grid, "bass", PROV)
    tokens = tokens_from_events(events, 4, 1, 0.0)
    measures = build_measures(tokens, 4, 4)
    assert validate_measures(measures) == []
    # y el generador completo no lanza
    xml = events_to_musicxml([PartSpec("bass", events)])
    assert "<score-partwise" in xml


def test_dense_drum_voice_mixing_binary_and_triplet_grid_stays_exact():
    """Regresión de una transcripción real: ataques de bombo alternados entre
    semicorcheas y tresillos pueden quedar separados por sólo dos ticks. La segunda voz no debe
    desbordar el compás ni heredar por error la longitud de un compás como longitud del score."""
    positions = [0, 6, 8, 12, 16, 18, 24, 30, 32, 36, 40, 42, 48, 54, 56, 60, 64, 66]
    tokens = [
        NoteToken(
            event_id=f"kick-{index}",
            position=position,
            duration=8 if position % 8 == 0 else 6,
            drum_class="kick",
            voice=2,
        )
        for index, position in enumerate(positions)
    ]
    # Añade una primera voz para cubrir el bug de sombreado que antes sustituía la longitud
    # total de la partitura por los 96 ticks del último compás procesado.
    tokens.extend(
        NoteToken(
            event_id=f"snare-{measure}",
            position=measure * 96,
            duration=6,
            drum_class="snare",
            voice=1,
        )
        for measure in range(90)
    )
    tokens.extend(
        NoteToken(
            event_id=f"late-kick-{index}",
            position=88 * 96 + position,
            duration=8 if position % 8 == 0 else 6,
            drum_class="kick",
            voice=2,
        )
        for index, position in enumerate(positions)
    )

    measures = build_measures(tokens, numerator=4, n_measures=90)

    assert validate_measures(measures) == []
    assert sum(item.duration for item in measures[88].voices[2]) == 96


def test_note_crossing_barline_is_tied():
    grid = _grid(bars=2)
    # nota de 2 pulsos empezando en el pulso 4 del compás 1: cruza a compás 2
    events = _bass_events(grid, [(3.0, 5.0, 43)])
    xml = events_to_musicxml([PartSpec("bass", events)])
    root = ET.fromstring(
        xml.split("?>", 1)[1].split(">", 1)[1] if False else xml[xml.index("<score") :]
    )
    tied = root.findall(".//tied")
    assert {t.get("type") for t in tied} >= {"start", "stop"}


def test_bass_musicxml_structure_and_clef():
    grid = _grid()
    events = _bass_events(grid, [(0.0, 0.5, 40), (1.0, 1.5, 45), (2.0, 2.5, 47), (3.0, 3.5, 43)])
    xml = events_to_musicxml(
        [PartSpec("bass", events, tuning=["E1", "A1", "D2", "G2"], include_tab=True)], title="Test"
    )
    body = xml[xml.index("<score") :]
    root = ET.fromstring(body)
    assert root.tag == "score-partwise"
    clefs = root.findall(".//clef/sign")
    assert "F" in {c.text for c in clefs}  # clave de Fa para bajo
    assert "TAB" in {c.text for c in clefs}  # pentagrama de tablatura
    # afinación de 4 cuerdas
    assert len(root.findall(".//staff-tuning")) == 4
    # transposición de octava (bajo suena una octava por debajo de lo escrito)
    assert root.find(".//transpose/octave-change").text == "-1"


def test_drums_musicxml_unpitched_and_voices():
    grid = _grid()
    hits = [
        {"onset": 0.0, "drum_class": "kick", "velocity": 100, "confidence": 0.9},
        {"onset": 0.0, "drum_class": "hihat_closed", "velocity": 70, "confidence": 0.7},
        {"onset": 1.0, "drum_class": "snare", "velocity": 90, "confidence": 0.8},
        {"onset": 1.5, "drum_class": "hihat_open", "velocity": 70, "confidence": 0.6},
    ]
    events = grid_events(grid, "drums", PROV) + quantize_hits(hits, grid, "drums", PROV)
    xml = events_to_musicxml([PartSpec("drums", events)])
    root = ET.fromstring(xml[xml.index("<score") :])
    assert "percussion" in {c.text for c in root.findall(".//clef/sign")}
    assert len(root.findall(".//unpitched")) >= 4  # notas sin altura
    assert {n.text for n in root.findall(".//notehead")} >= {"x"}  # charles con cabeza en X
    # bombo (voz 2, plica abajo) y caja/charles (voz 1, plica arriba)
    assert {s.text for s in root.findall(".//stem")} == {"up", "down"}


def test_confidence_coloring():
    assert confidence_color(0.95) == "#1a9850"
    assert confidence_color(0.7) == "#e0a000"
    assert confidence_color(0.1) == "#d73027"
    assert confidence_color(None) is None
    grid = _grid()
    # confianza alta en todas las dimensiones → verde; la del evento es el mínimo de las tres
    notes = [
        {
            "onset": 0.0,
            "offset": 0.5,
            "pitch_midi": 40,
            "velocity": 90,
            "onset_confidence": 0.95,
            "pitch_confidence": 0.95,
            "duration_confidence": 0.9,
        }
    ]
    events = grid_events(grid, "bass", PROV) + quantize_notes(notes, grid, "bass", PROV)
    xml = events_to_musicxml([PartSpec("bass", events)], color_by_confidence=True)
    assert 'color="#1a9850"' in xml  # nota de alta confianza pintada de verde


def test_multipart_score_shares_measures():
    grid = _grid()
    bass = _bass_events(grid, [(0.0, 1.0, 40), (2.0, 3.0, 45)])
    hits = [
        {"onset": b, "drum_class": "kick", "velocity": 90, "confidence": 0.8}
        for b in (0.0, 1.0, 2.0, 3.0)
    ]
    drums = grid_events(grid, "drums", PROV) + quantize_hits(hits, grid, "drums", PROV)
    xml = events_to_musicxml([PartSpec("bass", bass), PartSpec("drums", drums)])
    root = ET.fromstring(xml[xml.index("<score") :])
    parts = root.findall("part")
    assert len(parts) == 2
    assert len(parts[0].findall("measure")) == len(parts[1].findall("measure"))


def test_piano_splits_into_two_hands():
    grid = _grid()
    # notas graves (mano izquierda) y agudas (mano derecha)
    low = _bass_events(grid, [(0.0, 1.0, 40), (2.0, 3.0, 45)])  # helper reutilizado para notas
    high_notes = [
        {"onset": 0.0, "offset": 1.0, "pitch_midi": 72, "velocity": 90},
        {"onset": 2.0, "offset": 3.0, "pitch_midi": 76, "velocity": 90},
    ]
    events = low + quantize_notes(high_notes, grid, "piano", PROV)
    xml = events_to_musicxml([PartSpec("piano", events)])
    root = ET.fromstring(xml[xml.index("<score") :])
    parts = root.findall("part")
    assert len(parts) == 1  # un solo instrumento con dos pentagramas unidos por llave
    assert root.findtext(".//staves") == "2"
    clefs = {c.text for c in root.findall(".//clef/sign")}
    assert clefs == {"G", "F"}  # Sol (derecha) y Fa (izquierda)
    staves = {n.findtext("pitch/octave"): n.findtext("staff") for n in root.iter("note")}
    assert staves["5"] == "1" and staves["2"] == "2"


def test_acoustic_piano_always_has_treble_and_bass_staves():
    grid = _grid()
    events = grid_events(grid, "acoustic_piano", PROV) + quantize_notes(
        [{"onset": 0.0, "offset": 1.0, "pitch_midi": 72, "velocity": 90}],
        grid,
        "acoustic_piano",
        PROV,
    )

    xml = events_to_musicxml([PartSpec("acoustic_piano", events)])
    root = ET.fromstring(xml[xml.index("<score") :])
    parts = root.findall("part")

    assert len(parts) == 1
    assert [c.findtext("sign") for c in parts[0].iter("clef")] == ["G", "F"]
    left = [n for n in parts[0].iter("note") if n.findtext("staff") == "2"]
    assert left and all(n.find("rest") is not None for n in left)  # la mano vacía se conserva


def test_wellformed_with_lxml():
    lxml = pytest.importorskip("lxml.etree")
    grid = _grid()
    events = _bass_events(grid, [(0.0, 0.5, 40), (0.5, 1.0, 42), (1.0, 2.0, 45)])
    xml = events_to_musicxml([PartSpec("bass", events)])
    doc = lxml.fromstring(xml.encode("utf-8"))
    assert doc.tag == "score-partwise"


def test_verovio_can_render():
    verovio = pytest.importorskip("verovio")
    grid = _grid()
    bass = _bass_events(grid, [(0.0, 0.5, 40), (1.0, 1.5, 45), (2.0, 3.0, 47), (3.0, 4.0, 43)])
    hits = [
        {"onset": b / 2, "drum_class": "hihat_closed", "velocity": 70, "confidence": 0.7}
        for b in range(8)
    ]
    drums = grid_events(grid, "drums", PROV) + quantize_hits(hits, grid, "drums", PROV)
    xml = events_to_musicxml([PartSpec("bass", bass), PartSpec("drums", drums)], title="Verovio")
    tk = verovio.toolkit()
    assert tk.loadData(xml), "Verovio no pudo cargar el MusicXML generado"
    assert tk.getPageCount() >= 1
    svg = tk.renderToSVG(1)
    assert svg.startswith("<") and "svg" in svg[:200]


@pytest.mark.parametrize(
    ("instrument", "pitch", "clef", "lines"),
    [("electric_bass", 28, "F", 4), ("acoustic_guitar", 40, "G", 6), ("lead_guitar", 64, "G", 6)],
)
def test_string_variants_get_their_clef_octave_and_tab(instrument, pitch, clef, lines):
    from notation_engine.tablature import attach_tablature, config_for

    events = [
        MusicalEvent(
            id="n", track_id="t", type="note", time_seconds=0, duration_seconds=0.5,
            measure=1, beat=1.0, pitch_midi=pitch, notation={"duration_beats": 1.0},
        )
    ]  # fmt: skip
    attach_tablature(events, config_for(instrument))
    root = ET.fromstring(events_to_musicxml([PartSpec(instrument, events, include_tab=True)]))
    assert [c.text for c in root.findall(".//clef/sign")] == [clef, "TAB"]
    assert root.findtext(".//staff-lines") == str(lines)
    assert root.findtext(".//transpose/octave-change") == "-1"
    assert root.find(".//fret") is not None


@pytest.mark.parametrize("beats", [(1.0,), (4 / 3,), (1.0, 5 / 3), (4 / 3, 5 / 3), (5 / 3,)])
@pytest.mark.parametrize("instrument", ["guitar", "piano"])
def test_triplets_with_rests_are_opened_and_closed(beats, instrument):
    """El silencio también lleva el principio o el final del tresillo."""
    events = [
        MusicalEvent(
            id=f"n{i}", track_id="t", type="note", time_seconds=beat, duration_seconds=0.2,
            measure=1, beat=beat, pitch_midi=64, notation={"duration_beats": 1 / 3},
        )
        for i, beat in enumerate(beats)
    ]  # fmt: skip
    root = ET.fromstring(
        events_to_musicxml([PartSpec(instrument, events, include_tab=instrument == "guitar")])
    )
    opened: set[str] = set()
    seen = 0
    for note in root.iter("note"):
        voice = note.findtext("voice")
        for mark in note.findall("notations/tuplet"):
            assert note.find("time-modification") is not None
            assert instrument == "piano" or note.findtext("staff") == "1"  # nunca en la tablatura
            if mark.get("type") == "start":
                assert voice not in opened
                opened.add(voice)
                seen += 1
            else:
                opened.remove(voice)
    assert seen > 0 and not opened
