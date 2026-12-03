// The App page drawn on its own, with no network, for a screenshot check
// (packages/core/services/workspace_page_shot.py). The server hands in what the
// page reads (a draft page preview) as ``window.__MANOR_PAGE_SHOT__``; once the
// page has settled this writes what it measured into ``#manor-page-shot``.
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { showDraftPage, type WorkspaceDraftPagePreview } from "./lib/api";
import { setLocale, type Locale } from "./lib/i18n";
import WorkspaceAppView from "./components/workspaces/WorkspaceAppView";
import { measurePage } from "./appPageShotMeasure";
import "./index.css";

interface ShotInput {
  preview: WorkspaceDraftPagePreview;
  locale?: Locale;
  dark?: boolean;
}

declare global {
  interface Window { __MANOR_PAGE_SHOT__?: ShotInput }
}

const errors: string[] = [];
window.addEventListener("error", (event) => { errors.push(String(event.message || event.error)); });
window.addEventListener("unhandledrejection", (event) => {
  const reason = String((event.reason as Error)?.message || event.reason);
  // A read the preview does not hold is reported apart: it is what was not drawn, not a fault.
  if (!reason.includes("Not part of this page preview")) errors.push(reason);
});

function report(result: unknown) {
  const out = document.createElement("script");
  out.id = "manor-page-shot";
  out.type = "application/json";
  out.textContent = JSON.stringify(result);
  document.body.appendChild(out);
  document.documentElement.dataset.shot = "done";
}

async function settled(client: QueryClient) {
  // Reads resolve from memory; a few frames let lazy parts and fonts land.
  for (let round = 0; round < 40; round += 1) {
    await new Promise((resolve) => setTimeout(resolve, 50));
    if (!client.isFetching() && !document.querySelector("[aria-busy='true'], .loading-spinner")) break;
  }
  await document.fonts?.ready;
  await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
}

async function main() {
  const input = window.__MANOR_PAGE_SHOT__;
  if (!input?.preview?.view) return report({ error: "no page was handed in" });
  document.documentElement.dataset.theme = input.dark ? "dark" : "white";
  await setLocale(input.locale || "en");
  const workspaceId = showDraftPage(input.preview);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  createRoot(document.getElementById("root")!).render(
    <MemoryRouter initialEntries={[`/workspaces/${workspaceId}/app`]}>
      <QueryClientProvider client={client}>
        <WorkspaceAppView view={input.preview.view} loading={false} error={false} busy={false} canStart={false} sample
          onRetry={() => undefined} onAction={async () => ({ content: "", files: [] })}
          onEdit={() => undefined} onClose={() => undefined} />
      </QueryClientProvider>
    </MemoryRouter>,
  );
  await settled(client);
  report({ ...measurePage(), errors });
}

main().catch((error) => report({ error: String(error?.message || error), errors }));
