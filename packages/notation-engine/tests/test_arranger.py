"""Rejilla ajustada, acordes, transporte y arreglos de piano."""

import itertools

import numpy as np
import pytest
from music_schema import EventType, MusicalEvent, Provenance
from notation_engine import (
    ArrangementError,
    ArrangeOptions,
    BeatGrid,
    Chord,
    PartSpec,
    Sources,
    arrange,
    detect_chords,
    estimate_key,
    events_to_musicxml,
    fuse_repeated_bass,
    refine_grid,
    transpose_events,
    transpose_key,
)
from notation_engine.arranger import (
    CHORD_STYLES,
    LEFT_HANDS,
    LEVELS,
    MELODIES,
    RIGHT_HANDS,
    clean_melody,
    voice_chord,
)
from notation_engine.pitch import LETTER_CLASS, key_fifths, spell_class, spell_pitch

BEAT = 0.8
C, AM, F, G = (0, "maj"), (9, "min"), (5, "maj"), (7, "maj")
TONES = {"maj": (0, 4, 7), "min": (0, 3, 7)}


def note(position: float, length: float, pitch: int, velocity: int = 80) -> dict:
    return {
        "onset": position * BEAT,
        "offset": (position + length) * BEAT,
        "pitch_midi": pitch,
        "velocity": velocity,
    }


def song(bars: int = 16) -> Sources:
    """Do-Lam-Fa-Sol en corcheas arpegiadas, bajo en redondas y una melodía por encima."""
    piano, bass, voice, guitar = [], [], [], []
    for bar in range(bars):
        root, quality = (C, AM, F, G)[bar % 4]
        tones = [60 + (root + i) % 12 for i in TONES[quality]]
        start = 4 * bar
        bass.append(note(start, 4, 36 + root))
        piano += [note(start + i / 2, 0.5, sorted(tones)[(0, 1, 2, 1)[i % 4]]) for i in range(8)]
        guitar += [note(start + i, 1, max(tones) + 12) for i in range(4)]
        if bar % 4 != 3:  # un compás de cada cuatro no canta nadie
            voice += [note(start, 1.5, tones[2]), note(start + 1.5, 0.5, tones[1])]
            voice += [note(start + 2, 2, tones[0])]
    return Sources(piano, guitar, bass, voice)


def grid(bars: int = 17) -> BeatGrid:
    beats = [i * BEAT for i in range(4 * bars)]
    return BeatGrid(beats, beats[::4], 60 / BEAT)


def played(events: list[MusicalEvent], staff: int | None = None) -> list[MusicalEvent]:
    return [
        e
        for e in events
        if e.type == EventType.NOTE and (staff is None or e.notation.staff == staff)
    ]


# ------------------------------------------------------------------ rejilla


def test_late_and_shaky_beats_are_moved_to_the_notes():
    rng = np.random.default_rng(3)
    g = grid()
    shaky = [b + 0.045 + rng.normal(0, 0.012) for b in g.beats]
    fixed = refine_grid(BeatGrid(shaky, shaky[::4], 75.0), song().harmony())
    errors = [min(abs(b - t) for b in fixed.beats) for t in np.arange(8, 48) * BEAT]
    assert max(errors) < 0.012


def test_double_tempo_is_halved_and_bars_start_at_the_chord_change():
    fast = [i * BEAT / 2 for i in range(136)]
    wrong_bars = fast[3::4]
    fixed = refine_grid(BeatGrid(fast, wrong_bars, 150.0), song().harmony())
    assert fixed.tempo_bpm == pytest.approx(75, abs=0.5)
    assert all(abs(d / (4 * BEAT) - round(d / (4 * BEAT))) < 0.02 for d in fixed.downbeats)


def test_a_song_already_well_measured_keeps_its_tempo():
    fixed = refine_grid(grid(), song().harmony())
    assert fixed.tempo_bpm == pytest.approx(75, abs=0.5)
    forced = refine_grid(grid(), song().harmony(), tempo="half")
    assert forced.tempo_bpm == pytest.approx(37.5, abs=0.5)


def test_a_sustained_bass_note_broken_in_pieces_is_one_note():
    pieces = [note(i * 0.2, 0.18, 33) for i in range(4)]
    repeated = [note(4 + i / 2, 0.45, 35) for i in range(4)]  # corcheas de verdad
    high = [note(8 + i * 0.2, 0.18, 72) for i in range(4)]  # un trino agudo no se toca
    out = fuse_repeated_bass(pieces + repeated + high, grid())
    assert [n["pitch_midi"] for n in out] == [33, 33, *[35] * 4, *[72] * 4]


# ------------------------------------------------------------------ acordes y tonalidad


