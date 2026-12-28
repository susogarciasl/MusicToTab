"""Optimizador de digitación: alturas → posiciones (cuerda, traste) de coste mínimo (§7.2, F3.3).

Para cada nota se enumeran las parejas cuerda/traste válidas y se elige la secuencia de menor
coste con programación dinámica (Viterbi). La función de coste combina:

    coste = desplazamiento_de_mano
          + penalización_por_estiramiento
          + cambio_de_cuerda
          + salto_de_posición
          - bonificación_por_cuerda_al_aire
          - bonificación_por_forma_de_acorde_estable

Los acordes (notas simultáneas) se resuelven asignando cada altura a una cuerda distinta
minimizando el estiramiento; luego el DP encadena las «formas» consecutivas.

Configurable por el usuario (F3.4): afinación, capo, nº de cuerdas, traste máximo y preferencia
por digitación compacta o por timbre (cuerdas graves / posiciones altas).
"""

from dataclasses import dataclass, field

from notation_engine.pitch import midi_from_name

# Afinaciones estándar como MIDI de cuerda al aire, de grave (cuerda 1 en el orden físico) a agudo.
STANDARD_TUNINGS: dict[str, list[str]] = {
    "guitar": ["E2", "A2", "D3", "G3", "B3", "E4"],
    "guitar7": ["B1", "E2", "A2", "D3", "G3", "B3", "E4"],
    "bass4": ["E1", "A1", "D2", "G2"],
    "bass5": ["B0", "E1", "A1", "D2", "G2"],
    "bass6": ["B0", "E1", "A1", "D2", "G2", "C3"],
}


@dataclass
class TabConfig:
    """Configuración física del instrumento (F3.4).

    `tuning`: MIDI de cada cuerda al aire (sin capo), de grave a aguda.
    En MusicXML/tablatura la cuerda 1 es la más aguda; aquí `string_number` se numera desde la
    aguda (1) hacia la grave, como en la notación.
    """

    tuning: list[int]
    capo: int = 0
    max_fret: int = 24
    prefer: str = "compact"  # "compact" (posiciones bajas) | "timbre" (cuerdas graves)

    @property
    def n_strings(self) -> int:
        return len(self.tuning)

    def open_pitch(self, string_index: int) -> int:
        """Altura al aire de la cuerda (índice 0 = más grave), con capo aplicado."""
        return self.tuning[string_index] + self.capo

    def string_number(self, string_index: int) -> int:
        """Número de cuerda en notación (1 = más aguda)."""
        return self.n_strings - string_index

    @classmethod
    def from_names(
        cls, names: list[str], capo: int = 0, max_fret: int = 24, prefer: str = "compact"
    ) -> "TabConfig":
        return cls(
            tuning=[midi_from_name(n) for n in names], capo=capo, max_fret=max_fret, prefer=prefer
        )

    @classmethod
    def preset(cls, name: str, **kwargs) -> "TabConfig":
        return cls.from_names(STANDARD_TUNINGS[name], **kwargs)


@dataclass
class Position:
    """Una posición física para una altura: índice de cuerda (0=grave) y traste (0=al aire)."""

    string_index: int
    fret: int
    pitch: int

    @property
    def is_open(self) -> bool:
        return self.fret == 0


@dataclass
class CostWeights:
    hand_movement: float = 1.0
    stretch: float = 1.4
    string_change: float = 0.5
    position_jump: float = 2.0
    open_string_bonus: float = 1.2
    chord_shape_bonus: float = 1.0
    high_fret_penalty: float = 0.08  # por traste, favorece posiciones bajas en modo "compact"
    low_string_bonus: float = 0.15  # favorece cuerdas graves en modo "timbre"


@dataclass
class TabResult:
    positions: list[Position | None]  # una por evento de entrada (None si no realizable)
    total_cost: float = 0.0
    diagnostics: dict = field(default_factory=dict)


def enumerate_positions(pitch: int, config: TabConfig) -> list[Position]:
    """Todas las parejas (cuerda, traste) válidas para una altura MIDI."""
    out: list[Position] = []
    for s in range(config.n_strings):
        fret = pitch - config.open_pitch(s)
        if 0 <= fret <= config.max_fret:
            out.append(Position(string_index=s, fret=fret, pitch=pitch))
    return out


def _node_cost(pos: Position, weights: CostWeights, config: TabConfig) -> float:
    cost = 0.0
    if pos.is_open:
        cost -= weights.open_string_bonus
    if config.prefer == "compact":
        cost += weights.high_fret_penalty * pos.fret
    elif config.prefer == "timbre":
        # premia cuerdas graves (índice bajo) y penaliza trastes muy altos suavemente
        cost -= weights.low_string_bonus * (config.n_strings - 1 - pos.string_index)
    return cost


