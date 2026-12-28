import { expect, test, type Page, type TestInfo } from "@playwright/test";
import { installMusicToTabMocks, PROJECT_ID } from "./fixtures/music-to-tab";

async function openView(page: Page, view: "audio" | "midi" = "audio") {
  await installMusicToTabMocks(page);
  await page.goto(`/projects/${PROJECT_ID}?view=${view}`);
  await page.locator(".studio-shell").waitFor({ state: "visible" });
}

test("armoniza paneles y reserva un escenario central útil", async ({ page }, testInfo) => {
  await openView(page);
  const viewport = testInfo.project.use.viewport as { width: number; height: number };
  const source = page.locator("#studio-prepare-panel");
  const tracks = page.locator("#studio-tracks-panel");

  if (viewport.width >= 900 && viewport.width < 1200) {
    await expect(source).toBeHidden();
    const trackBox = await tracks.boundingBox();
    expect(trackBox?.width ?? 0).toBeGreaterThan(viewport.width * 0.9);
    await page.locator(".studio-navigation-compact").getByRole("button", { name: "Song" }).click();
    await expect(source).toBeVisible();
    await page.locator(".studio-navigation-compact").getByRole("button", { name: /Tracks/ }).click();
    await expect(source).toBeHidden();
  }

  if (viewport.width >= 1200) {
    const trackBox = await tracks.boundingBox();
    expect(trackBox?.width ?? 0).toBeGreaterThanOrEqual(650);
    expect(trackBox?.height ?? 0).toBeGreaterThanOrEqual(500);
  }

  const dimensions = await page.evaluate(() => ({
    clientWidth: document.documentElement.clientWidth,
    scrollWidth: document.documentElement.scrollWidth,
  }));
  expect(dimensions.scrollWidth).toBeLessThanOrEqual(dimensions.clientWidth + 1);
});

test("cambiar de móvil a escritorio no reinicia selección ni posición", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "phone-reference", "Flujo de redimensionado único");
  await openView(page);

  const mobileVoice = page.getByRole("button", { name: "Include Vocals in playback" });
  await mobileVoice.click();
  await page.setViewportSize({ width: 1024, height: 768 });
  const desktopVoice = page.locator(".mixer-track-desktop").nth(1).locator(".mixer-select-toggle");
  await expect(desktopVoice).toHaveAttribute("aria-pressed", "false");

  await page.getByRole("button", { name: /^SCORES/ }).click();
  await expect(page.getByText("Loading the notes…")).toBeHidden();
  const seek = page.getByRole("slider", { name: "MIDI position" });
  await seek.fill("1");
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(seek).toHaveValue("1");
  await page.setViewportSize({ width: 1366, height: 768 });
  await expect(seek).toHaveValue("1");
});
