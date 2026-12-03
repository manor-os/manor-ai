import { useCallback, useEffect, useRef, useState } from "react";
import type { CSSProperties } from "react";
import { createPortal } from "react-dom";
import { useQuery } from "@tanstack/react-query";
import { api, type WorkspaceAppView as WorkspaceAppViewData, type WorkspaceDraftPageChange } from "../../lib/api";
import { t } from "../../lib/i18n";
import LoadingSpinner from "../ui/LoadingSpinner";
import WorkspaceAppView from "./WorkspaceAppView";
import { WorkspaceAppDraftContext } from "./workspaceAppDraft";
import { changeMarks, changeName, changeSpot, nothingStarts, onlyBrowsing } from "./appPagePreview";

// Both pages are drawn as a phone shows them; the card fits them to its columns.
const PAGE_WIDTH = 390;
type Side = "before" | "after";
// A change is below the fold when its part starts this close to the frame's bottom edge, or lower.
const FOLD = 24;
// Scrolls the card makes itself (a change brought into view) are not mirrored for this long.
const OWN_SCROLL_MS = 700;

const circled = (n: number) => (n >= 1 && n <= 20 ? String.fromCodePoint(0x2460 + n - 1) : String(n));

function Page({ side, view, loading, error, onRetry, changes, draftId, browsing }: {
  side: Side;
  view?: WorkspaceAppViewData;
  loading: boolean;
  error: boolean;
  onRetry: () => void;
  changes: WorkspaceDraftPageChange[];
  draftId: string;
  browsing: boolean;
}) {
  const frameRef = useRef<HTMLDivElement>(null);
  const [scale, setScale] = useState(1);
  useEffect(() => {
    const frame = frameRef.current;
    if (!frame) return undefined;
    const fit = () => setScale(Math.min(1, frame.clientWidth / PAGE_WIDTH));
    fit();
    const observer = new ResizeObserver(fit);
    observer.observe(frame);
    return () => observer.disconnect();
  }, []);
  const page = <WorkspaceAppView view={view} loading={loading} error={error} busy={false} canStart={false} sample
    marks={changeMarks(changes, side)} markSide={side} onRetry={onRetry}
    onAction={async () => ({ content: "", files: [] })} onEdit={() => undefined} onClose={() => undefined} />;
  return (
    <figure className="workspace-app-page-change__side" data-side={side}>
      <figcaption>{t(`component.workspace_app_page_change.${side}`)}</figcaption>
      <div ref={frameRef} className="workspace-app-page-change__frame">
        <div className="workspace-app-page-change__canvas"
          style={{ "--page-change-width": `${PAGE_WIDTH}px`, "--page-change-scale": scale } as CSSProperties}
          // In the card the pages are only looked at; opened large, their views and records can be moved between.
          onClickCapture={browsing ? onlyBrowsing : nothingStarts} onSubmitCapture={nothingStarts}>
          {side === "after" ? <WorkspaceAppDraftContext.Provider value={draftId}>{page}</WorkspaceAppDraftContext.Provider> : page}
        </div>
      </div>
    </figure>
  );
}

