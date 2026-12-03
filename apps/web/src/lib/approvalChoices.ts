/**
 * One vocabulary for an approval's choices, on every surface that offers
 * them: the chat card, the approval bar and the review dialog. A choice reads
 * the same and carries the same weight wherever the person meets it.
 */
import { t } from "./i18n";
import { APPROVAL_CHOICE_ALWAYS_APPROVE } from "./approvalOptions";
import { ALWAYS_ALLOW_CHOICE, optionDetailLabel, type RecommendedQuestion } from "./recommendedOptions";

export type ApprovalChoiceTone = "approve" | "always" | "reject" | "secondary";

export function normalizeApprovalChoice(choice: string): string {
  return String(choice || "").toLowerCase().replace(/[-\s]+/g, "_");
}

export function approvalChoiceTone(choice: string): ApprovalChoiceTone {
  const normalized = normalizeApprovalChoice(choice);
  if (normalized === APPROVAL_CHOICE_ALWAYS_APPROVE) return "always";
  if (["approve", "approved", "approve_all", "approve_selected", "accept", "yes", "confirm", "continue_after_login", ALWAYS_ALLOW_CHOICE].includes(normalized)) return "approve";
  if (
    normalized === "revise"
    || normalized === "request_changes"
    || normalized === "cancel"
    || normalized === "confirm_effect_not_applied"
  ) return "secondary";
  if (
    ["reject", "rejected", "reject_all", "skip"].includes(normalized)
    || normalized === "no"
    || normalized === "deny"
    || normalized === "decline"
    || normalized === "stopped"
  ) return "reject";
  return "secondary";
}

/** The choice's words: the card's own wording for it first (e.g. "Always
 * generate audio without asking"), else the shared label. */
export function approvalChoiceLabel(choice: string, question?: RecommendedQuestion | null): string {
  const own = question ? optionDetailLabel(question, choice) : null;
  if (own) return own;
  const normalized = normalizeApprovalChoice(choice);
  if (normalized === ALWAYS_ALLOW_CHOICE) return t("recommendation.label.always_allow");
  if (normalized === "approve_all") return t("component.chat_action_card.approve_all");
  if (normalized === "approve_selected") return t("component.chat_action_card.approve_selected");
  if (normalized === "reject_all") return t("component.chat_action_card.reject_all");
  if (normalized === "provide_answers" || normalized === "submit") return t("component.chat_action_card.submit");
  if (normalized === "confirm") return t("component.chat_action_card.confirm");
  if (normalized === "revise") return t("component.chat_action_card.revise");
  if (normalized === "request_changes") return t("page.task_detail.request_changes");
  if (normalized === "accept") return t("component.chat_action_card.accept");
  if (normalized === "cancel") return t("component.chat_action_card.cancel");
  if (normalized === "skip") return t("component.chat_action_card.skip");
  if (normalized === "sign_in") return t("component.chat_action_card.sign_in");
  if (normalized === "continue_after_login") return t("component.chat_action_card.continue");
  if (normalized === "retry" || normalized === "retry_now") return t("component.chat_action_card.retry");
  if (normalized === "confirm_effect_applied") return t("component.chat_action_card.effect_applied");
  if (normalized === "confirm_effect_not_applied") return t("component.chat_action_card.effect_not_applied");
  const tone = approvalChoiceTone(choice);
  if (tone === "always") return t("component.chat_action_card.always");
  if (tone === "reject") return t("component.approval_action_bar.reject");
  if (tone === "approve") return t("component.approval_action_bar.approve");
  // A choice of the request's own (a Workflow node's "publish_now"): its own words.
  const words = String(choice || "").trim();
  return words ? words.replaceAll("_", " ").replace(/^./, (letter) => letter.toUpperCase()) : t("component.approval_action_bar.approve");
}
