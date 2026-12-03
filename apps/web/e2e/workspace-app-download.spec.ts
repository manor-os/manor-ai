import { expect, test, type Page } from "@playwright/test";
import { readFile } from "node:fs/promises";
import JSZip from "jszip";

const picture = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j9WQAAAAASUVORK5CYII=", "base64");
const files = [
  { document_id: "audio", name: "song.wav", bytes: Buffer.from([82, 73, 70, 70, 0, 255, 13, 10]) },
  { document_id: "cover", name: "cover.png", bytes: picture },
  ...Array.from({ length: 14 }, (_, index) => ({ document_id: `doc_${index}`, name: `notes-${index}.md`, bytes: Buffer.from(`Document ${index}\n歌词`) })),
  { document_id: "duplicate", name: "notes-0.md", bytes: Buffer.from("Another document") },
];

async function setup(page: Page, title: string, denied = false) {
  await page.addInitScript(() => localStorage.setItem("manor_locale", "en"));
  const deliverables = title === "Research report" ? [
    { document_id: "report", name: "research.md", bytes: Buffer.from("Research findings") },
    { document_id: "data", name: "evidence.csv", bytes: Buffer.from("source,value\nStudy,42") },
  ] : files;
  const requests: string[] = [];
  let reject = denied;
  await page.route("**/api/v1/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/components/deliveries/data")) return route.fulfill({ json: {
      component_key: "deliveries", context: { kind: "workspace", id: "download-fixture" }, status: "ready",
      blocks: [{ key: "files", type: "gallery", source: "results", status: "ready", items: [{
        id: "family", title, status: "completed", downloadable: true, run_id: "delivered-edition", workflow_id: "flow",
        media: [{ document_id: "cover", title: "cover.png", mime_type: "image/png", thumbnail_url: `data:image/png;base64,${picture.toString("base64")}` }],
        fields: [{ label: "Artist", value: "Simon", format: "text" }],
      }] }],
    } });
    if (path.endsWith("/workflows/runs/delivered-edition")) return route.fulfill({ json: {
      id: "delivered-edition", status: "completed", variables: { __result: {
        schema_version: "workflow-file-collection/v1", title, delivery_verified: true, preparation_completed: true,
        files: deliverables.map(({ bytes: _bytes, ...file }) => file),
      } },
    } });
    const id = path.match(/\/documents\/([^/]+)\/download$/)?.[1];
    if (id) {
      requests.push(id);
      if (reject && id === "cover") return route.fulfill({ status: 403, json: { detail: "Read access revoked" } });
      return route.fulfill({ contentType: "application/octet-stream", body: deliverables.find((file) => file.document_id === id)!.bytes });
    }
    return route.fulfill({ json: {} });
  });
  await page.goto("/e2e/fixtures/workspace-app-download.html");
  return { requests, deliverables, allow: () => { reject = false; } };
}

for (const [width, title] of [[1440, "Make to spark"], [390, "Research report"]] as const) {
  test(`a complete collection downloads independently of its cover at ${width}px`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width, height: 900 });
    const { requests, deliverables } = await setup(page, title);
    const button = page.getByRole("button", { name: `Download all files for ${title} (ZIP)`, exact: true });
    await expect(button).toBeVisible();
    const card = page.locator(".workspace-app-data__pack");
    const cover = await card.locator(".workspace-app-data__pack-cover").boundingBox();
    const corner = await button.boundingBox();
    expect(corner!.x + corner!.width).toBeCloseTo(cover!.x + cover!.width - 8, 0);
    expect(corner!.y).toBeCloseTo(cover!.y + 8, 0);
    await page.screenshot({ path: testInfo.outputPath(`download-${width}.png`) });
    const downloaded = page.waitForEvent("download");
    await button.click();
    const download = await downloaded;
    expect(download.suggestedFilename()).toBe(`${title}.zip`);
    const zip = await JSZip.loadAsync(await readFile((await download.path())!));
    expect(Object.keys(zip.files)).toHaveLength(deliverables.length);
    for (const file of deliverables) {
      const name = file.document_id === "duplicate" ? "notes-0 (2).md" : file.name;
      expect(await zip.file(name)!.async("nodebuffer")).toEqual(file.bytes);
    }
    expect(requests).toEqual(deliverables.map((file) => file.document_id));
    await expect(page.getByTestId("opened-run")).toBeEmpty();
    await card.click();
    await expect(page.getByTestId("opened-run")).toHaveText("delivered-edition");
  });
}

test("a denied file produces no partial ZIP and the button can retry", async ({ page }) => {
  const state = await setup(page, "Release", true);
  let downloads = 0;
  page.on("download", () => { downloads += 1; });
  const button = page.getByRole("button", { name: "Download all files for Release (ZIP)" });
  await button.click();
  await expect(page.getByText("Couldn't download all files. Please try again.")).toBeVisible();
  await expect(button).toBeEnabled();
  expect(downloads).toBe(0);
  state.allow();
  const downloaded = page.waitForEvent("download");
  await button.click();
  await downloaded;
  expect(downloads).toBe(1);
});
