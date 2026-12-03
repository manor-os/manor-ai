import {
  createContext,
  useContext,
  useState,
  type ButtonHTMLAttributes,
  type HTMLAttributes,
  type ReactNode,
} from "react";
import { createPortal } from "react-dom";
import { IconPlus } from "../icons";

const PAGE_HEADER_TITLE_CLASS =
  "page-header-title m-0 flex h-10 min-w-0 items-center overflow-hidden text-ellipsis whitespace-nowrap text-[22px] font-semibold leading-[1.2] tracking-[-0.02em] text-[color:var(--text-strong)] md:text-[26px]";
const EDITOR_HEADER_TITLE_CLASS =
  "page-header-title manor-editor-title m-0 min-w-0 max-w-[58vw] flex-auto overflow-hidden text-ellipsis whitespace-nowrap text-base font-[750] leading-5 tracking-[-0.014em] text-[color:var(--text-strong)] 2xl:max-w-[760px]";
const PAGE_HEADER_SUBTITLE_CLASS =
  "page-header-subtitle mt-1 h-5 max-w-3xl overflow-hidden text-ellipsis whitespace-nowrap text-[13px] font-normal leading-5 text-[color:var(--text-muted)]";
const PAGE_HEADER_META_CLASS =
  "page-header-meta mt-1 flex min-h-6 max-w-3xl items-center text-[13px] font-normal leading-5 text-[color:var(--text-muted)]";

interface PageHeaderPortalContextValue {
  target: HTMLDivElement | null;
  /** Shell-wide controls every app-level header ends with (e.g. Feedback). */
  trailing?: ReactNode;
}

const PageHeaderPortalContext = createContext<PageHeaderPortalContextValue | null>(null);

export interface PageHeaderProps {
  title: ReactNode;
  subtitle?: ReactNode;
  /** Small navigation row (e.g. a back link) pinned above the title, so it
   *  stays visible in the app-level header instead of scrolling with content. */
  breadcrumb?: ReactNode;
  /** Counts, scope, or other compact context shown in the dedicated metadata row. */
  meta?: ReactNode;
  /** Primary page-level actions. */
  actions?: ReactNode;
  /** Section navigation or in-page segmented controls. */
  tabs?: ReactNode;
  /** Search, filters, and contextual tools. */
  toolbar?: ReactNode;
  /** Legacy slot: prefer actions/tabs/toolbar for new code. */
  children?: ReactNode;
  /** Keep a section-level header in place instead of using the app-level header slot. */
  inline?: boolean;
  /** Align the header with a centered page body without changing shell gutters. */
  contentMaxWidth?: number;
}

interface PageHeaderAddButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  label: string;
  caret?: boolean;
}

interface PageHeaderTitleProps extends HTMLAttributes<HTMLHeadingElement> {
  children: ReactNode;
  variant?: "page" | "editor";
}

export function PageHeaderTitle({
  children,
  className = "",
  variant = "page",
  ...props
}: PageHeaderTitleProps) {
  const titleClass = variant === "editor" ? EDITOR_HEADER_TITLE_CLASS : PAGE_HEADER_TITLE_CLASS;
  return (
    <h1 className={`${titleClass} ${className}`} {...props}>
      {children}
    </h1>
  );
}

export function PageHeaderSubtitle({ children, className = "" }: { children: ReactNode; className?: string }) {
  return <div className={`${PAGE_HEADER_SUBTITLE_CLASS} ${className}`}>{children}</div>;
}

export function PageHeaderBoundary({ children, trailing }: { children: ReactNode; trailing?: ReactNode }) {
  const [target, setTarget] = useState<HTMLDivElement | null>(null);

  return (
    <PageHeaderPortalContext.Provider value={{ target, trailing }}>
      <div ref={setTarget} className="page-header-host shrink-0" data-page-header-host />
      {children}
    </PageHeaderPortalContext.Provider>
  );
}

