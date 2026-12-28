import { expect, test, type Page, type TestInfo } from "@playwright/test";
import { installMusicToTabMocks, PROJECT_ID } from "./fixtures/music-to-tab";

async function openProjects(page: Page) {
  await installMusicToTabMocks(page);
  await page.goto("/projects");
  await page.getByRole("heading", { name: "Your projects" }).waitFor({ state: "visible" });
}

test("no expone controles sin nombre ni identificadores duplicados", async ({ page }, testInfo) => {
  await installMusicToTabMocks(page);
  await page.goto(`/projects/${PROJECT_ID}?view=audio`);
  await page.locator(".studio-shell").waitFor({ state: "visible" });

  const audit = await page.evaluate(() => {
    const duplicateIds = [...document.querySelectorAll("[id]")]
      .map((element) => element.id)
      .filter((id, index, all) => all.indexOf(id) !== index);
    const unnamedButtons = [...document.querySelectorAll("button")].filter((button) => {
      const style = getComputedStyle(button);
      if (style.display === "none" || style.visibility === "hidden") return false;
      return !(button.getAttribute("aria-label") || button.textContent?.trim() || button.getAttribute("title"));
    }).length;
    return { duplicateIds, unnamedButtons };
  });
  expect(audit.duplicateIds).toEqual([]);
  expect(audit.unnamedButtons).toBe(0);

  const viewport = testInfo.project.use.viewport as { width: number; height: number };
  if (viewport.width < 900) {
    const sizes = await page.locator(".transport-primary, .midi-transport-primary, .mixer-track-mobile").first().evaluate((root) =>
      [...root.querySelectorAll("button, output")]
        .filter((element) => getComputedStyle(element).display !== "none")
        .map((element) => Number.parseFloat(getComputedStyle(element).fontSize)),
    );
    expect(sizes.every((size) => size >= 12)).toBe(true);
  }
});

test("atrapa y restaura el foco y conserva el borrador de creación", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "phone-reference", "Flujo de teclado único");
  await openProjects(page);
  const trigger = page.getByRole("button", { name: "New project" }).first();
  await trigger.focus();
  await trigger.click();
  const dialog = page.getByRole("dialog", { name: "Create from audio" });
  await expect(dialog.getByRole("button", { name: "Close project creation" })).toBeFocused();

  await dialog.locator('input[type="file"]').setInputFiles({
    name: "borrador-accesible.wav",
    mimeType: "audio/wav",
    buffer: Buffer.from("audio de prueba"),
  });
  await dialog.getByRole("textbox", { name: "Project title" }).fill("Borrador conservado");
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
  await expect(trigger).toBeFocused();

  await trigger.click();
  await expect(dialog.getByRole("textbox", { name: "Project title" })).toHaveValue("Borrador conservado");
  await expect(dialog.locator(".project-audio-dropzone")).toContainText("borrador-accesible.wav");
  await page.keyboard.press("Escape");
  await page.reload();
  await trigger.click();
  await expect(dialog.getByRole("textbox", { name: "Project title" })).toHaveValue("Borrador conservado");
});

test("anuncia pérdida y recuperación de conexión", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "phone-reference", "Flujo de red único");
  await installMusicToTabMocks(page);
  await page.goto(`/projects/${PROJECT_ID}?view=audio`);
  await page.locator(".audio-mixer").waitFor({ state: "visible" });
  await page.evaluate(() => window.dispatchEvent(new Event("offline")));
  await expect(page.getByRole("status").filter({ hasText: "Offline" })).toBeVisible();
  await expect(page.locator(".status-chip").filter({ hasText: "OFFLINE" })).toHaveCount(1);
  await page.evaluate(() => window.dispatchEvent(new Event("online")));
  await expect(page.getByRole("status").filter({ hasText: "Connection restored" })).toBeVisible();
});

test("respeta movimiento reducido y refluye en el equivalente a zoom 200%", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "phone-reference", "Flujo de preferencia único");
  await page.emulateMedia({ reducedMotion: "reduce" });
  await installMusicToTabMocks(page);
  await page.setViewportSize({ width: 683, height: 384 });
  await page.goto(`/projects/${PROJECT_ID}?view=midi`);
  await expect(page.getByText("Loading the notes…")).toBeHidden();
  await page.locator(".midi-track-chip").nth(1).getByRole("button", { name: "Acoustic piano", exact: true }).click();
  const motion = await page.locator(".studio-piano-key").first().evaluate((element) => ({
    transition: getComputedStyle(element).transitionDuration,
    animation: getComputedStyle(element).animationDuration,
  }));
  expect(["0s", "0.00001s", "1e-05s"]).toContain(motion.transition);
  expect(["0s", "0.00001s", "1e-05s"]).toContain(motion.animation);
  const dimensions = await page.evaluate(() => ({
    clientWidth: document.documentElement.clientWidth,
    scrollWidth: document.documentElement.scrollWidth,
  }));
  expect(dimensions.scrollWidth).toBeLessThanOrEqual(dimensions.clientWidth + 1);
});