def _transition_cost(prev: Position, cur: Position, weights: CostWeights) -> float:
    cost = 0.0
    # desplazamiento de mano: distancia de trastes (ignora cuerdas al aire, que no fijan posición)
    if not prev.is_open and not cur.is_open:
        cost += weights.hand_movement * abs(cur.fret - prev.fret)
        if abs(cur.fret - prev.fret) > 4:
            cost += weights.position_jump  # salto de posición grande
    if cur.string_index != prev.string_index:
        cost += weights.string_change * abs(cur.string_index - prev.string_index)
    return cost


def optimize_monophonic(
    pitches: list[int], config: TabConfig, weights: CostWeights | None = None
) -> TabResult:
    """Viterbi sobre las posiciones de una secuencia monofónica (bajo, melodía de guitarra)."""
    weights = weights or CostWeights()
    candidates = [enumerate_positions(p, config) for p in pitches]

    best_cost: list[dict[int, float]] = []
    back: list[dict[int, int]] = []
    for i, cand in enumerate(candidates):
        layer: dict[int, float] = {}
        ptr: dict[int, int] = {}
        for j, pos in enumerate(cand):
            node = _node_cost(pos, weights, config)
            if i == 0 or not best_cost[i - 1]:
                layer[j] = node
                ptr[j] = -1
            else:
                best_prev, best_k = min(
                    (
                        (
                            best_cost[i - 1][k]
                            + _transition_cost(candidates[i - 1][k], pos, weights),
                            k,
                        )
                        for k in best_cost[i - 1]
                    ),
                    key=lambda t: t[0],
                )
                layer[j] = node + best_prev
                ptr[j] = best_k
        best_cost.append(layer)
        back.append(ptr)

    positions: list[Position | None] = [None] * len(pitches)
    if not pitches:
        return TabResult(positions=[], total_cost=0.0)

    # backtrack desde la última capa no vacía
    total = 0.0
    last = len(pitches) - 1
    while last >= 0 and not best_cost[last]:
        last -= 1
    if last < 0:
        return TabResult(
            positions=positions, total_cost=0.0, diagnostics={"unrealizable": len(pitches)}
        )
    j = min(best_cost[last], key=lambda k: best_cost[last][k])
    total = best_cost[last][j]
    i = last
    while i >= 0:
        if not best_cost[i]:
            i -= 1
            continue
        positions[i] = candidates[i][j]
        j = back[i][j]
        i -= 1
        if j < 0:
            break
    return TabResult(positions=positions, total_cost=total)


@dataclass
class ChordShape:
    """Asignación de las notas de un acorde a cuerdas distintas."""

    positions: list[Position]

    @property
    def fretted(self) -> list[int]:
        return [p.fret for p in self.positions if not p.is_open]

    @property
    def stretch(self) -> int:
        f = self.fretted
        return max(f) - min(f) if len(f) > 1 else 0

    @property
    def anchor_fret(self) -> float:
        f = self.fretted
        return sum(f) / len(f) if f else 0.0


def _chord_shapes(pitches: list[int], config: TabConfig, max_shapes: int = 40) -> list[ChordShape]:
    """Asigna cada altura del acorde a una cuerda distinta (una nota por cuerda)."""
    per_note = [enumerate_positions(p, config) for p in sorted(set(pitches))]
    if any(not c for c in per_note):
        return []
    shapes: list[ChordShape] = []

    def backtrack(idx: int, used: set[int], chosen: list[Position]):
        if len(shapes) >= max_shapes:
            return
        if idx == len(per_note):
            shapes.append(ChordShape(positions=list(chosen)))
            return
        for pos in per_note[idx]:
            if pos.string_index in used:
                continue
            # poda: mantener el estiramiento razonable
            fretted = [c.fret for c in chosen if c.fret > 0] + ([pos.fret] if pos.fret > 0 else [])
            if fretted and max(fretted) - min(fretted) > 5:
                continue
            used.add(pos.string_index)
            chosen.append(pos)
            backtrack(idx + 1, used, chosen)
            chosen.pop()
            used.remove(pos.string_index)

    backtrack(0, set(), [])
    return shapes


def _shape_node_cost(shape: ChordShape, weights: CostWeights, config: TabConfig) -> float:
    cost = weights.stretch * shape.stretch
    cost -= weights.chord_shape_bonus * sum(1 for p in shape.positions if p.is_open) * 0.5
    for p in shape.positions:
        cost += _node_cost(p, weights, config)
    return cost


def _shape_transition(prev: ChordShape, cur: ChordShape, weights: CostWeights) -> float:
    return weights.hand_movement * abs(cur.anchor_fret - prev.anchor_fret)


