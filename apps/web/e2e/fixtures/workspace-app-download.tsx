import React, { useState } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import type { WorkspaceAppDataComponent } from "../../src/lib/api";
import WorkspaceAppDataView from "../../src/components/workspaces/WorkspaceAppDataView";
import ToastContainer from "../../src/components/ToastContainer";
import { useAuthStore } from "../../src/stores/auth";
import "../../src/index.css";

useAuthStore.setState({ token: "synthetic-download-test", isLoading: false });
const component: WorkspaceAppDataComponent = {
  key: "deliveries", type: "data_view", schema_version: 1, title: "Release packages",
  context: { kind: "workspace" },
  blocks: [{ key: "files", type: "gallery", source: "results", fields: [], limit: 12 }],
};
function Fixture() {
  const [opened, setOpened] = useState("");
  return <main style={{ padding: 24, maxWidth: 480 }}>
    <WorkspaceAppDataView workspaceId="download-fixture" component={component} openRun={(run) => setOpened(run.id)} />
    <p data-testid="opened-run">{opened}</p><ToastContainer />
  </main>;
}
createRoot(document.getElementById("root")!).render(<MemoryRouter>
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <Fixture />
  </QueryClientProvider>
</MemoryRouter>);
