/**
 * Which App entry a Workflow run opens in. The App's data views, its outputs
 * and a Workspace chat run row all open a run where it was made, so it shows
 * its progress, its result and what can be done with it there.
 */

export interface WorkspaceAppRunEntryAction {
  key: string;
  kind: string;
  workflow_id?: string | null;
}

export interface WorkspaceAppRunEntryRun {
  app_action?: string | null;
  binding_id?: string | null;
  workflow_id?: string | null;
}

/** The entry that started the run, else its binding's own entry; a run started
 *  elsewhere (from chat, with no binding) opens in the one entry of its Flow.
 *  Null when the App has no such entry, or several for that Flow. */
export function workspaceAppRunEntryKey(
  actions: readonly WorkspaceAppRunEntryAction[],
  run: WorkspaceAppRunEntryRun,
): string | null {
  const flowEntries = actions.filter((action) => action.kind === "workflow");
  const keys = new Set(flowEntries.map((action) => action.key));
  const own = [run.app_action, run.binding_id ? `workflow:${run.binding_id}` : null]
    .find((key): key is string => Boolean(key && keys.has(key)));
  if (own) return own;
  const ofFlow = run.workflow_id ? flowEntries.filter((action) => action.workflow_id === run.workflow_id) : [];
  return ofFlow.length === 1 ? ofFlow[0].key : null;
}
