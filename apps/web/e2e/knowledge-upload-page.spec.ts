import { expect, test, type Page, type Route } from "@playwright/test";

const fixtureUrl = "/e2e/fixtures/knowledge-upload-page.html";
const folderId = "01FIXTUREKNOWLEDGEFOLDER1";

function browsePayload(folders: any[] = [], maxUploadMb = 500) {
  return {
    folders,
    items: [],
    next_cursor: null,
    storage_used_mb: 0,
    storage_limit_mb: 500,
    max_upload_mb: maxUploadMb,
  };
}

function fixtureFolder() {
  return {
    id: folderId,
    entity_id: "01FIXTUREKNOWLEDGEENTITY1",
    name: "Other folder",
    parent_id: null,
    owner_id: "01FIXTUREKNOWLEDGEUSER001",
    visibility: "private",
    classification: "internal",
    client_visible: false,
    document_count: 0,
    current_user_capabilities: ["view", "edit", "upload_to", "manage_metadata"],
  };
}

async function mockKnowledgeApi(
  page: Page,
  { includeFolder = false, maxUploadMb = 500, folders = includeFolder ? [fixtureFolder()] : [] } = {},
) {
  const uploads: Route[] = [];
  await page.route("**/api/v1/**", async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/documents/upload")) {
      uploads.push(route);
      return;
    }
    if (url.pathname.endsWith("/documents/browse-page")) {
      const requestedFolder = url.searchParams.get("folder_id");
      const inFolder = Boolean(requestedFolder && requestedFolder !== "root");
      await route.fulfill({
        json: browsePayload(inFolder ? [] : folders, maxUploadMb),
      });
      return;
    }
    if (url.pathname.endsWith("/documents/folder-tree")) {
      await route.fulfill({ json: folders });
      return;
    }
    await route.fulfill({ json: [] });
  });
  return uploads;
}

async function startUpload(page: Page, fileName: string) {
  await page.getByLabel("Choose upload file").setInputFiles({
    name: fileName,
    mimeType: "text/plain",
    buffer: Buffer.from("fixture upload"),
  });
  await page.getByRole("button", { name: "Use defaults" }).click();
}

async function chooseFromAddItem(page: Page, fileName: string) {
  await page.getByRole("button", { name: "Add Item", exact: true }).click();
  const [chooser] = await Promise.all([
    page.waitForEvent("filechooser", { timeout: 5000 }),
    page.getByRole("menuitem", { name: "Upload File", exact: true }).click(),
  ]);
  await chooser.setFiles({ name: fileName, mimeType: "text/plain", buffer: Buffer.from("fixture upload") });
}

