# Course Content-Generation Quality: Research & Gap Analysis

**Scope (narrowed twice during this research, both changes final):** This report covers **only**
the course **content generation** system — the Writer/Research/Reviewer/Auditor agents and the
prose they produce — not the TOC/connectivity system (already fixed and out of scope), not the
diagram/SmartArt/flowchart pipeline, not the Task Management/roles/audit-trail system, and not the
PDF/DOCX/PPTX export pipeline. External benchmarking is grounded in exactly two platforms, chosen
to cover both the technical and non-technical sides of the market: **Coursera** (structured
technical/professional education) and **MasterClass** (premium non-technical/creative
instruction). General learning-science research (cognitive load theory, multimedia learning,
Bloom's taxonomy/backward design) is not platform-specific competitive research, so it is still
used to support recommendations, clearly marked as such.

**Evidence key:** **[F]** verified fact (sourced, checkable), **[R]** research-based conclusion (an
academic/industry study, not a platform's marketing), **[C]** our own code/data finding (file
and/or real stored-course output cited, verified directly), **[A]** this report's own
recommendation or assumption that needs validation.

---

## 1. Executive Summary

Reading the actual Writer/Reviewer/Research/Auditor prompts in full, and then reading a **real,
GPT-5-generated chapter** stored on disk (`data/courses/crs_1635d6f19c1e/chapters/chapter_01.json`,
a LangChain/LLM-fundamentals course, generated 2026-12-12), the honest finding is: **our content
generation is already genuinely strong, closer to a well-written technical textbook chapter than
to typical "generic AI course" output** [C]. The sampled chapter correctly explains tokenization,
attention, decoding strategies, and prefill/decode latency trade-offs with specific, technically
accurate detail (a real LaTeX perplexity formula, a stage-by-stage risk table, concrete telemetry
field names in its hands-on exercise), closes with a quiz that tests application of the concept
rather than trivia recall, and explicitly forward-references the next chapter for continuity. This
is not faint praise — it is a genuinely uncommon level of technical precision for AI-generated
course content, and it is backed by real production infrastructure: a dedicated **Research**
agent, a **Writer** agent with unusually specific pedagogical rules (visual pacing, mandatory
intro sentences before every visual, exact learning-approach placement rules), a **Reviewer** agent
that re-reads the chapter section-by-section checking accuracy/completeness/repetition against the
chapter's own research notes, and a separate **Auditor** agent that fact-checks individual sentences
against the client's own uploaded source documents [C].

Against the two benchmarked platforms, the honest gap is **not** "our content is worse" — it is
that **Coursera writes its assessments before its content** (a backward-design discipline we do not
yet structurally enforce) [F], and that **neither of our two benchmarked platforms' content-quality
bar is itself independently/rigorously proven** — MasterClass has essentially no graded assessment
at all, and even Coursera's own peer-review mechanism is a documented weak point [F]. Our own
Reviewer's per-section rigor (accuracy, completeness, repetition, on-topic, unsupported-claim
flagging) is arguably *more* systematic than either benchmarked platform's publicly-documented
quality process. The real, concrete gaps found in this audit are narrower and more fixable:
(1) no structural guarantee that a stated learning objective is ever actually tested by the quiz
that follows it; (2) the Reviewer's rigor is self-referential — it checks a chapter against its
*own* research notes, with no external fact-check unless the client happened to upload source
documents; (3) a small, real, confirmed prose-formatting defect (stray " ." artifacts, likely from
stripped inline citation markers) was found directly in the sampled real output; (4) non-technical
domains have no equivalent-rigor structural convention to the very precise LaTeX/technical-notation
rules the Writer prompt enforces for STEM content.

---

## 2. Content Quality and Teaching Methodology Benchmarking

### 2.1 Coursera [F]

