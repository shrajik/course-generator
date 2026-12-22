/**
 * Regression for the client-reported bug: a chapter with exactly one
 * visible section (1.1), which itself has one nested subsection (1.1.1),
 * showed "2 Sections" in the summary card even though the tree in
 * TocEditor only ever shows ONE top-level section. `estimate.ts` must
 * count only a chapter's direct children as "sections" - nested
 * subsections still count toward the page/hour estimate, just not
 * toward the displayed section count.
 *
 * Run with `npm test` (Node's built-in runner; no extra dependencies).
 */

import assert from "node:assert/strict";
import { test } from "node:test";

import type { BlueprintChapter, CourseBlueprint, TocItem } from "../types/course.ts";
import { estimateFromBlueprint, estimateFromToc } from "./estimate.ts";

test("a nested subsection does not inflate the displayed section count (TOC)", () => {
  const toc: TocItem[] = [
    {
      title: "IAM building blocks",
      notes: "",
      sections: [
        {
          title: "IAM users and groups",
          sections: [{ title: "IAM users and groups: when to use them", sections: [] }],
        },
      ],
    },
  ];

  const estimate = estimateFromToc(toc);

  assert.equal(estimate.chapters, 1);
  assert.equal(estimate.sections, 1, "only the direct child counts as a section");
});

test("a flat TOC with several direct sections counts them all", () => {
  const toc: TocItem[] = [
    {
      title: "Chapter one",
      notes: "",
      sections: [
        { title: "Section 1.1", sections: [] },
        { title: "Section 1.2", sections: [] },
      ],
    },
  ];

  assert.equal(estimateFromToc(toc).sections, 2);
});

test("page estimate still grows with nested subsections even though the section count does not", () => {
  const shallow: TocItem[] = [
    { title: "Chapter one", notes: "", sections: [{ title: "Section 1.1", sections: [] }] },
  ];
  const deep: TocItem[] = [
    {
      title: "Chapter one",
      notes: "",
      sections: [
        {
          title: "Section 1.1",
          sections: [{ title: "Subsection 1.1.1", sections: [{ title: "Topic 1.1.1.1", sections: [] }] }],
        },
      ],
    },
  ];

  const shallowEstimate = estimateFromToc(shallow);
  const deepEstimate = estimateFromToc(deep);

  assert.equal(shallowEstimate.sections, 1);
  assert.equal(deepEstimate.sections, 1, "still one direct section, despite the deeper nesting");
  assert.ok(
    deepEstimate.pages > shallowEstimate.pages,
    "the extra nested nodes are still content and should still add pages",
  );
});

test("a nested subsection does not inflate the displayed section count (blueprint)", () => {
  const chapter: BlueprintChapter = {
    id: "ch-1",
    title: "IAM building blocks",
    summary: "",
    objectives: [],
    estimated_words: 0,
    sections: [
      {
        title: "IAM users and groups",
        sections: [{ title: "IAM users and groups: when to use them", sections: [] }],
      },
    ],
  } as unknown as BlueprintChapter;
  const blueprint = { chapters: [chapter] } as unknown as CourseBlueprint;

  assert.equal(estimateFromBlueprint(blueprint).sections, 1);
});
