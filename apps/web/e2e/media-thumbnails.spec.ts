import { expect, test } from "@playwright/test";

const picture = '<svg xmlns="http://www.w3.org/2000/svg" width="160" height="90"><rect width="160" height="90" fill="teal"/></svg>';

test("updated contents refresh a thumbnail; vector and canonical references still render", async ({ page }) => {
  let revision = 1;
  await page.route("**/media/v1/thumb/**", route => route.fulfill({ contentType: "image/svg+xml", body: picture }));
  await page.route("**/api/v1/**", route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/media-urls")) return route.fulfill({ json: { items: route.request().postDataJSON().document_ids
      .filter((id: string) => id !== "vector").map((document_id: string) => ({ document_id, url: `/media/v1/thumb/${document_id}.jpg?v=${revision}` })) } });
    if (path === "/api/v1/documents/vector/preview/content") return route.fulfill({ contentType: "image/svg+xml", body: picture });
    return route.fulfill({ status: 404 });
  });
  await page.goto("/e2e/fixtures/media-thumbnails.html?review");
  await expect(page.getByAltText("Updated image")).toHaveAttribute("src", /v=1$/);
  revision = 2;
  await page.getByRole("button", { name: "Update image" }).click();
  await expect(page.getByAltText("Updated image")).toHaveAttribute("src", /v=2$/);
  await expect(page.getByAltText("Vector illustration")).toHaveAttribute("src", /^blob:/);
  await expect(page.locator(".chat-artifact-thumb")).toHaveAttribute("src", /\/media\/v1\/thumb\/canonical-doc/);
});

test("video cards allow a second play attempt after a failed stream grant", async ({ page }) => {
  const attempts = new Map<string, number>();
  await page.route("**/media/v1/thumb/**", route => route.fulfill({ contentType: "image/svg+xml", body: picture }));
  await page.route("**/api/v1/**", route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/media-urls")) return route.fulfill({ json: { items: [] } });
    if (path.endsWith("/thumbnail")) return route.fulfill({ contentType: "image/svg+xml", body: picture });
    if (path.endsWith("/stream-url")) {
      const count = (attempts.get(path) || 0) + 1;
      attempts.set(path, count);
      return count === 1 ? route.fulfill({ status: 502 }) : route.fulfill({ json: { url: "/play.mp4", expires_in: 3600 } });
    }
    return route.fulfill({ status: 404 });
  });
  await page.route("**/play.mp4", route => route.fulfill({ contentType: "video/mp4", body: "" }));
  await page.goto("/e2e/fixtures/media-thumbnails.html?review");
  for (const card of [page.getByRole("region", { name: "retry.mp4", exact: true }), page.getByRole("region", { name: "Job video" })]) {
    const play = card.getByRole("button", { name: /^Play/ });
    await play.click();
    await expect(card).toContainText(/failed|unavailable|could not be loaded/i);
    await expect(play).toBeEnabled();
    await play.click();
    await expect(card.locator("video")).toHaveCount(1);
  }
  expect([...attempts.values()]).toEqual([2, 2]);
});

test("App, chat, composer and workflow media use signed posters; only selected video loads", async ({ page }) => {
  const batches: string[][] = [], originals: string[] = [], streams: string[] = [];
  await page.route("**/media/v1/thumb/**", route => route.fulfill({ contentType: "image/svg+xml", body: picture }));
  await page.route("**/api/v1/**", route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/media-urls")) {
      const ids = route.request().postDataJSON().document_ids as string[];
      batches.push(ids);
      return route.fulfill({ json: { items: ids.map(document_id => ({ document_id, url: `/media/v1/thumb/${document_id}.jpg` })), unavailable: [] } });
    }
    if (path.endsWith("/family")) return route.fulfill({ json: [{ id: "run1", status: "completed" }] });
    if (path === "/api/v1/media/jobs") return route.fulfill({ json: Array.from({ length: 6 }, (_, i) => ({
      id: `job${i + 1}`, kind: "video", status: "completed", run_id: "run1", document_id: `doc${i + 1}`,
      result_url: `/api/v1/fs/entity/videos/${i + 1}.mp4`, created_at: `2026-11-11T00:00:0${i}Z`, duration_seconds: 5,
    })) });
    if (path.endsWith("/stream-url")) { streams.push(path); return route.fulfill({ json: { url: "/play.mp4", expires_in: 3600 } }); }
    if (/\/documents\/|\/fs\//.test(path)) originals.push(path);
    return route.fulfill({ status: 404 });
  });
  await page.route("**/play.mp4", route => route.fulfill({ contentType: "video/mp4", body: "" }));
  await page.goto("/e2e/fixtures/media-thumbnails.html");
  await expect(page.locator(".run-production__frame img")).toHaveCount(6);
  await expect(page.locator(".generated-file img")).toHaveCount(1);
  await expect(page.getByRole("region", { name: "Chat media" }).locator("img")).toHaveCount(3);
  await expect(page.getByRole("region", { name: "Workflow media" }).locator("img")).toHaveCount(2);
  expect(new Set(batches.flat())).toEqual(new Set(["doc1", "doc2", "doc3", "doc4", "doc5", "doc6", "chat", "artifact", "composer", "workflow-image", "workflow-video"]));
  expect(originals).toEqual([]);
  expect(streams).toEqual([]);
  await expect(page.locator("video")).toHaveCount(0);
  await page.getByRole("button", { name: "Play the video so far", exact: true }).click();
  await expect.poll(() => streams.length).toBe(1);
  expect(streams[0]).toBe("/api/v1/documents/doc1/stream-url");
  expect(originals).toEqual([]);
});