test("empty Knowledge folder renders its pending upload card with cancellation", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("manor_locale", "en"));
  const uploads = await mockKnowledgeApi(page);
  await page.goto(fixtureUrl);
  await expect(page.getByText("Empty folder", { exact: true }).first()).toBeVisible();

  await chooseFromAddItem(page, "empty-folder-upload.txt");
  await page.getByRole("button", { name: "Use defaults" }).click();

  await expect.poll(() => uploads.length).toBe(1);
  await expect(page.getByText("empty-folder-upload.txt", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Cancel" })).toBeEnabled();
  await expect(page.getByText("Empty folder", { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Cancel" }).click();
});

test("Add Item honors the upload grant in a shared folder and disables upload for viewers", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("manor_locale", "en"));
  const shared = { ...fixtureFolder(), owner_id: "another-owner", current_user_capabilities: ["view", "upload_to"] };
  const viewer = { ...shared, id: "readonly-folder", name: "Read-only folder", current_user_capabilities: ["view"] };
  const uploads = await mockKnowledgeApi(page, { folders: [shared, viewer] });
  await page.goto(fixtureUrl);
  await page.getByText(shared.name, { exact: true }).last().click();
  await chooseFromAddItem(page, "shared-upload.txt");
  await page.getByRole("button", { name: "Use defaults" }).click();
  await expect.poll(() => uploads.length).toBe(1);
  expect(new URL(uploads[0].request().url()).searchParams.get("folder_id")).toBe(shared.id);
  await uploads[0].fulfill({ status: 201, json: { id: "uploaded", name: "shared-upload.txt" } });
  await page.getByText("All Files", { exact: true }).click();
  await page.getByText(viewer.name, { exact: true }).last().click();
  await page.getByRole("button", { name: "Add Item", exact: true }).click();
  await expect(page.getByRole("menuitem", { name: "Upload File" })).toBeDisabled();
});

test("Add Item in a selected Workspace uploads to its folder and never falls back to the library root", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("manor_locale", "en"));
  const shared = { ...fixtureFolder(), owner_id: "another-owner", current_user_capabilities: ["view", "download", "upload_to"] };
  const viewer = { ...shared, id: "viewer-root", current_user_capabilities: ["view", "download"] };
  const uploads = await mockKnowledgeApi(page, { folders: [shared, viewer] });
  await page.route("**/api/v1/workspaces?view=summary", (route) => route.fulfill({ json: [
    { id: "shared-workspace", name: "Contributor Workspace", artifact_folder_id: shared.id },
    { id: "viewer-workspace", name: "Viewer Workspace", artifact_folder_id: viewer.id },
    { id: "unresolved-workspace", name: "Unresolved Workspace", artifact_folder_id: null },
  ] }));
  await page.goto(fixtureUrl);
  await page.locator(".kb-expand-sidebar").click();
  await page.getByRole("button", { name: "Contributor Workspace", exact: true }).click();
  await chooseFromAddItem(page, "workspace-not-personal.txt");
  await page.getByRole("button", { name: "Use defaults" }).click();
  await expect.poll(() => uploads.length).toBe(1);
  expect(new URL(uploads[0].request().url()).searchParams.get("folder_id")).toBe(shared.id);
  await uploads[0].fulfill({ status: 201, json: { id: "workspace-upload", name: "workspace-not-personal.txt" } });

  for (const name of ["Viewer Workspace", "Unresolved Workspace"]) {
    await page.getByRole("button", { name, exact: true }).click();
    await page.getByRole("button", { name: "Add Item", exact: true }).click();
    await expect(page.getByRole("menuitem", { name: "Upload File", exact: true })).toBeDisabled();
    await page.keyboard.press("Escape");
  }
  expect(uploads).toHaveLength(1);
});

test("Add Item in Trash opens the file picker and reveals the new upload in the library", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("manor_locale", "en"));
  const uploads = await mockKnowledgeApi(page);
  await page.goto(fixtureUrl);
  await page.locator(".kb-expand-sidebar").click();
  await page.getByRole("button", { name: "Library", exact: true }).click();
  await page.getByRole("button", { name: /^Trash\b/i }).click();
  await chooseFromAddItem(page, "from-trash.txt");
  await page.getByRole("button", { name: "Use defaults" }).click();
  await expect.poll(() => uploads.length).toBe(1);
  expect(new URL(uploads[0].request().url()).searchParams.has("folder_id")).toBe(false);
  await expect(page.getByText("from-trash.txt", { exact: true })).toBeVisible();
  await uploads[0].abort("aborted");
});

test("pending upload card stays in its target folder when navigation changes", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("manor_locale", "en"));
  const uploads = await mockKnowledgeApi(page, { includeFolder: true });
  await page.goto(fixtureUrl);

  await startUpload(page, "root-only-upload.txt");
  await expect.poll(() => uploads.length).toBe(1);
  await expect(page.getByText("root-only-upload.txt", { exact: true })).toBeVisible();

  await page.getByText("Other folder", { exact: true }).click();

  await expect(page.getByText("root-only-upload.txt", { exact: true })).toHaveCount(0);
  await expect(page.getByText("Empty folder", { exact: true }).first()).toBeVisible();
  await uploads[0].abort("aborted");
});

test("upload started from search reveals its real target and stays actionable", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("manor_locale", "en"));
  const uploads = await mockKnowledgeApi(page);
  await page.goto(fixtureUrl);

  const search = page.getByPlaceholder("Search documents...");
  await search.fill("missing document");
  await expect(search).toHaveValue("missing document");

  await startUpload(page, "search-origin-upload.txt");

  await expect.poll(() => uploads.length).toBe(1);
  await expect(search).toHaveValue("");
  await expect(page.getByText("search-origin-upload.txt", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Cancel" })).toBeEnabled();
  await uploads[0].abort("aborted");
});

