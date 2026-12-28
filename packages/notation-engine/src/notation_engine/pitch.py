"""Deletreo de alturas y armaduras (§6.5: elección de clave y alteraciones)."""

FIFTHS_LETTERS = "FCGDAEB"

MAJOR_FIFTHS: dict[str, int] = {
    "C": 0, "G": 1, "D": 2, "A": 3, "E": 4, "B": 5, "F#": 6, "C#": 7,
    "F": -1, "Bb": -2, "Eb": -3, "Ab": -4, "Db": -5, "Gb": -6, "Cb": -7,
}  # fmt: skip
# Nombres con sostenido del estimador → equivalentes usuales en armaduras
ENHARMONIC_MAJOR = {"A#": "Bb", "D#": "Eb", "G#": "Ab", "C#": "Db"}
ENHARMONIC_MINOR_RELATIVE = {"A#": "Bb", "D#": "Eb"}

NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
SHARP_ORDER = ["F", "C", "G", "D", "A", "E", "B"]
FLAT_ORDER = ["B", "E", "A", "D", "G", "C", "F"]


def key_fifths(tonic: str, mode: str) -> int:
    """Número de alteraciones (positivo sostenidos, negativo bemoles) de una tonalidad."""
    tonic = tonic.strip()
    if mode == "minor":
        # Relativo mayor: tónica + 3 semitonos
        idx = NOTE_NAMES.index(tonic) if tonic in NOTE_NAMES else 0
        tonic = NOTE_NAMES[(idx + 3) % 12]
    tonic = ENHARMONIC_MAJOR.get(tonic, tonic)
    return MAJOR_FIFTHS.get(tonic, 0)


def key_alterations(fifths: int) -> dict[str, int]:
    """Alteración que la armadura impone a cada grado (C..B)."""
    alts = dict.fromkeys("CDEFGAB", 0)
    if fifths > 0:
        for step in SHARP_ORDER[:fifths]:
            alts[step] = 1
    elif fifths < 0:
        for step in FLAT_ORDER[:-fifths]:
            alts[step] = -1
    return alts


def spell_class(pitch_class: int, fifths: int = 0) -> tuple[str, int]:
    """(nota, alteración) de una clase de altura dentro de una armadura.

    Se escribe como el grado que representa: las siete notas de la escala y, fuera de ella, las
    alteraciones habituales, de la tercera menor (♭3, ♭7) a la quinta aumentada (♯4, ♯1, ♯5). Así
    la sensible del relativo menor sale como si♯ en do♯ menor y no como un do natural.
    """
    # Posición en el círculo de quintas con do = 0; hay una sola por clase entre ♭3 y ♯5.
    position = fifths - 3 + (pitch_class * 7 - (fifths - 3)) % 12
    letter = FIFTHS_LETTERS[(position + 1) % 7]
    alter = (position + 1) // 7
    if abs(alter) > 1 and position - fifths != 8:
        # Un doble sostenido o bemol sólo se justifica en la sensible.
        position += -12 if alter > 0 else 12
        letter = FIFTHS_LETTERS[(position + 1) % 7]
        alter = (position + 1) // 7
    return letter, alter


LETTER_CLASS = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}


def spell_pitch(midi: int, fifths: int = 0) -> tuple[str, int, int]:
    """(step, alter, octave) para una altura MIDI según la armadura."""
    step, alter = spell_class(midi % 12, fifths)
    return step, alter, (midi - alter - LETTER_CLASS[step]) // 12 - 1


def transpose_key(key: tuple[str, str] | None, semitones: int) -> tuple[str, str] | None:
    """Tonalidad transportada, con el nombre (en sostenidos) que usa el estimador."""
    if key is None:
        return None
    index = (midi_from_name(f"{key[0]}4") + semitones) % 12
    return NOTE_NAMES[index], key[1]


def midi_from_name(name: str) -> int:
    """'E1' → 28, 'A#2' → 46, 'Bb2' → 46. Octava científica (C4 = 60)."""
    name = name.strip()
    letter = name[0].upper()
    rest = name[1:]
    alter = 0
    while rest and rest[0] in "#b":
        alter += 1 if rest[0] == "#" else -1
        rest = rest[1:]
    octave = int(rest)
    return (octave + 1) * 12 + LETTER_CLASS[letter] + alter
