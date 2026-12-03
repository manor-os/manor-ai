import type { AssistantResponseSurfaceBlock } from "../../lib/chatStream";
import { t } from "../../lib/i18n";
import ResponseCard from "../chat/ResponseCard";
import type { TikTokReview } from "./TikTokPublishReview";

/** What an open TikTok approval will post, as the post itself: account, media and
 *  the exact caption, once. Null when the request carries no readable review. */
export default function TikTokPostSummary({ review, argsPreview }: { review: unknown; argsPreview?: unknown }) {
  const post = review as Partial<TikTokReview> | null;
  if (post?.kind !== "tiktok_publish" || !post.media) return null;
  // The video's document opens in the viewer and has a thumbnail; its fs path has neither.
  const documentId = (argsPreview as { video_url?: { document_id?: unknown } } | null)?.video_url?.document_id;
  const video = post.media.type === "video";
  const surface: AssistantResponseSurfaceBlock = {
    id: `tiktok-post:${post.review_id || ""}`,
    type: "surface",
    version: 1,
    title: "TikTok",
    render: {
      kind: "template",
      template_id: "card.post",
      template_version: 1,
      props: {
        posts: [{
          platform: "TikTok",
          account: post.creator_info?.creator_nickname,
          status: "draft",
          format: video ? "vertical_video" : "portrait_image",
          media: video
            ? { name: post.media.name || "video", url: typeof documentId === "string" ? `/viewer/${documentId}` : post.media.url }
            : undefined,
          images: video ? undefined : post.media.items?.map((item) => ({ name: item.name, url: item.url })),
          text: post.initial_caption,
        }],
      },
    },
    display: { preferred: "inline", inline_height: 0, focusable: false },
    actions: [],
    fallback_markdown: post.initial_caption || "",
  };
  return (
    <div className="chat-hitl-summary">
      <div className="chat-hitl-title">
        {t("component.approval_action_bar.publish_content_to").replace("{destination}", "TikTok")}
      </div>
      <ResponseCard surface={surface} />
    </div>
  );
}