test("Knowledge uses the server-provided upload size limit", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("manor_locale", "en"));
  const uploads = await mockKnowledgeApi(page, { maxUploadMb: 1 });
  await page.goto(fixtureUrl);

  await page.getByLabel("Choose upload file").setInputFiles({
    name: "too-large.txt",
    mimeType: "text/plain",
    buffer: Buffer.alloc(2 * 1024 * 1024, 1),
  });
  await page.getByRole("button", { name: "Use defaults" }).click();

  await expect(page.getByText("File too large. Maximum upload size is 1MB.")).toBeVisible();
  expect(uploads).toHaveLength(0);
});

const chunkedDocument = { id: "chunked-document", name: "interview.mp4", classification: "internal" };

async function mockChunkedUploadApi(
  page: Page,
  begin: { status?: number; json: unknown },
  // What "complete" answers ("never": the proxy in front gives no answer in
  // time), and what the outcome route then reports, one entry per look.
  after: { complete?: "never" | { status: number; body: string }; outcomes?: unknown[] } = {},
) {
  const calls: string[] = [];
  const partBytes: Record<string, number> = {};
  const outcomes = [...(after.outcomes ?? [])];
  await page.route("**/api/v1/documents/chunked-uploads/**", async (route) => {
    const request = route.request();
    const step = new URL(request.url()).pathname.replace(/^.*\/chunked-uploads\/[^/]+/, "") || "/";
    calls.push(`${request.method()} ${step}`);
    if (step === "/" && request.method() === "GET") {
      await route.fulfill({ json: outcomes.shift() ?? { document: null, error: null, storing: true } });
      return;
    }
    if (step === "/") {
      await route.fulfill(begin);
      return;
    }
    if (step.startsWith("/parts/")) {
      partBytes[step] = request.postDataBuffer()?.length ?? 0;
      await route.fulfill({ json: { part_number: Number(step.split("/").pop()), size: partBytes[step] } });
      return;
    }
    if (after.complete === "never") return;
    if (after.complete) {
      await route.fulfill({ ...after.complete, contentType: "text/html" });
      return;
    }
    await route.fulfill({ status: 201, json: chunkedDocument });
  });
  return { calls, partBytes };
}

async function uploadLargeFile(page: Page) {
  await page.getByLabel("Choose upload file").setInputFiles({
    name: "interview.mp4",
    mimeType: "video/mp4",
    buffer: Buffer.alloc(17 * 1024 * 1024, 1),
  });
  await page.getByRole("button", { name: "Use defaults" }).click();
}

test("a file too large for one request goes up in parts and skips staged ones", async ({ page }) => {
  const mib = 1024 * 1024;
  await page.addInitScript(() => localStorage.setItem("manor_locale", "en"));
  const singleRequestUploads = await mockKnowledgeApi(page);
  const { calls, partBytes } = await mockChunkedUploadApi(page, {
    json: { part_size: 8 * mib, part_count: 3, received_parts: [2], completed: false },
  });
  await page.goto(fixtureUrl);

  await page.getByLabel("Choose upload file").setInputFiles({
    name: "interview.mp4",
    mimeType: "video/mp4",
    buffer: Buffer.alloc(17 * mib, 1),
  });
  await page.getByRole("button", { name: "Use defaults" }).click();

  await expect(page.getByText("Document uploaded", { exact: true })).toBeVisible();
  expect(calls).toEqual(["POST /", "PUT /parts/1", "PUT /parts/3", "POST /complete"]);
  expect(partBytes).toEqual({ "/parts/1": 8 * mib, "/parts/3": mib });
  expect(singleRequestUploads).toHaveLength(0);
});

