import { expect, test, type Page, type TestInfo } from "@playwright/test";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import { installMusicToTabMocks, project, PROJECT_ID } from "./fixtures/music-to-tab";

interface OverflowFinding {
  selector: string;
  clientWidth: number;
  scrollWidth: number;
  overflowX: string;
}

interface TouchFinding {
  selector: string;
  label: string;
  width: number;
  height: number;
}

interface ResponsiveAudit {
  viewport: { width: number; height: number };
  document: { clientWidth: number; scrollWidth: number; scrollHeight: number };
  internalOverflows: OverflowFinding[];
  touchTargetsBelow44: TouchFinding[];
}

const baselineBudgets: Record<string, { internalOverflows: number; touchTargetsBelow44: number }> = {
  "phone-small": { internalOverflows: 0, touchTargetsBelow44: 1 },
  "phone-reference": { internalOverflows: 0, touchTargetsBelow44: 1 },
  "phone-large": { internalOverflows: 0, touchTargetsBelow44: 1 },
  "phone-landscape": { internalOverflows: 0, touchTargetsBelow44: 1 },
  tablet: { internalOverflows: 2, touchTargetsBelow44: 49 },
  "tablet-landscape": { internalOverflows: 2, touchTargetsBelow44: 49 },
  laptop: { internalOverflows: 0, touchTargetsBelow44: 58 },
  desktop: { internalOverflows: 0, touchTargetsBelow44: 58 },
};

async function openFixture(page: Page, path: string) {
  await installMusicToTabMocks(page);
  await page.goto(path);
  await page.waitForLoadState("domcontentloaded");
  if (path.startsWith(`/projects/${PROJECT_ID}`)) {
    await page.locator(".studio-shell").waitFor({ state: "visible" });
  } else if (path === "/projects") {
    await page.getByRole("link", { name: project.title }).waitFor({ state: "visible" });
  }
}

async function expectNoDocumentOverflow(page: Page) {
  const dimensions = await page.evaluate(() => ({
    clientWidth: document.documentElement.clientWidth,
    scrollWidth: document.documentElement.scrollWidth,
  }));
  expect(dimensions.scrollWidth, JSON.stringify(dimensions)).toBeLessThanOrEqual(
    dimensions.clientWidth + 1,
  );
}

async function collectAudit(page: Page): Promise<ResponsiveAudit> {
  return page.evaluate(() => {
    function selectorFor(element: Element) {
      const name = element.tagName.toLowerCase();
      const id = element.id ? `#${element.id}` : "";
      const classes = [...element.classList].slice(0, 3).map((value) => `.${value}`).join("");
      return `${name}${id}${classes}`;
    }

    const internalOverflows = [...document.body.querySelectorAll("*")]
      .filter((element) => {
        const htmlElement = element as HTMLElement;
        const style = getComputedStyle(element);
        const intentionalEllipsis = style.overflowX === "hidden" && style.textOverflow === "ellipsis";
        return (
          !intentionalEllipsis &&
          !element.classList.contains("sr-only") &&
          htmlElement.clientWidth > 0 &&
          htmlElement.scrollWidth > htmlElement.clientWidth + 2
        );
      })
      .slice(0, 40)
      .map((element) => {
        const htmlElement = element as HTMLElement;
        return {
          selector: selectorFor(element),
          clientWidth: htmlElement.clientWidth,
          scrollWidth: htmlElement.scrollWidth,
          overflowX: getComputedStyle(element).overflowX,
        };
      });

    const touchTargetsBelow44 = [...document.querySelectorAll("button, summary, input, select")]
      .filter((element) => {
        const htmlElement = element as HTMLElement;
        const style = getComputedStyle(element);
        const rect = htmlElement.getBoundingClientRect();
        return (
          style.display !== "none" &&
          style.visibility !== "hidden" &&
          Number(style.opacity) > 0 &&
          rect.width > 1 &&
          rect.height > 1 &&
          (rect.width < 44 || rect.height < 44)
        );
      })
      .slice(0, 60)
      .map((element) => {
        const rect = element.getBoundingClientRect();
        return {
          selector: selectorFor(element),
          label:
            element.getAttribute("aria-label") ??
            element.textContent?.trim().replace(/\s+/g, " ").slice(0, 80) ??
            "",
          width: Math.round(rect.width),
          height: Math.round(rect.height),
        };
      });

    return {
      viewport: { width: innerWidth, height: innerHeight },
      document: {
        clientWidth: document.documentElement.clientWidth,
        scrollWidth: document.documentElement.scrollWidth,
        scrollHeight: document.documentElement.scrollHeight,
      },
      internalOverflows,
      touchTargetsBelow44,
    };
  });
}

