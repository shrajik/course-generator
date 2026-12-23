/**
 * Small, immutable helpers for editing a TOC's nested section tree
 * (Chapter > Section > Subsection [> Topic]) by path - used by the
 * recursive TocEditor/ChapterItem/SectionItem components.
 *
 * A path addresses one node within a single chapter's own `sections` tree:
 * `[]` is the chapter itself; `[i]` is its i-th direct section; `[i, j]` is
 * that section's j-th subsection, and so on. Every helper here works on
 * `TocSection[]` (one chapter's `sections`), never across chapters -
 * `TocEditor` still addresses chapters by their own flat index, exactly as
 * it always has.
 */

import type { ImproveTocResponse, TocItem, TocSection } from "@/lib/types/course";

/** How deep a TOC may nest below the chapter - 2 for 3-Level (Section,
 * Subsection), 3 for 4-Level (+ Topic). Mirrors MAX_TOC_DEPTH - 2 in
 * backend/app/schemas/toc_validation.py. */
export function maxSectionDepth(tocLevel: 3 | 4): number {
  return tocLevel - 1;
}

function cloneSections(sections: TocSection[]): TocSection[] {
  return sections.map((s) => ({ title: s.title, sections: cloneSections(s.sections) }));
}

export function getAtPath(sections: TocSection[], path: number[]): TocSection | null {
  let node: TocSection | undefined;
  let level = sections;
  for (const index of path) {
    node = level[index];
    if (!node) return null;
    level = node.sections;
  }
  return node ?? null;
}

/** Returns a new tree with the node at `path` replaced by `updater(node)`.
 * `path` must not be empty - there is no "root" node to update. */
export function setAtPath(
  sections: TocSection[],
  path: number[],
  updater: (node: TocSection) => TocSection,
): TocSection[] {
  const [head, ...rest] = path;
  return sections.map((section, index) => {
    if (index !== head) return section;
    if (rest.length === 0) return updater(section);
    return { ...section, sections: setAtPath(section.sections, rest, updater) };
  });
}

/** Removes the node at `path` and its whole subtree. */
export function removeAtPath(sections: TocSection[], path: number[]): TocSection[] {
  const [head, ...rest] = path;
  if (rest.length === 0) {
    return sections.filter((_, index) => index !== head);
  }
  return sections.map((section, index) =>
    index !== head ? section : { ...section, sections: removeAtPath(section.sections, rest) },
  );
}

/** Appends a new child (bare, empty title) under the node at `parentPath`
 * (`[]` = add a top-level section). Callers gate this on `maxSectionDepth`
 * themselves - this never enforces the ceiling. */
export function addChildAtPath(sections: TocSection[], parentPath: number[]): TocSection[] {
  const child: TocSection = { title: "", sections: [] };
  if (parentPath.length === 0) {
    return [...sections, child];
  }
  const [head, ...rest] = parentPath;
  return sections.map((section, index) => {
    if (index !== head) return section;
    if (rest.length === 0) return { ...section, sections: [...section.sections, child] };
    return { ...section, sections: addChildAtPath(section.sections, rest) };
  });
}

/** Reorders a node among its own siblings only - `path`'s last index moves
 * to `toIndex` within that same parent's children. Children move with
 * their parent unchanged, since this only ever splices the one shared
 * parent array; moving across a different parent is never possible
 * through this function (drag-and-drop/reorder-buttons both go through
 * it, so that restriction is enforced in exactly one place). A no-op if
 * `toIndex` is out of range. */
export function moveWithinParent(
  sections: TocSection[],
  path: number[],
  toIndex: number,
): TocSection[] {
  const parentPath = path.slice(0, -1);
  const fromIndex = path[path.length - 1];
  const siblings = parentPath.length === 0 ? sections : getAtPath(sections, parentPath)?.sections;
  if (!siblings) return sections;
  if (toIndex < 0 || toIndex >= siblings.length) return sections;

  const reordered = cloneSections(siblings);
  const [moved] = reordered.splice(fromIndex, 1);
  reordered.splice(toIndex, 0, moved);

  if (parentPath.length === 0) return reordered;
  return setAtPath(sections, parentPath, (node) => ({ ...node, sections: reordered }));
}

/** How many Topic-level (depth 4) nodes exist anywhere in this chapter's
 * tree - used to warn before pruning on a 4->3 toc_level change. */
export function countNodesAtDepth(sections: TocSection[], depth: number): number {
  if (depth <= 0) return sections.length;
  return sections.reduce((total, s) => total + countNodesAtDepth(s.sections, depth - 1), 0);
}

