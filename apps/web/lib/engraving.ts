import { fetchMusicXml } from "./score";

/** Lo que se usa de OpenSheetMusicDisplay por dentro; sus tipos no lo publican. */
interface Box {
  AbsolutePosition: { x: number; y: number };
  Size: { width: number; height: number };
}
interface EngravedMeasure {
  PositionAndShape: Box;
  beginInstructionsWidth?: number;
  /** `multipleRestMeasures`: compases de silencio que se imprimen juntos en este. */
  parentSourceMeasure: { measureListIndex: number; multipleRestMeasures?: number };
  staffEntries: Array<{
    relInMeasureTimestamp: { RealValue: number };
    PositionAndShape: Box;
  }>;
}
interface EngravedSystem {
  PositionAndShape: Box;
  StaffLines: Array<{ PositionAndShape: Box; StaffHeight: number }>;
  GraphicalMeasures: Array<Array<EngravedMeasure | undefined>>;
}
interface EngravedSheet {
  MusicPages: Array<{ PositionAndShape: Box; MusicSystems: EngravedSystem[] }>;
  Title?: { PositionAndShape: Box };
}

export interface Engraving {
  sheet: EngravedSheet;
  pages: SVGSVGElement[];
  /** Quita la partitura de la página; las líneas ya extraídas siguen valiendo. */
  dispose: () => void;
}

/**
 * Graba la partitura en páginas A4. El PDF y la lectura en pantalla salen de aquí, así que los
 * compases de cada línea son siempre los mismos.
 */
export async function engraveScore(versionId: string, semitones: number): Promise<Engraving> {
  const [xml, osmdModule] = await Promise.all([
    fetchMusicXml(versionId, false, semitones),
    import("opensheetmusicdisplay"),
  ]);
  const bundle = osmdModule as unknown as {
    OpenSheetMusicDisplay?: typeof osmdModule.OpenSheetMusicDisplay;
    default?: { OpenSheetMusicDisplay?: typeof osmdModule.OpenSheetMusicDisplay };
  };
  const OpenSheetMusicDisplay =
    bundle.OpenSheetMusicDisplay ?? bundle.default?.OpenSheetMusicDisplay;
  if (!OpenSheetMusicDisplay) throw new Error("The score could not be laid out");

  const host = document.createElement("div");
  Object.assign(host.style, {
    position: "fixed",
    left: "-10000px",
    top: "0",
    width: "794px",
    background: "#ffffff",
    opacity: "0",
    pointerEvents: "none",
  });
  document.body.appendChild(host);
  try {
    const osmd = new OpenSheetMusicDisplay(host, {
      autoResize: false,
      backend: "svg",
      pageFormat: "A4_P",
      pageBackgroundColor: "#FFFFFF",
      drawTitle: true,
    });
    // Cuatro compases por línea como mucho: con más, las semicorcheas se montan.
    osmd.EngravingRules.RenderXMeasuresPerLineAkaSystem = 4;
    await osmd.load(xml);
    osmd.zoom = 0.7;
    osmd.render();
    const pages = [...host.querySelectorAll<SVGSVGElement>("svg")];
    if (pages.length === 0) throw new Error("The score could not be laid out");
    // Los silencios ocultos llegan en un color transparente que otros programas pintan en negro.
    host.querySelectorAll('[fill="#00000000"]').forEach((hidden) => hidden.remove());
    return {
      sheet: (osmd as unknown as { GraphicSheet: EngravedSheet }).GraphicSheet,
      pages,
      dispose: () => {
        osmd.clear();
        host.remove();
      },
    };
  } catch (caught) {
    host.remove();
    throw caught;
  }
}

export function saveFile(url: string, filename: string) {
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.rel = "noopener";
  document.body.appendChild(link);
  link.click();
  link.remove();
}

export function exportFilename(name: string, semitones: number, suffix: string): string {
  const safe = name.toLowerCase().replace(/[^a-z0-9_-]+/g, "-").replace(/^-+|-+$/g, "");
  const key = semitones === 0 ? "" : `${semitones > 0 ? "+" : ""}${semitones}-`;
  return `${safe || "track"}-${key}${suffix}`;
}

