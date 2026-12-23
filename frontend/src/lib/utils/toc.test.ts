/**
 * Run with `npm test` (Node's built-in runner) - mirrors overlayLabels.test.ts's
 * own conventions. Covers the recursive TOC tree helpers backing TocEditor/
 * ChapterItem/SectionItem's add/rename/delete/reorder-at-any-depth editing.
 */

import assert from "node:assert/strict";
import { test } from "node:test";

import {
  addChildAtPath,
  countAllNodes,
  countNodesAtDepth,
  flattenDescendantTitles,
  getAtPath,
  maxSectionDepth,
  moveWithinParent,
  pruneBeyondDepth,
  removeAtPath,
  resolveImproveTocBase,
  setAtPath,
  toTocItems,
} from "./toc.ts";
import type { ImproveTocResponse, TocItem, TocSection } from "../types/course.ts";

function tree(): TocSection[] {
  return [
    {
      title: "Section A",
      sections: [
        { title: "Subsection A.1", sections: [{ title: "Topic A.1.1", sections: [] }] },
        { title: "Subsection A.2", sections: [] },
      ],
    },
    { title: "Section B", sections: [{ title: "Subsection B.1", sections: [] }] },
  ];
}

test("maxSectionDepth matches the two client-exposed TOC depths", () => {
  assert.equal(maxSectionDepth(3), 2);
  assert.equal(maxSectionDepth(4), 3);
});

test("getAtPath finds a node at every depth", () => {
  assert.equal(getAtPath(tree(), [0])?.title, "Section A");
  assert.equal(getAtPath(tree(), [0, 1])?.title, "Subsection A.2");
  assert.equal(getAtPath(tree(), [0, 0, 0])?.title, "Topic A.1.1");
});

test("getAtPath returns null for an out-of-range path", () => {
  assert.equal(getAtPath(tree(), [5]), null);
  assert.equal(getAtPath(tree(), [0, 9]), null);
});

test("setAtPath renames a node at any depth, leaving its siblings untouched", () => {
  const next = setAtPath(tree(), [0, 0], (node) => ({ ...node, title: "Renamed" }));
  assert.equal(next[0].sections[0].title, "Renamed");
  assert.equal(next[0].sections[1].title, "Subsection A.2"); // sibling unaffected
  assert.equal(next[1].title, "Section B"); // untouched branch unaffected
});

test("setAtPath does not mutate the original tree", () => {
  const original = tree();
  setAtPath(original, [0], (node) => ({ ...node, title: "Changed" }));
  assert.equal(original[0].title, "Section A");
});

test("removeAtPath on a leaf removes only that leaf", () => {
  const next = removeAtPath(tree(), [0, 1]);
  assert.deepEqual(
    next[0].sections.map((s) => s.title),
    ["Subsection A.1"],
  );
});

test("removeAtPath on a parent removes its whole subtree", () => {
  const next = removeAtPath(tree(), [0, 0]); // Subsection A.1, which has a Topic child
  assert.deepEqual(
    next[0].sections.map((s) => s.title),
    ["Subsection A.2"],
  );
  assert.equal(countAllNodes(next), 4); // Section A, Subsection A.2, Section B, Subsection B.1
});

test("removeAtPath on a top-level section removes it and everything under it", () => {
  const next = removeAtPath(tree(), [0]);
  assert.deepEqual(
    next.map((s) => s.title),
    ["Section B"],
  );
});

test("addChildAtPath appends a bare new child under the given parent", () => {
  const next = addChildAtPath(tree(), [1]); // under Section B
  assert.equal(next[1].sections.length, 2);
  assert.deepEqual(next[1].sections[1], { title: "", sections: [] });
  // Section A's own branch is untouched.
  assert.equal(next[0].sections.length, 2);
});

test("addChildAtPath with an empty path adds a new top-level section", () => {
  const next = addChildAtPath(tree(), []);
  assert.equal(next.length, 3);
  assert.deepEqual(next[2], { title: "", sections: [] });
});

