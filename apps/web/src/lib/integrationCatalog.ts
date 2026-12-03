import { queryOptions, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "./api";
import { collaboratorSessionWorkspaceId, decodeAuthTokenClaims, getAuthToken } from "./authToken";

/** Shared by Integrations and Chat; connect/disconnect invalidates this same cache. */
export const INTEGRATION_CATALOG_QUERY_KEY = ["mcp-servers"] as const;

/**
 * The catalog is the company's: a collaborator's session (a customer trial)
 * is confined to one Workspace and the server refuses it, so it never asks.
 */
function companyCatalogReadable(): boolean {
  return decodeAuthTokenClaims(getAuthToken())?.typ !== "collaborator_session";
}

function accessRefused(error: unknown): boolean {
  const status = (error as { status?: unknown } | null)?.status;
  return status === 401 || status === 403;
}

export function integrationCatalogQueryOptions(enabled: boolean) {
  return queryOptions({
    queryKey: INTEGRATION_CATALOG_QUERY_KEY,
    queryFn: () => api.integrations.mcpServers(),
    enabled: enabled && companyCatalogReadable(),
    retry: (failures, error) => failures < 1 && !accessRefused(error),
    staleTime: 60_000,
    // A failed read or a setup that could not be checked recovers by itself; nobody has to press retry.
    // A refusal answers the same every time, so it is not asked again.
    refetchInterval: (query) => {
      if (query.state.status === "error") return accessRefused(query.state.error) ? false : 15_000;
      const rows = query.state.data;
      return Array.isArray(rows) && rows.some((row) => row.setup_unavailable) ? 30_000 : false;
    },
  });
}

export function integrationCatalogSnapshotQueryOptions(enabled: boolean) {
  return queryOptions({
    queryKey: [...INTEGRATION_CATALOG_QUERY_KEY, "snapshot"],
    queryFn: () => api.integrations.mcpServers({ snapshot: true }),
    enabled: enabled && companyCatalogReadable(),
    retry: false,
    staleTime: 60_000,
  });
}

/** Full data remains authoritative and shared with Chat, including after errors. */
export function useIntegrationCatalog(enabled: boolean) {
  const client = useQueryClient();
  const hasCatalog = client.getQueryData(INTEGRATION_CATALOG_QUERY_KEY) !== undefined;
  const snapshot = useQuery(integrationCatalogSnapshotQueryOptions(enabled && !hasCatalog));
  // Let the cheap read finish first: first-use Skill recovery in the full
  // endpoint must not compete with the snapshot's first paint.
  const catalog = useQuery(integrationCatalogQueryOptions(
    enabled && (hasCatalog || !snapshot.isPending),
  ));
  const data = catalog.data ?? snapshot.data;
  return {
    ...catalog,
    data,
    isLoading: data === undefined && (snapshot.isLoading || catalog.isLoading),
    isFetching: snapshot.isFetching || catalog.isFetching,
  };
}

/**
 * Whether Agents can use this provider's account now. A collaborator's session
 * reads its pinned Workspace's connection status (the same cache as the
 * Workspace's connection notice) instead of the company catalog.
 */
export function useIntegrationReady(provider: string): boolean {
  const token = getAuthToken();
  const claims = decodeAuthTokenClaims(token);
  const workspaceId = collaboratorSessionWorkspaceId(token);
  const catalog = useQuery(integrationCatalogQueryOptions(Boolean(provider)));
  const status = useQuery({
    queryKey: ["workspace-connection-status", claims?.entity_id, claims?.sub, workspaceId],
    queryFn: ({ signal }) => api.workspaces.connectionStatus(workspaceId!, signal),
    enabled: Boolean(provider && workspaceId),
    staleTime: 30_000,
  });
  if (!provider) return false;
  if (workspaceId) {
    return Boolean(status.data?.requirements.some((item) => item.kind === "integration" && item.provider === provider && item.ready));
  }
  return Boolean(catalog.data?.find((server) => server.server_key === provider)?.agent_can_use);
}