def optimize(
    events: list[dict], config: TabConfig, weights: CostWeights | None = None
) -> TabResult:
    """Optimiza la digitación de una lista de eventos de nota (con `time_seconds` y `pitch_midi`).

    Agrupa notas simultáneas (mismo tiempo, ±20 ms) como acordes y encadena las formas con DP.
    Devuelve una posición por evento en el orden de entrada.
    """
    weights = weights or CostWeights()
    indexed = [(i, e) for i, e in enumerate(events) if e.get("pitch_midi") is not None]
    # agrupa por tiempo
    groups: list[list[tuple[int, dict]]] = []
    for i, e in sorted(indexed, key=lambda t: t[1]["time_seconds"]):
        if groups and abs(e["time_seconds"] - groups[-1][0][1]["time_seconds"]) <= 0.02:
            groups[-1].append((i, e))
        else:
            groups.append([(i, e)])

    positions: list[Position | None] = [None] * len(events)
    total = 0.0
    unrealizable = 0
    prev_shape: ChordShape | None = None

    for group in groups:
        pitches = [e["pitch_midi"] for _, e in group]
        if len(pitches) == 1:
            res = optimize_monophonic([pitches[0]], config, weights)
            pos = res.positions[0]
            if pos is None:
                unrealizable += 1
            else:
                # coste de enlace con la forma previa (por su ancla)
                if prev_shape is not None and not pos.is_open:
                    total += weights.hand_movement * abs(pos.fret - prev_shape.anchor_fret) * 0.5
                total += _node_cost(pos, weights, config)
                prev_shape = ChordShape(positions=[pos])
            positions[group[0][0]] = pos
            continue

        shapes = _chord_shapes(pitches, config)
        if not shapes:
            unrealizable += len(pitches)
            continue
        scored = []
        for sh in shapes:
            c = _shape_node_cost(sh, weights, config)
            if prev_shape is not None:
                c += _shape_transition(prev_shape, sh, weights)
            scored.append((c, sh))
        best_cost, best_shape = min(scored, key=lambda t: t[0])
        total += best_cost
        prev_shape = best_shape
        # mapea cada posición de la forma a su evento por altura
        by_pitch: dict[int, list[Position]] = {}
        for p in best_shape.positions:
            by_pitch.setdefault(p.pitch, []).append(p)
        for idx, e in group:
            plist = by_pitch.get(e["pitch_midi"])
            if plist:
                positions[idx] = plist.pop(0)
            else:
                unrealizable += 1

    return TabResult(
        positions=positions,
        total_cost=round(total, 3),
        diagnostics={"unrealizable": unrealizable, "n_groups": len(groups)},
    )


def positions_to_tablature(pos: Position, config: TabConfig) -> dict:
    """Convierte una Position al campo `tablature` (§8.2): cuerda notacional y traste."""
    return {"string": config.string_number(pos.string_index), "fret": pos.fret}


def string_family(instrument: str) -> str | None:
    """`bass` o `guitar` para cualquier variante (`electric_bass`, `lead_guitar`…)."""
    return next((family for family in ("bass", "guitar") if family in instrument), None)


DEFAULT_PRESET = {"bass": "bass4", "guitar": "guitar"}


def config_for(
    instrument: str,
    tuning_names: list[str] | None = None,
    capo: int = 0,
    max_fret: int = 24,
    prefer: str = "compact",
) -> TabConfig:
    """TabConfig a partir de la afinación del usuario o el preset por instrumento (F3.4, F3.7)."""
    if tuning_names:
        return TabConfig.from_names(tuning_names, capo=capo, max_fret=max_fret, prefer=prefer)
    preset = DEFAULT_PRESET.get(string_family(instrument) or "", "guitar")
    return TabConfig.preset(preset, capo=capo, max_fret=max_fret, prefer=prefer)


def attach_tablature(events, config: TabConfig, weights: CostWeights | None = None) -> dict:
    """Calcula la digitación de los eventos de nota y rellena su campo `tablature` in situ.

    `events`: lista de `MusicalEvent` (se modifican los de tipo nota). Devuelve las métricas.
    """
    from music_schema import EventType, TablatureInfo

    notes = [e for e in events if e.type == EventType.NOTE and e.pitch_midi is not None]
    payload = [{"time_seconds": e.time_seconds, "pitch_midi": e.pitch_midi} for e in notes]
    result = optimize(payload, config, weights)
    for e, pos in zip(notes, result.positions, strict=True):
        if pos is not None:
            tab = positions_to_tablature(pos, config)
            e.tablature = TablatureInfo(string=tab["string"], fret=tab["fret"])
    return tablature_metrics(result)


def tablature_metrics(result: TabResult) -> dict:
    """Métricas de calidad de la tablatura (F3.6, §12.1)."""
    placed = [p for p in result.positions if p is not None]
    total = len(result.positions)
    realizable = len(placed) / total if total else 1.0
    fretted = [p.fret for p in placed if not p.is_open]
    displacements = [abs(fretted[i] - fretted[i - 1]) for i in range(1, len(fretted))]
    mean_disp = sum(displacements) / len(displacements) if displacements else 0.0
    max_stretch = 0
    # consistencia de posición: fracción de transiciones sin salto (>4 trastes)
    jumps = sum(1 for d in displacements if d > 4)
    consistency = 1.0 - (jumps / len(displacements)) if displacements else 1.0
    if fretted:
        max_stretch = max(fretted) - min(fretted)
    return {
        "realizable_ratio": round(realizable, 3),
        "mean_displacement": round(mean_disp, 2),
        "max_stretch": max_stretch,
        "position_consistency": round(consistency, 3),
        "n_unrealizable": total - len(placed),
    }