/** A page change's review: the page as it is and as the change leaves it, side by side, each change numbered. */
export default function WorkspaceAppPageChange({ workspaceId, draftId, changes }: {
  workspaceId: string;
  draftId: string;
  changes: WorkspaceDraftPageChange[];
}) {
  const [expanded, setExpanded] = useState(false);
  const pagesRef = useRef<HTMLDivElement>(null);
  const ownScrollUntil = useRef(0);
  // The changes still below the fold of both pages, and those neither page draws (a view with no data yet).
  const [below, setBelow] = useState<number[]>([]);
  const [undrawn, setUndrawn] = useState<number[]>([]);
  const frames = useCallback(() => [...(pagesRef.current?.querySelectorAll<HTMLElement>(
    ".workspace-app-page-change__frame") ?? [])], []);
  // Where change ``n`` is drawn: a part carrying its number, or the number its part shows when it shares
  // one (the page's words sit on its cover with the cover's own number). Null for one all over the page.
  const partOf = useCallback((frame: HTMLElement, n: number) => {
    const spot = changeSpot(changes[n - 1]);
    if (!spot) return null;
    const shown = { ...changeMarks(changes, "before"), ...changeMarks(changes, "after") }[spot] ?? n;
    return frame.querySelector<HTMLElement>(`[data-marks~="${n}"], [data-marks~="${shown}"]`);
  }, [changes]);
  // A change lower on the page is brought into both frames from its number in the list.
  const showChange = (n: number) => {
    ownScrollUntil.current = Date.now() + OWN_SCROLL_MS;
    frames().forEach((frame) => {
      const part = partOf(frame, n);
      if (!part) return;
      const top = part.getBoundingClientRect().top - frame.getBoundingClientRect().top;
      frame.scrollTo({ top: frame.scrollTop + top - 12, behavior: "smooth" });
    });
  };
  const measure = useCallback(() => {
    const all = frames();
    if (!all.length) return;
    const nextBelow: number[] = [];
    const nextUndrawn: number[] = [];
    for (let n = 1; n <= changes.length; n += 1) {
      // A change to the page's colours or layout shows all over it: neither below nor missing.
      if (!changeSpot(changes[n - 1])) continue;
      const drawn = all.flatMap((frame) => {
        const part = partOf(frame, n);
        return part ? [{ frame, part }] : [];
      });
      if (!drawn.length) nextUndrawn.push(n);
      else if (drawn.every(({ frame, part }) => part.getBoundingClientRect().top - frame.getBoundingClientRect().top
        > frame.clientHeight - FOLD)) nextBelow.push(n);
    }
    all.forEach((frame) => {
      frame.dataset.more = frame.scrollTop + frame.clientHeight < frame.scrollHeight - 4 ? "true" : "false";
    });
    const same = (a: number[], b: number[]) => a.length === b.length && a.every((n, i) => n === b[i]);
    setBelow((current) => (same(current, nextBelow) ? current : nextBelow));
    setUndrawn((current) => (same(current, nextUndrawn) ? current : nextUndrawn));
  }, [changes, frames, partOf]);
  const before = useQuery({
    queryKey: ["workspace-app-view", workspaceId, "runtime"],
    queryFn: ({ signal }) => api.workspaces.appView(workspaceId, { includeCatalog: false, signal }),
    retry: false,
  });
  const after = useQuery({
    queryKey: ["workspace-app-view", workspaceId, "draft", draftId],
    queryFn: ({ signal }) => api.workspaces.appView(workspaceId, { includeCatalog: false, draftId, signal }),
    retry: false,
  });
  // The two pages scroll as one: each to the same share of its own length, as the pages differ in length.
  useEffect(() => {
    const all = frames();
    let leader: HTMLElement | null = null;
    let leadUntil = 0;
    let settle = 0;
    const onScroll = (event: Event) => {
      const source = event.currentTarget as HTMLElement;
      const now = Date.now();
      const mirrored = leader !== null && leader !== source && now < leadUntil;
      if (!mirrored && now >= ownScrollUntil.current) {
        leader = source;
        leadUntil = now + 120;
        const share = source.scrollTop / Math.max(1, source.scrollHeight - source.clientHeight);
        all.forEach((frame) => {
          if (frame !== source) frame.scrollTop = share * (frame.scrollHeight - frame.clientHeight);
        });
      }
      cancelAnimationFrame(settle);
      settle = requestAnimationFrame(measure);
    };
    all.forEach((frame) => frame.addEventListener("scroll", onScroll, { passive: true }));
    // Views read their data after the page draws, and grow; what is below the fold is measured again.
    const grown = new ResizeObserver(() => measure());
    pagesRef.current?.querySelectorAll(".workspace-app-page-change__canvas").forEach((canvas) => grown.observe(canvas));
    measure();
    return () => {
      all.forEach((frame) => frame.removeEventListener("scroll", onScroll));
      grown.disconnect();
      cancelAnimationFrame(settle);
    };
  }, [before.data, after.data, frames, measure]);

  useEffect(() => {
    if (!expanded) return undefined;
    const close = (event: KeyboardEvent) => { if (event.key === "Escape") setExpanded(false); };
    window.addEventListener("keydown", close);
    return () => window.removeEventListener("keydown", close);
  }, [expanded]);

  const pages = (browsing: boolean) => (["before", "after"] as Side[]).map((side) => {
    const query = side === "before" ? before : after;
    return <Page key={side} side={side} view={query.data} loading={query.isLoading} error={query.isError}
      onRetry={() => { void query.refetch(); }} changes={changes} draftId={draftId} browsing={browsing} />;
  });
  const views = [after.data, before.data];
  return (
    <div className="workspace-app-page-change">
      <div className="workspace-app-page-change__head">
        <ol className="workspace-app-page-change__list">
          {changes.map((change, index) => (
            <li key={`${change.what}:${change.key}`}>
              <button type="button" onClick={() => showChange(index + 1)}>
                <span className="workspace-app-page-change__n" aria-hidden="true">{index + 1}</span>
                <strong>{changeName(change, views)}</strong>
                <span>{t(`page.workspace_draft_chat.page.change.${change.change}`)}</span>
                {/* Only once both pages are read can a part be known to be on neither. */}
                {before.data && after.data && undrawn.includes(index + 1) && <em>{t("component.workspace_app_page_change.not_drawn")}</em>}
              </button>
            </li>
          ))}
        </ol>
        <button type="button" className="workspace-app-page-change__expand" onClick={() => setExpanded(true)}
          disabled={!before.data || !after.data}>
          {t("page.workspace_draft_chat.page.expand")}
        </button>
      </div>
      <div ref={pagesRef} className="workspace-app-page-change__pages">
        {before.isLoading && after.isLoading
          ? <div className="workspace-app-page-change__loading"><LoadingSpinner size={18} /></div>
          : pages(false)}
      </div>
      {below.length > 0 && <button type="button" className="workspace-app-page-change__more" onClick={() => showChange(below[0])}>
        {t("component.workspace_app_page_change.more_below", { count: below.length, numbers: below.map(circled).join(" ") })}
        <span aria-hidden="true"> ↓</span>
      </button>}
      {expanded && createPortal(
        <>
          <div className="workspace-draft-page__backdrop" onClick={() => setExpanded(false)} aria-hidden="true" />
          <div className="workspace-app-page-change__large" role="dialog" aria-label={t("component.workspace_app_page_change.title")}>
            <button type="button" className="workspace-draft-page__shrink" onClick={() => setExpanded(false)}>
              {t("page.workspace_draft_chat.page.shrink")}
            </button>
            <div className="workspace-app-page-change__pages">{pages(true)}</div>
          </div>
        </>,
        document.body,
      )}
    </div>
  );
}
