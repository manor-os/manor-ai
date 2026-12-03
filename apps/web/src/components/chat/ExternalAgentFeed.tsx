import { useEffect, useRef } from "react";
import { Brain, Check, Loader2 } from "lucide-react";
import {
  formatRuntimeExternalAgentFeedStep,
  type RuntimeExternalAgentFeed,
  type RuntimeExternalAgentFeedEntry,
} from "../../lib/chatStream";
import { t } from "../../lib/i18n";
import ChatMarkdown from "../ChatMarkdown";

/** Thinking keeps to a few lines and follows its end: the part being thought now. */
function Thinking({ entry }: { entry: RuntimeExternalAgentFeedEntry }) {
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (box.current) box.current.scrollTop = box.current.scrollHeight;
  }, [entry.text]);
  return (
    <li className="external-agent-feed-thinking">
      <span className="external-agent-feed-thinking-label">
        <Brain className="external-agent-feed-icon" aria-hidden="true" />
        {t("component.chat_runtime_external_agent.thinking")}
        {entry.live ? "…" : ""}
      </span>
      {entry.text && <div ref={box} className="external-agent-feed-thinking-text">{entry.text}</div>}
    </li>
  );
}

/**
 * The turn as an outside agent (Claude) works on it: every step in order, what
 * it says as it writes it, and what it thinks. Shown under the reply's status
 * line while the turn waits on the agent.
 */
export default function ExternalAgentFeed({ feed }: { feed: RuntimeExternalAgentFeed }) {
  const lastIndex = feed.entries.length - 1;
  return (
    <ul className="external-agent-feed" aria-live="polite">
      {feed.earlier > 0 && (
        <li className="external-agent-feed-earlier">
          {t("component.chat_runtime_external_agent.earlier_steps", { count: feed.earlier })}
        </li>
      )}
      {feed.entries.map((entry, index) => {
        if (entry.kind === "thinking") return <Thinking key={entry.id} entry={entry} />;
        if (entry.kind === "said") {
          // Its own words, laid out like any reply (lists, code, emphasis).
          return entry.text ? (
            <li key={entry.id} className="external-agent-feed-said">
              <ChatMarkdown content={entry.text} streaming={Boolean(entry.live)} />
            </li>
          ) : null;
        }
        const label = formatRuntimeExternalAgentFeedStep(entry);
        if (!label) return null;
        // The step still under way: the file being written, or the last thing started.
        const current = entry.kind === "writing_file" || index === lastIndex;
        return (
          <li key={entry.id} className={`external-agent-feed-step${current ? " is-current" : ""}`}>
            {current
              ? <Loader2 className="external-agent-feed-icon is-spinning" aria-hidden="true" />
              : <Check className="external-agent-feed-icon is-done" aria-hidden="true" />}
            <span>{label}</span>
          </li>
        );
      })}
    </ul>
  );
}
