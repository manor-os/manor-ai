/**
 * An approval's choices, the same in the approval bar and the review dialog:
 * same words (the card's own wording for a choice first), same order, same
 * weight — the recommended or approving choice is the primary button.
 */
import { approvalChoiceLabel, approvalChoiceTone } from "../../lib/approvalChoices";
import type { RecommendedQuestion } from "../../lib/recommendedOptions";
import Button from "../ui/Button";

export default function ApprovalDecisionButtons({ question, options, primaryOption, disabled, onChoose }: {
  question?: RecommendedQuestion | null;
  options: string[];
  primaryOption?: string;
  disabled?: boolean;
  onChoose: (option: string) => void;
}) {
  return (
    <>
      {options.map((option) => {
        const tone = approvalChoiceTone(option);
        const variant = option === primaryOption ? "primary" : tone === "reject" ? "ghost" : "outline";
        return (
          <span key={option} className={`approval-action-bar__button-slot approval-action-bar__button-slot--${tone}`}>
            <Button
              variant={variant}
              size="sm"
              className={`approval-action-bar__btn approval-action-bar__btn--${tone}`}
              disabled={disabled}
              onClick={() => onChoose(option)}
            >
              {approvalChoiceLabel(option, question)}
            </Button>
          </span>
        );
      })}
    </>
  );
}
