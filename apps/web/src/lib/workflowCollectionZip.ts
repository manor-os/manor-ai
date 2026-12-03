import type { WorkflowFileCollection } from "./workflowFileCollection";

/** Keep filenames portable and flat; never let a manifest create ZIP paths. */
export function collectionZipName(name: string): string {
  return name.replace(/[\\/<>:"|?*\u0000-\u001f\u007f]/g, "_").replace(/^\.+|[. ]+$/g, "").trim() || "files";
}

/** Read every authorized Document before offering an archive. A missing or
 * forbidden file rejects the whole download rather than making a partial ZIP. */
export async function workflowCollectionZip(
  collection: WorkflowFileCollection,
  read: (documentId: string) => Promise<Blob>,
): Promise<Blob> {
  if (!collection.files.length) throw new Error("The collection has no files.");
  const JSZip = (await import("jszip")).default;
  const zip = new JSZip();
  const names = new Set<string>();
  for (const file of collection.files) {
    const base = collectionZipName(file.name);
    const dot = base.lastIndexOf(".");
    const stem = dot > 0 ? base.slice(0, dot) : base;
    const extension = dot > 0 ? base.slice(dot) : "";
    let name = base;
    for (let index = 2; names.has(name.toLowerCase()); index += 1) name = `${stem} (${index})${extension}`;
    names.add(name.toLowerCase());
    zip.file(name, await (await read(file.documentId)).arrayBuffer());
  }
  return zip.generateAsync({ type: "blob" });
}
