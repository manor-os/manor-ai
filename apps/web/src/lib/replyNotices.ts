/**
 * Notices the server writes into a saved reply, shown in the viewer's language.
 *
 * A reply that was cut off is stored with an English sentence saying so. The
 * sentence is matched whole (the current wording and the earlier one, which
 * older messages still carry) and replaced; any other text is left alone.
 */
import { t } from "./i18n";

const INTERRUPTED_NOTES = [
  "This reply stopped before it finished. Anything it had already made, such as files, is saved. "
    + "Send your request again to pick it up.",
  "The response was interrupted before the assistant could finish. "
    + "Some tool-created files or media jobs may already exist, but this "
    + "run did not complete its final reply.",
];

export function localizeReplyNotices(text: string): string {
  if (!text || !text.includes("before")) return text;
  let shown = text;
  for (const note of INTERRUPTED_NOTES) {
    if (!shown.includes(note)) continue;
    const words = t("lib.chat_stream.reply_interrupted");
    // After partial text the server appends the note in brackets.
    shown = shown.split(`[${note}]`).join(words).split(note).join(words);
  }
  return shown;
}
