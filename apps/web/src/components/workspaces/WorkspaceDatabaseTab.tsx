/**
 * Workspace configuration → Develop → Data tables.
 *
 * The Workspace's own database, read-only: its tables, a page of rows at a
 * time, and the structure changes that have run. Shown only to managers of
 * the Workspace who turned the developer view on.
 */
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, ApiError } from "../../lib/api";
import { formatFileSize, relativeTime } from "../../lib/format";
import { t } from "../../lib/i18n";
import { useToastStore } from "../../stores/toast";
import Button from "../ui/Button";
import EmptyState from "../ui/EmptyState";
import { ConfigGroup, ConfigPage, ConfigRow } from "../ui/GroupedList";
import LoadingSpinner from "../ui/LoadingSpinner";

const PAGE_SIZE = 50;

function cellText(value: unknown): string {
  if (value === null || value === undefined) return "";
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}

export default function WorkspaceDatabaseTab({ workspaceId }: { workspaceId: string }) {
  const queryClient = useQueryClient();
  const toastError = useToastStore((s) => s.error);
  const [table, setTable] = useState<string | null>(null);
  const [offset, setOffset] = useState(0);

  const stateKey = ["workspace-database", workspaceId];
  const state = useQuery({
    queryKey: stateKey,
    queryFn: () => api.workspaces.observability.database(workspaceId),
    staleTime: 15_000,
  });
  const create = useMutation({
    mutationFn: () => api.workspaces.observability.createDatabase(workspaceId),
    onSuccess: (created) => queryClient.setQueryData(stateKey, created),
    onError: () => toastError(t("page.workspace_data.create_failed")),
  });
  const rows = useQuery({
    queryKey: ["workspace-database-rows", workspaceId, table, offset],
    queryFn: () => api.workspaces.observability.databaseRows(workspaceId, table!, PAGE_SIZE, offset),
    enabled: !!table,
    staleTime: 5_000,
  });
  const exportTable = useMutation({
    mutationFn: async (name: string) => {
      const blob = await api.workspaces.observability.exportDatabaseTable(workspaceId, name);
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = `${name}.csv`;
      link.click();
      URL.revokeObjectURL(url);
    },
    onError: (error) => toastError(t(
      error instanceof ApiError && error.status === 403
        ? "page.workspace_data.export_not_allowed"
        : "page.workspace_data.export_failed",
    )),
  });

  const open = (name: string) => {
    setTable(name === table ? null : name);
    setOffset(0);
  };

  if (state.isLoading) {
    return (
      <ConfigPage title={t("page.workspace_data.title")} wide>
        <div style={{ padding: 24, display: "flex", justifyContent: "center" }}><LoadingSpinner /></div>
      </ConfigPage>
    );
  }
  if (state.isError || !state.data) {
    return (
      <ConfigPage title={t("page.workspace_data.title")} wide>
        <EmptyState title={t("page.workspace_data.load_failed")} />
      </ConfigPage>
    );
  }
  if (!state.data.exists) {
    return (
      <ConfigPage title={t("page.workspace_data.title")} wide>
        <EmptyState
          title={t("page.workspace_data.none_title")}
          description={t("page.workspace_data.none_note")}
          action={(
            <Button variant="primary" loading={create.isPending} onClick={() => create.mutate()}>
              {t("page.workspace_data.create")}
            </Button>
          )}
        />
      </ConfigPage>
    );
  }

  const { tables, migrations } = state.data;
  const page = rows.data;

  return (
    <ConfigPage title={t("page.workspace_data.title")} wide>
      <ConfigGroup
        title={t("page.workspace_data.tables")}
        note={`${t("page.workspace_data.read_only_note")} ${t("page.workspace_data.usage", {
          used: formatFileSize(state.data.used_bytes), max: formatFileSize(state.data.max_bytes),
        })}`}
      >
        {tables.length === 0 ? (
          <EmptyState title={t("page.workspace_data.no_tables")} />
        ) : tables.map((entry) => (
          <ConfigRow
            key={entry.name}
            label={<span className="mono">{entry.name}</span>}
            note={entry.columns.map((column) => column.name).join(" · ")}
            expanded={entry.name === table}
            onClick={() => open(entry.name)}
            meta={(
              <span className="mono" style={{ color: "var(--text-muted)" }}>
                {t(entry.rows_exact ? "page.workspace_data.rows" : "page.workspace_data.about_rows", { count: entry.rows })} · {formatFileSize(entry.bytes)}
              </span>
            )}
            chevron
          />
        ))}
      </ConfigGroup>

      {table && (
        <ConfigGroup
          title={<span className="mono">{table}</span>}
          note={page ? t("page.workspace_data.showing", { from: page.rows.length ? offset + 1 : 0, to: offset + page.rows.length }) : undefined}
        >
          {rows.isLoading ? (
            <div style={{ padding: 16, display: "flex", justifyContent: "center" }}><LoadingSpinner /></div>
          ) : rows.isError || !page ? (
            <EmptyState title={t("page.workspace_data.rows_failed")} />
          ) : page.rows.length === 0 ? (
            <EmptyState title={t("page.workspace_data.no_rows")} />
          ) : (
            <div style={{ overflowX: "auto" }}>
              <table className="mono" style={{ width: "100%", borderCollapse: "collapse", fontSize: 12 }}>
                <thead>
                  <tr>
                    {page.columns.map((column) => (
                      <th key={column} style={{ textAlign: "left", padding: "8px 12px", color: "var(--text-muted)", fontWeight: 500, whiteSpace: "nowrap" }}>
                        {column}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {page.rows.map((row, index) => (
                    <tr key={offset + index} className="workspace-data-row">
                      {row.map((value, cell) => (
                        <td
                          key={cell}
                          title={cellText(value)}
                          style={{ padding: "8px 12px", maxWidth: 280, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}
                        >
                          {value === null ? <span style={{ color: "var(--text-muted)" }}>null</span> : cellText(value)}
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          <div style={{ display: "flex", gap: 8, padding: 12, justifyContent: "space-between" }}>
            <span style={{ display: "inline-flex", gap: 8 }}>
              <Button size="sm" variant="outline" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}>
                {t("page.workspace_data.previous")}
              </Button>
              <Button size="sm" variant="outline" disabled={!page?.truncated} onClick={() => setOffset(offset + PAGE_SIZE)}>
                {t("page.workspace_data.next")}
              </Button>
            </span>
            <Button size="sm" variant="outline" loading={exportTable.isPending} onClick={() => exportTable.mutate(table)}>
              {t("page.workspace_data.export")}
            </Button>
          </div>
        </ConfigGroup>
      )}

      <ConfigGroup title={t("page.workspace_data.changes")} note={t("page.workspace_data.changes_note")}>
        {migrations.length === 0 ? (
          <EmptyState title={t("page.workspace_data.no_changes")} />
        ) : [...migrations].reverse().map((migration) => (
          <ConfigRow
            key={migration.version}
            label={<><span className="mono">{migration.version}</span> · {migration.name}</>}
            meta={<span style={{ color: "var(--text-muted)" }}>{relativeTime(migration.applied_at)}</span>}
          />
        ))}
      </ConfigGroup>
    </ConfigPage>
  );
}