test("a large file the server refuses is rejected before any bytes are sent", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("manor_locale", "en"));
  const singleRequestUploads = await mockKnowledgeApi(page);
  const { calls } = await mockChunkedUploadApi(page, {
    status: 413,
    json: {
      detail: {
        code: "page.knowledge.file_too_large_max_mb",
        message: "File too large. Max 16MB",
        vars: { max: 16 },
      },
    },
  });
  await page.goto(fixtureUrl);

  await page.getByLabel("Choose upload file").setInputFiles({
    name: "interview.mp4",
    mimeType: "video/mp4",
    buffer: Buffer.alloc(17 * 1024 * 1024, 1),
  });
  await page.getByRole("button", { name: "Use defaults" }).click();

  await expect(page.getByText("File too large. Maximum upload size is 16MB.")).toBeVisible();
  expect(calls).toEqual(["POST /"]);
  expect(singleRequestUploads).toHaveLength(0);
});

test("a large file is stored although its completion outlasts the proxy", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("manor_locale", "en"));
  await mockKnowledgeApi(page);
  const { calls } = await mockChunkedUploadApi(
    page,
    { json: { part_size: 16 * 1024 * 1024, part_count: 2, received_parts: [1], completed: false } },
    {
      complete: "never",
      outcomes: [
        { document: null, error: null, storing: true },
        { document: chunkedDocument, error: null, storing: false },
      ],
    },
  );
  await page.clock.install();
  await page.goto(fixtureUrl);

  await uploadLargeFile(page);
  await expect.poll(() => calls).toContain("POST /complete");
  await expect(page.getByText("Processing", { exact: true })).toBeVisible();
  // The page stops waiting for the answer before a proxy would cut it off,
  // and asks what became of the upload instead.
  await page.clock.fastForward(30_000);

  await expect(page.getByText("Document uploaded", { exact: true })).toBeVisible();
  expect(calls).toEqual(["POST /", "PUT /parts/2", "POST /complete", "GET /", "GET /"]);
});

test("a large file refused after the proxy gave up fails without waiting on", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("manor_locale", "en"));
  await mockKnowledgeApi(page);
  const { calls } = await mockChunkedUploadApi(
    page,
    { json: { part_size: 16 * 1024 * 1024, part_count: 2, received_parts: [1], completed: false } },
    {
      complete: { status: 524, body: "<html>A timeout occurred</html>" },
      outcomes: [
        { document: null, error: null, storing: true },
        { document: null, error: { status: 400, detail: "File content does not match .mp4" }, storing: false },
      ],
    },
  );
  await page.goto(fixtureUrl);

  await uploadLargeFile(page);

  await expect(page.locator("section").getByText("Upload failed", { exact: true })).toBeVisible();
  expect(calls).toEqual(["POST /", "PUT /parts/2", "POST /complete", "GET /", "GET /"]);
});

test("server processing does not offer a cancellation the backend cannot honor", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("manor_locale", "en"));
  await mockKnowledgeApi(page);
  await page.goto(fixtureUrl);
  await page.evaluate(() => {
    class ProcessingXHR extends EventTarget {
      upload = new EventTarget();
      responseText = "";
      status = 0;
      statusText = "";

      open() {}

      setRequestHeader() {}

      send() {
        this.upload.dispatchEvent(new ProgressEvent("loadstart"));
        this.upload.dispatchEvent(new ProgressEvent("progress", {
          lengthComputable: true,
          loaded: 1,
          total: 1,
        }));
        this.upload.dispatchEvent(new ProgressEvent("load"));
      }

      abort() {
        this.dispatchEvent(new Event("abort"));
      }
    }
    (window as any).XMLHttpRequest = ProcessingXHR;
  });

  await startUpload(page, "processing-upload.txt");

  await expect(page.getByText("Processing", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Cancel" })).toHaveCount(0);
  await expect(page.getByText("processing-upload.txt", { exact: true })).toBeVisible();
});

