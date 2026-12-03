/**
 * Whose items are in a Knowledge home that several owners have.
 *
 * Each person has their own "Chat sessions" and "Unfiled", and the account
 * has an "Unfiled" of its own. The browse API lists such a home once and,
 * inside it, marks every folder and file with whose home it is in
 * (`home_owner`). The page lists them in parts by that owner. This is who an
 * item belongs to, not who may see it: visibility stays what each item says.
 */
import type { HomeOwner } from "./types";

export interface OwnerSection<F, D> {
  key: string;
  /** null: an ordinary folder, listed as one part with no heading. */
  owner: HomeOwner | null;
  folders: F[];
  documents: D[];
}

type Owned = { home_owner?: HomeOwner | null };

function sectionKey(owner: HomeOwner): string {
  return owner.kind === "member" ? `member:${owner.id ?? ""}` : owner.kind;
}

function sectionOrder(owner: HomeOwner): string {
  // The viewer's own first, then the account's, then members by name.
  if (owner.kind === "you") return "0";
  if (owner.kind === "account") return "1";
  return `2:${(owner.name ?? "").toLowerCase()}:${owner.id ?? ""}`;
}

export function sectionsByHomeOwner<F extends Owned, D extends Owned>(
  folders: F[],
  documents: D[],
): OwnerSection<F, D>[] {
  if (![...folders, ...documents].some((item) => item.home_owner)) {
    return [{ key: "all", owner: null, folders, documents }];
  }
  const sections = new Map<string, OwnerSection<F, D>>();
  const sectionOf = (item: Owned) => {
    // An item the API did not mark is the viewer's: it is in the folder they opened.
    const owner: HomeOwner = item.home_owner ?? { kind: "you" };
    const key = sectionKey(owner);
    let section = sections.get(key);
    if (!section) {
      section = { key, owner, folders: [], documents: [] };
      sections.set(key, section);
    }
    return section;
  };
  folders.forEach((folder) => sectionOf(folder).folders.push(folder));
  documents.forEach((document) => sectionOf(document).documents.push(document));
  return [...sections.values()].sort((a, b) => sectionOrder(a.owner!).localeCompare(sectionOrder(b.owner!)));
}
