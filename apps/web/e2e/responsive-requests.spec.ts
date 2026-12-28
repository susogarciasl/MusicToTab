import { expect, test, type Page } from "@playwright/test";
import { installMusicToTabMocks, PROJECT_ID, SCORE_BARS } from "./fixtures/music-to-tab";

async function openSong(page: Page) {
  await installMusicToTabMocks(page, { initialJobs: [] });
  await page.goto(`/projects/${PROJECT_ID}?view=prepare`);
  await page.locator(".song-row").first().waitFor({ state: "visible" });
}

async function expectInsideViewport(page: Page, selector: string) {
  const box = await page.locator(selector).boundingBox();
  const viewport = page.viewportSize();
  expect(box).not.toBeNull();
  expect(box!.x).toBeGreaterThanOrEqual(-1);
  expect(box!.y).toBeGreaterThanOrEqual(-1);
  expect(box!.x + box!.width).toBeLessThanOrEqual(viewport!.width + 1);
  expect(box!.y + box!.height).toBeLessThanOrEqual(viewport!.height + 1);
}

test("«Now I want…» y «I want to change…» están en todas las vistas", async ({ page }) => {
  await installMusicToTabMocks(page);
  for (const view of ["prepare", "audio", "midi", "jobs"]) {
    await page.goto(`/projects/${PROJECT_ID}?view=${view}`);
    await expect(page.getByRole("button", { name: "Now I want…" })).toBeInViewport({ ratio: 1 });
    await expect(page.getByRole("button", { name: "I want to change…" })).toBeInViewport({ ratio: 1 });
  }
});

test("pide un resultado sabiendo qué falta y cuánto tarda", async ({ page }) => {
  await openSong(page);
  await page.getByRole("button", { name: "Now I want…" }).click();
  const dialog = page.getByRole("dialog", { name: "Now I want…" });
  await expect(dialog.locator(".request-plan li")).toHaveCount(3);
  await expect(dialog.locator(".request-plan li").first()).toContainText("Ready");
  await expectInsideViewport(page, ".request-dialog");

  const sent = page.waitForRequest((r) => r.url().endsWith("/requests") && r.method() === "POST");
  await dialog.getByRole("button", { name: "Create it · ~9 min" }).click();
  expect((await sent).postDataJSON()).toMatchObject({ goal: "piano", use_vocals: true });
  await expect(dialog).toBeHidden();
});

test("toca con la partitura: un compás de entrada y dos líneas a la vista", async ({ page }) => {
  await openSong(page);
  await page.getByRole("button", { name: /^Play along with/ }).first().click();
  const reader = page.getByRole("dialog", { name: /^Play along with/ });
  const lines = reader.locator(".play-along-line");
  await expect(lines.first().locator("svg")).toBeVisible({ timeout: 30_000 });
  await expectInsideViewport(page, ".play-along");

  const shown = () =>
    lines.evaluateAll((items) => {
      const stage = document.querySelector(".play-along-stage")!.getBoundingClientRect();
      return items.flatMap((item, index) => {
        const box = item.getBoundingClientRect();
        const inside = box.top >= stage.top - 1 && box.bottom <= stage.bottom + 1;
        return getComputedStyle(item).visibility === "visible" && inside ? [index] : [];
      });
    });
  expect(await lines.count()).toBeGreaterThan(2);
  expect(await shown()).toEqual([0, 1]);

  // El compás de entrada va en su franja: la barra de la partitura espera.
  await reader.getByRole("button", { name: "▶ Play" }).click();
  await expect(reader.locator(".play-along-count.is-active")).toBeVisible();
  await expect(reader.locator(".play-along-head")).toHaveCSS("opacity", "0");
  await expect(reader.getByText(`Bar 1 of ${SCORE_BARS}`)).toBeVisible();
  await expect(reader.locator(".play-along-count.is-active")).toHaveCount(0);
  await expect(reader.locator(".play-along-head")).toHaveCSS("opacity", "1");
  await expect(reader.getByText(`Bar 3 of ${SCORE_BARS}`)).toBeVisible();

  await reader.getByRole("button", { name: "❚❚ Pause" }).click();
  await expect(reader.getByRole("button", { name: "▶ Play" })).toBeVisible();
  // En la segunda línea se ven la segunda y la tercera.
  await lines.nth(1).click({ position: { x: 60, y: 20 } });
  await expect.poll(shown).toEqual([1, 2]);

  await page.keyboard.press("Escape");
  await expect(reader).toBeHidden();
});