async function attachAudit(page: Page, testInfo: TestInfo, audit: ResponsiveAudit) {
  const baselineDirectory = path.resolve(process.cwd(), "e2e-results", "responsive-baseline");
  const auditPath = path.join(baselineDirectory, `${testInfo.project.name}.json`);
  const screenshotPath = path.join(baselineDirectory, `${testInfo.project.name}.png`);
  await mkdir(baselineDirectory, { recursive: true });
  await writeFile(auditPath, JSON.stringify(audit, null, 2), "utf8");
  await page.screenshot({ fullPage: true, path: screenshotPath });

  await testInfo.attach("responsive-audit.json", {
    body: Buffer.from(JSON.stringify(audit, null, 2)),
    contentType: "application/json",
  });
  await testInfo.attach("responsive-baseline.png", {
    body: await page.screenshot({ fullPage: true }),
    contentType: "image/png",
  });
}

test("la lista de proyectos carga sin overflow del documento", async ({ page }) => {
  await openFixture(page, "/projects");
  await expect(page.getByRole("heading", { name: "Projects", level: 1 })).toBeVisible();
  await expect(page.getByRole("link", { name: project.title })).toBeVisible();
  await expectNoDocumentOverflow(page);
});

test("el estudio carga el shell adaptativo sin overflow del documento", async ({ page }) => {
  await openFixture(page, `/projects/${PROJECT_ID}`);
  await expect(page.getByRole("heading", { name: project.title })).toBeVisible();
  await expect(page.getByRole("button", { name: "Now I want…" })).toBeVisible();
  await expect(page.getByRole("button", { name: "I want to change…" })).toBeVisible();
  await expect(page.locator("#studio-tracks-panel")).toHaveCount(1);
  await expect(page.locator("#studio-jobs-panel")).toHaveCount(1);
  await expectNoDocumentOverflow(page);
});

test("genera un baseline medido de deuda responsive", async ({ page }, testInfo) => {
  await openFixture(page, `/projects/${PROJECT_ID}`);
  const audit = await collectAudit(page);
  await attachAudit(page, testInfo, audit);
  const budget = baselineBudgets[testInfo.project.name];

  expect(audit.internalOverflows.length).toBeLessThanOrEqual(budget.internalOverflows);
  expect(audit.touchTargetsBelow44.length).toBeLessThanOrEqual(budget.touchTargetsBelow44);
});