test("processing upload survives Knowledge route unmount and remount", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("manor_locale", "en"));
  await mockKnowledgeApi(page);
  await page.goto(fixtureUrl);
  await page.evaluate(() => {
    class PersistentProcessingXHR extends EventTarget {
      upload = new EventTarget();
      responseText = "";
      status = 0;
      statusText = "";

      open() {}

      setRequestHeader() {}

      send() {
        this.upload.dispatchEvent(new ProgressEvent("loadstart"));
        this.upload.dispatchEvent(new ProgressEvent("progress", {
          lengthComputable: true,
          loaded: 1,
          total: 1,
        }));
        this.upload.dispatchEvent(new ProgressEvent("load"));
        (window as any).__completeKnowledgeUpload = () => {
          this.status = 201;
          this.responseText = JSON.stringify({
            id: "persistent-document",
            name: "persistent-processing.txt",
          });
          this.dispatchEvent(new Event("load"));
        };
      }

      abort() {
        (window as any).__knowledgeUploadAborted = true;
        this.dispatchEvent(new Event("abort"));
      }
    }
    (window as any).XMLHttpRequest = PersistentProcessingXHR;
  });

  await startUpload(page, "persistent-processing.txt");
  await expect(page.getByText("Processing", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Hide Knowledge" }).click();
  await expect(page.getByText("Knowledge route unmounted", { exact: true })).toBeVisible();
  expect(await page.evaluate(() => Boolean((window as any).__knowledgeUploadAborted))).toBe(false);

  await page.getByRole("button", { name: "Show Knowledge" }).click();
  await expect(page.getByText("persistent-processing.txt", { exact: true })).toBeVisible();
  await expect(page.getByText("Processing", { exact: true })).toBeVisible();
  await page.evaluate(() => (window as any).__completeKnowledgeUpload());
  await expect(page.getByText("persistent-processing.txt", { exact: true })).toHaveCount(0);
});

test("completion from a previous account cannot toast or refresh the current account", async ({ page }) => {
  await page.addInitScript(() => {
    localStorage.setItem("manor_locale", "en");
    const token = (sub: string, entityId: string) => (
      `fixture.${btoa(JSON.stringify({ sub, entity_id: entityId }))}.signature`
    );
    localStorage.setItem("manor_token", token("user-a", "entity-a"));
    (window as any).__otherKnowledgeToken = token("user-b", "entity-b");
  });
  await mockKnowledgeApi(page);
  await page.goto(fixtureUrl);
  await page.evaluate(() => {
    class AccountSwitchXHR extends EventTarget {
      upload = new EventTarget();
      responseText = "";
      status = 0;
      statusText = "";

      open() {}

      setRequestHeader() {}

      send() {
        this.upload.dispatchEvent(new ProgressEvent("loadstart"));
        this.upload.dispatchEvent(new ProgressEvent("progress", {
          lengthComputable: true,
          loaded: 1,
          total: 1,
        }));
        this.upload.dispatchEvent(new ProgressEvent("load"));
        (window as any).__completePreviousAccountUpload = () => {
          localStorage.setItem("manor_token", (window as any).__otherKnowledgeToken);
          this.status = 201;
          this.responseText = JSON.stringify({
            id: "previous-account-document",
            name: "private-previous-account.txt",
            pii_detected: true,
            classification: "confidential",
          });
          this.dispatchEvent(new Event("load"));
        };
      }

      abort() {
        this.dispatchEvent(new Event("abort"));
      }
    }
    (window as any).XMLHttpRequest = AccountSwitchXHR;
  });

  await startUpload(page, "private-previous-account.txt");
  await expect(page.getByText("Processing", { exact: true })).toBeVisible();
  await page.evaluate(() => (window as any).__completePreviousAccountUpload());

  await expect(page.getByText("private-previous-account.txt", { exact: true })).toHaveCount(0);
  await expect(page.getByText("Document uploaded", { exact: true })).toHaveCount(0);
  await expect(page.getByText(/sensitive data/i)).toHaveCount(0);
});

