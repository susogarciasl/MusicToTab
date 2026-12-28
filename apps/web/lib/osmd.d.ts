declare module "opensheetmusicdisplay" {
  export class OpenSheetMusicDisplay {
    constructor(container: HTMLElement | string, options?: Record<string, unknown>);
    load(xml: string): Promise<void>;
    render(): void;
    clear(): void;
    zoom: number;
    readonly EngravingRules: { RenderXMeasuresPerLineAkaSystem: number };
    cursor: {
      show(): void;
      hide(): void;
      reset(): void;
      next(): void;
      iterator: { EndReached: boolean };
    };
  }
}
