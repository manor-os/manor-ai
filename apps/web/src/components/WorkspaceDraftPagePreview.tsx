import { useEffect, useRef, useState } from "react";
import type { CSSProperties } from "react";
import { createPortal } from "react-dom";
import { useQuery } from "@tanstack/react-query";
import { api, showDraftPage, type WorkspaceDraftPage } from "../lib/api";
import { t } from "../lib/i18n";
import LoadingSpinner from "./ui/LoadingSpinner";
import WorkspaceAppView from "./workspaces/WorkspaceAppView";
import { changeLine, onlyBrowsing } from "./workspaces/appPagePreview";

type Device = "desktop" | "phone";
// The width each device draws the page at; the panel shows it scaled to fit.
const DEVICE_WIDTH: Record<Device, number> = { desktop: 1180, phone: 390 };

/** The App page a plan gives its person, drawn by the App page itself from one read with sample records. */
export default function WorkspaceDraftPagePreview({ draftId, page, designing }: {
  draftId: string;
  page: WorkspaceDraftPage | null | undefined;
  designing: boolean;
}) {
  // The panel is about a phone's width, so the phone page reads there as it is; the desktop one opens enlarged.
  const [device, setDevice] = useState<Device>("phone");
  const frameRef = useRef<HTMLDivElement>(null);
  const [scale, setScale] = useState(1);
  // The panel is narrow; a desktop page read at its width is opened over the window instead.
  const [expanded, setExpanded] = useState(false);
  const preview = useQuery({
    queryKey: ["workspace-draft-page", draftId, page?.version ?? 0],
    queryFn: async ({ signal }) => {
      const read = await api.workspaceDrafts.pagePreview(draftId, signal);
      showDraftPage(read);
      return read;
    },
    enabled: Boolean(page),
    staleTime: Infinity,
    retry: 1,
  });

  useEffect(() => {
    const frame = frameRef.current;
    if (!frame) return undefined;
    const fit = () => setScale(Math.min(1, frame.clientWidth / DEVICE_WIDTH[device]));
    fit();
    const observer = new ResizeObserver(fit);
    observer.observe(frame);
    return () => observer.disconnect();
  }, [device, expanded, preview.data]);

  useEffect(() => {
    if (!expanded) return undefined;
    const close = (event: KeyboardEvent) => { if (event.key === "Escape") setExpanded(false); };
    window.addEventListener("keydown", close);
    return () => window.removeEventListener("keydown", close);
  }, [expanded]);

  if (!page) {
    return (
      <div className="workspace-draft-page workspace-draft-page--empty" aria-live="polite">
        {designing ? <LoadingSpinner size={18} /> : null}
        <p>{t(designing ? "page.workspace_draft_chat.page.designing" : "page.workspace_draft_chat.page.after_plan")}</p>
      </div>
    );
  }
  const changes = page.changes ?? [];
  const frame = (
    <div ref={frameRef} className="workspace-draft-page__frame" data-device={device}
      data-expanded={expanded ? "true" : undefined}
      role={expanded ? "dialog" : undefined}
      aria-label={expanded ? t("page.workspace_draft_chat.page.tab_page") : undefined}>
      {expanded && (
        <button type="button" className="workspace-draft-page__shrink" onClick={() => setExpanded(false)}>
          {t("page.workspace_draft_chat.page.shrink")}
        </button>
      )}
      {preview.isLoading ? (
        <div className="workspace-draft-page__loading"><LoadingSpinner size={18} /></div>
      ) : preview.isError || !preview.data ? (
        <p className="workspace-draft-page__error">
          {t("page.workspace_draft_chat.page.unavailable")}{" "}
          <button type="button" onClick={() => { void preview.refetch(); }}>{t("page.workspace_draft_chat.page.retry")}</button>
        </p>
      ) : (
        <div
          className="workspace-draft-page__canvas"
          style={{ "--draft-page-width": `${DEVICE_WIDTH[device]}px`, "--draft-page-scale": scale } as CSSProperties}
          onClickCapture={onlyBrowsing}
          onSubmitCapture={onlyBrowsing}
        >
          <WorkspaceAppView
            view={preview.data.view}
            loading={false}
            error={false}
            busy={false}
            canStart={false}
            sample
            onRetry={() => { void preview.refetch(); }}
            onAction={async () => ({ content: "", files: [] })}
            onEdit={() => undefined}
            onClose={() => undefined}
          />
        </div>
      )}
    </div>
  );
  return (
    <div className="workspace-draft-page">
      <div className="workspace-draft-page__bar">
        <span className="workspace-draft-page__version">
          {t("page.workspace_draft_chat.page.version", { n: page.version })}
        </span>
        <div className="workspace-draft-page__tools">
          <div className="workspace-draft-page__devices" role="group" aria-label={t("page.workspace_draft_chat.page.device")}>
            {(["desktop", "phone"] as Device[]).map((option) => (
              <button key={option} type="button" aria-pressed={device === option} onClick={() => setDevice(option)}>
                {t(`page.workspace_draft_chat.page.${option}`)}
              </button>
            ))}
          </div>
          <button type="button" className="workspace-draft-page__expand" disabled={!preview.data}
            onClick={() => setExpanded(true)}>
            {t("page.workspace_draft_chat.page.expand")}
          </button>
        </div>
      </div>
      {page.from_build && (
        <p className="workspace-draft-page__notice" role="status">{t("page.workspace_draft_chat.page.from_build")}</p>
      )}
      {changes.length > 0 && (
        <div className="workspace-draft-page__changes">
          <strong>{t("page.workspace_draft_chat.page.changed", { n: changes.length })}</strong>
          <ul>{changes.slice(0, 6).map((change) => <li key={`${change.what}:${change.key}`}>{changeLine(change)}</li>)}</ul>
        </div>
      )}
      <p className="workspace-draft-page__note">{t("page.workspace_draft_chat.page.samples")}</p>
      {expanded ? createPortal(
        <>
          <div className="workspace-draft-page__backdrop" onClick={() => setExpanded(false)} aria-hidden="true" />
          {frame}
        </>,
        document.body,
      ) : frame}
    </div>
  );
}