def test_chords_and_key_of_a_known_progression():
    harmony = song().harmony()
    chords = detect_chords(harmony, grid())
    assert [(c.start, c.root, c.quality) for c in chords[:4]] == [
        (0.0, *C),
        (4.0, *AM),
        (8.0, *F),
        (12.0, *G),
    ]
    assert estimate_key(harmony, chords) == ("C", "major")


@pytest.mark.parametrize(
    ("style", "expected"), [("standard", [55, 60, 64]), ("simple", [60, 64, 67])]
)
def test_right_hand_shapes(style: str, expected: list[int]):
    """Do: estándar sol-do-mi; simplificado do-mi-sol."""
    assert voice_chord(Chord(0, 4, 0, "maj"), style) == expected


def test_original_chords_use_the_recorded_notes():
    sources = song()
    result = arrange(
        sources,
        ArrangeOptions(right="chords", melody="none", chords="original", level="easy"),
        grid(),
        "t",
        ("C", "major"),
    )
    first = sorted(e.pitch_midi for e in played(result.events, 1) if e.measure == 1)
    assert first == [60, 64, 67]
    assert {p % 12 for p in first} == {0, 4, 7}


# ------------------------------------------------------------------ ortografía y transporte


def test_spelling_follows_the_key():
    assert spell_class(0, 4) == ("B", 1)  # si# en mi mayor / do# menor
    assert spell_class(10, 0) == ("B", -1)
    assert spell_class(8, 0) == ("G", 1)
    assert spell_pitch(60, 4) == ("B", 1, 3)
    for midi, fifths in itertools.product(range(21, 109), range(-6, 7)):
        step, alter, octave = spell_pitch(midi, fifths)
        assert (octave + 1) * 12 + LETTER_CLASS[step] + alter == midi


def test_transposing_moves_notes_and_key_but_not_drums():
    prov = Provenance(model="m", model_version="1")
    events = [
        MusicalEvent(
            id="n", track_id="t", type="note", time_seconds=0, pitch_midi=60, provenance=prov
        ),
        MusicalEvent(
            id="low", track_id="t", type="note", time_seconds=0, pitch_midi=22, provenance=prov
        ),
        MusicalEvent(id="d", track_id="t", type="drum_hit", time_seconds=0, drum_class="kick"),
    ]
    moved = transpose_events(events, -4)
    assert [e.pitch_midi for e in moved] == [56, 30, None]  # la grave salta a la octava que cabe
    assert events[0].pitch_midi == 60
    assert transpose_key(("E", "major"), -4) == ("C", "major")
    assert key_fifths(*transpose_key(("C", "major"), 3)) == -3  # mi bemol, no re sostenido


# ------------------------------------------------------------------ arreglos

COMBINATIONS = [
    (left, right, style, melody, level)
    for left, right, style, melody, level in itertools.product(
        LEFT_HANDS, RIGHT_HANDS, CHORD_STYLES, MELODIES, LEVELS
    )
    if not (melody == "none" and right in ("melody", "melody_chords"))
]


@pytest.mark.parametrize("left", LEFT_HANDS)
def test_every_combination_is_playable_and_engravable(left: str):
    sources, g = song(8), grid(9)
    for options in (ArrangeOptions(*c) for c in COMBINATIONS if c[0] == left):
        result = arrange(sources, options, g, "t", ("C", "major"))
        attacks: dict[tuple[float, int], list[int]] = {}
        for event in played(result.events):
            key = (round(event.time_seconds, 3), event.notation.staff)
            attacks.setdefault(key, []).append(event.pitch_midi)
        for (time, staff), pitches in attacks.items():
            assert max(pitches) - min(pitches) <= 16, (options, time, staff, pitches)
            assert len(pitches) == len(set(pitches))
            other = attacks.get((time, 3 - staff))
            if staff == 2 and other:
                assert max(pitches) < min(other), (options, time)
        # Valida además que cada voz de cada compás suma lo que debe.
        xml = events_to_musicxml(
            [PartSpec("piano", result.events, key=("C", "major"), extra={"chords": result.chords})]
        )
        assert xml.count("<harmony") >= 7  # el último compás puede quedar en silencio


def test_harder_levels_have_more_notes():
    counts = [
        arrange(song(), ArrangeOptions(level=level), grid(), "t", ("C", "major")).n_notes
        for level in ("easy", "medium", "hard")
    ]
    assert counts == sorted(counts) and counts[0] < counts[2]


def test_melody_is_the_top_line_and_keeps_its_rhythm():
    result = arrange(song(), ArrangeOptions(), grid(), "t", ("C", "major"))
    top: dict[tuple[int, float], int] = {}
    for event in played(result.events, 1):
        place = (event.measure, event.beat)
        top[place] = max(top.get(place, 0), event.pitch_midi)
    assert [top[(1, b)] % 12 for b in (1.0, 2.5, 3.0)] == [7, 4, 0]