test("processing upload restores receipt reconciliation after a full page reload", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("manor_locale", "en"));
  await mockKnowledgeApi(page);
  let receiptRequests = 0;
  let releaseSecondReceipt!: () => void;
  const secondReceiptGate = new Promise<void>((resolve) => {
    releaseSecondReceipt = resolve;
  });
  await page.route("**/api/v1/documents/upload-receipts/**", async (route) => {
    receiptRequests += 1;
    if (receiptRequests === 1) {
      await route.fulfill({ status: 404, json: { detail: "Upload receipt not visible yet" } });
      return;
    }
    await secondReceiptGate;
    await route.fulfill({
      status: 200,
      json: {
        id: "reloaded-document",
        name: "reload-processing.txt",
        classification: "internal",
        pii_detected: false,
      },
    });
  });
  await page.goto(fixtureUrl);
  await page.evaluate(() => {
    class ReloadProcessingXHR extends EventTarget {
      upload = new EventTarget();
      responseText = "";
      status = 0;
      statusText = "";

      open() {}

      setRequestHeader() {}

      send() {
        this.upload.dispatchEvent(new ProgressEvent("loadstart"));
        this.upload.dispatchEvent(new ProgressEvent("progress", {
          lengthComputable: true,
          loaded: 1,
          total: 1,
        }));
        this.upload.dispatchEvent(new ProgressEvent("load"));
      }

      abort() {
        this.dispatchEvent(new Event("abort"));
      }
    }
    (window as any).XMLHttpRequest = ReloadProcessingXHR;
  });

  await startUpload(page, "reload-processing.txt");
  await expect(page.getByText("Processing", { exact: true })).toBeVisible();
  await expect.poll(() => page.evaluate(() => (
    sessionStorage.getItem("manor_knowledge_upload_recovery_v1") || ""
  ))).toContain("reload-processing.txt");

  await page.reload();

  await expect(page.getByText("reload-processing.txt", { exact: true })).toBeVisible();
  await expect(page.getByText("Processing", { exact: true })).toBeVisible();
  releaseSecondReceipt();
  await expect(page.getByText("reload-processing.txt", { exact: true })).toHaveCount(0, { timeout: 5_000 });
  expect(receiptRequests).toBe(2);
  expect(await page.evaluate(() => (
    sessionStorage.getItem("manor_knowledge_upload_recovery_v1")
  ))).toBeNull();
});

test("failed reload recovery reselects the original file and reuses its upload key", async ({ page }) => {
  const originalName = "reload-rolled-back.txt";
  const originalBytes = Buffer.from("fixture upload");
  const uploadId = "reload-rollback-upload-0001";
  await page.addInitScript(({ fileName, fileSize, idempotencyKey }) => {
    const token = `fixture.${btoa(JSON.stringify({
      sub: "01FIXTUREKNOWLEDGEUSER001",
      entity_id: "01FIXTUREKNOWLEDGEENTITY1",
    }))}.signature`;
    localStorage.setItem("manor_locale", "en");
    localStorage.setItem("manor_token", token);
    sessionStorage.setItem("manor_knowledge_upload_recovery_v1", JSON.stringify({
      version: 1,
      items: [{
        id: idempotencyKey,
        scopeId: "01FIXTUREKNOWLEDGEENTITY1:01FIXTUREKNOWLEDGEUSER001",
        principalKey: JSON.stringify([
          "01FIXTUREKNOWLEDGEUSER001",
          "01FIXTUREKNOWLEDGEENTITY1",
        ]),
        fileName,
        fileSize,
        folderId: null,
        createdAt: Date.now(),
      }],
    }));
  }, { fileName: originalName, fileSize: originalBytes.length, idempotencyKey: uploadId });
  const uploads = await mockKnowledgeApi(page);
  await page.route("**/api/v1/documents/upload-receipts/**", async (route) => {
    await route.fulfill({ status: 410, json: { detail: "Original commit rolled back" } });
  });
  await page.goto(fixtureUrl);

  await expect(page.getByText(originalName, { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Select original file" })).toBeEnabled();
  await page.getByRole("button", { name: "Select original file" }).click();
  await page.getByLabel("Select original file").setInputFiles({
    name: "wrong-file.txt",
    mimeType: "text/plain",
    buffer: originalBytes,
  });
  await expect(page.getByText(`Select the original file: ${originalName}`)).toBeVisible();
  expect(uploads).toHaveLength(0);

  await page.getByRole("button", { name: "Select original file" }).click();
  await page.getByLabel("Select original file").setInputFiles({
    name: originalName,
    mimeType: "text/plain",
    buffer: originalBytes,
  });
  await expect.poll(() => uploads.length).toBe(1);
  expect(uploads[0].request().headers()["idempotency-key"]).toBe(uploadId);
  await uploads[0].fulfill({
    status: 201,
    json: { id: "recovered-document", name: originalName },
  });
  await expect(page.getByText(originalName, { exact: true })).toHaveCount(0);
});
