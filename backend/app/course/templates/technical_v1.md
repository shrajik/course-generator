# Technical Template (`technical_v1`)

**Kind:** `technical`
**For:** Programming, AI/ML, engineering, cloud, DevOps, cybersecurity and other hands-on technical subjects.

This is a built-in template (no upload needed) — one of the two templates behind "Default Template" on the Create Course screen. It is read from [`technical_v1.json`](technical_v1.json); this file is a human-readable description of the same thing.

## Chapter structure

Every chapter follows these sections, in this order. "Required" sections must appear in every chapter; the rest appear only when relevant.

| # | Section | Required | Max blocks | Allowed block types | What it's for |
|---|---|---|---|---|---|
| 1 | Introduction | Yes | 4 | heading, paragraph, image | Why this chapter matters and what problem it solves. If the topic is something visualizable (a system, architecture, device, structure), opens with one labelled diagram before anything else. |
| 2 | Learning Objectives | Yes | 1 | learning_objectives | 3–6 measurable objectives starting with an action verb (implement, configure, evaluate). |
| 3 | Concept | Yes | 6 | heading, paragraph, callout, quote | Defines the core concepts precisely; terminology is introduced explicitly before use. |
| 4 | How It Works | Yes | 6 | heading, paragraph, table, callout, image | The mechanism step by step: inputs, processing, outputs, failure modes. Gets a diagram when there's a real data flow or layered structure. |
| 5 | Visual Explanation | No | 3 | paragraph, image | 1–2 diagrams (flow_chart, hierarchy, comparison or smart_art) for a process, architecture, comparison or hierarchy — each with a short paragraph beside it. Skipped only when there's genuinely no structure to show. |
| 6 | Technical Example | Yes | 4 | paragraph, code, code_cell, table | A concrete worked example with realistic values, explained before and after. |
| 7 | Code Example | No | 4 | code, code_cell, paragraph | Only when the topic involves code — runnable, idiomatic, commented, correct language set. |
| 8 | Step-by-Step Implementation | No | 6 | heading, paragraph, code, code_cell, table | Ordered, reproducible steps a learner can follow on their own machine/cloud account. |
| 9 | Common Mistakes | Yes | 4 | warning, paragraph | Real mistakes practitioners make, each with the symptom and the fix. |
| 10 | Best Practices | Yes | 4 | tip, learning_objectives, paragraph | Actionable, current practices — never vague advice like "follow best practices". |
| 11 | Exercise | Yes | 2 | exercise | A hands-on task with clear instructions, hints and a verifiable expected outcome. |
| 12 | Challenge | No | 1 | challenge | A harder, open-ended extension for confident learners. |
| 13 | Quiz | Yes | 1 | quiz | 3–5 questions testing understanding (not recall), each with the answer and a short explanation. |
| 14 | Summary | Yes | 1 | summary | Key takeaways, plus what the next chapter builds on. |

## Allowed block types (whole chapter)

`heading`, `paragraph`, `image`, `quote`, `callout`, `code`, `code_cell`, `table`, `quiz`, `exercise`, `case_study`, `story`, `tip`, `warning`, `summary`, `divider`, `learning_objectives`, `challenge`, `reflection`

**Always required somewhere in the chapter:** `heading`, `paragraph`, `learning_objectives`, `exercise`, `quiz`, `summary`

## Writing rules given to the AI

> Write for practitioners. Be precise and concrete: name real tools, versions, commands and trade-offs. Prefer short paragraphs over walls of text. Never invent APIs, benchmark numbers, or citations. Use code blocks for anything a learner would type. Depth over breadth — it is better to explain three things properly than nine things vaguely.

## Research rules

> Prioritise authoritative and current sources: official documentation, specifications, well-known engineering blogs and papers. Capture exact terminology, version-specific behaviour, common failure modes and performance characteristics.

## What the reviewer checks for

- Technical correctness of every claim, command and code sample
- Code quality: runnable, idiomatic, safe defaults, no deprecated APIs
- Correct and consistent terminology
- No invented sources, statistics or benchmarks
- Progression from prerequisites to advanced material

## Image style

> Prefer clean architecture, data-flow or sequence diagrams on a light background. Minimal, legible labels. Flat vector style, no photorealism, no decorative clutter, no fake UI screenshots.

## Visual theme

| | |
|---|---|
| Font | Inter, Segoe UI, Helvetica, Arial, sans-serif |
| Monospace font | JetBrains Mono, Consolas, Menlo, monospace |
| Text colour | `#0f172a` |
| Muted text | `#475569` |
| Accent colour | `#2563eb` (blue) |
| Page background | `#ffffff` |
| Surface colour | `#f8fafc` |
| Border colour | `#e2e8f0` |
| Base font size | 15px, line height 1.6 |
| Diagram palette | corporate |

Each block type (callout, code, exercise, challenge, warning, tip, summary, …) has its own background/border/accent colour tuned to this palette — see `technical_v1.json`'s `block_styles` for the exact values.
