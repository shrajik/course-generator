# Non-Technical Template (`non_technical_v1`)

**Kind:** `non_technical`
**For:** Business, marketing, leadership, sales, communication, finance and management subjects.

This is a built-in template (no upload needed) — the other of the two templates behind "Default Template" on the Create Course screen. It is read from [`non_technical_v1.json`](non_technical_v1.json); this file is a human-readable description of the same thing.

## Chapter structure

Every chapter follows these sections, in this order. "Required" sections must appear in every chapter; the rest appear only when relevant.

| # | Section | Required | Max blocks | Allowed block types | What it's for |
|---|---|---|---|---|---|
| 1 | Introduction | Yes | 4 | heading, paragraph, image | Hooks the reader with the stake — what changes for them once they master this chapter. If the chapter centres on a concrete thing worth seeing (a model, a framework), opens with one labelled diagram. |
| 2 | Learning Objectives | Yes | 1 | learning_objectives | 3–6 outcome-focused objectives in plain business language. |
| 3 | Story / Scenario | Yes | 2 | story | A short, believable scenario with a named role and a concrete situation, ending with the takeaway it sets up. |
| 4 | Core Concept | Yes | 6 | heading, paragraph, callout, quote, image | The idea in plain language, with jargon defined after it's introduced. Gets a diagram (smart_art or conceptual) when the concept has parts, stages or a relationship worth seeing. |
| 5 | Real-World Example | Yes | 3 | paragraph, callout, table | A recognisable example — real companies/figures named only when the research actually supports it. |
| 6 | Case Study | No | 2 | case_study | Context, challenge, actions taken, outcome, lessons — kept honest, including what didn't work. |
| 7 | Framework / Method | Yes | 4 | table, learning_objectives, paragraph, image | A repeatable model or checklist the reader can apply on Monday morning. Gets a diagram (flow_chart, cycle, hierarchy, comparison or smart_art) for named steps/stages or a 2x2 shape. |
| 8 | Practical Application | Yes | 4 | paragraph, table, callout | Translates the framework into specific actions for the target audience's day-to-day work. |
| 9 | Common Mistakes | Yes | 4 | warning, paragraph | The traps people actually fall into, each with its early warning sign. |
| 10 | Pro Tips | Yes | 4 | tip | Insider advice that's specific and immediately usable. |
| 11 | Reflection | No | 1 | reflection | 2–4 questions that make the reader apply the chapter to their own context. |
| 12 | Exercise | Yes | 2 | exercise | A practical activity: a draft, a conversation plan, a worksheet, an audit of their own work. |
| 13 | Quiz | Yes | 1 | quiz | 3–5 scenario-based questions, each with an answer and short explanation. |
| 14 | Summary | Yes | 1 | summary | Key takeaways, plus the bridge into the next chapter. |

## Allowed block types (whole chapter)

`heading`, `paragraph`, `image`, `quote`, `callout`, `table`, `quiz`, `exercise`, `case_study`, `story`, `tip`, `warning`, `summary`, `divider`, `learning_objectives`, `challenge`, `reflection`, `code`

**Always required somewhere in the chapter:** `heading`, `paragraph`, `learning_objectives`, `story`, `exercise`, `quiz`, `summary`

## Writing rules given to the AI

> Write in warm, confident, plain business English. Short sentences. Prefer a concrete story or example over abstract theory. Avoid buzzword stacking and motivational filler. Never invent statistics, quotes or company outcomes — use only what the research supports, and say "often" rather than fabricating a number. Code blocks are rarely appropriate; use tables and checklists instead.

## Research rules

> Prioritise reputable business sources: industry reports, established publications, documented company cases and peer-reviewed management research. Capture named examples, dated statistics with their source, and frameworks with their original author.

## What the reviewer checks for

- Clarity for a non-specialist reader
- Practical relevance — can the reader act on this tomorrow
- No fabricated statistics, quotes or company outcomes
- Story and example quality: specific rather than generic
- Jargon is defined before it is used

## Image style

> Prefer clean conceptual illustrations, framework diagrams or simple quadrant/matrix visuals on a light background. Flat modern vector style, minimal text, no stock-photo clichés, no photorealistic faces.

## Visual theme

| | |
|---|---|
| Font | Inter, Segoe UI, Helvetica, Arial, sans-serif |
| Monospace font | JetBrains Mono, Consolas, Menlo, monospace |
| Text colour | `#1c1917` |
| Muted text | `#57534e` |
| Accent colour | `#0f766e` (teal) |
| Page background | `#ffffff` |
| Surface colour | `#fafaf9` |
| Border colour | `#e7e5e4` |
| Base font size | 15.5px, line height 1.7 |
| Diagram palette | corporate |

Each block type (callout, exercise, challenge, warning, tip, story, summary, …) has its own background/border/accent colour tuned to this palette — see `non_technical_v1.json`'s `block_styles` for the exact values.