export async function downloadScorePdf(versionId: string, name: string, semitones = 0) {
  const [engraving, jspdfModule, svg2pdfModule] = await Promise.all([
    engraveScore(versionId, semitones),
    import("jspdf"),
    import("svg2pdf.js"),
  ]);
  try {
    type Svg2Pdf = typeof import("svg2pdf.js").svg2pdf;
    const bundle = svg2pdfModule as unknown as {
      svg2pdf?: Svg2Pdf;
      default?: { svg2pdf?: Svg2Pdf };
    };
    const svg2pdf = bundle.svg2pdf ?? bundle.default?.svg2pdf;
    if (!svg2pdf) throw new Error("The PDF generator could not be initialized");
    const pdf = new jspdfModule.jsPDF({
      orientation: "portrait",
      unit: "mm",
      format: "a4",
      compress: true,
    });
    const pageWidth = pdf.internal.pageSize.getWidth();
    const pageHeight = pdf.internal.pageSize.getHeight();
    for (const [index, page] of engraving.pages.entries()) {
      // svg2pdf no dibuja textos con el tamaño en puntos, que es como llega el tempo.
      for (const text of page.querySelectorAll<SVGTextElement>('text[font-size$="pt"]')) {
        const points = parseFloat(text.getAttribute("font-size") ?? "12");
        text.setAttribute("font-size", `${(points * 4) / 3}px`);
      }
      if (index > 0) pdf.addPage("a4", "portrait");
      const viewBox = page.viewBox.baseVal;
      const sourceWidth = viewBox.width || page.getBoundingClientRect().width;
      const sourceHeight = viewBox.height || page.getBoundingClientRect().height;
      const scale = Math.min(pageWidth / sourceWidth, pageHeight / sourceHeight);
      const width = sourceWidth * scale;
      const height = sourceHeight * scale;
      await svg2pdf(page, pdf, {
        x: (pageWidth - width) / 2,
        y: (pageHeight - height) / 2,
        width,
        height,
      });
    }
    pdf.save(exportFilename(name, semitones, "score.pdf"));
  } finally {
    engraving.dispose();
  }
}

/** Un compás dentro de su línea: dónde cae cada momento, en negras desde su comienzo. */
export interface LineBar {
  index: number;
  left: number;
  right: number;
  marks: Array<{ quarter: number; x: number }>;
}

/** Una línea de la partitura, recortada de su página. Medidas en unidades del SVG. */
export interface ScoreLine {
  svg: SVGSVGElement;
  width: number;
  height: number;
  staffTop: number;
  staffBottom: number;
  bars: LineBar[];
}

const UNIT = 10;
const SIDE = 8;
const BRACE = 16;
const GAP = 6;

/**
 * Con un tresillo en la tablatura, OpenSheetMusicDisplay deja un grupo sin cerrar y mete dentro las líneas
 * siguientes: parecerían una sola, altísima. Se deshacen los grupos que contengan otro pentagrama.
 */
function separateStaves(root: Element) {
  for (;;) {
    const parent = root.querySelector(".staffline .staffline")?.parentElement;
    if (!parent) return;
    parent.replaceWith(...parent.childNodes);
  }
}