test("the editor media picker requests signed thumbnails, without opening original files", async ({ page }) => {
  const originals: string[] = [];
  await page.route("**/media/v1/thumb/**", route => route.fulfill({ contentType: "image/svg+xml", body: picture }));
  await page.route("**/api/v1/**", route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/media-urls")) return route.fulfill({ json: { items: route.request().postDataJSON().document_ids.map((document_id: string) => ({ document_id, url: `/media/v1/thumb/${document_id}.jpg` })) } });
    if (path === "/api/v1/documents") return route.fulfill({ json: { items: [{ id: "insert-image", name: "insert.png", file_type: "png", mime_type: "image/png" }], total: 1 } });
    originals.push(path);
    return route.fulfill({ status: 404 });
  });
  await page.goto("/e2e/fixtures/media-thumbnails.html?covers&insert");
  await expect(page.locator(".media-insert-card img")).toHaveAttribute("src", "/media/v1/thumb/insert-image.jpg");
  expect(originals).toEqual([]);
});

test("expired signatures refresh in one batch; missing posters fall back only to thumbnails", async ({ page }) => {
  let batches = 0;
  const fallbacks: string[] = [];
  await page.route("**/media/v1/thumb/**", route => {
    const url = route.request().url();
    if (url.includes("doc3")) return route.fulfill({ status: 404 });
    if (url.includes("expired")) return route.fulfill({ status: 403 });
    return route.fulfill({ contentType: "image/svg+xml", body: picture });
  });
  await page.route("**/api/v1/**", route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/media-urls")) {
      const attempt = ++batches;
      const ids = route.request().postDataJSON().document_ids as string[];
      return route.fulfill({ json: { items: ids.map(document_id => ({ document_id, url: `/media/v1/thumb/${document_id}.jpg?${attempt === 1 ? "expired" : "fresh"}` })), unavailable: [] } });
    }
    fallbacks.push(path);
    return route.fulfill({ contentType: "image/svg+xml", body: picture });
  });
  await page.goto("/e2e/fixtures/media-thumbnails.html?covers");
  await expect(page.locator("img")).toHaveCount(4);
  await expect.poll(() => page.locator("img").evaluateAll(imgs => imgs.length === 4 && imgs.every(img => (img as HTMLImageElement).naturalWidth > 0))).toBe(true);
  expect(batches).toBe(2);
  expect(fallbacks).toEqual(["/api/v1/documents/doc3/thumbnail"]);
});

test("a failed grant batch does not fan out into per-document API reads", async ({ page }) => {
  const paths: string[] = [];
  await page.route("**/media/v1/thumb/**", route => route.fulfill({ contentType: "image/svg+xml", body: picture }));
  await page.route("**/api/v1/**", route => {
    paths.push(new URL(route.request().url()).pathname);
    return route.fulfill({ status: 400, json: { detail: "Unavailable" } });
  });
  await page.goto("/e2e/fixtures/media-thumbnails.html?covers");
  await expect.poll(() => paths.length).toBe(1);
  await expect(page.getByText("Cov", { exact: true })).toHaveCount(3);
  expect(paths).toEqual(["/api/v1/documents/media-urls"]);
});