/** Returns a new tree with every node past `maxDepth` (0 = sections
 * themselves) removed - used when lowering toc_level from 4 to 3 after the
 * user confirms the prune. `maxDepth` counts section-levels below the
 * chapter, so `maxSectionDepth(3) === 2` keeps Section+Subsection only. */
export function pruneBeyondDepth(sections: TocSection[], maxDepth: number): TocSection[] {
  return sections.map((s) => ({
    title: s.title,
    sections: maxDepth <= 1 ? [] : pruneBeyondDepth(s.sections, maxDepth - 1),
  }));
}

/** Flattens every descendant title (not the node's own) into one
 * " · "-joined string, depth-first - e.g. for an ImproveTocDialog preview
 * that used to just do `item.sections.join(" · ")` on the old flat shape. */
export function flattenDescendantTitles(sections: TocSection[]): string {
  const titles: string[] = [];
  const walk = (nodes: TocSection[]) => {
    for (const node of nodes) {
      titles.push(node.title);
      walk(node.sections);
    }
  };
  walk(sections);
  return titles.join(" · ");
}

/** Total node count across the whole tree (every depth) - replaces a flat
 * `.length` read in estimate.ts once sections can nest. */
export function countAllNodes(sections: TocSection[]): number {
  return sections.reduce((total, s) => total + 1 + countAllNodes(s.sections), 0);
}

function duplicateSiblingTitles(titles: string[]): string[] {
  const seen = new Set<string>();
  const duplicates: string[] = [];
  for (const title of titles) {
    const key = title.trim().toLowerCase();
    if (seen.has(key)) duplicates.push(title);
    else seen.add(key);
  }
  return duplicates;
}

function walkSectionProblems(sections: TocSection[], problems: string[]): void {
  for (const duplicate of duplicateSiblingTitles(sections.map((s) => s.title))) {
    problems.push(`Duplicate section "${duplicate}" under the same parent.`);
  }
  for (const section of sections) {
    if (!section.title.trim()) problems.push("A section has no title.");
    walkSectionProblems(section.sections, problems);
  }
}

/** Defense-in-depth structural check run right before Apply Changes commits
 * an AI suggestion - the backend's own schema validator (see
 * app.schemas.course.ImproveTocResponse) already guarantees any suggestion
 * that reaches here has no duplicate/blank titles or over-deep nesting, but
 * this re-checks on the exact object about to be applied so a broken TOC can
 * never silently land in the user's course, whatever produced it. Returns a
 * list of human-readable problems - empty means it's safe to apply. */
export function validateTocStructure(toc: TocItem[]): string[] {
  const problems: string[] = [];
  if (toc.length === 0) {
    problems.push("The table of contents has no chapters.");
    return problems;
  }
  for (const duplicate of duplicateSiblingTitles(toc.map((item) => item.title))) {
    problems.push(`Duplicate chapter "${duplicate}".`);
  }
  for (const chapter of toc) {
    if (!chapter.title.trim()) problems.push("A chapter has no title.");
    walkSectionProblems(chapter.sections, problems);
  }
  return problems;
}

/** Normalizes one `ImproveTocResponse.suggested_toc` entry into a plain
 * `TocItem` - defensive against `sections`/`notes` coming back missing even
 * though the type claims they're required (an API response boundary, not
 * really enforced at runtime). */
export function toTocItems(items: TocItem[]): TocItem[] {
  return items.map((item) => ({
    title: item.title,
    sections: item.sections ?? [],
    notes: item.notes ?? "",
  }));
}

/** Client bug: "Regenerate with this" (typing a follow-up instruction after
 * already seeing a suggestion) always re-sent the ORIGINAL, unmodified TOC
 * as the "current table of contents" to improve - discarding whatever the
 * prior round had already proposed instead of building on it. A user who
 * saw real improvements suggested, then typed a further instruction (e.g.
 * "also add a CI/CD chapter") and regenerated, lost those improvements
 * entirely: the AI reviewed the untouched original from scratch again and
 * could independently reach a different, sometimes near-identical-to-
 * original conclusion, making it look like NEITHER the earlier suggestions
 * NOR the new instruction took effect. Once a suggestion already exists, it
 * is the base being refined, not the pre-AI original - the same "keep
 * building on the latest draft" behavior a multi-turn chat about one
 * evolving document would have, instead of silently restarting from
 * scratch on every regenerate. */
export function resolveImproveTocBase(
  currentToc: TocItem[],
  suggestion: ImproveTocResponse | null,
): TocItem[] {
  return suggestion ? toTocItems(suggestion.suggested_toc) : currentToc;
}