test("moveWithinParent reorders top-level sections, children travel with their parent", () => {
  const next = moveWithinParent(tree(), [0], 1); // move Section A to index 1
  assert.deepEqual(
    next.map((s) => s.title),
    ["Section B", "Section A"],
  );
  // Section A's own children (Subsection A.1/A.2) moved with it, unchanged.
  const movedSectionA = next[1];
  assert.deepEqual(
    movedSectionA.sections.map((s) => s.title),
    ["Subsection A.1", "Subsection A.2"],
  );
});

test("moveWithinParent reorders among a deeper parent's own children only", () => {
  const next = moveWithinParent(tree(), [0, 0], 1); // move Subsection A.1 after A.2
  assert.deepEqual(
    next[0].sections.map((s) => s.title),
    ["Subsection A.2", "Subsection A.1"],
  );
  // A completely different parent (Section B's own children) is untouched -
  // moving within one parent never leaks into a sibling parent's children.
  assert.deepEqual(
    next[1].sections.map((s) => s.title),
    ["Subsection B.1"],
  );
});

test("moveWithinParent is a no-op when the target index is out of range", () => {
  const next = moveWithinParent(tree(), [0], 99);
  assert.deepEqual(next, tree());
});

test("countNodesAtDepth counts only the requested depth", () => {
  const data = tree();
  assert.equal(countNodesAtDepth(data, 0), 2); // Section A, Section B
  assert.equal(countNodesAtDepth(data, 1), 3); // A.1, A.2, B.1
  assert.equal(countNodesAtDepth(data, 2), 1); // Topic A.1.1 only
});

test("pruneBeyondDepth at maxSectionDepth(3) removes Topic-level nodes only", () => {
  const next = pruneBeyondDepth(tree(), maxSectionDepth(3));
  assert.equal(countNodesAtDepth(next, 2), 0); // no Topics remain
  assert.equal(countNodesAtDepth(next, 1), 3); // Subsections (A.1, A.2, B.1) survive
});

test("pruneBeyondDepth at maxSectionDepth(4) removes nothing", () => {
  const next = pruneBeyondDepth(tree(), maxSectionDepth(4));
  assert.equal(countAllNodes(next), countAllNodes(tree()));
});

test("flattenDescendantTitles joins every descendant title depth-first", () => {
  assert.equal(
    flattenDescendantTitles(tree()),
    "Section A · Subsection A.1 · Topic A.1.1 · Subsection A.2 · Section B · Subsection B.1",
  );
});

test("flattenDescendantTitles on an empty tree", () => {
  assert.equal(flattenDescendantTitles([]), "");
});

test("countAllNodes counts every node at every depth", () => {
  assert.equal(countAllNodes(tree()), 6); // A, A.1, A.1.1, A.2, B, B.1
});

function improveResponse(suggestedToc: TocItem[]): ImproveTocResponse {
  return {
    suggested_toc: suggestedToc,
    changes: [],
    reasoning: "",
    missing_concepts: [],
    duplicate_topics: [],
  };
}

test("toTocItems fills in missing sections/notes defensively", () => {
  const raw = [{ title: "Chapter" } as TocItem];
  assert.deepEqual(toTocItems(raw), [{ title: "Chapter", sections: [], notes: "" }]);
});

test("resolveImproveTocBase uses the original TOC when there is no suggestion yet", () => {
  const original: TocItem[] = [{ title: "Original chapter", sections: [], notes: "" }];
  assert.deepEqual(resolveImproveTocBase(original, null), original);
});

test("resolveImproveTocBase builds on the prior suggestion, not the original, once one exists", () => {
  // Client bug this guards against: "Regenerate with this" (typing a
  // follow-up instruction after already seeing a suggestion) always re-sent
  // the pre-AI original as the base to improve, silently discarding
  // whatever the first pass had already proposed - see this function's own
  // docstring for the full trace.
  const original: TocItem[] = [{ title: "Original chapter", sections: [], notes: "" }];
  const suggested: TocItem[] = [
    { title: "Original chapter", sections: [], notes: "" },
    { title: "AI-proposed new chapter", sections: [], notes: "" },
  ];
  const result = resolveImproveTocBase(original, improveResponse(suggested));
  assert.deepEqual(result, suggested);
  assert.notDeepEqual(result, original);
});
