/**
 * What an option picked as a picture makes (``x-enum-previews``): on its card, the clip plays
 * while the pointer or focus is on it and the picture it starts from sits in a corner; under the
 * list, the picked option's clip plays large, or its starting pictures stand beside the result.
 */
import { useState } from "react";
import { t } from "../../lib/i18n";
import { useProtectedMediaUrl } from "../../lib/useProtectedMediaUrl";
import ConfiguredImage from "../ui/ConfiguredImage";
import type { WorkflowSchemaPreview } from "./workflowSchema";

function PreviewVideo({ src, poster, controls = false }: { src: string; poster?: string; controls?: boolean }) {
  const video = useProtectedMediaUrl(src);
  const still = useProtectedMediaUrl(poster);
  if (!video.src) return null;
  return <video src={video.src} poster={still.src || undefined} muted autoPlay loop playsInline controls={controls}
    preload={controls ? "auto" : "none"} aria-hidden={controls ? undefined : true} />;
}

/** A card's picture: the option's still, its clip while looked at, its starting picture in a corner. */
export function PictureChoiceArt({ image, preview }: { image?: string; preview?: WorkflowSchemaPreview }) {
  const [live, setLive] = useState(false);
  const watch = preview?.video ? {
    onPointerEnter: () => setLive(true), onPointerLeave: () => setLive(false),
    onFocus: () => setLive(true), onBlur: () => setLive(false),
  } : {};
  return <span className="picture-choice-art" {...watch}>
    <ConfiguredImage src={image} alt="" loading="lazy" decoding="async" />
    {preview?.video && live && <PreviewVideo src={preview.video} poster={image} />}
    {preview?.before?.length ? <span className="picture-choice-art__before" aria-hidden="true">
      {preview.before.slice(0, 3).map((url) => <ConfiguredImage key={url} src={url} alt="" loading="lazy" decoding="async" />)}
    </span> : null}
  </span>;
}

/** The picked option, shown large: its clip with controls, or what it starts from beside the result. */
export function PictureChoicePreview({ label, image, preview }: { label: string; image?: string; preview?: WorkflowSchemaPreview }) {
  if (!preview?.video && !preview?.after) return null;
  const before = preview.before || [];
  const result = preview.video
    ? <span className="picture-choice-preview__video"><PreviewVideo key={preview.video} src={preview.video} poster={image} controls /></span>
    : <ConfiguredImage className="picture-choice-preview__after" src={preview.after} alt={label} loading="lazy" decoding="async" />;
  return <figure className="picture-choice-preview" aria-label={t("component.workflow_schema.preview_of", { name: label })}>
    <span className="picture-choice-preview__pair">
      {before.length > 0 && <span className="picture-choice-preview__side">
        <small>{t("component.workflow_schema.preview_before")}</small>
        <span className="picture-choice-preview__befores">
          {before.map((url) => <ConfiguredImage key={url} src={url} alt="" loading="lazy" decoding="async" />)}
        </span>
      </span>}
      {before.length > 0 && <span className="picture-choice-preview__arrow" aria-hidden="true">→</span>}
      <span className="picture-choice-preview__side picture-choice-preview__result">
        <small>{t("component.workflow_schema.preview_after")}</small>
        {result}
      </span>
    </span>
    <figcaption>{preview.video ? t("component.workflow_schema.preview_video", { name: label }) : label}</figcaption>
  </figure>;
}