export function PageHeaderAddButton({
  label,
  caret = false,
  className = "",
  disabled,
  children,
  ...props
}: PageHeaderAddButtonProps) {
  return (
    <button
      type="button"
      className={`page-header-add-button inline-flex h-9 min-w-[152px] max-w-full shrink-0 items-center justify-center gap-1.5 whitespace-nowrap rounded-[10px] border-0 bg-manor-700 px-3 text-[13px] font-semibold text-white transition-colors hover:bg-manor-800 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-manor-700/25 focus-visible:ring-offset-2 disabled:pointer-events-none disabled:cursor-not-allowed disabled:opacity-55 ${className}`}
      disabled={disabled}
      {...props}
    >
      {children ?? (
        <>
          <IconPlus size={14} className="shrink-0" />
          <span>{label}</span>
        </>
      )}
      {caret && (
        <svg
          width={14}
          height={14}
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          strokeWidth={2}
          aria-hidden="true"
        >
          <path strokeLinecap="round" strokeLinejoin="round" d="M19 9l-7 7-7-7" />
        </svg>
      )}
    </button>
  );
}

export default function PageHeader({
  title,
  subtitle,
  breadcrumb,
  meta,
  actions: pageActions,
  tabs,
  toolbar,
  children,
  inline = false,
  contentMaxWidth,
}: PageHeaderProps) {
  const portalContext = useContext(PageHeaderPortalContext);
  // App-level headers end with the shell's own controls, after the page's actions.
  const trailing = portalContext && !inline ? portalContext.trailing : null;
  const actions = trailing
    ? <>{pageActions}{trailing}</>
    : pageActions;
  const hasControls = tabs || toolbar || children || actions;
  // Tabs or a search need their own line on a narrow page; a lone action never does.
  const actionsOnly = Boolean(actions) && !tabs && !toolbar && !children;
  const frameClass = actionsOnly
    ? "page-header-frame flex w-full flex-row items-center justify-between gap-3 xl:gap-6"
    : "page-header-frame flex w-full flex-col gap-3 xl:flex-row xl:items-center xl:justify-between xl:gap-6";
  // The title column takes all the space the controls don't need — a fixed
  // cap truncated long titles while the row had plenty of room.
  const titleClass = "page-header-identity min-w-0 text-left xl:flex-1";
  const controlsClass =
    `page-header-controls flex min-w-0 flex-row items-center gap-2.5 ${actionsOnly
      ? "flex-none justify-end"
      : "w-full flex-wrap justify-start xl:w-auto xl:flex-none xl:flex-nowrap xl:justify-end"}`;
  const groupClass =
    "flex min-w-0 max-w-full flex-none flex-wrap items-center gap-2.5 md:flex-nowrap md:justify-end";
  const actionsClass =
    "ml-auto flex min-w-0 max-w-full flex-wrap items-center gap-2.5 self-end md:flex-none md:justify-end";

  const header = (
    <header
      className={portalContext && !inline
        ? "page-header shrink-0 px-3 pb-0 pt-3 sm:px-4 sm:pt-4 md:px-6 md:pt-6"
        : "page-header mb-4 shrink-0 px-2 pt-1"}
      data-page-header-layout={portalContext && !inline ? "app" : "inline"}
    >
      <div style={contentMaxWidth ? { width: "100%", maxWidth: contentMaxWidth, marginInline: "auto" } : undefined}>
      {breadcrumb && (
        <div className="page-header-breadcrumb mb-2 flex items-center">
          {breadcrumb}
        </div>
      )}
      <div className={frameClass}>
        <div className={titleClass}>
          <PageHeaderTitle>{title}</PageHeaderTitle>
          {/* App-level headers are title + controls only: the explanatory
              line repeated what the page itself shows. Inline section
              headers keep their subtitle. */}
          {subtitle && (!portalContext || inline) && (
            <PageHeaderSubtitle>{subtitle}</PageHeaderSubtitle>
          )}
          {meta && (
            <div className={PAGE_HEADER_META_CLASS}>
              <div className="flex min-w-0 flex-wrap items-center gap-2">{meta}</div>
            </div>
          )}
        </div>

        {/* Unified controls row: tabs -> filters/search -> page actions. */}
        {hasControls && (
          <div className={controlsClass}>
            {tabs && (
              <div className="page-header-tabs min-w-0 flex-none overflow-x-auto overflow-y-hidden">
                {tabs}
              </div>
            )}
            {(toolbar || children) && (
              <div className={groupClass}>
                {toolbar}
                {children}
              </div>
            )}
            {actions && (
              <div className={actionsClass}>
                {actions}
              </div>
            )}
          </div>
        )}
      </div>
      </div>
    </header>
  );

  if (portalContext && !inline) {
    return portalContext.target ? createPortal(header, portalContext.target) : null;
  }

  return header;
}