test("usa diálogos propios y no los del navegador", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "phone-reference", "Comprobación funcional única");
  const nativeDialogs: string[] = [];
  page.on("dialog", async (dialog) => {
    nativeDialogs.push(dialog.type());
    await dialog.dismiss();
  });

  await openFixture(page, `/projects/${PROJECT_ID}`);
  await page.getByRole("button", { name: "Now I want…" }).click();
  await expect(page.getByRole("dialog", { name: "Now I want…" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog")).toHaveCount(0);

  await page.goto("/projects");
  await page.getByRole("button", { name: `Delete ${project.title}` }).click();
  await expect(page.getByRole("dialog", { name: "DELETE PROJECT" })).toBeVisible();
  expect(nativeDialogs).toEqual([]);
  await page.getByRole("button", { name: "Cancel" }).click();
});

test("sincroniza vistas, historial y navegación adaptativa", async ({ page }, testInfo) => {
  await openFixture(page, `/projects/${PROJECT_ID}`);
  await expect(page).toHaveURL(/\?view=prepare$/);

  const viewport = testInfo.project.use.viewport as { width: number; height: number };
  const singleView = viewport.width < 600 || (viewport.width < 900 && viewport.height <= 500);
  const drawerView = viewport.width >= 600 && viewport.width < 900 && viewport.height > 500;
  const splitView = viewport.width >= 900 && viewport.width < 1200;

  const prepare = page.locator("#studio-prepare-panel");
  const tracks = page.locator("#studio-tracks-panel");
  const jobs = page.locator("#studio-jobs-panel");
  const mobileNav = page.locator(".studio-navigation-mobile");
  const compactNav = page.locator(".studio-navigation-compact");

  if (singleView) {
    await expect(mobileNav).toBeVisible();
    await expect(compactNav).toBeHidden();
    await expect(prepare).toBeVisible();
    await expect(tracks).toBeHidden();
    await expect(jobs).toBeHidden();
  } else if (drawerView) {
    await expect(compactNav).toBeVisible();
    await expect(mobileNav).toBeHidden();
    await expect(prepare).not.toHaveAttribute("aria-hidden", "true");
    await expect(tracks).toHaveAttribute("aria-hidden", "true");
  } else if (splitView) {
    await expect(compactNav).toBeVisible();
    await expect(prepare).toBeVisible();
    await expect(tracks).toBeVisible();
  } else {
    await expect(compactNav).toBeHidden();
    await expect(mobileNav).toBeHidden();
    await expect(prepare).toBeVisible();
    await expect(tracks).toBeVisible();
    await expect(jobs).toBeVisible();
  }

  const activeNavigation = singleView ? mobileNav : compactNav;
  if (viewport.width < 1200) {
    await activeNavigation.getByRole("button", { name: /Tracks/ }).click();
  } else {
    await page.getByRole("button", { name: /AUDIO TRACKS/ }).click();
  }
  await expect(page).toHaveURL(/\?view=audio$/);
  await expect(tracks).not.toHaveAttribute("aria-hidden", "true");
  if (testInfo.project.name === "phone-reference") {
    const phaseDirectory = path.resolve(process.cwd(), "e2e-results", "responsive-phase-1");
    await mkdir(phaseDirectory, { recursive: true });
    await page.screenshot({ path: path.join(phaseDirectory, "phone-audio.png") });
  }

  await page.getByRole("button", { name: /^SCORES/ }).click();
  await expect(page).toHaveURL(/\?view=midi$/);
  await expect(page.locator(".midi-studio")).toBeVisible();
  if (testInfo.project.name === "phone-reference") {
    const phaseDirectory = path.resolve(process.cwd(), "e2e-results", "responsive-phase-1");
    await page.screenshot({ path: path.join(phaseDirectory, "phone-midi.png") });
  }
  await page.reload();
  await page.locator(".studio-shell").waitFor({ state: "visible" });
  await expect(page).toHaveURL(/\?view=midi$/);
  await expect(page.locator(".midi-studio")).toBeVisible();

  if (viewport.width < 1200) {
    await activeNavigation.getByRole("button", { name: /Jobs/ }).click();
    await expect(page).toHaveURL(/\?view=jobs$/);
    await expect(jobs).not.toHaveAttribute("aria-hidden", "true");
    if (singleView) await expect(jobs).toBeVisible();
    if (testInfo.project.name === "phone-reference") {
      const phaseDirectory = path.resolve(process.cwd(), "e2e-results", "responsive-phase-1");
      await page.screenshot({ path: path.join(phaseDirectory, "phone-jobs.png") });
    }

    await page.goBack();
    await expect(page).toHaveURL(/\?view=midi$/);
    await expect(tracks).not.toHaveAttribute("aria-hidden", "true");
  }

  await expectNoDocumentOverflow(page);
});

test("mantiene la selección del mezclador al cambiar de vista", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "phone-reference", "Comprobación funcional única");
  await openFixture(page, `/projects/${PROJECT_ID}?view=audio`);

  const firstTrack = page.getByRole("button", { name: "Include Vocals in playback" });
  await expect(firstTrack).toHaveAttribute("aria-pressed", "true");
  await firstTrack.click();
  await page.locator(".studio-navigation-mobile").getByRole("button", { name: /Jobs/ }).click();
  await page.locator(".studio-navigation-mobile").getByRole("button", { name: /Tracks/ }).click();
  await expect(firstTrack).toHaveAttribute("aria-pressed", "false");
});