/** Reparte cada página en sus líneas, tal como están en el PDF. */
export function splitIntoLines({ sheet, pages }: Engraving): ScoreLine[] {
  const lines: ScoreLine[] = [];
  const placed = sheet.MusicPages.flatMap((page, pageIndex) =>
    page.MusicSystems.map((system) => ({ system, pageIndex, origin: page.PositionAndShape })),
  );
  const spans = placed.map(({ system, origin }) => {
    const staves = system.StaffLines;
    const last = staves[staves.length - 1];
    return {
      left: (system.PositionAndShape.AbsolutePosition.x - origin.AbsolutePosition.x) * UNIT,
      right: Math.max(
        ...system.GraphicalMeasures.map((measure) => {
          const box = measure.find(Boolean)!.PositionAndShape;
          return (box.AbsolutePosition.x - origin.AbsolutePosition.x + box.Size.width) * UNIT;
        }),
      ),
      top: (staves[0].PositionAndShape.AbsolutePosition.y - origin.AbsolutePosition.y) * UNIT,
      bottom:
        (last.PositionAndShape.AbsolutePosition.y - origin.AbsolutePosition.y + last.StaffHeight) *
        UNIT,
    };
  });
  const left = Math.min(...spans.map((span) => span.left)) - BRACE;
  const right = Math.max(...spans.map((span) => span.right)) + SIDE;

  pages.forEach((page, pageIndex) => {
    const own = placed
      .map((item, index) => ({ ...item, ...spans[index] }))
      .filter((item) => item.pageIndex === pageIndex);
    if (own.length === 0) return;
    // El título está por encima de la primera línea y no se toca.
    const title = pageIndex === 0 ? sheet.Title?.PositionAndShape : undefined;
    const ceiling = title
      ? (title.AbsolutePosition.y - own[0].origin.AbsolutePosition.y) * UNIT + 4
      : -Infinity;
    const limits = own.map((item, index) =>
      index + 1 < own.length ? (item.bottom + own[index + 1].top) / 2 : Infinity,
    );
    const root = page.children.length === 1 ? page.children[0] : page;
    separateStaves(root);
    const groups = own.map(() => ({
      nodes: [] as Element[],
      top: Infinity,
      bottom: -Infinity,
    }));
    for (const node of [...root.children] as SVGGraphicsElement[]) {
      if (typeof node.getBBox !== "function") continue;
      const box = node.getBBox();
      const center = box.y + box.height / 2;
      const isPaper = node.tagName === "rect" && box.height > own[0].bottom - own[0].top + 400;
      if (isPaper || (box.width === 0 && box.height === 0) || center < ceiling) continue;
      const group = groups[limits.findIndex((limit) => center < limit)];
      group.nodes.push(node);
      group.top = Math.min(group.top, box.y);
      group.bottom = Math.max(group.bottom, box.y + box.height);
    }

    own.forEach((item, index) => {
      const group = groups[index];
      const top = Math.min(group.top, item.top) - GAP;
      const height = Math.max(group.bottom, item.bottom) + GAP - top;
      const width = right - left;
      const svg = page.cloneNode(false) as SVGSVGElement;
      const parent = root === page ? svg : svg.appendChild(root.cloneNode(false));
      group.nodes.forEach((node) => parent.appendChild(node));
      svg.setAttribute("viewBox", `${left} ${top} ${width} ${height}`);
      svg.removeAttribute("width");
      svg.removeAttribute("height");
      svg.removeAttribute("id");
      svg.removeAttribute("style");
      svg.setAttribute("aria-hidden", "true");
      lines.push({
        svg,
        width,
        height,
        staffTop: item.top - top,
        staffBottom: item.bottom - top,
        bars: item.system.GraphicalMeasures.flatMap((staves) =>
          lineBars(staves, (x) => (x - item.origin.AbsolutePosition.x) * UNIT - left),
        ),
      });
    });
  });
  return lines;
}

function lineBars(
  staves: Array<EngravedMeasure | undefined>,
  toLine: (x: number) => number,
): LineBar[] {
  const measures = staves.filter((measure): measure is EngravedMeasure => Boolean(measure));
  const box = measures[0].PositionAndShape;
  const left = toLine(box.AbsolutePosition.x);
  const right = toLine(box.AbsolutePosition.x + box.Size.width);
  const instructions = Math.max(0, ...measures.map((m) => m.beginInstructionsWidth ?? 0)) * UNIT;
  const { measureListIndex, multipleRestMeasures: together = 1 } = measures[0].parentSourceMeasure;
  if (together > 1) {
    // Un silencio de varios compases es un solo dibujo: la barra lo recorre repartido entre ellos.
    const from = left + instructions;
    const step = (right - from) / together;
    return Array.from({ length: together }, (_, order) => ({
      index: measureListIndex + order,
      left: from + order * step,
      right: from + (order + 1) * step,
      marks: [{ quarter: 0, x: from + order * step }],
    }));
  }
  const byQuarter = new Map<number, number>();
  for (const entry of measures.flatMap((measure) => measure.staffEntries)) {
    const quarter = Math.round(entry.relInMeasureTimestamp.RealValue * 4 * 1000) / 1000;
    const x = toLine(entry.PositionAndShape.AbsolutePosition.x);
    byQuarter.set(quarter, Math.min(byQuarter.get(quarter) ?? Infinity, x));
  }
  if (!byQuarter.has(0)) {
    byQuarter.set(0, left + instructions + UNIT);
  }
  const marks = [...byQuarter]
    .map(([quarter, x]) => ({ quarter, x }))
    .sort((a, b) => a.quarter - b.quarter);
  return [{ index: measureListIndex, left, right, marks }];
}