def test_guitar_fills_only_where_nobody_sings():
    alone = arrange(song(), ArrangeOptions(right="melody"), grid(), "t", ("C", "major"))
    filled = arrange(
        song(), ArrangeOptions(right="melody", melody="voice_guitar"), grid(), "t", ("C", "major")
    )
    assert not [e for e in played(alone.events, 1) if e.measure == 4]
    assert [e for e in played(filled.events, 1) if e.measure == 4]
    assert len([e for e in played(alone.events, 1) if e.measure == 2]) == len(
        [e for e in played(filled.events, 1) if e.measure == 2]
    )


def test_octaves_play_a_low_and_a_high_root():
    result = arrange(song(), ArrangeOptions(left="octaves"), grid(), "t", ("C", "major"))
    first = [e.pitch_midi for e in played(result.events, 2) if e.measure == 1]
    assert first == [48, 60, 48, 60]


def _reach(events: list[MusicalEvent], staff: int) -> int:
    """Lo más que tiene que abrirse la mano, contando las notas que siguen sujetas."""
    notes = played(events, staff)
    return max(
        max(sounding) - min(sounding)
        for now in notes
        if (
            sounding := [
                n.pitch_midi
                for n in notes
                if n.time_seconds <= now.time_seconds + 0.01
                and n.time_seconds + n.duration_seconds > now.time_seconds + 0.02
            ]
        )
    )


def test_each_hand_fits_in_an_octave():
    wide = song(8)  # bajo una octava más hondo, sujeto bajo los acordes: imposible de abarcar
    wide.piano += [{**n, "pitch_midi": n["pitch_midi"] - 12} for n in wide.bass]
    for options in (ArrangeOptions(*c) for c in COMBINATIONS if c[4] != "original"):
        events = arrange(wide, options, grid(9), "t", ("C", "major")).events
        for staff in (1, 2):
            if played(events, staff):
                assert _reach(events, staff) <= 12, (options, staff)


@pytest.mark.parametrize("left", ["original", "octaves", "octaves_chords", "arpeggio"])
@pytest.mark.parametrize("level", ["easy", "medium"])
def test_left_hand_does_not_jump_within_a_chord(left: str, level: str):
    options = ArrangeOptions(left=left, level=level)
    sources = song()
    sources.piano += sources.bass
    events = arrange(sources, options, grid(), "t", ("C", "major")).events
    bars: dict[int, list[int]] = {}
    for event in played(events, 2):
        bars.setdefault(event.measure, []).append(event.pitch_midi)
    assert bars and all(max(p) - min(p) <= 12 for p in bars.values()), bars


def test_slides_and_octave_slips_of_the_voice_are_not_written():
    line = clean_melody(
        [
            note(0, 0.2, 66),  # la voz llega a sol desde fa#
            note(0.2, 1.0, 67),
            note(2, 0.5, 69),
            note(2.5, 1.0, 57),  # el detector se cae una octava a mitad de la nota
            note(4, 1.0, 67),
        ],
        grid(),
        ("C", "major"),
    )
    assert [(round(n.position, 2), n.pitch) for n in line] == [(0, 67), (2, 69), (4, 67)]


@pytest.mark.parametrize("left", ["original", "bass"])
@pytest.mark.parametrize("level", ["medium", "hard"])
def test_left_hand_has_time_for_every_jump(left: str, level: str):
    sources = song()
    # Bajo y piano que saltan dos octavas en corcheas.
    leaps = [note(b / 2, 0.5, (31, 55)[b % 2]) for b in range(128)]
    sources.bass = leaps
    sources.piano += leaps
    options = ArrangeOptions(left=left, level=level)
    events = arrange(sources, options, grid(), "t", ("C", "major")).events
    line = sorted((e.time_seconds, e.pitch_midi) for e in played(events, 2))
    assert line
    for (t0, low), (t1, high) in itertools.pairwise(line):
        same_chord = int(t0 / (4 * BEAT) + 0.01) == int(t1 / (4 * BEAT) + 0.01)
        assert not (same_chord and t1 - t0 <= BEAT / 2 + 0.01 and abs(high - low) > 12)


def test_impossible_requests_say_why():
    with pytest.raises(ArrangementError, match="melody"):
        ArrangeOptions(melody="none")
    with pytest.raises(ArrangementError, match="Unknown"):
        ArrangeOptions(level="expert")
    sources = Sources(bass=song().bass)
    with pytest.raises(ArrangementError, match="voice"):
        arrange(sources, ArrangeOptions(), grid(), "t")
    with pytest.raises(ArrangementError, match="piano"):
        arrange(sources, ArrangeOptions("original", "chords", melody="none"), grid(), "t")
    with pytest.raises(ArrangementError, match="first"):
        arrange(Sources(), ArrangeOptions(), grid(), "t")
