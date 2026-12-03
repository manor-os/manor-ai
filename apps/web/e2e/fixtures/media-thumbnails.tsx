import React, { useState } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import RunProduction from "../../src/components/ui/RunProduction";
import { PackCover } from "../../src/components/workspaces/WorkspaceAppMedia";
import GeneratedFileCard from "../../src/components/GeneratedFileCard";
import ChatInputFooter from "../../src/components/ChatInputFooter";
import { ChatMessageReferenceStrip } from "../../src/components/ChatMessageDisplay";
import { ArtifactSummaryCards } from "../../src/components/EmbeddedChat";
import MediaPreview from "../../src/components/workflows/MediaPreview";
import MediaInsertDialog from "../../src/components/MediaInsertDialog";
import MediaJobCard from "../../src/components/ui/MediaJobCard";
import { useDocumentThumbnail } from "../../src/components/ui/useDocumentThumbnail";
import { setLocale } from "../../src/lib/i18n";
import "../../src/index.css";

localStorage.setItem("manor_token", `h.${btoa(JSON.stringify({ sub: "media-test", entity_id: "entity-test", exp: 9e9 }))}.s`);
await setLocale("en");
const minimal = new URLSearchParams(location.search).has("covers");
const review = new URLSearchParams(location.search).has("review");
function ReviewCases() {
  const [version, setVersion] = useState("v1");
  const thumbnail = useDocumentThumbnail("updated-image", "updated.png", { version });
  return <>
    <button onClick={() => setVersion("v2")}>Update image</button>
    {thumbnail.src && <img alt="Updated image" src={thumbnail.src} onError={thumbnail.onError} />}
    <GeneratedFileCard file={{ reference: "/viewer/retry-video", name: "retry.mp4", fileType: "mp4" }} />
    <section aria-label="Job video"><MediaJobCard resultJson={JSON.stringify({ job_id: "retry-job", status: "completed", document_id: "retry-job-doc", result_url: "/api/v1/fs/job.mp4" })} /></section>
    <MediaPreview refItem={{ documentId: "vector", type: "image", url: "/api/v1/fs/vector.svg", name: "Vector illustration" }} />
    <ArtifactSummaryCards artifacts={[{ id: "canonical", kind: "image", title: "canonical.png", status: "done", href: "/viewer/canonical-doc" }]} onOpen={() => {}} />
  </>;
}
createRoot(document.getElementById("root")!).render(<MemoryRouter><QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
  {review ? <ReviewCases /> :
  <main style={{ maxWidth: 900, margin: "auto" }}>
    <section aria-label="Covers" style={{ display: "flex", height: 100 }}>
      {[1, 2, 3].map(i => <PackCover key={i} documentId={`doc${i}`} label={`Cover ${i}`} />)}
      <PackCover documentId="provided" label="Provided" thumbnailUrl="/media/v1/thumb/provided.jpg" />
    </section>
    {!minimal && <>
      <section aria-label="Chat media">
        <ChatMessageReferenceStrip references={[{ key: "chat", document_id: "chat", kind: "image", name: "chat.png" }]} />
        <ArtifactSummaryCards artifacts={[{ id: "artifact", kind: "image", title: "artifact.png", status: "done", data: { document_id: "artifact" } }]} onOpen={() => {}} />
        <ChatInputFooter value="#composer.png " onChange={() => {}} streaming={false} onSend={() => {}} onStop={() => {}}
          seedAttachmentsKey="media" seedAttachments={[{ id: "composer", name: "composer.png", type: "knowledge", fileType: "png", mimeType: "image/png" }]} />
      </section>
      <section aria-label="Workflow media">
        <MediaPreview refItem={{ documentId: "workflow-image", type: "image", url: "/api/v1/fs/workflow.png" }} />
        <MediaPreview refItem={{ documentId: "workflow-video", type: "video", url: "/api/v1/fs/workflow.mp4", name: "workflow.mp4" }} />
      </section>
      <RunProduction runId="run1" status="completed" currentStepId={null} steps={[]}
        config={{ unit: { name: "Clip" }, lanes: [], stages: [], units: Array.from({ length: 6 }, (_, i) => ({ id: `${i + 1}`, title: `Clip ${i + 1}`, duration_s: 5, lanes: {} })) }} />
      <GeneratedFileCard file={{ reference: "/viewer/doc6", name: "final.mp4", fileType: "mp4", mimeType: "video/mp4" }} />
    </>}
    {new URLSearchParams(location.search).has("insert") && <MediaInsertDialog open onClose={() => {}} onInsert={() => {}} />}
  </main>}
</QueryClientProvider></MemoryRouter>);