test("la barra pasa por todos los compases, también por los silencios que se imprimen juntos", async ({ page }) => {
  await openSong(page);
  await page.getByRole("button", { name: /^Play along with/ }).first().click();
  const reader = page.getByRole("dialog", { name: /^Play along with/ });
  await expect(reader.locator(".play-along-line svg").first()).toBeVisible({ timeout: 30_000 });
  const place = () =>
    reader.locator(".play-along-head").evaluate((head) => {
      const [, x, y] = head.style.transform.match(/3d\(([-\d.]+)px, ([-\d.]+)px/)!;
      return { x: Number(x), y: Number(y) };
    });
  let previous = await place();
  for (let bar = 2; bar <= SCORE_BARS; bar += 1) {
    await reader.getByRole("button", { name: "Next bar" }).click();
    await expect(reader.getByText(`Bar ${bar} of ${SCORE_BARS}`)).toBeVisible();
    const now = await place();
    expect(now.y > previous.y || (now.y === previous.y && now.x > previous.x), `compás ${bar}`).toBe(true);
    previous = now;
  }
});

test("cambiar de pistas mientras carga, y con los enlaces caducados, suena igual", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "phone-reference", "Flujo funcional único");
  await installMusicToTabMocks(page, { initialJobs: [], expiredAudio: true });
  await page.goto(`/projects/${PROJECT_ID}?view=prepare`);
  await page.getByRole("button", { name: /^Play along with/ }).first().click();
  const reader = page.getByRole("dialog", { name: /^Play along with/ });
  await expect(reader.locator(".play-along-line svg").first()).toBeVisible({ timeout: 30_000 });
  await reader.getByRole("button", { name: "▶ Play" }).click();
  await reader.getByRole("button", { name: "Bass", exact: true }).click();
  await expect(reader.getByRole("button", { name: "❚❚ Pause" })).toBeVisible();
  await expect(reader.getByRole("alert")).toHaveCount(0);
  await expect(reader.getByText(`Bar 2 of ${SCORE_BARS}`)).toBeVisible();
});

test("avisa si lo elegido no se oye hasta pasados dos compases", async ({ page }) => {
  await openSong(page);
  await page.getByRole("button", { name: /^Play along with/ }).first().click();
  const reader = page.getByRole("dialog", { name: /^Play along with/ });
  await expect(reader.locator(".play-along-line svg").first()).toBeVisible({ timeout: 30_000 });
  const notice = reader.locator(".play-along-entry");
  const only = async (...names: string[]) => {
    for (const name of ["Vocals", "Piano", "Bass", "Drums", "Guitar", "Other"]) {
      const track = reader.getByRole("button", { name, exact: true });
      const on = (await track.getAttribute("aria-pressed")) === "true";
      if (on !== names.includes(name)) await track.click();
    }
  };

  // Con todas suena desde el principio.
  await expect(notice).toHaveCount(0);
  await only("Drums");
  await expect(notice).toContainText("Drums starts at 0:20");
  await expectInsideViewport(page, ".play-along-entry");
  await only("Drums", "Guitar");
  await expect(notice).toContainText("Mix starts at 0:12");
  // Con una que suene ya no hace falta, y entrar en el segundo compás no es tardar.
  await only("Drums", "Vocals");
  await expect(notice).toHaveCount(0);
  await only("Bass");
  await expect(notice).toHaveCount(0);
  await only();
  await expect(notice).toHaveCount(0);

  await only("Drums");
  await reader.getByRole("button", { name: "▶ Play" }).click();
  await expect(notice).toContainText("Drums starts at 0:20");
  await notice.getByRole("button", { name: /^Go to bar/ }).click();
  await expect(notice).toHaveCount(0);
  await expect(reader.getByRole("button", { name: "❚❚ Pause" })).toBeVisible();
  await reader.getByRole("button", { name: "❚❚ Pause" }).click();
  await expect(notice).toHaveCount(0);
});

test("una tablatura con tresillos se ve a su tamaño, línea a línea", async ({ page }) => {
  await installMusicToTabMocks(page, { initialJobs: [], tablature: true });
  await page.goto(`/projects/${PROJECT_ID}?view=prepare`);
  await page.getByRole("button", { name: /^Play along with/ }).locator("visible=true").first().click();
  const reader = page.getByRole("dialog", { name: /^Play along with/ });
  await expect(reader.locator(".play-along-line svg").first()).toBeVisible({ timeout: 30_000 });
  const heights = await reader
    .locator(".play-along-line svg")
    .evaluateAll((lines) => lines.map((line) => (line as SVGSVGElement).viewBox.baseVal.height));
  expect(heights).toHaveLength(6);
  expect(Math.max(...heights)).toBeLessThan(Math.min(...heights) * 1.8);
  // Ninguna línea se ha quedado sin sus notas.
  const notes = await reader
    .locator(".play-along-line svg")
    .evaluateAll((lines) => lines.map((line) => line.querySelectorAll(".vf-stavenote, .vf-tabnote").length));
  expect(Math.min(...notes)).toBeGreaterThan(0);
});