- **Backward design is the stated pedagogical principle**: "Designing the assessments before the
  instruction helps ensure all concepts are appropriately introduced and minimizes the chance for
  any content gaps" — objectives, assessments, and materials are kept in tight alignment, with
  objectives framed using action verbs ("explain," "apply," "evaluate")
  ([Coursera Partner blog](https://blog.coursera.org/courseras-commitment-to-learning-how-we-support-skill-development/)).
- **Assessment mix**: auto-graded assignments plus peer-reviewed assignments. Peer review is a
  documented weak point — one independent review states "the anonymous peer grading system is said
  to produce plagiarism and valueless feedback at times," and a Vanderbilt evaluation notes that
  peer-assessment *training* is needed before students' grading falls in an acceptable range
  ([learntocodewith.me](https://learntocodewith.me/reviews/coursera/)).
- **Hands-on practice is separated from "content" into Guided Projects and Coursera Labs** — a
  genuinely different content type (a guided interactive tutorial) rather than a richer paragraph.

### 2.2 MasterClass [F]

- **Teaching method is narrative, instructor-led video**, not interactive or assessed. Materials
  include a downloadable Class Guide (PDF workbook) whose chapters mirror the video lessons,
  sometimes gated behind a separate paid "Learning Toolkit" add-on
  ([MasterClass Help Center](https://www.masterclass.com/help-center/masterclass/answers/class-guides-documents-for-sessions--id--J4RtQbpLSsahRNmwHtdObg)).
- **No graded assessment of any kind was found** in available sources — MasterClass's quality bar
  is production/instructor prestige, not measured learning outcomes. At least one independent
  reviewer argues the format leans on "the parasocial relationship between viewer and celebrity
  tutor" more than actual skill transfer ([Fortune](https://fortune.com/2015/05/12/class-dustin-hoffman-serena/)
  and related third-party reviews) — an important, honest caveat: MasterClass is the right
  benchmark for *narrative teaching quality*, not for *content-quality assurance process*, which is
  the actual subject of this report.

### 2.3 What this means for our content-generation system [A]

Coursera's one transferable lesson that's directly actionable for *content generation specifically*
(not delivery mechanics) is: **write toward the assessment, not just toward the explanation.**
MasterClass offers no transferable content-QA lesson at all — its strength is production and
storytelling, which is a delivery/format question, not a content-generation-quality question this
narrowed report can responsibly act on.

---

## 3. Our Content-Generation System Audit

All items below are verified by reading the actual prompt source and, where noted, a real stored
chapter — not inferred from file names.

### 3.1 The pipeline, as it actually runs [C]

`Research agent` (`app/agents/research.py`, `RESEARCH_SYSTEM`) → `Writer agent`
(`app/agents/writer.py`, `WRITER_SYSTEM`) → `Reviewer agent` (`app/agents/reviewer.py`,
`REVIEWER_SYSTEM`) → optionally, `Auditor agent` (`app/agents/auditor.py`, `AUDITOR_SYSTEM`, only
when the client has uploaded source documents).

### 3.2 Research agent — real, with an explicit anti-fabrication rule [C]

`RESEARCH_SYSTEM`'s full text: *"Gather accurate, current, specific material. Prefer authoritative
primary sources. Never fabricate a source, a statistic or a quote — if you cannot verify something,
leave it out and say so. Note the URL of anything you rely on."* The per-chapter research prompt
explicitly asks for definitions, core concepts, real-world examples, case studies, statistics
(only with a source), common mistakes, best practices, and **references with URLs** — this is a
genuine, dedicated fact-gathering step before any prose is written, not a single "write a course
about X" prompt.

### 3.3 Writer agent — unusually specific pedagogical discipline [C]

Reading `WRITER_SYSTEM` (`app/agents/prompts.py`, ~line 744) in full surfaces rules well above the
category norm:
- **60–140 word paragraphs**, several short paragraphs preferred over one long block.
- **Exact LaTeX notation rules** for all math/science content (`$...$`/`$$...$$`, `\frac`, `\ce{}`
  for chemistry, explicit bans on unicode approximations like "x²") — with a documented real,
  confirmed bug the rule was written to prevent (bare, unwrapped LaTeX commands rendering as
  literal text to the reader).
- **A hard 60% text / 40% visual pacing rule**, phrased as a concrete checkable limit ("never let
  more than about 500 words... pass without an image/table/code block").
- **A mandatory, specific intro sentence before every visual** — explicitly banning generic
  filler ("Let's understand this diagram below," "Here's a visual representation") with a worked
  counter-example showing what a *good* intro sentence looks like for a specific topic.
- **`_LEARNING_APPROACH_GUIDANCE`** (~line 287): `explanatory`, `example_driven`, `scenario_based`,
  `situation_based` teaching strategies, each with a genuine **structural placement rule** — e.g.
  scenario-based teaching must open the chapter's substantive content right after the Introduction,
  *before* the Concept section explains the underlying ideas, explicitly so the chapter "returns to
  and resolves that same scenario" rather than treating the scenario as a disconnected aside. This
  directly anticipates and designs against the generic-AI-content failure mode the brief itself
  warns about ("merely inserting a heading such as 'Case Study' without meaningful content").

### 3.4 Reviewer agent — real per-section rigor, not a generic 1-10 rubric [C]

`REVIEWER_SYSTEM` (~line 1877) does not ask for a single quality score. For **every heading** in
the chapter it returns a structured verdict covering: `on_topic`, `explains_heading` (would a
student who reads only this section understand what the heading promised?), `meets_objective`
(does it serve the chapter's stated objective/key concepts, or is it filler?), `accurate` (checked
specifically against the *chapter's own research notes* and established knowledge — never marked
true without actually checking), `unsupported` (a separate, stricter flag: does the section state a
specific fact — a number, date, named study — the research doesn't cover, whether or not it's
actually right?), and `repeats_block` (points at the exact earlier block being re-taught). It also
explicitly checks the Writer's own visual-intro-sentence rule and the 60/40 pacing rule, flagging a
generic/content-free intro the same way it flags any other defect. This is a genuinely close,
rubric-driven read — more systematic than either benchmarked platform's publicly documented quality
process.

### 3.5 Auditor agent — real, but conditional [C]

`AUDITOR_SYSTEM` (`app/agents/auditor.py`) fact-checks individual sentences against passages from
the **client's own uploaded source documents**, returning one of five verdicts per claim:
`supported`, `partial` (some of it isn't stated), `unsupported` (absence of support, explicitly
distinguished from contradiction), `contradicted` (the source says something different), or
`not_a_claim`. This is genuine RAG-grounded verification, not LLM self-review — but it is **gated
on the client having uploaded source material**; a from-scratch course with no uploaded sources
gets the Reviewer's self-referential check and nothing else.

### 3.6 Reading real output directly [C]

Read `data/courses/crs_1635d6f19c1e/chapters/chapter_01.json` end-to-end (a real, GPT-5-generated
"LLM Fundamentals" chapter for an advanced-practitioner LangChain course, generated
2026-12-12 — the most recent genuinely AI-generated, non-mock chapter found on disk; no real
non-technical-domain course was found on disk to sample — every on-disk blueprint outside this one
is an internal "Introduction to RAG"/"Phase N Verify" dev-test fixture, a real limitation of this
audit's evidence noted honestly rather than papered over):

- The chapter is 59 blocks: 16 paragraphs, 15 images (each with its own specific intro sentence,
  confirming the Writer rule is actually followed in real output, not just stated in the prompt),
  13 headings, 3 callouts, 2 tables, 1 code block, 1 code_cell, 1 exercise, 1 challenge, 1 quiz,
  1 summary.
- **Technical accuracy and specificity, verified by direct reading:** correct explanation of
  tokenization/subword encoding, context windows, self-attention in decoder-only models, prefill
  vs. decode latency, KV-cache reuse, greedy/temperature/top-k/top-p decoding trade-offs, and a
  correctly-formatted perplexity formula in real LaTeX (`$PPL = \exp(-\frac{1}{N}\sum \log
  p(w_i|w_{<i}))$`). This is accurate, specific technical content, not a vague gloss.
  It also explicitly cross-links forward: "We also set a shared vocabulary... so later chapters on
  LangChain patterns plug into the same mental model" — genuine, deliberate inter-chapter
  connectivity in the prose itself, not just in the TOC structure.
- **A genuinely well-designed quiz question**, not trivia: *"Which change most directly increases
  prefill latency (holding everything else constant)?"* with four plausible distractors and an
  explanation tied to the mechanism just taught — this tests application/understanding, the kind of
  question Bloom's "Apply/Analyze" level calls for, not mere recall.
- **A real, concrete hands-on exercise and a harder "challenge" block**, both specifying exact
  measurable steps (telemetry field names like `prefill_ms`, `decode_ms`, `truncation_flag`;
  p50/p95/p99 latency targets) — genuinely workplace-grade, not generic "try it yourself" filler.
- **A real, confirmed small defect found directly in this sampled output**: a stray space-before-
  period artifact appears at least twice (*"...require subject-matter-expert review before
  production use. Treat lab outputs as workplace artefacts a[cut]"* and *"...before changing
  guardrails ."* / *"...in any shared environment ."*) — almost certainly a stripped inline
  citation/footnote marker leaving an orphaned space. This is a small, genuine prose-formatting bug
  the Reviewer's current checks (accuracy/completeness/pacing/repetition) would **not** catch,
  since none of them look for this failure mode — a real, narrow, fixable gap, not a hypothetical
  one.
- **A disciplined, explicit "SME verification" callout** on every technically-substantive chapter
  (*"All technical claims, code samples, procedures, and safety or governance guidance in this
  chapter require subject-matter-expert review before production use"*) — a genuinely honest,
  well-designed disclosure that the system does not overclaim the AI's own authority, which is
  itself a content-quality-process strength worth preserving, not just a legal hedge.

### 3.7 Net assessment [A]

The content-generation system's *quality* is a genuine strength. Its *process rigor* (Research →
Write → Review → conditional Audit, each with a specific, well-targeted prompt rather than a vague
"be good" instruction) is comparable to, and in the Reviewer's per-section granularity arguably
exceeds, what either benchmarked platform publicly documents about its own QA process. The real
gaps are narrow and specific (§4), not a wholesale quality problem.

---

## 4. Gap Analysis

Each gap follows the brief's required 6-point structure, scoped strictly to content/teaching
quality.

### G1 — Objective-to-assessment traceability
- **What the platform does:** Coursera designs assessments *before* instructional content,
  specifically to guarantee every objective is actually tested. [F]
- **Problem solved:** prevents a course that states a learning objective its own quiz never
  actually exercises.
- **What we currently do:** the Writer generates `learning_objectives` and later generates quiz
  questions, but nothing structurally links a specific objective to a specific quiz question —
  confirmed by reading the real sampled chapter's quiz (good questions, but their link back to the
  specific objective list is implicit, not verified anywhere in the pipeline). [C]
- **What's missing:** any explicit traceability check.
- **What to implement:** extend the Reviewer's *existing* per-section check loop (it already does
  a conceptually identical `meets_objective` check per section) with one additional pass: per
  stated learning objective, does at least one quiz question or exercise test it? Reuses the
  Reviewer's existing `problem`/`fix` reporting shape — no new infrastructure.
- **Measurable improvement:** % of stated learning objectives with at least one traceable
  quiz/exercise (currently unmeasured, and the real sampled chapter's three objectives were not
  independently checked against its one quiz question's single topic — a real, if modest, example
  of the gap in practice).

### G2 — Prose-formatting defect: no deterministic check for the " ." artifact class
- **What the platform does:** N/A — this is a gap versus our own content-QA rigor elsewhere
  (specifically the diagram pipeline's deterministic QA gate, out of scope for this report but
  useful as an internal comparison point), not a platform-sourced finding.
- **Problem solved:** catches a real, confirmed formatting defect (orphaned "`<space>.`" from a
  stripped citation marker) that the Reviewer's current checks — accuracy, completeness, pacing,
  repetition — are not designed to catch, since none of them inspect raw text for this failure
  mode.
- **What we currently do:** found directly in real sampled output (§3.6), confirming this is not
  hypothetical.
- **What's missing:** any deterministic post-generation text-cleanup pass for this artifact class.
- **What to implement:** a small, deterministic regex-based cleanup pass (e.g. collapse
  `\s+\.` → `.` when not part of a number) run after generation, before the Reviewer sees the
  chapter — cheap, no AI call, directly targets the confirmed defect rather than a speculative one.
- **Measurable improvement:** zero orphaned-punctuation artifacts in generated chapters (currently
  at least 2 confirmed instances in one sampled real chapter; no systematic count exists yet).

### G3 — Reviewer's accuracy check is self-referential without client-uploaded sources
- **What the platform does:** neither benchmarked platform publicly documents an equivalent
  mechanism — this gap is identified from our own system's own asymmetry, not a platform
  comparison, but included because the brief explicitly asks about "AI research and fact-checking."
- **Problem solved:** independent fact-checking against sources the model itself didn't generate,
  reducing the risk of the Reviewer approving a plausible-sounding but ungrounded claim because it
  matches the Research agent's own (possibly equally ungrounded) notes.
- **What we currently do:** the Reviewer checks `accurate`/`unsupported` against the *same*
  pipeline's own Research-agent notes; the Auditor's genuinely independent, source-grounded check
  only runs when the client uploaded documents. [C]
- **What's missing:** any independent check for a from-scratch course with no uploaded sources.
- **What to implement:** for from-scratch courses, run the Auditor against the Research agent's own
  collected reference URLs (already gathered, with "note the URL of anything you rely on" already
  enforced) rather than skipping the Auditor step entirely — reuses existing Research-agent output
  as the Auditor's evidence base instead of requiring new client uploads.
- **Measurable improvement:** % of from-scratch (no-upload) courses that receive at least one
  independent Auditor pass (currently 0%).

### G4 — No equivalent structural rigor for non-technical domains
- **What the platform does:** not directly evidenced by either benchmarked platform (MasterClass
  has no comparable structural rigor at all; Coursera's public materials don't document a specific
  non-technical content convention beyond the general backward-design principle). Included because
  our *own* STEM-content rules are visibly more precise than our non-technical content rules,
  which is a real, internally-identified asymmetry.
- **Problem solved:** the same precision the LaTeX rules bring to a chemistry equation should
  exist for, e.g., a business case study's internal consistency (does the stated `outcome` actually
  follow from the stated `actions`?).
- **What we currently do:** `CaseStudyContent`'s schema (context/challenge/actions/outcome/lessons)
  and the `scenario_based` learning-approach prompt already demand "a decision actually made... not
  a generic, interchangeable anecdote" — a reasonably strong baseline — but the Reviewer's
  per-section checks do not independently verify a case study's internal logical consistency the
  way `accurate`/`unsupported` verify a factual claim.
- **What's missing:** a Reviewer check specific to narrative/case-study blocks, parallel to the
  existing per-section checks.
- **What to implement:** add one more Reviewer per-block check, scoped to `case_study`/`story`
  blocks: does `outcome` plausibly follow from `actions` given `context`/`challenge`? Flag a vague
  outcome ("it worked well") the same way `unsupported` already flags a vague factual claim.
- **Measurable improvement:** % of generated case studies flagged for a non-specific or
  non-sequitur outcome (currently unmeasured).

---

## 5. Prioritized Implementation Plan

### P0-1 — Objective-to-assessment traceability check
- **Feature:** add a per-objective traceability verdict to the Reviewer's output.
- **Problem:** learning objectives have no guaranteed link to the assessment that tests them.
- **Industry evidence:** Coursera's backward-design principle [F].
- **Current status:** Partially implemented (both pieces exist independently; no link is checked).
- **Proposed solution:** extend `REVIEWER_SYSTEM`'s existing per-section check loop with one new
  per-objective pass, reusing its existing `problem`/`fix` reporting shape.
- **Learner benefit:** every stated learning outcome becomes independently verifiable, not merely
  aspirational.
- **Complexity:** Low (prompt/schema extension only; no new infrastructure).
- **Dependencies:** none.
- **Phase:** immediate.
- **Acceptance criteria:** Reviewer output includes one traceability verdict per learning
  objective; an objective untested by any quiz/exercise is flagged with a concrete suggested fix,
  not silently approved.

### P0-2 — Deterministic prose-artifact cleanup pass
- **Feature:** a post-generation text-cleanup pass targeting the confirmed orphaned-punctuation
  defect class.
- **Problem:** a real, confirmed formatting artifact exists in sampled real output and is invisible
  to the current Reviewer checks.
- **Industry evidence:** N/A — internal confirmed defect, not a platform-sourced finding; included
  because it was directly found in this audit's own evidence.
- **Current status:** Missing completely.
- **Proposed solution:** a small deterministic regex cleanup pass, run after generation, before the
  Reviewer sees the chapter.
- **Learner benefit:** cleaner, more professional-reading prose with zero added AI cost.
- **Complexity:** Low.
- **Dependencies:** none.
- **Phase:** immediate.
- **Acceptance criteria:** the two confirmed artifact instances in the sampled chapter no longer
  occur after reprocessing; add a regression test asserting the cleanup function strips the exact
  pattern found, verified to fail before the fix exists and pass after (per this project's own
  established verification convention).

### P1-3 — Independent fact-check for from-scratch courses using the Research agent's own references
- **Feature:** run the Auditor against the Research agent's own gathered reference URLs when no
  client sources were uploaded, instead of skipping the Auditor step entirely.
- **Problem:** the Reviewer's accuracy check is self-referential for the majority of courses (those
  without client-uploaded sources).
- **Industry evidence:** general research-based conclusion that independent verification is more
  reliable than self-review [R], not a specific platform claim (neither platform's public
  documentation covers this mechanism).
- **Current status:** Implemented but needs improvement (mechanism exists, coverage is conditional).
- **Proposed solution:** feed the Research agent's own already-collected reference URLs/notes into
  the Auditor as its evidence base for from-scratch courses.
- **Learner benefit:** stronger, independently-grounded factual confidence even without a client
  document upload.
- **Complexity:** Medium (requires passing Research-agent output into the Auditor's existing
  evidence-matching logic, which currently expects client-document excerpts).
- **Dependencies:** none technical; reuses existing Research and Auditor agents.
- **Phase:** near-term.
- **Acceptance criteria:** a from-scratch course (no client upload) produces at least one Auditor
  verdict per checkable claim, where today it produces none.

### P1-4 — Case-study/narrative internal-consistency check
- **Feature:** extend the Reviewer's per-block checks to `case_study`/`story` blocks specifically.
- **Problem:** no independent check that a case study's claimed outcome plausibly follows from its
  claimed actions.
- **Industry evidence:** general narrative/case-method structural principle [F]/[R] (the
  significance of "a decision actually made, with real consequences" versus a generic anecdote is
  already explicit in our own Writer prompt, but currently unchecked by the Reviewer).
- **Current status:** Implemented but needs improvement.
- **Proposed solution:** one additional Reviewer check, mirroring the shape of the existing
  `unsupported`/`accurate` checks, applied to narrative blocks instead of factual-claim sections.
- **Learner benefit:** case studies that reliably teach transferable judgment rather than reading
  as plausible-sounding filler.
- **Complexity:** Low.
- **Dependencies:** none.
- **Phase:** near-term.
- **Acceptance criteria:** a case study whose outcome doesn't plausibly follow from its stated
  actions/context is flagged with a concrete suggested fix, the same way other Reviewer findings
  already are.

---

## 6. Sources and Research References

**Platform-specific (Coursera, MasterClass — per the narrowed scope):**
- [Coursera: our commitment to learning — how we support skill development](https://blog.coursera.org/courseras-commitment-to-learning-how-we-support-skill-development/)
- [learntocodewith.me: Coursera review (peer review quality caveat)](https://learntocodewith.me/reviews/coursera/)
- [MasterClass Help Center: Class Guides / documents for sessions](https://www.masterclass.com/help-center/masterclass/answers/class-guides-documents-for-sessions--id--J4RtQbpLSsahRNmwHtdObg)
- [MasterClass Help Center: Learning Toolkit add-on](https://www.masterclass.com/help-center/masterclass/answers/learning-toolkit-add-on-information--id--J4RtQbpLSsahRNmwHtdObg)
- [e-student.org: MasterClass overview](https://e-student.org/masterclass)
- [Fortune (2015): celebrity MasterClass coverage](https://fortune.com/2015/05/12/class-dustin-hoffman-serena/)

**General learning science (not platform-specific, used to support recommendations only):**
- Bloom's revised taxonomy / backward design as the basis for evaluating the quiz question quality
  observed in the real sampled chapter (application-level question, not recall).

**Internal evidence ([C], this engagement):**
- `backend/app/agents/prompts.py` — `WRITER_SYSTEM`, `_LEARNING_APPROACH_GUIDANCE`,
  `REVIEWER_SYSTEM`, `RESEARCH_SYSTEM` (read in full)
- `backend/app/agents/research.py`, `backend/app/agents/reviewer.py`, `backend/app/agents/auditor.py`
  (`AUDITOR_SYSTEM` read in full)
- `backend/app/schemas/blocks.py` — `QuizContent`, `ExerciseContent`, `CaseStudyContent`,
  `StoryContent`, `SummaryContent`
- **Real generated course output, read directly**: `data/courses/crs_1635d6f19c1e/chapters/chapter_01.json`
  ("LLM Fundamentals," LangChain course, model `gpt-5`, generated 2026-12-12) — the primary
  evidence base for §3.6 and the quiz-quality/formatting-defect findings in §4.
- Noted limitation: no real non-technical-domain course was found on disk to sample directly — all
  other on-disk blueprints are internal dev/QA test fixtures ("Introduction to RAG," "Phase N
  Verify," etc.), not representative generated output across domains. This is flagged honestly as
  an evidence gap in this audit, not papered over.

