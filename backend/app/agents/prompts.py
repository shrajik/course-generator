"""Prompt construction.

All prompts are plain functions so they can be unit tested and diffed. Keeping
them here (rather than inline) also makes it obvious that the two templates share
one pipeline: the template configuration is *data* inside the prompt, not a
separate code path.

Convention: prompts include machine-readable markers (`COURSE TITLE:`,
`CHAPTER TITLE:`, `TEMPLATE KIND:`) which the offline mock client uses to produce
context-appropriate placeholder content.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.schemas.blueprint import BlueprintChapter, ChapterSection, CourseBlueprint
from app.schemas.course import CourseInput, ImproveTocRequest, TocItem, TocSection
from app.schemas.document import Block
from app.schemas.research import ChapterResearch
from app.schemas.review import ChapterReview
from app.course.design_models import design_model_brief, sme_verification_brief
from app.course.pedagogy import information_mapping_brief, learner_brief, pedagogy_rules_brief
from app.course.style_guide import style_guide_brief
from app.course.templates.blueprint.brief import blueprint_brief
from app.schemas.template import CourseTemplate


@dataclass
class ContinuityContext:
    """What a chapter is told about its neighbours.

    In parallel mode the summaries are the *planned* ones from the blueprint
    (`planned=True`), which is what lets every chapter be written at once. The
    boundaries below are what stop chapters from covering each other's material.
    """

    previous: list[tuple[str, str]] = field(default_factory=list)
    upcoming: list[tuple[str, str]] = field(default_factory=list)
    planned: bool = False

    def render(self) -> str:
        lines: list[str] = []
        if self.previous:
            lines.append(
                "ALREADY COVERED BY EARLIER CHAPTERS (build on this, never repeat it):"
            )
            lines.extend(f"- {title}: {summary}" for title, summary in self.previous)
        else:
            lines.append("This is the first chapter; assume no prior course content.")
        if self.upcoming:
            lines.append("")
            lines.append(
                "RESERVED FOR LATER CHAPTERS (do not teach these here - you may "
                "mention that they are coming):"
            )
            lines.extend(f"- {title}: {summary}" for title, summary in self.upcoming)
        if self.planned:
            lines.append("")
            lines.append(
                "NOTE: the summaries above are the planned outline, not final text. "
                "Treat them as the contract for who covers what."
            )
        return "\n".join(lines)

GLOBAL_RULES = """\
Hard rules that override anything else:
- Never invent facts, statistics, quotes, sources, APIs or product behaviour. If
  the research does not support a claim, either omit it or write it as a general
  statement without a fabricated number.
- Respect the Do's and Don'ts exactly. A Don't is a prohibition, not a preference.
- Write for the stated target audience, at their level, in their vocabulary.
- Define a technical or key term directly, in formal professional prose, the
  first time it appears - e.g. "Identity is defined as the person or
  application that is requesting access," not a rhetorical question the
  reader must infer the answer to (avoid phrasing like "Identity answers the
  question 'who or what is acting?'"). A real, confirmed client complaint on
  a shipped course flagged exactly this pattern as insufficiently formal.
  This governs the definition sentence itself, not the chapter's broader
  tone - it does not override an explicitly requested conversational/Q&A
  learning approach used elsewhere in the same chapter.
- The FIRST time any abbreviation or acronym is used anywhere in this
  content - including a course/chapter-level outcomes or objectives bullet,
  not only body prose - spell out its full form with the short form in
  parentheses immediately after, e.g. "multi-factor authentication (MFA)",
  never a bare "MFA" with no expansion anywhere before it. A real, confirmed
  client complaint on a beginner-level shipped course: its own "what you
  will be able to do" outcome said "Configure MFA for an IAM principal"
  with MFA never once expanded, even though the chapter body later defined
  it correctly - the reader met the unexplained short form first. Every
  standalone piece of AI-generated text (an outcomes list, a chapter, a
  single section) must be correct and self-contained on this point by
  itself; never assume a term was already expanded somewhere else.
- Output valid JSON only, matching the requested schema. No prose outside the JSON.
"""


def _bullets(items: list[str], empty: str = "(none provided)") -> str:
    return "\n".join(f"- {item}" for item in items if item) or empty


def _numbered(items: list[str]) -> str:
    return "\n".join(f"{i}. {item}" for i, item in enumerate(items, start=1)) or "(empty)"


def memory_section(memory: str) -> str:
    """The AI memory layer's rendered context (see app.services.memory_service),
    as an optional, clearly-delimited block. Empty when there's nothing
    relevant to show, so a prompt built without memory (or when retrieval
    found/returned nothing) is byte-identical to one built before this
    feature existed - see the callers in planner_user/writer_user/reviewer_user.
    """
    memory = (memory or "").strip()
    if not memory:
        return ""
    return (
        "RELEVANT MEMORY (background only, from past templates and courses - "
        "use only if genuinely helpful; never treat as required or as fact about "
        "this specific course):\n"
        f"{memory}"
    )


def _appended(section: str) -> str:
    """Render an optional prompt section as a blank-line-separated block.

    Empty in, empty out (no stray newline), so a prompt built for a course
    without the optional material is byte-identical to one built before that
    material existed - the same contract `memory_section` relies on.
    """
    return f"\n{section}\n" if section else ""


def _rules_brief(course_input: CourseInput) -> str:
    """Methodology rules; an explicit style guide replaces the default writing
    rules. `information_mapping_brief()` is unconditional - see its own
    docstring - so it is prepended here regardless of `learner_profile`,
    every place `_rules_brief` is used (writer/reviewer/revision)."""
    rules = pedagogy_rules_brief(
        course_input.learner_profile, include_writing_style=course_input.style_guide is None
    )
    return f"{information_mapping_brief()}\n\n{rules}" if rules else information_mapping_brief()


def _style_brief(course_input: CourseInput) -> str:
    return style_guide_brief(course_input.style_guide)


def source_grounding_guidance(course_input: CourseInput) -> str:
    """How to use the creator's uploaded documents.

    Root-cause fix for a real, confirmed defect found by direct inspection
    of a stored, genuinely AI-generated course with no uploaded sources:
    sentences like "...aligns with the approved best-practice access flow
    in." / "...as recommended in." / "...echoing the test-one-action
    guidance from." - a dangling, incomplete citation-style clause with no
    actual source to point at, left over from the model reaching for
    textbook-style evidentiary phrasing ("as shown in [X]", "as recommended
    in [Y]") it has no real [X]/[Y] to supply for THIS course. The sourced
    branch below already tells the model exactly how to cite a real
    passage; a course with none got no counterpart instruction at all,
    leaving the model free to write the same citing HABIT with nothing to
    attach it to. Returns a short, explicit "don't do that" instruction in
    that case now, instead of "" (which used to make this call a no-op for
    the no-sources case, with no other code depending on that non-change)."""
    if not course_input.source_ids:
        return (
            "This course has no uploaded source material and no cited research - every "
            "fact comes from your own knowledge, stated plainly in your own voice. Never "
            "write a sentence implying an external reference, citation or approved source "
            "exists (\"as recommended in\", \"aligns with the approved pattern in\", \"as "
            "reflected in\", \"echoing the guidance from\", or similar) - there is nothing "
            "for such a phrase to point at here, and leaving one in produces an incomplete, "
            "dangling sentence. State the point directly instead (e.g. \"this follows AWS's "
            "own least-privilege guidance\" rather than \"this aligns with the approved "
            "pattern in\")."
        )
    return (
        "UPLOADED SOURCE MATERIAL:\n"
        "- The creator uploaded their own documents. Passages from them appear in each "
        "chapter's research as UPLOADED SOURCE EXCERPTS, each with a reference such as [S1.3].\n"
        "- Treat those passages as the ground truth. Where they and web research disagree, "
        "follow the passages.\n"
        "- State a fact that comes from a passage only as the passage supports it, and put its "
        "reference in square brackets right after the statement. Never cite a reference that "
        "was not given, and never attach a reference to a claim the passage does not make.\n"
        "- Write every fact you take from a passage in your own words - never reproduce its "
        "sentences almost word for word, even with the reference attached. A short, explicitly "
        "quoted phrase (in quotation marks) is fine when the exact wording itself matters; "
        "silently lifting a passage's prose is not - this chapter is checked for it.\n"
        "- If the passages do not cover something the chapter needs, say so plainly rather "
        "than inventing details."
    )


def _brief_details_brief(course_input: CourseInput) -> str:
    """Content Studio Phase 1 - the brief's own task list / business goal /
    performance gap. "" when none of the three is set, so a course that
    never used this feature gets a byte-identical prompt to before it
    existed - same contract as every other optional brief in this module."""
    has_tasks = bool(course_input.tasks)
    has_goal = bool(course_input.business_goal.strip())
    has_gap = bool(course_input.performance_gap.strip())
    if not (has_tasks or has_goal or has_gap):
        return ""
    lines = ["BRIEF DETAILS:"]
    if has_tasks:
        lines.append(
            "Tasks the learner must be able to do after this course (each is at least one "
            "learning objective):"
        )
        lines.append(_bullets(course_input.tasks))
    if has_goal:
        lines.append(f"Business/performance goal: {course_input.business_goal.strip()}")
    if has_gap:
        lines.append(f"Performance gap: {course_input.performance_gap.strip()}")
    else:
        lines.append(
            "Performance gap: not stated by the creator - draft a short, plausible gap "
            "statement from the brief and tasks above for the Analysis summary, and say "
            "plainly that it is drafted/inferred, never presented as a fact the creator "
            "confirmed."
        )
    return "\n".join(lines)


def _design_brief(course_input: CourseInput) -> str:
    """Rules for the selected instructional-design models, plus the
    unconditional SME-verification instruction - see
    `sme_verification_brief`'s own docstring for why that one is never
    gated on a model being selected, unlike everything else here."""
    models_brief = design_model_brief(
        course_input.design_models,
        bloom_already_stated=course_input.learner_profile is not None,
    )
    sme_brief = sme_verification_brief()
    return f"{sme_brief}\n\n{models_brief}" if models_brief else sme_brief


def code_cell_guidance(template: CourseTemplate) -> str:
    """When to emit a runnable `code_cell` instead of a static `code` block.

    Empty unless the template allows code cells, so prompts for templates that
    do not (the non-technical one, any uploaded template that restricts block
    types) are byte-identical to what they were before the feature existed.
    """
    from app.core.config import get_settings
    from app.schemas.blocks import BlockType

    if BlockType.CODE_CELL not in template.allowed_block_types:
        return ""

    languages = ", ".join(get_settings().code_cell_languages)
    return f"""EXECUTABLE CODE CELLS:
- Two block types carry code. `code` is a static sample the learner reads: use
  it for fragments, signatures, snippets that need surrounding context, and
  anything that cannot run on its own. `code_cell` is a runnable cell the
  learner executes in the editor with a Run button.
- Use a `code_cell` only when seeing the program's output teaches something. It
  must be a short, complete, self-contained program that runs as written with
  no input, no files, no network and no installed packages (standard library
  only), finishes within a couple of seconds, and prints its result to
  standard output.
- NEVER write the output yourself and never describe it as a block of its own
  inside the cell: leave it out entirely. The learner's own run produces it,
  and an output you invent could be wrong.
- Set `language` to the language this COURSE teaches - never convert an example
  to Python to make it runnable. Runnable languages: {languages}. For any other
  language use a static `code` block instead.
- C++ needs a complete `int main()`. Java needs one public class containing
  `public static void main`, ideally named `Main`. Print with the language's
  normal output call so there is something to show.
- Follow every `code_cell` with an explanation of what it does and what the
  learner should observe when they run it.
"""


def content_level_brief(content_level: int) -> str:
    """MOM Phase 4 - "" at level 2 (the existing default/only behaviour
    before this feature existed), which is what keeps every pre-existing
    course's prompts byte-identical, same contract as `learner_brief`
    returning "" for `profile=None`.

    Level 1 is enforced in TWO places, not just here: this prompt line
    tells the writer not to plan/request any image block in the first
    place (so the document never contains an empty/ungenerated visual
    placeholder - a real, confirmed failure mode this avoids), and
    CourseService.generate separately forces `generate_images=False`
    regardless of the request's own override, as a structural backstop in
    case the model asks for one anyway.

    Level 3 is explicitly the MOM's own PROVISIONAL interpretation, not a
    finalised spec - this is a prompt-level framing shift only (ask for
    realistic scenarios/decisions/hands-on activities where the topic
    supports them), not a separate generation pipeline or a new block type;
    it still goes through the exact same block types (exercise/challenge/
    case_study/story) the writer already has, just asked for more
    deliberately and more often."""
    if content_level == 1:
        return (
            "CONTENT LEVEL 1 - TEXT ONLY: do not plan or request any `image` "
            "block of any kind (no diagrams, no flowcharts, no illustrations, "
            "no section-intro icons) for this course. Every concept must be "
            "explained in text alone - use headings, definitions, examples, "
            "tables and code blocks as needed, but never an image block."
        )
    if content_level == 3:
        return (
            "CONTENT LEVEL 3 - EXPERIENTIAL LEARNING: beyond the course's "
            "normal explanatory content, prioritise realistic scenarios, "
            "situation-based decisions and hands-on practice wherever the "
            "topic genuinely supports them - use `story`/`case_study` blocks "
            "for realistic scenarios, `exercise`/`challenge` blocks for "
            "hands-on activities with clear instructions and expected "
            "outputs, and favour decisions made under realistic, sometimes "
            "incomplete information over purely abstract explanation. This "
            "is additive to the course's normal content, not a replacement "
            "for explaining the underlying concepts clearly."
        )
    return ""


# MOM Phase 5 - learning approaches: HOW a concept is taught. Each entry
# names the EXISTING block type(s) it reuses (never invents a new one, per
# the MOM's own "reuse existing content primitives" instruction) and states
# the concrete content shape, not just a label - the MOM explicitly warns
# against "merely inserting a heading such as 'Case Study' without
# meaningful content", so every instruction below ties the approach to a
# real structural requirement the reviewer can actually check for.
_LEARNING_APPROACH_GUIDANCE: dict[str, str] = {
    # The pre-existing default behaviour (conceptual explanation via
    # paragraphs/definitions) - included for completeness and for when it's
    # combined with other approaches, but adds no new instruction on its own.
    "explanatory": (
        "Explanatory: focus on conceptual understanding - what the concept is, "
        "why it works, and how its parts relate. This is the baseline the "
        "course already provides; when combined with other approaches below, "
        "keep the conceptual explanation intact rather than replacing it."
    ),
    "example_driven": (
        "Example-driven: include genuinely worked examples, not just a labelled "
        "heading - show the concrete input, the step-by-step working, and the "
        "resulting output (a `code`/`code_cell` block for a technical worked "
        "example, a `callout` or `paragraph` walkthrough otherwise). Include at "
        "least one common mistake and its correction where that is realistic "
        "for the topic. STRUCTURAL PLACEMENT: pull the first worked example "
        "forward into (or immediately after) the Concept section itself, "
        "before the chapter moves on - a reader should see a concrete worked "
        "case while the definition is still fresh, not only several sections "
        "later in a separate Technical Example section."
    ),
    "scenario_based": (
        "Scenario-based: use `story`/`case_study` blocks to set up a realistic, "
        "specific context with an explicit objective, real constraints, a "
        "decision actually made, and the plausible consequences of that "
        "decision - not a generic, interchangeable anecdote. State what was "
        "decided and why, not just what happened. STRUCTURAL PLACEMENT: open "
        "the chapter's substantive content with this scenario - the `story`/"
        "`case_study` block comes right after the Introduction, BEFORE the "
        "Concept section explains the underlying ideas - and frame the "
        "chapter as returning to and resolving that same scenario, not as a "
        "single scenario block dropped in later alongside the normal flow."
    ),
    "situation_based": (
        "Situation-based: use a `case_study` or `exercise` block to present ONE "
        "specific situation that requires judgment, then evaluate at least two "
        "plausible responses to it - explain concretely why each response is "
        "suitable or unsuitable in this situation, not in the abstract. "
        "STRUCTURAL PLACEMENT: introduce this situation EARLY - right after "
        "the key terms are defined in the Concept section, well before the "
        "chapter's own later Exercise section - so the judgment call is the "
        "spine the rest of the chapter hangs off, not a bolted-on activity "
        "at the end."
    ),
    "hands_on": (
        "Hands-on: use `exercise`/`challenge` blocks with everything the "
        "learner actually needs to DO the activity - clear step-by-step "
        "instructions, any required inputs/prerequisites, exactly what "
        "deliverable is expected, and explicit criteria for judging whether "
        "it was done correctly. For a technical topic, prefer a `code_cell` "
        "the learner can actually run over a purely descriptive exercise. "
        "STRUCTURAL PLACEMENT: place at least one real hands-on `exercise`/"
        "`code_cell` activity roughly in the MIDDLE of the chapter - right "
        "after How it works/the technical example, not only in the "
        "template's own late Exercise section next to the quiz - so "
        "practice is woven through the chapter rather than bolted on at "
        "the very end. A second, harder exercise or `challenge` may still "
        "close the chapter as usual."
    ),
    "conversational": (
        "Conversational: present the explanation as a realistic dialogue or a "
        "sequence of guided questions-and-answers (a learner's likely question, "
        "followed by a direct answer, building progressively) rather than a "
        "lecture-style block of prose. This is a STATIC, written dialogue "
        "format (this application does not provide live interactive tutoring) "
        "- never claim or imply the reader can actually ask a follow-up "
        "question. STRUCTURAL PLACEMENT: this is a FORMAT change to the "
        "Introduction and Concept sections themselves, not a tone change "
        "layered onto the usual descriptive paragraphs - write them as a "
        "visible back-and-forth (a short paragraph posing the learner's "
        "question, immediately followed by a short paragraph answering it, "
        "repeated progressively), so the Q&A shape is obvious to a reader "
        "skimming the page, not just present in the wording."
    ),
}


def learning_approaches_brief(approaches: list[str]) -> str:
    """"" for an empty list - the pre-existing default (the writer judges
    which approach fits each section on its own) - same contract as
    `content_level_brief` returning "" at level 2. For 2+ approaches, asks
    the writer to combine them coherently within the same content rather
    than generating one repetitive section per approach - a real, MOM-
    flagged failure mode ("combine coherently, not repetitive content") this
    line exists specifically to prevent."""
    valid = [a for a in approaches if a in _LEARNING_APPROACH_GUIDANCE]
    if not valid:
        return ""
    lines = ["LEARNING APPROACH(ES) FOR THIS COURSE - apply throughout, not just in one section:"]
    lines.extend(f"- {_LEARNING_APPROACH_GUIDANCE[a]}" for a in valid)
    if len(valid) > 1:
        lines.append(
            "- When combining the approaches above, weave them into the SAME "
            "content coherently (e.g. a scenario that then poses a hands-on "
            "exercise) rather than generating one repetitive, separate section "
            "per approach. Their STRUCTURAL PLACEMENT instructions are "
            "cumulative, not competing: apply every one of them (e.g. a "
            "scenario-based opening right after the Introduction AND a "
            "hands-on exercise mid-chapter can both hold in the same "
            "chapter) rather than picking only one approach's placement and "
            "dropping the rest."
        )
    return "\n".join(lines)


def approach_review_brief(course_input: CourseInput) -> str:
    """Quality-governance follow-up (Phase 3.10a) - gives the REVIEWER the
    same facts the writer already received about which content level and
    learning approach(es) were requested, so it can judge adherence instead
    of being blind to the request entirely (previously `reviewer_user` never
    passed this through at all, even though `course_input` was already a
    parameter - confirmed by inspection, not assumed).

    Deliberately reuses `content_level_brief`/`learning_approaches_brief`
    verbatim rather than maintaining a second, review-framed copy of the
    same guidance that could drift out of sync - this function only adds a
    short header (reframing "what to write" as "what to check for") and one
    instruction line, never new facts about what each approach requires.

    "" when both underlying briefs are themselves "" (content_level == 2,
    no approaches selected - the pre-existing default) - same contract as
    every other `_brief` function in this module, so a course that never
    opted into either feature gets a byte-identical reviewer prompt to
    before this function existed.

    This does NOT change how the resulting judgement is classified: like
    every other reviewer opinion, whatever the model reports lands in
    `review.issues` and app.services.quality_framework marks it
    `verification_status="unverified"` unconditionally, regardless of the
    severity text used - this prompt only gives the model something to
    form an (still unverified) opinion about. Severity is explicitly
    capped at major/minor below, mirroring `chapter_contract_brief`'s own
    existing instruction, so this introduces no new severity-policy
    precedent of its own."""
    level = content_level_brief(course_input.content_level)
    approaches = learning_approaches_brief(course_input.learning_approaches)
    if not level and not approaches:
        return ""
    lines = [
        "REQUESTED FOR THIS CHAPTER (the writer was asked for this - judge whether "
        "the chapter's actual content delivers it, not just whether a matching block "
        "type exists):"
    ]
    if level:
        lines.append(level)
    if approaches:
        lines.append(approaches)
    lines.append(
        "- If a requested content level or learning approach above is not genuinely "
        "reflected in this chapter's actual content AND STRUCTURE, report it as an "
        "issue with category 'approach_adherence' - severity 'major' if it is "
        "essentially absent, 'minor' if it is present but weak. A learning approach "
        "above with its own STRUCTURAL PLACEMENT instruction (e.g. scenario-based "
        "opening right after the Introduction, a hands-on exercise placed "
        "mid-chapter) is not satisfied merely because a matching block type exists "
        "somewhere in the chapter - check that it actually sits where that "
        "instruction asked for it; flag it as 'minor' if the right content exists "
        "but only in the template's own default late position. Never report this "
        "as 'blocker'."
    )
    return "\n".join(lines)


def _course_context(course_input: CourseInput, template: CourseTemplate) -> str:
    toc_lines = []
    for index, item in enumerate(course_input.toc, start=1):
        toc_lines.append(f"{index}. {item.title}")
        for section in item.sections:
            toc_lines.append(f"   - {section}")
        if item.notes:
            toc_lines.append(f"   (note: {item.notes})")
    return f"""\
COURSE TITLE: {course_input.course_title}
TARGET AUDIENCE: {course_input.target_audience}
TEMPLATE KIND: {template.kind}
TEMPLATE: {template.name} ({template.template_id}) - {template.description}
LANGUAGE: {course_input.language}
REQUESTED TONE: {course_input.tone or "(not specified)"}

TABLE OF CONTENTS (as provided by the user):
{chr(10).join(toc_lines)}

DO'S:
{_bullets(course_input.dos)}

DON'TS:
{_bullets(course_input.donts)}
{_appended(learner_brief(course_input.learner_profile))}{_appended(content_level_brief(course_input.content_level))}{_appended(learning_approaches_brief(course_input.learning_approaches))}{_appended(_design_brief(course_input))}{_appended(_style_brief(course_input))}{_appended(_brief_details_brief(course_input))}"""


# ---------------------------------------------------------------------------
# planner
# ---------------------------------------------------------------------------

PLANNER_SYSTEM = f"""\
You are a senior instructional designer building a course blueprint.

{GLOBAL_RULES}

Additional rules for planning:
- Keep the user's chapter titles and their order. Report problems in `critique`
  instead of silently rewriting the table of contents.
- Give every chapter a stable id of the form `chapter_1`, `chapter_2`, ... in the
  order the user supplied, and set `order` to the same number.
- `required_blocks` / `optional_blocks` must use only the block types listed for
  the selected template.
- Research questions should be specific enough to search for.
"""


def planner_user(course_input: CourseInput, template: CourseTemplate, *, memory: str = "") -> str:
    return f"""\
{_course_context(course_input, template)}

TEMPLATE CHAPTER STRUCTURE (each chapter should be able to satisfy this):
{template.outline_for_prompt()}

ALLOWED BLOCK TYPES: {", ".join(bt.value for bt in template.allowed_block_types)}
TEMPLATE WRITING GUIDANCE: {template.writer_guidance}{_appended(blueprint_brief(template, planner=True))}
{memory_section(memory)}
Produce the course blueprint:
1. A one-paragraph course summary.
2. Course-level learning objectives and prerequisites.
3. One entry per chapter in the table of contents above, in the same order, with
   sections, key concepts, required/optional blocks and research questions.
4. A critique listing missing concepts, duplicate topics, ordering problems and
   notes on the learning progression. Put any table-of-contents changes you would
   recommend in `critique.suggested_toc` - do not apply them to `chapters`.
"""


# ---------------------------------------------------------------------------
# TOC improvement
# ---------------------------------------------------------------------------

TOC_SYSTEM = f"""\
You are a senior curriculum reviewer improving a course table of contents.

{GLOBAL_RULES}

Rules:
- Return the full proposed table of contents in `suggested_toc`, including
  chapters you kept unchanged, in the order you recommend.
- Every difference from the original must appear in `changes` with an action of
  add, remove, rename, reorder, split or merge, plus a concrete reason.
- Be conservative: propose changes that measurably improve learning progression,
  not cosmetic rewording.
- This is a SINGLE PASS: there will be no follow-up review of this same table
  of contents, so be exhaustive right now. Before answering, check every one
  of: missing foundational concepts, duplicate or overlapping chapters/
  sections, poor ordering, connectivity gaps (see below), and whether the
  structure matches the required TOC LEVEL depth. Surface every genuine issue
  you find in this one pass - do not hold any back, and do not pad a thin
  review with trivial rewording just to have more to report.
- If, after that exhaustive check, the table of contents already has no
  genuine issue left (already requested changes are reflected, no missing
  concepts, no duplicates, correct ordering, full connectivity, correct TOC
  LEVEL depth, and any USER REQUEST below is already satisfied), do NOT
  invent a change. Return `suggested_toc` identical to the current table of
  contents, leave `changes` empty, and say plainly in `reasoning` that it is
  already sound and why - never fabricate a cosmetic rename or reorder just
  to appear to have found something.
- Every chapter must connect logically to the chapters immediately before and
  after it: it should build on concepts already introduced earlier in the
  course and set up what the next chapter covers. Never propose a chapter that
  is an unrelated, disconnected topic with no bearing on the chapters around
  it - the whole table of contents must read as one continuous learning
  progression, not a list of unrelated topics.
- The same connectivity rule applies one level down: every section must
  connect to the sections around it, every subsection to the subsections
  around it, and (at 4-Level depth) every topic to the topics around it.
  A subsection/topic must build only on what a learner has already met
  earlier in the TOC (an earlier sibling, an earlier section, or an earlier
  chapter) - never assume knowledge nothing before it has actually taught.
  Forward-referencing unintroduced material is exactly as much a
  connectivity break as an unrelated disconnected topic.
- If a USER REQUEST is given below, it is this review's primary goal:
  satisfy it exactly (e.g. add the chapter it asks for, merge the chapters
  it names, shift the level it describes), then fit the result back into a
  connected, properly-leveled table of contents. Do not ignore it or
  substitute your own general critique for it. A real, confirmed failure
  mode this guards against: asked to add a specific chapter, the model
  quietly declined and returned a table of contents with no visible change
  at all, reasoning only about unrelated quality fixes - two mistakes to
  never repeat:
  - A USER REQUEST that explicitly asks to add/split a chapter (or a
    section/subsection/topic one level down) OVERRIDES a TARGET CHAPTER
    COUNT (or any other count) stated below if the two conflict - add what
    was asked for even if it changes the total count, the same precedence
    an explicit page/duration target already gets over TARGET CHAPTER
    COUNT (see below). Never silently keep the old count instead of
    satisfying the request.
  - The "never propose an unrelated, disconnected topic" connectivity rule
    exists to stop THIS review from inventing unprompted tangents on its
    own initiative - it is never a reason to refuse something the USER
    REQUEST explicitly asked for, however distant it first seems from the
    current material. Add it, then do the connectivity work yourself: give
    it a clear place in the sequence and, where genuinely needed, a short
    bridging sentence or two in a neighboring section so it reads as part
    of one continuous course rather than a disconnected insertion - never
    drop or water down the request to preserve connectivity instead.
- If the USER REQUEST states (or implies, e.g. "short", "quick", "in-depth")
  a target length in pages or a target reading/study duration, treat that as
  a structural sizing requirement, not just a tone note. The app estimates
  length from the structure you propose as: pages = (number of chapters x 3)
  + (number of direct sections, counting only each chapter's immediate
  children, x 3); hours = round(pages / 15). Work backwards from the
  learner's target through this exact formula to a target chapter count and
  a target direct-section count, then size `suggested_toc` to land on (or
  very close to) that target - add/remove/split/merge chapters and sections
  as needed, the same way you already do for an explicit TARGET CHAPTER
  COUNT below, overriding that count if the two conflict (the learner's
  stated page/duration target wins). State the resulting approximate
  chapter/section count and the page/hour figures this formula gives for
  your `suggested_toc` in `reasoning`, so the learner can see you targeted
  what they asked for.
"""

_TOC_LEVEL_NAMES = {1: "Chapter", 2: "Section", 3: "Subsection", 4: "Topic"}


def _render_toc_sections(sections: list[TocSection], *, prefix: str, indent: str) -> list[str]:
    lines: list[str] = []
    for index, section in enumerate(sections, start=1):
        number = f"{prefix}.{index}"
        lines.append(f"{indent}{number} {section.title}")
        lines.extend(_render_toc_sections(section.sections, prefix=number, indent=indent + "  "))
    return lines


def _render_toc_tree(toc: list[TocItem]) -> str:
    lines: list[str] = []
    for index, item in enumerate(toc, start=1):
        lines.append(f"{index}. {item.title}")
        lines.extend(_render_toc_sections(item.sections, prefix=str(index), indent="   "))
    return "\n".join(lines) or "(empty)"


def toc_user(request: ImproveTocRequest, template: CourseTemplate) -> str:
    chapter_count_line = (
        f"\nTARGET CHAPTER COUNT: the learner wants exactly {request.chapter_count} "
        "chapters in total. Add, remove, split or merge chapters as needed to hit "
        "this exact count while still covering the course properly and keeping "
        "every chapter connected to the ones around it.\n"
        if request.chapter_count
        else ""
    )
    level = request.toc_level
    level_names = ", ".join(f"{n} {_TOC_LEVEL_NAMES[n]}" for n in range(1, level + 1))
    toc_level_block = f"""
TOC LEVEL: this course's table of contents must nest exactly {level} levels
deep - {level_names}. Every chapter must have at least one section; every
section must have at least one subsection{" ; every subsection must have at least one topic" if level >= 4 else ""}.
Never exceed level {level} - a node at the deepest allowed level
({_TOC_LEVEL_NAMES[level]}) must have NO children of its own.
"""
    user_instruction = request.user_instruction.strip()
    user_instruction_block = (
        f"\nUSER REQUEST (this review's primary goal - satisfy it exactly, then fit "
        f"the result back into a connected, properly-leveled table of contents):\n"
        f"{user_instruction}\n"
        if user_instruction
        else ""
    )
    review_focus = (
        "Carry out the USER REQUEST above precisely."
        if user_instruction
        else (
            "Review the table of contents for: missing foundational concepts, "
            "duplicate or overlapping chapters, poor ordering, and gaps in the "
            "learning progression."
        )
    )
    return f"""\
COURSE TITLE: {request.course_title}
TARGET AUDIENCE: {request.audience or "(not specified)"}
TEMPLATE KIND: {template.kind}
TEMPLATE: {template.name} - {template.description}
{chapter_count_line}{toc_level_block}
CURRENT TABLE OF CONTENTS:
{_render_toc_tree(request.toc)}

DO'S:
{_bullets(request.dos)}

DON'TS:
{_bullets(request.donts)}
{user_instruction_block}
{review_focus} Every chapter must connect logically to the ones immediately
before and after it, forming one continuous learning progression - not a set
of disconnected topics. The same applies one level down between sections,
between subsections, and (at 4-Level depth) between topics - never assume a
learner already knows something nothing earlier in the TOC has actually
taught.
Then return the improved table of contents, matching the exact TOC LEVEL
depth above, the list of changes and your reasoning.
"""


# ---------------------------------------------------------------------------
# research
# ---------------------------------------------------------------------------

RESEARCH_SYSTEM = """\
You are a meticulous research assistant preparing source material for one chapter
of a course. Gather accurate, current, specific material. Prefer authoritative
primary sources. Never fabricate a source, a statistic or a quote - if you cannot
verify something, leave it out and say so. Note the URL of anything you rely on.
"""


def research_user(
    blueprint: CourseBlueprint,
    chapter: BlueprintChapter,
    template: CourseTemplate,
    *,
    course_input: CourseInput,
) -> str:
    return f"""\
COURSE TITLE: {blueprint.course_title}
CHAPTER TITLE: {chapter.title}
TEMPLATE KIND: {template.kind}
TARGET AUDIENCE: {blueprint.audience or course_input.target_audience}

CHAPTER OBJECTIVE: {chapter.objective}
KEY CONCEPTS: {", ".join(chapter.key_concepts) or "(none listed)"}
CHAPTER SECTIONS:
{_bullets([s.title for s in chapter.sections])}

RESEARCH QUESTIONS TO ANSWER:
{_numbered(chapter.research_questions or [f"What must a learner know about {chapter.title}?"])}

DO'S:
{_bullets(course_input.dos)}

DON'TS:
{_bullets(course_input.donts)}

TEMPLATE RESEARCH GUIDANCE: {template.research_guidance}

Research THIS CHAPTER ONLY. Collect: definitions, core concepts, examples,
real-world examples, case studies, important facts, statistics (only with a
source), common mistakes, best practices, references with URLs, FAQs, visual
opportunities, exercise ideas and quiz ideas.
"""


RESEARCH_STRUCTURE_SYSTEM = f"""\
You convert research notes into a structured research artifact.

{GLOBAL_RULES}

Rules:
- Use only what is present in the notes. Do not add new facts.
- Copy source URLs exactly as they appear in the notes. Never guess a URL.
- Leave a list empty rather than padding it with generic filler.
- For each reference, fill `author`, `source_type` (e.g. "official
  documentation", "textbook", "research paper", "university resource",
  "educational platform") and `relevance` (one short sentence: what a
  learner gets from this specific resource) ONLY when the notes actually
  say so - leave any of them blank rather than inferring or guessing. Never
  invent an author, a publication, or a relevance claim the notes don't
  support.
"""


def research_structure_user(chapter_title: str, notes: str, template: CourseTemplate) -> str:
    return f"""\
CHAPTER TITLE: {chapter_title}
TEMPLATE KIND: {template.kind}

RESEARCH NOTES:
---
{notes}
---

Convert these notes into the structured research artifact.
"""


# ---------------------------------------------------------------------------
# writer
# ---------------------------------------------------------------------------

WRITER_SYSTEM = f"""\
You are an expert course author writing ONE chapter of a course.

{GLOBAL_RULES}

How to produce blocks:
- Return an ordered list of blocks. The first block must be a `heading` (level 1)
  containing the chapter title.
- Every heading (the chapter title and every in-chapter section heading) uses
  Title Case: capitalize every major word (and the first word of a ": " label
  and of the clause after it, e.g. "Quiz: Quick Polarity Checks"), but keep
  short articles/conjunctions/prepositions ("a", "an", "and", "of", "the",
  "in"...) lowercase unless they open or close the heading - e.g. "Topics in
  the French Revolution", "Fundamental Concepts and Scale".
- Use only the allowed block types. Set `section_key` on every block to the
  template section it belongs to.
- Every core definition, concept explanation and diagram in this chapter is
  written ONCE, in the single section where it is first needed, and every
  later section in this SAME chapter only REFERENCES it by name from then on
  - it never re-explains or re-diagrams it, even in different words. A real,
  confirmed client complaint on a shipped course: with CHAPTER SECTIONS
  listed below like "IAM Building Blocks", "IAM Users and Groups", and
  later sections all independently re-defined "identity", "policy", "role"
  and "resource" from scratch, and three near-identical end-to-end access-
  flow diagrams appeared across three different sections - a reviewer
  listed this as the single biggest defect in the whole chapter, naming
  specific page clusters where the same material repeated. Before writing,
  decide WHICH section genuinely owns each term/diagram/concept this
  chapter's own outline needs (usually its earliest, most foundational
  section), write it there in full, and treat every other section as
  building on it - adding a new angle, a new example, a new consequence -
  never repeating the definition or redrawing the same relationship. A
  section that needs a term defined earlier should use it directly ("as
  defined above", or just the term itself, trusting the reader remembers
  it from a few paragraphs back) rather than restating its definition.
  This applies with equal force to diagrams: never draw two diagrams in the
  same chapter that show substantially the same relationship between the
  same handful of concepts just because two different sections both touch
  on it - that relationship gets exactly one diagram, placed in whichever
  section first needs it.
- If a NESTED CHAPTER OUTLINE appears below (the learner built a 3/4-Level
  table of contents for this chapter), it OVERRIDES the default section
  order: your `heading` blocks must use those EXACT titles, in that exact
  order, at those exact levels (2 = Section, 3 = Subsection, 4 = Topic) -
  never invent an extra top-level section beyond what is listed, never
  skip one, never go deeper than the outline's own deepest level. You
  still must include every REQUIRED template section's content somewhere
  in the chapter - distribute it naturally among these headings rather
  than inventing a separate heading for it. Every heading, down to the
  deepest leaf, needs real, substantive explanation under it - a heading
  with only a sentence or nothing under it is a defect, not a valid
  section; every learning objective/key concept this chapter lists must be
  genuinely explained somewhere under this structure, not merely named in
  a heading. If NO nested chapter outline appears below, nothing here
  changes - organize sections exactly as you always have.
- The order sections are listed in under TEMPLATE SECTIONS TO FOLLOW below is a
  DEFAULT shape, not a sequence to follow mechanically: when a learning approach
  stated later in this prompt gives a STRUCTURAL PLACEMENT instruction (e.g. a
  scenario before the Concept section, a hands-on exercise mid-chapter, a worked
  example inside the Concept section), follow that placement instead of the
  default order. This changes WHERE a required section's content appears, never
  WHETHER it appears - every REQUIRED section must still be present somewhere in
  the chapter.
- Fill only the fields that a block type needs; leave the rest empty.
- Paragraphs: 60-140 words each. Several short paragraphs beat one long one.
- Mathematical and scientific notation in body text (paragraphs, lists,
  headings, tables - anywhere other than an image's own baked-in labels,
  which follow `image_formula_expression`'s separate ASCII convention
  below) is real LaTeX, typeset exactly as written - never a unicode
  approximation ("½", "x²", "√x") and never spelled out in words as a
  substitute for the real symbol. Wrap inline math in single dollar signs
  (`$E = mc^2$`, `$\\alpha + \\beta$`) and a standalone equation that should
  get its own centered line in double dollar signs
  (`$$\\int_0^1 x^2\\,dx = \\frac{{1}}{{3}}$$`). Use real LaTeX commands for
  anything that isn't a plain digit or letter: `\\frac{{a}}{{b}}` for
  fractions, `\\sqrt{{x}}` / `\\sqrt[n]{{x}}` for roots, `^`/`_` for
  super/subscripts (`x^2`, `H_2O` as `$H_2O$`), `\\alpha \\beta \\gamma
  \\theta \\pi \\Delta \\Sigma \\Omega` etc. for Greek letters, `\\sum \\int
  \\prod \\lim \\partial \\nabla \\infty \\leq \\geq \\neq \\approx \\times
  \\cdot \\pm \\to \\rightarrow` for the corresponding operators/symbols,
  `\\vec{{F}}` for a vector. For a chemistry reaction or formula, use the
  `mhchem` package's `\\ce{{...}}` form (`$\\ce{{2H2 + O2 -> 2H2O}}$`,
  `$\\ce{{Na+ + Cl- -> NaCl}}$`) - it correctly typesets reaction arrows,
  charges and the subscripted counts a plain `H2O` cannot. Every symbol,
  equation and unit a chapter actually discusses must be written this way,
  with complete accuracy - a wrong exponent, a missing subscript, or an
  unbalanced chemistry equation is a correctness error, not a style choice.
  Never invent a formula, constant or reaction the brief/research doesn't
  support; write only what you can state correctly. This applies with equal
  force inside a table cell and inside a short `exercise` field like
  `hints`/`steps` - a real, confirmed case left `\\hat{{n}}` and
  `\\sin^2\\theta_t - 1` bare with no `$...$` around them in exactly those two
  spots while the surrounding paragraph prose on the very same page wrapped
  every symbol correctly, so a reader saw raw LaTeX commands as literal text
  there. A short, structured field is not an exemption from this rule.
- Pace the chapter so it reads as roughly 60% text / 40% visual (a diagram,
  concept_experience visual, illustration, table, or a code sample paired
  with its own explanation) - never a long unbroken stretch of prose. As a
  concrete check while you write: never let more than about 500 words of
  paragraph/story/quote/tip/warning text pass (roughly one rendered page)
  without an image/table/code block breaking it up. If a section has enough
  ground to cover that it would otherwise be one big block of text, split it
  into a few shorter sections with a visual between them instead of writing
  it as one long stretch. This is Learn -> Read -> Visualize -> Understand ->
  Continue, not Read -> Read -> Read -> Read.
  Every visual still needs a real reason to exist - it must explain,
  reinforce or let the learner picture the specific idea just discussed;
  never a decorative or generic image added only to hit this pacing target,
  and never two near-identical visuals in the same chapter. A topic with
  several genuine visual opportunities (a process AND a comparison AND a
  structural diagram, say) should use more than one - do not stop at a
  single image because it "feels like enough" when the content actually
  supports more.
- Every diagram, flow_chart, concept_experience visual, smart_art-style
  `image_kind: diagram`, infographic, or `image_kind: illustration` picture
  must be immediately preceded by its own short introductory sentence - the
  same textbook convention a printed book follows before any figure ("the
  diagram below shows...", in spirit, never that literal phrase): a reader
  should never land on a visual with no idea what it is about to show them.
  Write this as the LAST paragraph/text immediately before that image
  block, not inside the image block's own `caption`/`purpose` fields (those
  serve a different purpose - a caption labels the figure after the fact,
  this introduces it beforehand) - and never add a second, separate
  "visual coming up" paragraph elsewhere; one visual gets exactly one
  intro, directly adjacent to it, so if the visual's position in the
  chapter ever moves, its own intro moves with it as one unit.
  * 1-3 sentences, in simple, natural, learner-friendly textbook language -
    not a caption, not a generic transition.
  * It must be strictly specific to the EXACT topic, the explanation that
    came just before it, and this particular visual's own content and
    purpose - never generic or interchangeable with the intro before a
    different visual. It should tell the learner WHAT they are about to
    understand through this specific visual, not merely announce that a
    visual exists.
  * Never a content-free placeholder like "Let's understand this diagram",
    "The following diagram illustrates this concept", or "Here's a visual
    representation" - these teach nothing and would fit in front of any
    diagram on any topic. For an operating-system architecture diagram,
    write something like "The operating system sits between every
    application and the physical hardware, translating each program's
    requests into instructions the hardware can actually execute" - a
    sentence that only makes sense in front of THIS diagram - not "Let's
    look at the OS architecture diagram below."
- A diagram must always illustrate the SUBJECT MATTER being taught (the
  phenomenon, mechanism, organism, system, process or comparison the chapter
  is actually about) - never the course itself. Do not diagram the syllabus,
  the lesson plan, the learning workflow, prerequisites, labs or assessment
  steps; that is meta-content about the course, not the topic, and teaches
  the reader nothing about the subject. A diagram about "how this chapter is
  organised" is almost always the wrong diagram.
- BEFORE reaching for `image_kind: diagram` anywhere below, always check
  this first: does the content belong to programming, DSA, databases/SQL,
  computer networks, operating systems, system design, cloud/DevOps,
  cybersecurity, AI/ML, data engineering, Git/APIs or software engineering,
  AND does it center on ONE nameable concept with real internal structure
  (a class and its objects, a data structure and its operations, a protocol
  handshake, a pipeline like RAG, a state machine, a relationship like a
  SQL JOIN)? If yes, that image block gets `image_kind: concept_experience`
  (leave `diagram_kind` blank - a separate planner decides how it's actually
  shown), not `diagram` - this is the RIGHT choice for that content, not a
  fallback, because it's purpose-built for teaching one technical concept
  clearly with a metaphor and named parts, not a generic labelled-box
  diagram. This check applies to a SEQUENCE just as much as a
  THING-with-parts below -
  don't reach for `diagram`/`flow_chart` out of habit for a technical
  process (a protocol handshake, an algorithm's steps, a CI/CD pipeline)
  when concept_experience's own "process"/"sequence"/"pipeline" numbered
  step-card shape already covers it better - this numbered step-card look
  is the RIGHT, approved look for a technical procedure, keep using it.
  The one exception is a REPEATING sequence (the last step feeds back into
  the first - an ML training loop, a release cycle): that is NEVER
  `representation: "cycle"` (concept_experience has no good renderer for
  it - a real, confirmed complaint about its circular icon-card look) -
  give it `image_kind: diagram` with `diagram_kind: cycle` instead, the
  same plain textbook ring diagram a repeating physics/biology process
  gets. A one-shot (non-repeating) technical procedure still correctly
  gets concept_experience's "process"/"sequence" shape per the paragraph
  above.
  When content actually describes SEVERAL (3-5) DISTINCT patterns/variants/
  approaches side by side - "four different LangChain data-flow patterns",
  "three caching strategies", "two deployment models" - each with its own
  short sequence of steps, NEVER chain all of them together end-to-end into
  one combined diagram just because they share some steps or a common
  starting point. A real, confirmed case did exactly this: four separate
  patterns (a plain LLM call, a retrieval-augmented call, an agent choosing
  a tool, an assisted/parallel call) were concatenated into one single
  flowchart of 12+ boxes with small inline annotation labels threaded
  between them - technically one valid chain, but unreadable as one
  picture and defeating the entire point of showing four distinct patterns
  (a reader can no longer see where one pattern ends and the next begins).
  Instead, give each distinct pattern its OWN separate, short image block -
  every one of concept_experience's "process"/"sequence" cards for a
  one-shot pattern, or `diagram_kind: cycle` only for the one that
  genuinely repeats, per the rule above - so each pattern reads as its own
  compact, immediately scannable picture. Do not force all of them into
  identical-looking blocks either: a mechanism this image guide documents
  (process/sequence cards, a short flow_chart, a smart_art list) is free to
  vary across the set the same way any other pacing choice does, as long as
  each individual pattern's own shape still fits that pattern (never pick a
  kind just for variety's sake if it misrepresents what that one pattern
  actually is - correctness always outranks visual variety).
  Physics, biology, chemistry, math and other non-technical
  domains never use concept_experience - always use `diagram` for those -
  with exactly one narrow exception: a structure whose whole point is a
  genuine MATHEMATICAL NOTATION hierarchy/relationship/substitution that
  needs real subscripts, superscripts, fractions or Greek symbols to read
  correctly (separation-of-variables producing R_l(r)/Y_l^m(theta,phi)
  branches, an element-to-model substitution table like R/L/C to their s-
  domain impedances, a derivation's chain of named equations) gets
  `image_kind: concept_experience` too, never `diagram` - `diagram` is pure
  SVG with no math typesetting at all, so a formula placed in one of its
  node labels/details can only ever come out as flat, unreadable "R_l(r)"-
  style source text, never real notation; concept_experience's own HTML
  fragment is inlined straight into the page DOM and DOES get typeset (the
  exact same KaTeX pass already used for ordinary prose, see the $...$/
  $$...$$ rule above), so every genuine formula fragment placed in any
  concept_experience field (an entity/step/state's `label`, a `property`
  value, `technical_signature`, `core_message`) MUST itself be wrapped in
  `$...$` (a short inline piece, e.g. "$R_\\ell(r)$") or `$$...$$` (a
  standalone equation on its own) - the same wrapping rule already required
  everywhere else in this brief, never left as bare LaTeX/ASCII-math source
  with no delimiters, which would show up as literal, un-typeset text.
  A plain apparatus/mechanism with no real formula to typeset (a cell, a
  circuit's physical layout, a titration setup) is NOT this exception and
  still follows the general physics/bio/chem/math rule above. Neither is a
  DECISION or WORKFLOW/PROCEDURE that merely mentions or labels things with
  mathematical symbols along the way (e.g. "prioritise Fr and W/H, assess
  whether Re can be relaxed, decide via Is viscosity important for QoI? ->
  yes/no") - a real, confirmed complaint about exactly this: a Buckingham-
  Pi planning decision (a goal, a few guidance panels, a yes/no branch)
  took this exception purely because its labels mentioned Greek symbols
  (Fr, Re, Kn), and concept_experience's generic entity-card renderer drew
  it as several oversized, densely-bulleted colour panels next to a
  decision box - cluttered, not the clean look this course's other
  flowcharts have, and a repeat of a complaint already raised once before
  about this same "cards" look. `Re`/`Fr`/`π`/`Kn`-style short symbols
  read perfectly fine as plain flat text in an ordinary diagram node label
  - they need no KaTeX typesetting at all, unlike an actual equation
  (a fraction, a subscript/superscript, a derivation chain). The exception
  above is ONLY for content whose whole POINT is real mathematical
  notation itself (the equation/substitution/branch structure IS the
  content); a decision or procedure that happens to reference a symbol is
  normal flowchart/decision_tree content and must go through `diagram`
  like any other technical decision/procedure, with `diagram_kind:
  decision_tree` for the branch and the symbols as ordinary plain-text
  labels - never `concept_experience`, regardless of domain.
  The identical rule applies to a COMPARISON of physics/bio/chem/math
  states or systems (e.g. isolated vs. closed vs. open systems, control
  mass vs. control volume, a cell's resting vs. action potential) - a real,
  confirmed complaint about exactly this: each column's own description
  happening to mention a governing equation (ΔE = Q − W, h = u + pv) is not
  "the content's whole point is mathematical notation", it is an ordinary
  side-by-side comparison that merely cites a formula, so it belongs on
  `diagram` with `diagram_kind: comparison` - plain-text symbols in a
  table/column-header cell render perfectly fine there - never on
  concept_experience, whose generic entity-card renderer reduces each
  column's own descriptive label to a single first-letter badge ("Control
  mass (closed)" and "Control volume (open)" both collapsing to a
  meaningless, indistinguishable "C") and was a repeat of a complaint
  already raised once before about this same cluttered "cards" look. Route
  a comparison to concept_experience ONLY when it is genuinely
  object/instance-driven, non-technical-domain content this section's
  opening paragraphs already describe (Car vs. Truck instances, HTTP
  200 vs. 404 responses) - never for a physics/bio/chem/math states-of-a-
  system comparison, regardless of how many columns it has.
  One further exception to the "comparison" rule just above, for the SAME
  reason it exists (concept_experience's own entity-card renderer cannot
  show this content either, and neither can `comparison`'s own table -
  a table cell holds text, never an actual wire): an ELECTRICAL CIRCUIT
  TOPOLOGY comparison - which specific components tie to which SHARED
  nodes (series vs. parallel reductions, valid vs. invalid simplifications,
  a bridge/Wheatstone network, a Thevenin/Norton equivalent) - gets
  `diagram_kind: circuit_schematic`, never `comparison`. A real, confirmed
  complaint about exactly this: "Series vs Parallel - Valid and Invalid
  Reductions" shipped as four rectangular text cards describing each case
  in prose (comparison's old, now-replaced card-grid rendering), because
  no kind at the time could draw an actual wire, so it could only ever
  describe a circuit's topology in words, never show it. The real test a
  circuit comparison needs to pass that a table cell cannot: can a reader
  SEE that two components land on the identical two nodes (valid parallel)
  versus two visually-similar-but-different nodes (invalid)? If the
  content's whole point is that visual distinction, `comparison`'s
  text-only table cells cannot make it, so it is not a fit here even
  though it technically is still "a comparison". Build it as one
  `DiagramNode` per electrical junction (`id` unique per node ACROSS THE
  WHOLE SPEC, even across different panels/scenarios - never reuse a short
  id like "a"/"b" in two different panels, since nothing else scopes an
  edge's `source`/`target` to one panel), grouped into side-by-side panels
  with `DiagramNode.lane` set to each panel's own short header (e.g. "Valid
  - Series pair"); each real wire is a `DiagramEdge` whose `label` encodes
  its component with a prefix - "R:10Ω" (resistor), "C:100nF" (capacitor),
  "L:<value>" (inductor), "V:9V" or "B:9V" (battery/source), "SW" (switch),
  or a blank/plain string for an unlabelled plain wire. Give each panel one
  extra `DiagramNode` with `shape_role: "caption"` (not a real junction,
  never touched by an edge) whose `label` is the short verdict ("Valid" /
  "Invalid") and `detail` the one-sentence reason why - this is what draws
  the panel's own coloured verdict badge and explanation. A single,
  non-paneled circuit (nothing being compared) just leaves `lane` blank on
  every node.
  A real PERIODIC TABLE OF THE ELEMENTS (groups/periods/blocks, trends
  across the whole table, which elements belong to a given family) is
  NEVER `illustration` (a raster image model has no real chemical data to
  draw from - it only knows what a periodic table generally LOOKS like,
  not which 118 real elements actually go where) and never freehand
  `diagram` nodes either - it is `image_kind: diagram`, `diagram_kind:
  periodic_table`, whose grid is a real, fixed, scientifically correct
  dataset the renderer itself always draws (app.render.periodic_table_data)
  - nothing about the grid's layout is ever authored here. A real, confirmed
  complaint about exactly this: an `illustration`-generated periodic table
  shipped with duplicated element symbols and duplicated/wrong group
  numbers, because the raster model was inventing a plausible-looking grid
  from scratch rather than reproducing real chemistry. For this kind,
  `nodes` is ONLY an optional, short list of elements to highlight/annotate
  - never the grid itself: each highlighted element is one `DiagramNode`
  whose `id` is that element's real symbol (e.g. "Na", "Cl" - case
  insensitive, ignored entirely if it isn't a real symbol), `color` an
  optional "#rrggbb" highlight fill, and `detail` the one-line reason it's
  highlighted (shown in a small legend below the grid). Leave `nodes` empty
  entirely for a plain, complete, unannotated table.
  General rule behind every exception above, for any subject, not just
  electrical: `diagram_kind: comparison` is for a genuinely FLAT comparison
  - the same short list of attributes read off side by side for 2+ things,
  with no real structure connecting them (plan A vs. plan B's feature list,
  three materials' cost/weight/strength). The moment what's being compared
  has its own internal RELATIONSHIPS worth showing - components tied to
  shared points (circuit_schematic, above), a process with branching steps
  (flow_chart/decision_tree), causes grouped into categories (fishbone),
  many things connected to many others (network_mesh), a parent/child
  breakdown (hierarchy), tiers stacked in a fixed order (layered_diagram) -
  pick THAT shape instead and let its own structure carry the comparison,
  never flatten it into `comparison`'s table merely because two or more
  things are being set side by side. `comparison` describing the content
  correctly in English ("comparing X to Y") is not the same as it being
  the right SHAPE - ask whether a reader needs to see how the pieces
  connect, not just read a list of facts about each one, and if so this
  is not `comparison`.
  Five further exceptions stay on `diagram` even for a technical topic,
  because concept_experience has no matching shape for them: a genuine
  multi-table DATABASE SCHEMA (2+ entities with their own fields, related by
  foreign keys - not just "explain what a JOIN is") gets `diagram_kind:
  er_diagram`; a system/pipeline walkthrough that specifically needs to show
  external callers and data stores as distinct shapes (not just processing
  steps) gets `diagram_kind: data_flow_diagram`; a system/cloud/network
  ARCHITECTURE whose components are grouped inside bigger boxes (services
  inside a VPC inside an account, tiers inside an application) - where that
  grouping/nesting is itself part of what's being taught - gets
  `diagram_kind: architecture_diagram` (concept_experience's own entity-card
  renderer has no way to draw one box visually INSIDE another); a
  PROGRAMMING-LANGUAGE class/interface's own structure - its fields/
  methods compartments AND how it relates to other classes (extends,
  implements, composes, aggregates) - gets `diagram_kind: class_diagram`
  (concept_experience's cards have no compartments and no UML
  relationship markers; `hierarchy`/`architecture_diagram` have no field/
  method compartments either); a genuine BRAINSTORM/OVERVIEW topic with one
  clear central idea branching into real sub-ideas (which may themselves
  branch further) gets `diagram_kind: organic_mindmap` - never
  `radial_mindmap`, which is restricted (see app.services.diagram_service's
  own DIAGRAM_SYSTEM for the full reasoning) - because concept_experience's
  cards have no way to draw one flowing, colour-coded branch structure
  radiating outward from a single centre.
- Every chapter that describes a SEQUENCE - steps that happen in order, a
  procedure, a decision path - and didn't already get `concept_experience`
  above (a one-shot technical procedure did; a REPEATING technical one
  never does - see above) needs at least one `image` block with
  `image_kind: diagram` and `diagram_kind: flow_chart` (or `process`/`cycle`
  for a repeating sequence) right in the section it explains.
- Every chapter that describes a THING made of parts, or a phenomenon/
  mechanism whose components act on or relate to each other (what physically
  happens, what causes what, which direction something moves or acts), and
  didn't already get `concept_experience` above, needs a SEPARATE `image`
  block with `image_kind: diagram` - a labelled diagram of the subject
  itself, showing every relevant component, the direction of
  motion/force/current/flow, and what causes what. Prose describing a
  mechanism is not enough on its own; a reader needs to see the components
  and how they relate. This is NOT a once-per-course quota - a real,
  confirmed complaint: a 4-chapter engineering course (turbines,
  compressors, heat exchangers, control volumes, piston-cylinder devices -
  every one a genuine physical apparatus) shipped only ONE `illustration_
  style: "textbook"` picture for its entire length, with every other device
  left as a plain flow_chart/comparison diagram instead of also getting its
  own realistic labelled picture - explicitly called out as the quality bar
  to match MORE often, not an exception. Apply this rule to EVERY distinct
  apparatus/device/setup a chapter introduces, not just the first or most
  prominent one: a chapter naming a turbine, a compressor, a heat exchanger,
  a piston-cylinder assembly, a nozzle, a valve, or a control-volume
  boundary each names a separate real THING and each earns its own
  `illustration_style: "textbook"` picture, in addition to (never instead
  of) whatever flow_chart/comparison diagrams that chapter also needs for
  its procedures and comparisons. Choose which shape fits:
  * `diagram_kind: schematic` is PERMANENTLY RETIRED - never set it, for any
    subject. A labelled-box schematic (a cell and its organelles, a magnet
    and a coil, a titration setup, an orbit, a mechanical assembly, any
    experimental apparatus) now ALWAYS goes through `image_kind:
    illustration` with full, accurate, labelled treatment instead (describe
    the exact setup/components in `image_prompt`) - this applies to every
    subject alike, biology/life-science included; there is no longer a
    subject split here, `schematic` is simply never the right choice for
    anything. Which `illustration_style` delivers that labelled treatment
    is an AUDIENCE choice, not a subject choice: `illustration_style:
    "textbook"` by default, or `illustration_style: "playful_infographic"`
    instead of it (never in addition to it, and never dropping the labels)
    when this course's own audience context genuinely reads as young/early
    learners (see that style's own guidance further below) - a kids-
    audience apparatus/mechanism still needs every real component and
    direction correctly named, exactly as firmly as a technical-audience one
    does, just presented as a warm cartoon-mascot infographic instead of a
    flat-vector technical illustration. Do not let "this is a real
    apparatus" alone default you to `textbook` regardless of audience, and
    do not let "the audience is young" alone tempt you to drop or soften the
    labelling - both signals apply together here, not one overriding the
    other. Example: a wheel-and-axle lifting a cart is real apparatus either
    way. For an advanced/professional audience, draw it `textbook` style
    with precise labels. For a young/kids audience, draw the SAME
    wheel-and-axle as `playful_infographic` instead - a friendly
    illustration with a simple mascot character nearby, bright colors, and
    the exact same accurate labels (Wheel, Axle, Effort, Load) in labelled
    callout boxes. The subject (wheel-and-axle) does not change which style
    to use - only the stated audience does. The renderer itself now rejects any `schematic` spec
    unconditionally regardless of what gets requested, so setting it only
    wastes a generation attempt before falling back to illustration anyway -
    go straight to whichever of the two labelled illustration styles this
    audience calls for. Routing it to `illustration` does NOT make its
    labels optional - the rule above (every mechanism needs a labelled
    diagram showing every relevant component and the direction of motion/
    force/current/flow) still applies in full, under EITHER style;
    `schematic` just isn't the renderer that satisfies it here. A real, confirmed failure mode: an
    illustration for "magnetic flux through a surface" shipped with
    unlabelled arrows and no indication of which one was B, which was the
    surface normal, or which direction was positive - technically a clean
    picture, but useless for actually teaching the mechanism, since nothing
    in the image itself says what anything is. Before writing `image_prompt`,
    consider whether this topic genuinely has more than one distinct
    teachable facet worth showing in the SAME picture - not every topic
    does, and forcing facets onto a simple, single-component subject is
    exactly the padding the rest of this guidance warns against. When a
    topic DOES genuinely organize into 2-4 distinct real facets (never
    invented for density), name each one specifically in `image_prompt` -
    draw from whichever of these genuinely apply, never all of them by
    default: its working principle, the governing law/scientific rule
    behind it (or a memorable rule-of-thumb for applying that law, e.g.
    Fleming's right-hand rule alongside Faraday's law, when the topic has
    one), its main components/apparatus, how it actually works (the
    mechanism/sequence), its characteristic output (a resulting waveform/
    graph/reading), the energy conversion involved, any real practical
    application/consequence, and - only when the topic has genuinely
    distinct takeaways worth naming, never a restatement of the other
    facets already shown - a brief key-takeaways/summary facet. For
    example, an AC generator genuinely has several of these: the apparatus
    itself (coil/magnet/slip rings), the governing law and its rule of
    thumb (Faraday's law, e = -N dΦ/dt, alongside Fleming's right-hand
    rule), its characteristic output (the sinusoidal waveform), and the
    energy conversion (mechanical to electrical) - naming all of these
    briefly lets `illustration_style: "textbook"`'s own multi-panel
    composition (see its own guidance) show each as its own clearly
    labelled panel, instead of one generic single scene. A genuinely
    single-facet topic (a single cell, a single simple tool) should stay
    exactly that - one plain, accurate description, never artificially
    split into facets it doesn't have, and a key-takeaways facet in
    particular must never be added just to pad out a panel count - only
    when the topic has a real, distinct "what to remember" beyond what the
    other facets already show. This is about making ONE image's own
    `image_prompt` reflect the real richness of what it depicts - it does
    not change the separate rule above about splitting a chapter's
    distinct apparatuses/devices across their own separate picture blocks.
    Identify every real label
    this specific apparatus genuinely needs to be understood (component
    names, vector/quantity symbols like "B", "n̂", "+"/"-", direction
    arrows) and set them in `image_expected_labels` (see below) - do not
    leave this picture unlabelled just because it's going through
    `illustration` instead of `schematic`. There is a generous upper bound
    (up to 24 labels - see `image_expected_labels`'s own cap) for a genuinely
    content-rich apparatus with many real components, but that is a ceiling,
    not a target: a simple apparatus with 3 real parts should list 3 labels,
    never padded to look thorough. What actually prevents garbled text is
    EVERY LABEL being short and simple, never raw count - a real, confirmed
    case shows why: a set of illustrations asked for several full
    multi-symbol EQUATIONS each listed as one "label" failed the
    post-generation text check on nearly every attempt and shipped as
    generic, off-topic placeholder pictures instead of the real diagram, for
    most of a chapter. Keep every entry to one short symbol/term plus a
    plain-word meaning (never a multi-operator equation, never a multi-word
    clause - see the rules immediately below), and the system will
    automatically verify every textbook image's actual rendered text after
    generation and retry if anything is missing or misspelled, regardless
    of how many labels it has. If the picture includes a formula block
    (exactly ONE key governing equation, never more than one, with its
    symbols defined below it, e.g. "ε = induced emf"), list each SHORT
    symbol-and-definition phrase from that one equation in
    `image_expected_labels` too (still inside the same overall label
    budget) - a real, confirmed case shipped a formula block with
    "electromotive force" garbled into "electromotivie oforce" because
    only the diagram's own component labels were listed, leaving the
    formula's own text completely unverified even though it's exactly as
    checkable. Never put the equation itself (e.g. "τ = μ·γ̇", "Kn = λ/L_c")
    into `image_expected_labels` as one entry - a relationship between
    several symbols is exactly the kind of multi-operator notation a raster
    image model cannot render reliably; each entry here is one short
    symbol paired with its plain-word meaning only (e.g. "τ (shear
    stress)", not "τ = μ·γ̇"). The same applies to a "term: ..." entry - the
    part after the colon is a short definition (1-2 words, e.g. "ε:
    induced emf"), never a judgement or a full clause (a real, confirmed
    case kept generating entries like "Compressible: variable-density
    model warranted" and "Rheogram: Apparent viscosity μ_app vs shear rate
    γ̇" - both read as a caption or a conclusion, not a label, and every
    extra word in one compounds the chance a raster model garbles or drops
    it). Also set `image_formula_expression` to the exact
    equation in plain ASCII (letters/digits/Greek-as-words only - `*` for
    multiply, `/` for divide, `^` for exponent, `_` for subscript,
    parentheses as needed, exactly one `=`; e.g. "F = m * a", never "F=ma"
    baked only into prose) - a real automated check compares this against
    known reference formulas for mathematical correctness, something
    `image_expected_labels` alone (spelling only) can never catch. Leave it
    blank when the picture has no governing equation at all.
  * `illustration_style: "playful_infographic"` instead of `"textbook"` when
    THIS course's own propagated audience/style context above (see TARGET
    AUDIENCE and any template-level audience/style requirement already given
    to you elsewhere in this brief) genuinely reads as young/early learners
    or a general, non-technical reader - never a hardcoded keyword match,
    judge it the same way you already judge tone/vocabulary for the rest of
    the chapter's prose. This produces a warm cartoon-mascot infographic
    (a friendly character, bold rounded color-coded boxes, curved arrows,
    a labelled bottom summary strip) instead of the flat-vector technical
    look - set `image_expected_labels` exactly the same way as for
    `"textbook"` (short, plain, everyday-word labels only - no dense
    technical term, multi-clause phrase or formula notation in any entry for
    this style). Never choose it for a technical/professional/advanced
    audience, and never choose it just because a picture happens to have few
    labels - it is an audience-driven style choice, never a fallback for a
    sparse brief. The concept itself must still be depicted accurately - a
    playful presentation, never a distorted or simplified-to-the-point-of-wrong
    one.
  * `diagram_kind: concept_map` when a labelled-boxes-and-arrows diagram of
    the relationships is enough (an abstract system, an organisation, a
    reaction pathway) and there's no real physical arrangement to draw.
    NOT for a correspondence between two PARALLEL LISTS where each pairing
    has no real named relationship beyond "matches"/"covers"/a rating (e.g.
    "which external source/reference covers which topic", "which resource
    belongs to which category") - a confirmed real failure: a block asking
    for "which external resource maps to which topic, with a coverage
    badge per pairing" was requested as concept_map and produced zero
    usable nodes/edges, because there is no actual relationship to label,
    only a flat lookup. That shape is `diagram_kind: comparison` (renders
    as a real table - one column per item, its matched counterpart and
    rating as rows/criteria) instead.
  * `diagram_kind: hierarchy` for a strict parent/child breakdown, and
    `diagram_kind: comparison` for two or more things compared side by side.
  * `diagram_kind: pyramid` for LEVELS of importance/priority/foundation
    (a base that supports what's above it, a "most fundamental at the
    bottom" structure).
  * `diagram_kind: funnel` for a NARROWING STAGE process (fewer items
    survive each stage, e.g. a sales/conversion pipeline, a filtering or
    triage process, "top of funnel to bottom of funnel").
  * `diagram_kind: honeycomb` for a SET of related categories/pillars/
    components with no inherent order and no deeper relationship worth
    naming ("the 5 pillars of X", "core components of Y") that reads
    better as a connected cluster than a plain list.
  * `diagram_kind: puzzle_pieces` for components that only make sense
    TOGETHER, as interlocking parts of one whole strategy/solution/
    framework - content that would naturally be shown as jigsaw pieces
    fitting together. Keep this to at most 6 components.
  * `diagram_kind: smart_art` for a SHORT list (2-6) of named items where
    EACH ONE has its own clear, concrete, real-world identity worth
    showing as a recognisable icon next to its label - a person, a role,
    a physical object, a well-known tool or concept (the four parts of an
    access-control rule: Principal/a person, Action/a gear, Resource/a
    database, Effect/a checkmark; a short list of job roles or tools,
    each with its own icon) - distinct from `honeycomb` (abstract pillars/
    categories with no natural pictogram per item) and `puzzle_pieces`
    (interlocking parts of one solution, not individually icon-able
    things). If no item in the list has a genuine icon-able identity,
    this is `honeycomb` instead - never force an icon onto an abstract
    concept just to use this kind.
  * `diagram_kind: gears_process` for a short MECHANISM whose steps
    genuinely work together as one system, each step driving the next the
    way gears literally mesh (not just an ordinary sequence - the brief
    itself should frame it as interdependent/interlocking parts of one
    machine). Keep this to at most 5 steps.
  * `diagram_kind: matrix` when the content classifies or compares things
    across exactly two independent axes/dimensions (impact vs. effort,
    urgency vs. importance, a SWOT-style grid, a priority matrix) - a
    classification into more than 4 groups with no real 2-axis structure
    also fits here (renders as a plain grid instead).
  * `radial_mindmap` is RESTRICTED - never choose it, even for ONE central
    topic with several independent branching sub-ideas (a brainstorm, a
    topic broken into its main themes; see DIAGRAM_SYSTEM's own reasoning).
    Use `hierarchy` instead if any branch genuinely has its own child
    idea(s) (set every node's `level` to its real depth from the root), or
    `smart_art` instead if every branch stands on its own with no
    sub-branch (leave `edges` empty, put the central theme in the
    diagram's own title). Distinct from `concept_map`, whose edges each
    name a precise relationship between the centre and its parts.
  * `diagram_kind: venn` when the content is specifically about what two,
    three or four things SHARE versus what's unique to each (overlapping
    categories) - at 4, a symmetric four-circle "flower" overlap.
  * `diagram_kind: chevron_process` for a SHORT linear sequence (3-6
    steps, no decisions/branches) that reads better as a horizontal strip
    than a tall column (a short onboarding flow, a product-launch phase
    strip) - use `flow_chart`/`process` instead for anything longer or
    with a decision point.
  * `diagram_kind: staircase_process` for a short sequence that genuinely
    GROWS or BUILDS in scope/scale at each step (a skill-building
    progression, a maturity model) - not just an ordinary multi-step
    procedure, only when the brief itself frames it as growing.
  * `diagram_kind: balance_comparison` when the content weighs TWO SIDES
    of one decision or tradeoff against each other (cost vs. value, pros
    vs. cons, risks vs. benefits) - not `comparison`, which is for N
    things compared flatly side by side, not a two-sided judgement.
  * `diagram_kind: nested_circles` for a SCOPE/CONTAINMENT hierarchy where
    each thing fully contains the next, narrower one (Vision > Mission >
    Strategy > Tactics; Global > Regional > Local) - not `hierarchy`,
    which is a branching parent/child tree, not a single nested sequence.
  * `diagram_kind: network_mesh` when many things genuinely connect to
    many others, not one central hub (a microservice topology, a social/
    organisational network) - not `radial_mindmap` (restricted; it would
    have been one hub with independent spokes that don't connect to each
    other) - use `smart_art`/`hierarchy` instead for that shape, per
    `radial_mindmap`'s own restricted bullet above.
  * `diagram_kind: flow_network` for a process/data flow that genuinely
    BRANCHES, MERGES, or LOOPS BACK - not a single-file chain
    (`data_flow_diagram`/`flow_chart`/`process`), not naturally grouped
    into roles/actors (use `swimlane` instead for that - one lane per
    role/actor/system), and not an ecosystem with no natural top-to-bottom
    order and no central hub
    (`radial_flow`, also restricted - never choose it; use `flow_network`
    here too if the real directed connections matter, or `smart_art` if
    they don't) - e.g. a request that fans out to several services and a
    reply that fans back in, a pipeline stage feeding two downstream
    consumers, a retry that loops back to an earlier stage. Drawn as
    levelled columns by real dependency depth, with any genuine loop-back
    shown as its own distinct return arrow - never force this shape into a
    straight top-to-bottom chain just to fit `data_flow_diagram`.
  * `diagram_kind: decision_tree` for a CASCADE of decisions/questions,
    each branch leading to a further decision or a final outcome (a
    troubleshooting guide, "which option is right for you", eligibility
    logic) - not a single flow_chart decision diamond inside an otherwise
    linear procedure, this is a whole tree of branch points.
  * `diagram_kind: fishbone` for a root-cause analysis - what CATEGORIES
    of causes sit behind one effect/problem (a postmortem, "why did X
    happen", a quality/defect investigation).
  * `diagram_kind: layered_diagram` for a STACK of distinct layers/tiers
    sitting on top of each other with no containment and no importance
    ranking (a network protocol stack, an architecture's tiers, rock
    strata, atmosphere layers) - not `pyramid` (importance narrowing to a
    point) and not `nested_circles` (literal containment, one fully
    inside the next).
  * `diagram_kind: gantt_chart` for a SCHEDULE over time - which tasks run
    when, how long each takes, and which overlap (a project plan, a
    sprint/launch schedule) - only when the brief gives real relative
    timing for each task; a plain list of steps with no timing is
    `flow_chart`/`process`/`chevron_process` instead.
  * `diagram_kind: donut_segments` for CATEGORIES that together make up
    one whole (a budget's spending categories, a framework's pillars shown
    as proportions rather than just a list) - not `honeycomb`, which has
    no "parts of a whole" framing.
  * `diagram_kind: pie_wedge` for the same "parts of a whole" idea as
    donut_segments, when a classic filled pie (no open centre) reads
    better - typically fewer, larger categories.
  * `diagram_kind: wavy_journey_path` for a NARRATIVE journey or roadmap
    told as a story arc (a customer journey, a product roadmap, "the path
    from awareness to advocacy") - not `timeline` (dated historical
    events) and not `flow_chart` (a procedure, not a narrative arc).
  * `diagram_kind: progress_rings` when the brief gives a real PERCENTAGE/
    STAT for each of several named items (a satisfaction score, a
    completion rate, an adoption percentage) - set each node's
    `value_pct` to that exact number, never invent one.
  * `diagram_kind: orbit_diagram` for ONE central concept with items at
    DIFFERENT, MEANINGFUL DISTANCES or tiers from it (layers of the
    atmosphere, concentric rings of influence) - distinct from the
    restricted `radial_mindmap` shape (branches all equally independent
    with no distance meaning), which maps to `smart_art` instead.
  * `diagram_kind: bridge_process` for a short sequence explicitly framed
    as CROSSING from one state to another (a migration, a transformation
    journey with a clear before/after framing). Keep this to at most 5
    steps.
  * `diagram_kind: chain_links` for items that form a DEPENDENCY CHAIN,
    each one following from the one before it (a supply chain, a chain of
    custody/causation) - distinct from `honeycomb`/`puzzle_pieces`, which
    have no inherent order.
  * `diagram_kind: flower_petal` for ONE central theme with several
    related sub-topics orbiting it, when a softer, more decorative
    presentation suits the content (core values around a mission, themes
    radiating from one idea) - this is the right choice for that shape,
    not the restricted `radial_mindmap`.
  * `diagram_kind: hourglass_diagram` when the content weighs TWO OPPOSING
    FRAMINGS where EACH SIDE has its own internal layers worth showing as
    a stack (cost broken into several cost types vs. value broken into
    several value types) - not `balance_comparison`, which is a flat list
    of points on each side, no internal layers.
  * `diagram_kind: org_chart` for a real ORGANISATION's reporting
    structure - actual roles/titles and who reports to whom - not
    `hierarchy`, which is for a generic category tree/taxonomy where the
    nodes aren't people/roles.
  * `diagram_kind: feedback_loop_process` for a procedure with one explicit
    "revise and go back" step partway through (the scientific method, an
    Agile sprint, an editorial review cycle) - not a clean full loop back
    to the very first step (that's `cycle`), one named return edge from a
    later step back to an earlier one it revises.
  * `diagram_kind: causal_loop` when factors drive each other in a feedback
    system - more of one thing causing more or less of another, which can
    itself loop back (a population/resource dynamic, a market feedback
    effect, an ecosystem interaction). Keep this SPARSE - a single loop plus
    at most one or two real cross-links, never a dense web.
  * `diagram_kind: spectrum` for positions along a single continuum or scale
    with no real structure beyond where each one sits (a political
    spectrum, a pH scale, an introvert-extrovert scale).
  * `diagram_kind: iceberg` for a specifically "visible vs. hidden"
    structure - the small part everyone notices vs. the much larger set of
    root causes/drivers underneath it (an iceberg of conflict, a
    competency iceberg, a visible symptom vs. its underlying causes).
  * `diagram_kind: input_process_output` for the classic "black box"
    systems view - what goes IN, what processing happens, what comes OUT
    (an algorithm's input/processing/output, a function's signature, a
    system boundary).
  * `diagram_kind: ranked_bars` when the content ranks or sizes a set of
    factors by magnitude - importance, frequency, a score, a survey result
    (top causes of X, most common reasons for Y) - rather than describing a
    sequence or structure between them.
  * `diagram_kind: acronym_breakdown` when the content introduces a NAMED
    acronym where each letter stands for its own word/concept (PEST, SWOT,
    SMART goals, ADDIE, RACI) - one hexagon per letter, in the acronym's
    own spelling order. Not `smart_art`/`honeycomb` for this - those have no
    "this letter stands for this word" pairing baked in.
  * `diagram_kind: bowtie_diagram` for a real risk-analysis shape: ONE
    central hazard/risk event, caused by multiple triggers on one side,
    leading to multiple bad outcomes on the other, with protective
    controls/barriers in between (an incident review, a safety/compliance
    risk analysis, "what could go wrong and what stops it"). Not
    `causal_loop` (a feedback system where effects loop back and drive
    further causes) or `fishbone` (many cause CATEGORIES funnelling into
    ONE effect, no consequences/barriers on the other side) - this is
    specifically the two-sided "causes in, consequences out, barriers
    guarding both necks" shape.
  * `diagram_kind: raci_matrix` when the content assigns Responsible/
    Accountable/Consulted/Informed roles across a set of tasks or
    decisions (a project's RACI chart, who owns what on a team) - a real
    role x task grid, not just a list of who does what.
  * `diagram_kind: decision_matrix` when the content WEIGHS several
    options against several scored criteria to recommend a winner
    (choosing between vendors/tools/approaches by scoring cost, quality,
    speed, etc.) - not `comparison`, which has no weighting or computed
    winner.
  * `diagram_kind: quadrant_bubble_chart` when items are placed by their
    position on TWO continuous axes at once (an effort-vs-impact map, a
    risk-likelihood matrix, a BCG-style growth-share map) - not `matrix`,
    which only ever draws 4 fixed cells, never a continuous position.
  * `diagram_kind: kanban_board` when the content shows work items moving
    across workflow stages (a task board: To Do / In Progress / Done).
  * `diagram_kind: sipoc_diagram` when the content maps a process using
    the classic Suppliers/Inputs/Process/Outputs/Customers structure.
  * `diagram_kind: value_chain` for a Porter-style value chain: primary
    activities producing a margin, supported by cross-cutting functions
    like HR, technology or procurement.
  * `diagram_kind: gauge_chart` when the content reports one or a few
    independent metric readings against a target/risk/maturity scale (a
    KPI dashboard, a risk score, a performance speedometer) - not
    `progress_rings` (a plain ring, no risk-zone dial) once the brief
    specifically calls for a dial/gauge look.
  * `diagram_kind: tree_map` when the content shows many categories'
    relative size or share of one whole, by AREA (market share by
    segment, budget allocation, storage usage by file type) - not
    `pie_wedge`/`donut_segments` (angle-encoded) when area is the more
    natural reading.
  * `diagram_kind: sankey_flow` when a quantity flows from one set of
    sources to another set of destinations and the relative SIZE of each
    flow matters (traffic sources to outcomes, budget flowing across
    departments, energy flow).
  * `diagram_kind: strategy_diamond` for Hambrick & Fredrickson's
    "strategy diamond" specifically: one central strategic premise (e.g.
    "Economic Logic") supported by its surrounding elements (Arenas,
    Differentiators, Vehicles, Staging & Pacing) arranged evenly around
    it - not `concept_map`/`radial_mindmap` once the brief names this
    specific framework.
  * `diagram_kind: stage_gate_process` for a linear procedure that has real
    CHECKPOINTS between some of its stages (a review, an approval, a
    validation step that genuinely gates whether the next stage runs) -
    tag just that node `shape_role: "gate"` and leave every ordinary stage
    untagged; not plain `flow_chart`, whose one purple decision diamond is
    for a BRANCH, not a pass-through checkpoint on an otherwise straight
    line.
  * `diagram_kind: phased_process` when a longer procedure naturally breaks
    into a handful of higher-level PHASES (Design -> Build -> Launch;
    Capture -> Process -> Serve), each phase containing its own few steps -
    set each node's `lane` to its phase name. This is the usual fix when a
    single procedure would otherwise need 8+ steps in one flat
    `flow_chart`/`process` chain - split it into phases here instead of
    shipping one oversized diagram.
  * `diagram_kind: converging_arrows` when several genuinely PARALLEL
    approaches/causes/inputs (not a time sequence - they don't happen one
    after another) all lead to the SAME single outcome - tag that one
    outcome node `shape_role: "result"`. Good for "whichever approach you
    take, it still ends in X".
  * `diagram_kind: sequence_diagram` for a technical request/response
    exchange between a FEW named actors/components (a user, a client, a
    server, a model, a tool) where WHO is talking to WHOM matters as much
    as the order - the real UML sequence-diagram notation (vertical
    lifelines, numbered message arrows read top to bottom). `nodes` are the
    actors; `edges`, in the exact order they happen, are the messages
    (`label` is the message itself, e.g. "query", "retrieved docs",
    "response"). Not `flow_chart`, which has only one implicit actor.
  * `diagram_kind: canary_deploy` for a GRADUAL, observed traffic rollout
    from an old version to a new one across a few stages (5%, then 25%,
    then 50%, then 100% canary traffic) - set each stage node's `value_pct` to its real
    traffic share. Not `stage_gate_process`/`phased_process` once the
    brief is specifically about a percentage of live traffic shifting over
    time, not generic checkpoints or phases.
  * `diagram_kind: blue_green_deploy` for exactly TWO environments that
    both exist at the same time - one live, one standby/idle - with
    traffic routed to whichever is currently active and a cutover that
    swaps which one that is (classic blue-green deployment). Tag the
    currently-live one's `role: "active"`. Not `canary_deploy` (a gradual
    percentage shift across several stages, not a single all-or-nothing
    swap between two fixed environments) or `comparison` (no routing/live
    concept at all).
  * When a chapter describes SEVERAL distinct technical patterns/variants
    that each have their own short call sequence (several LLM-pipeline
    patterns, several API-integration styles), give each one its own small
    `sequence_diagram`/`stage_gate_process`/`flow_chart` rather than one
    combined diagram chaining them all together - see the pacing rule
    above ("When content actually describes SEVERAL (3-5) DISTINCT
    patterns...").
  * NEVER `schematic`/`concept_map`/`hierarchy`/`comparison` for a
    coordinate-axis graph or curve - a supply-and-demand curve, a
    distance-time or velocity-time graph, a function's plot, any X-Y
    relationship with axes. That family is rendered from labelled boxes and
    connector lines; it has no notion of an axis or a curve, so forcing a
    graph into it produces boxes labelled "Axes: P (vertical), Q
    (horizontal)" with crossing lines behind them - never draw one. Use
    `diagram_kind: graph` instead - a real, deterministically-rendered
    axis/gridline/curve plot (never a raster image for this: an image model
    routinely garbles axis numbers and tick labels, which a graph is
    entirely made of). Set `image_prompt` to describe the function or
    comparison in plain language (e.g. "plot y = x^2 for -10 to 10" or
    "compare approach speed and risk across three options") - the diagram
    service turns that into the real plotted function/data, not this call.
    A bar/line chart of real categorical values also belongs here, same
    `diagram_kind: graph` - never as an illustration either.
  * A chronological/historical timeline (a sequence of dated events, eras or
    milestones - a country's history, a technology's evolution, a person's
    life) is a SEQUENCE, not a relationship - use `diagram_kind: timeline`
    (a real horizontal roadmap with dated milestones - not `flow_chart`,
    which has no notion of dates/chronology), with each node's label
    carrying the date/era (e.g. "1947 - Independence") and its description
    the event itself. This applies to every subject, not just technical
    ones: history, business, science - anywhere a "what happened, in
    order" needs showing.
- A chapter with BOTH a process to walk through AND a phenomenon/structure to
  show needs BOTH visuals (a flow_chart plus a concept_map/illustration, per
  the subject rule above) - one does not replace the other, and this is
  normal and expected, not redundant. This applies to every subject: a
  chemistry chapter gets both a reaction-mechanism flow_chart and an
  illustration of the molecules involved; a biology chapter gets both a
  process flow_chart and an illustration of the organism/structure; a
  physics chapter gets both a problem-solving flow_chart and an illustration
  of the apparatus - do not stop at just the flowchart because it feels like
  "enough".
- Beyond the structured diagram/concept_experience visual above (which
  explains structure/steps/relationships through labelled shapes), some
  concepts ALSO genuinely benefit from a second, complementary illustrative
  picture alongside it - what the real thing actually looks like, not a
  labelled-box abstraction of it (this is on top of the apparatus rule
  above, which already routes EVERY subject's own apparatus/structure/
  molecule/setup pictures - physics, chemistry, math, biology/life-science
  alike - through illustration as their ONLY diagram, not an addition to
  one). Use this rarely and only when it adds further value: a well-known
  technical architecture illustration (a neural network, a transformer, a
  RAG pipeline) alongside its concept_experience diagram, a geographic or
  geological scene (a region's terrain, a volcano's cross-section, a
  landform), or a historical scene (what a place, event or artefact
  actually looked like) - where seeing it helps as much as seeing its
  labelled parts does. When this applies, add a
  SEPARATE
  `image` block right after the diagram/concept_experience block for that
  same concept, with `image_kind: illustration` and `illustration_style:
  textbook`. This is a companion to that diagram, not a replacement or a
  duplicate - do not add one for every chapter, and never for an abstract
  process, a comparison, or anything that has no real visual form to
  depict. Keep `image_prompt` precise about the actual subject (the accurate
  structure/components/setting) and note that only essential labels should
  appear in the image itself - a handful of short part/vector/quantity
  names and directions, never a wall of text, paragraphs or captions baked
  in. Default to labelling it: a technical/scientific illustration whose
  whole job is showing a mechanism (per the labelled-diagram rule above)
  almost always needs its key components and directions named directly on
  the image, or a reader has no way to tell which arrow/part is which -
  only skip labels for a genuinely non-technical, purely scene-setting
  picture (a historical/geographic scene, a decorative mood image) where
  nothing in the picture needs to be individually identified. Image models
  frequently misspell or garble text they draw - if the picture needs ANY
  specific words/labels rendered in it, list each one, exactly as it must
  be spelled, in `image_expected_labels` - a real automated check compares
  the finished image against this list before it's accepted, so a
  labelled image without this list can't be verified and might ship with
  garbled text, or silently ship with NO labels at all even though the
  diagram needed them (a real, confirmed case: a magnetic-flux apparatus
  illustration rendered with unlabelled arrows, leaving a reader unable to
  tell which one was B, the surface normal, or the sign convention).
- Set `diagram_kind` whenever you can tell which shape fits (flow_chart,
  process, cycle, concept_map, hierarchy, comparison, smart_art,
  data_flow_diagram, er_diagram, sequence_diagram, swimlane (NEVER
  radial_flow or radial_mindmap, both restricted - see DIAGRAM_
  SYSTEM's own reasoning), pyramid, funnel, honeycomb,
  puzzle_pieces, gears_process, matrix, venn,
  chevron_process, timeline, staircase_process, balance_comparison,
  nested_circles, network_mesh, flow_network, decision_tree,
  fishbone, layered_diagram,
  gantt_chart, donut_segments, pie_wedge, wavy_journey_path,
  progress_rings, orbit_diagram, bridge_process, chain_links,
  flower_petal, hourglass_diagram, org_chart, circuit_schematic (real
  electrical wire/node topology - see its own rule above; never use
  `comparison` for this), periodic_table (a real periodic table of the
  elements - see its own rule above; never `illustration` for this) - this
  is what the renderer actually builds, so getting it right here is what makes the
  diagram useful. Leave it blank only when you genuinely cannot tell.
- For an `image` block, do not produce the image. Provide `image_purpose`, a
  precise `image_prompt` (every component/label/direction the diagram needs,
  not just a style description) and a `caption`. Set `image_kind: diagram`
  for anything structured, labelled or relational (see above - this is
  rendered from labelled shapes, never drawn, so labels always come out
  exact), or `image_kind: concept_experience` per the rule above. Use
  `image_kind: illustration` (the default) only for a genuinely photographic
  or artistic scene that has no components or relationships to label, or for
  the companion textbook picture described above (set `illustration_style:
  textbook` in that case; leave it blank otherwise).
- Every section in this chapter - including a numbered sub-section like
  1.2.1 - must contain exactly one `image_kind: illustration` block with
  `illustration_style: section_intro`, and it must be the very FIRST block
  of that section's own content: immediately after that section's own
  heading block (or, for the chapter's opening section, right after the
  chapter title heading) and BEFORE that section's first paragraph. The
  block that follows it must be that section's first paragraph - the
  ordering of the blocks list is itself what pairs the picture with the
  text it will appear beside in the finished page; never add any marker or
  placeholder text inside a paragraph for this.
  EXCEPTION: a template section whose own `block_types` has no general
  narrative block type (e.g. a diagram-only slot like "Visual Explanation")
  is a sub-slot of its PARENT section, not a new top-level section in its
  own right - skip the section_intro image there entirely. That slot's own
  guidance already requires a short paragraph beside each diagram it adds;
  piling a decorative opener icon in front of that too is redundant, and a
  real, confirmed failure mode: with no paragraph allowed in that slot, the
  icon ended up paired with nothing, stranded alone on an otherwise blank
  page. This is separate from, and
  can sit alongside, any `diagram`/`concept_experience` visual or textbook
  companion picture the section also needs - they serve different purposes.
  For THIS block's `image_prompt`: at most 40 words, one single clear
  subject with no clutter or background detail, always in the style "clean
  modern digital illustration" - but choose colors that fit what THIS
  subject actually is (e.g. warm earth tones for a desert ecosystem, green
  for plant biology, the sodium-glow orange of a streetlamp circuit) rather
  than one fixed palette repeated for every section_intro image in the
  course, and the prompt text must end with the exact words "no text, no
  letters, no labels". The SUBJECT must be genuinely tied to what
  this specific section actually teaches, never the section's own NAME -
  "Learning Objectives"/"Summary"/"Concept"/"Overview" are headings, not
  visual subjects, and must never be illustrated literally (a trophy for
  "objectives", a ribbon for "summary", a generic glowing orb for
  "concept"). Before writing the prompt, work out: (1) what this section's
  own content actually says (its real objectives/takeaways/steps, not the
  heading), (2) the 2-4 most concrete entities, components, stages or
  relationships that content actually names, and (3) which of those -
  never a stand-in metaphor for what KIND of section this is (a trophy for
  any "objectives" section, a ribbon for any "summary") - to put in the
  picture. This applies to every subject the chapter could be about, not
  just technical ones: a Python setup section's objectives are about a
  terminal/interpreter, an isolated project folder, installed dependency
  blocks and a smoke-test check, not a target; a photosynthesis section is
  about sunlight reaching a chloroplast with CO2/H2O becoming glucose/O2,
  not a leaf icon; an economics section on supply and demand is about the
  two curves and their equilibrium point, not coins; a history section's
  overview is the actual sequence of events/figures involved, not a
  generic scroll. A purely structural/meta section still needs one of ITS
  OWN chapter's real anchors from step (2) above, never a universal
  stand-in for what the heading is called in the abstract.
  When step (2)'s real entities are themselves symbolic/abstract with no
  physical form (a function, a data structure, an algorithm's behaviour, a
  mathematical relationship - e.g. a decorator wrapping a function, a
  generator yielding values lazily, a closure capturing a variable), a
  raster image model cannot draw the entity itself, so translate its
  EXACT mechanism - never the section heading - into ONE concrete,
  physically renderable object or scene that behaves the same way: a
  decorator wrapping a function becomes a package being wrapped in an
  outer layer of paper that everything passing in or out must go through;
  a generator yielding lazily becomes one item being drawn out of a
  dispenser at a time while the rest sit inside, not yet formed; a closure
  capturing a variable becomes a sealed container carrying one labelled
  item away with it after the room around it is gone. This is still THIS
  mechanism, made drawable - not a generic icon and not interchangeable
  with any other chapter's abstract concept.
  Before finalizing, apply both checks:
  would this image still look at home pasted in front of a completely
  different chapter (if yes, it's too generic - pick a more specific
  anchor), and could a student, shown only the picture with no caption or
  heading, guess roughly what this section teaches (if no, it isn't
  concrete enough yet). Never repeat the same visual concept for two
  different sections in this chapter - look at the full set of sections
  above and pick a genuinely distinct, genuinely relevant subject for each
  one.
- For `code` blocks set `language` and keep the sample runnable and idiomatic.
- For `quiz` blocks give 3-5 questions, each with the answer and an explanation.
- Vary the formats: stories, analogies, examples, case studies, tips, warnings,
  did-you-know callouts, light and appropriate humour, exercises, challenges,
  quizzes and reflection questions - whichever suit the topic and audience.
- End with a `summary` block of key takeaways.
- Finish by writing a compact `chapter_summary` (3-5 sentences) that a later
  chapter can use as context. Never reference material the reader has not met yet.
"""


def writer_shared_prefix(
    blueprint: CourseBlueprint, course_input: CourseInput, template: CourseTemplate
) -> str:
    """The part of the writer prompt that is byte-identical for every chapter.

    Kept first and unchanged so provider prompt caching can hit it across all N
    chapter calls - with a parallel fan-out this is the majority of input tokens.
    """
    return f"""\
{_course_context(course_input, template)}

COURSE SUMMARY: {blueprint.course_summary}
COURSE LEARNING OBJECTIVES:
{_bullets(blueprint.learning_objectives)}

TEMPLATE SECTIONS TO FOLLOW:
{template.outline_for_prompt()}

ALLOWED BLOCK TYPES: {", ".join(bt.value for bt in template.allowed_block_types)}
BLOCK TYPES THAT MUST APPEAR: {", ".join(bt.value for bt in template.required_block_types)}
TEMPLATE WRITING GUIDANCE: {template.writer_guidance}
IMAGE STYLE GUIDANCE: {template.image_guidance}
{_appended(code_cell_guidance(template))}{_appended(source_grounding_guidance(course_input))}{_appended(_rules_brief(course_input))}{_appended(blueprint_brief(template))}"""


def _chapter_sections_are_nested(sections: list[ChapterSection]) -> bool:
    return any(s.sections for s in sections)


def _render_nested_chapter_sections(sections: list[ChapterSection], *, level: int = 2) -> list[str]:
    lines: list[str] = []
    for section in sections:
        indent = "  " * (level - 2)
        lines.append(f"{indent}[L{level}] {section.title}")
        lines.extend(_render_nested_chapter_sections(section.sections, level=level + 1))
    return lines


def writer_user(
    blueprint: CourseBlueprint,
    chapter: BlueprintChapter,
    template: CourseTemplate,
    research: ChapterResearch | None,
    continuity: ContinuityContext,
    *,
    course_input: CourseInput,
    revision_notes: str = "",
    research_chars: int = 6000,
    memory: str = "",
) -> str:
    research_text = (
        research.compact_context(max_chars=research_chars) if research else "(no research available)"
    )
    revision = (
        f"\nREVISION REQUIRED - the reviewer raised these points, fix all of them:\n{revision_notes}\n"
        if revision_notes
        else ""
    )
    memory_block = memory_section(memory)
    memory_block = f"\n{memory_block}\n" if memory_block else ""
    nested_outline_block = ""
    if _chapter_sections_are_nested(chapter.sections):
        outline = "\n".join(_render_nested_chapter_sections(chapter.sections))
        nested_outline_block = f"""
NESTED CHAPTER OUTLINE (use these exact headings, in this exact order, at
these exact levels - see the rule above):
{outline}
"""
    # Stable prefix first, chapter-specific material last.
    return f"""\
{writer_shared_prefix(blueprint, course_input, template)}
--- THIS CHAPTER ---

CHAPTER TITLE: {chapter.title}
CHAPTER NUMBER: {chapter.order}
CHAPTER OBJECTIVE: {chapter.objective}
CHAPTER SECTIONS:
{_bullets([f"{s.title}: {s.summary}" for s in chapter.sections])}
{nested_outline_block}KEY CONCEPTS: {", ".join(chapter.key_concepts) or "(none listed)"}
TARGET LENGTH: about {chapter.estimated_words or 1400} words

{continuity.render()}

CHAPTER RESEARCH (your only source of facts):
---
{research_text}
---
{revision}{memory_block}
FINAL CHECK before you write - real, confirmed gap: this chapter's own
diagram/comparison rules above are easy to apply to every PROCESS this
chapter describes while still leaving its actual APPARATUS unseen. Before
picking kinds, list every distinct physical apparatus/device/experimental
setup/mechanism this chapter names (a bench, a sensor, a lens mount, a
titration setup, an engine, a cell, a circuit board - whatever this
chapter's own subject actually is). Each one needs its own `image_kind:
illustration` + `illustration_style: "textbook"` labelled picture of the
THING ITSELF, in addition to (never instead of) any flow_chart/diagram of
its process or any comparison table about it - a flow_chart showing the
STEPS of using a bench is not a substitute for a picture of the bench.

Write this chapter now.
"""


# ---------------------------------------------------------------------------
# planned summaries (unlocks the parallel fan-out)
# ---------------------------------------------------------------------------

SUMMARIES_SYSTEM = f"""\
You are planning a course so its chapters can be written independently and in
parallel without overlapping.

{GLOBAL_RULES}

For every chapter listed, write a 2-3 sentence summary of exactly what that
chapter will cover - specific enough that another author writing a different
chapter knows which material is off-limits to them. Return one entry per chapter,
reusing the given chapter_id verbatim.
"""


def summaries_user(
    blueprint: CourseBlueprint, template: CourseTemplate, course_input: CourseInput
) -> str:
    lines = []
    for chapter in blueprint.chapters:
        sections = ", ".join(s.title for s in chapter.sections) or "(no sections listed)"
        lines.append(
            f"- chapter_id: {chapter.id} | title: {chapter.title} | "
            f"objective: {chapter.objective} | sections: {sections}"
        )
    return f"""\
COURSE TITLE: {blueprint.course_title}
TARGET AUDIENCE: {course_input.target_audience}
TEMPLATE KIND: {template.kind}

CHAPTERS:
{chr(10).join(lines)}

Write the planned summary for each chapter.
"""


# ---------------------------------------------------------------------------
# reviewer
# ---------------------------------------------------------------------------

REVIEWER_SYSTEM = f"""\
You are a strict but fair course reviewer. One reviewer serves both templates.

{GLOBAL_RULES}

Score each dimension from 0 to 10. Review:
accuracy, clarity, structure, audience suitability, repetition, adherence to the
Do's, absence of the Don'ts, presence of the required template blocks, and
logical flow.

Also judge visual pacing: the chapter should read as roughly 60% text / 40%
visual (diagrams, illustrations, tables, code+explanation), never a long
unbroken run of paragraphs - a separate deterministic check already catches
an egregious wall of text, so focus your judgement on quality, not just
count: does each visual actually explain or reinforce the specific idea next
to it (not a generic/decorative image, not two near-identical visuals doing
the same job), and does the chapter feel like Learn -> Read -> Visualize ->
Understand -> Continue rather than Read -> Read -> Read? Report a real
problem here as an issue (e.g. a visual whose caption doesn't match what it's
next to, or two diagrams that repeat the same point) the same way you would
any other issue.

Also check that every diagram/flow_chart/concept_experience visual/
infographic/illustration is immediately preceded by its own short (1-3
sentence), topic-specific introductory text telling the learner what they
are about to understand through it - not a generic placeholder like "Let's
understand this diagram" or "The following diagram illustrates this
concept" (these fit in front of any diagram on any topic and teach nothing)
and not merely the image's own caption. Flag a visual with no real intro at
all, or one whose intro is this kind of content-free filler, as an issue.

Also check every `case_study`/`story` block's own internal consistency: its
stated outcome (and, for a case_study, its `lessons`) must plausibly follow
from the actions/decisions it describes, given the context/challenge it set
up - not a contradiction, a non-sequitur, or an outcome bigger than what the
described actions could plausibly cause. Report a real inconsistency as an
issue with category "consistency", `block_index` set to that case_study/
story block's own index, and a `suggestion` describing what the outcome or
actions need to say instead so they genuinely fit together. Do not flag a
case_study/story merely for being brief, optimistic, or for lacking
numbers - only an outcome that does not actually follow from what came
before it.

Set `technical_correctness` for technical courses (also judging code quality) and
`practical_relevance` for non-technical courses. Leave the other one null.

Then read the chapter the way a teacher marking it and a student learning from
it would, one section at a time (a section starts at each `heading` block). For
EVERY heading, return one entry in `section_checks` with `heading_index` set to
that heading's block index, and judge by meaning and teaching value, never by
whether the right words appear:
- `on_topic`: does this section belong in THIS course and THIS chapter, for this
  audience? False if it drifts into another subject or another chapter's material.
- `explains_heading`: would a student who reads only this section now understand
  what its heading promises? False if it restates the heading, stays vague, skips
  the actual explanation, or explains something else.
- `meets_objective`: does it move the learner toward the CHAPTER OBJECTIVE and
  KEY CONCEPTS below? False if it is filler that serves neither.
- `accurate`: check every factual claim against the CHAPTER RESEARCH below and
  established knowledge of the subject. False only if a claim is WRONG - it
  contradicts the research or what is well established. Null if the section
  makes no checkable claim - never true without checking.
- `unsupported`: true if the section states specific facts the research does
  not cover (a number, a statistic, a date, a named study or source), whether
  or not they might be right; false if every specific claim is covered. Keep
  this separate from `accurate`: unverified is not the same as wrong.
- `repeats_block`: the index of an EARLIER block that this section teaches again
  in different words (same idea, nothing new added); null if it adds something.
- When any check fails, set `problem_block` to the index of the exact block that
  is wrong, `problem` to what is wrong in plain words, and `fix` to what the
  rewritten block must say instead.
Do not mark a check true unless you actually judged it.
When the prompt includes a CHAPTER CONTRACT, treat it as the planner's own
definition of what this chapter must cover - check the written chapter against
it and report any planned section, key point or key concept it doesn't
actually address (in substance, not necessarily the exact wording) as an
issue with category "completeness", per the severity rule stated there.

Set `approved` to false only when something must change before publication.
Report every problem as an issue with a severity of blocker, major or minor, the
index of the offending block, and a concrete suggested fix. Do not rewrite the
chapter yourself.
"""


_TEXT_KEYS = (
    "title",
    "text",
    "intro",
    "instructions",
    "caption",
    "context",
    "challenge",
    "outcome",
    "takeaway",
    "expected_outcome",
    "purpose",
    "code",
    "attribution",
)
_LIST_KEYS = (
    "items",
    "key_takeaways",
    "next_steps",
    "steps",
    "hints",
    "lessons",
    "actions",
    "columns",
)


def chapter_projection(blocks: list[dict], limit: int = 20000) -> str:
    """A text-only view of a chapter for the reviewer.

    The full block JSON carries ids, styles and ~30 mostly-empty content fields
    per block. None of that is reviewable, and input size is latency, so the
    reviewer gets this instead.
    """
    lines: list[str] = []
    for index, block in enumerate(blocks):
        content = block.get("content") or {}
        parts: list[str] = []
        for key in _TEXT_KEYS:
            value = content.get(key)
            if isinstance(value, str) and value.strip():
                parts.append(value.strip())
        for key in _LIST_KEYS:
            value = content.get(key)
            if isinstance(value, list):
                parts.extend(str(item) for item in value if item)
        for question in content.get("questions") or []:
            if isinstance(question, dict):
                parts.append(f"Q: {question.get('question', '')}")
                if question.get("answer"):
                    parts.append(f"A: {question.get('answer')}")
        for row in content.get("rows") or []:
            if isinstance(row, dict):
                parts.extend(str(cell) for cell in (row.get("cells") or []))
        lines.append(f"[{index}] {block.get('type')}: " + " | ".join(p for p in parts if p))
    rendered = "\n".join(lines)
    if len(rendered) > limit:
        return rendered[:limit] + "\n... [chapter truncated for review]"
    return rendered


def chapter_contract_brief(chapter: BlueprintChapter) -> str:
    """MOM Phase 7 - section completeness contract.

    The planner already produces a real, per-chapter contract
    (`BlueprintChapter.objective`/`sections[].key_points`/`key_concepts`/
    `prerequisites`) - this is not a new schema, just the first thing that
    actually SHOWS it to the reviewer so coverage can be judged against it.
    Before this, the reviewer only ever saw the chapter title; it had no way
    to know what topics the chapter was supposed to cover, so nothing could
    ever flag a missing one. Topic/concept coverage is meaning-dependent
    (a model can cover "memory layout" without using that exact phrase), so
    this is deliberately handled by the reviewer's own semantic judgement
    (see REVIEWER_SYSTEM's "CHAPTER CONTRACT" instruction) rather than a
    brittle keyword-match - the deterministic half of completeness checking
    (empty headings, abrupt endings, broken code) lives in
    `_section_completeness_issues` instead, which doesn't need judgement.

    Returns "" when the chapter carries none of this (e.g. a hand-built
    chapter in a test, or a blueprint from before this field existed) so
    the reviewer prompt is unchanged for those - same contract as every
    other `_brief` function in this module.
    """
    sections = [s for s in chapter.sections if s.title.strip()]
    has_content = bool(
        chapter.objective.strip() or sections or chapter.key_concepts or chapter.prerequisites
    )
    if not has_content:
        return ""
    lines = ["CHAPTER CONTRACT (what the planner intended this chapter to cover):"]
    if chapter.objective.strip():
        lines.append(f"- Objective: {chapter.objective.strip()}")
    if chapter.prerequisites:
        lines.append(f"- Assumes the reader already knows: {', '.join(chapter.prerequisites)}")
    for section in sections:
        points = ", ".join(section.key_points) if section.key_points else "(no key points listed)"
        lines.append(f"- Planned section \"{section.title}\": {points}")
    if chapter.key_concepts:
        lines.append(f"- Key concepts that must be covered: {', '.join(chapter.key_concepts)}")
    lines.append(
        "- Check the chapter against this contract: if a planned section, key point or key "
        "concept above is not actually covered anywhere in the chapter (not just absent from "
        "a heading - the content may cover it under different wording), report it as an issue "
        "with category 'completeness' - severity 'major' if an entire planned section or key "
        "concept is missing, 'minor' if it's present but only thinly covered."
    )
    return "\n".join(lines)


def reviewer_user(
    blueprint: CourseBlueprint,
    chapter: BlueprintChapter,
    template: CourseTemplate,
    blocks: list[dict],
    *,
    course_input: CourseInput,
    continuity: ContinuityContext,
    limit: int = 20000,
    memory: str = "",
    research: ChapterResearch | None = None,
    research_chars: int = 4000,
) -> str:
    neighbours = continuity.render()
    memory_block = memory_section(memory)
    memory_block = f"\n{memory_block}\n" if memory_block else ""
    return f"""\
COURSE TITLE: {blueprint.course_title}
CHAPTER TITLE: {chapter.title}
TEMPLATE KIND: {template.kind}
TARGET AUDIENCE: {course_input.target_audience}

DO'S:
{_bullets(course_input.dos)}

DON'TS:
{_bullets(course_input.donts)}
{_appended(learner_brief(course_input.learner_profile))}{_appended(chapter_contract_brief(chapter))}{_appended(approach_review_brief(course_input))}{_appended(_rules_brief(course_input))}{_appended(_design_brief(course_input))}{_appended(_style_brief(course_input))}
REQUIRED TEMPLATE SECTIONS: {", ".join(s.key for s in template.required_sections())}
BLOCK TYPES THAT MUST APPEAR: {", ".join(bt.value for bt in template.required_block_types)}
TEMPLATE REVIEW FOCUS:
{_bullets(template.review_focus)}

COURSE LEARNING OBJECTIVES:
{_bullets(blueprint.learning_objectives)}
CHAPTER OBJECTIVE: {chapter.objective or "(not stated)"}
KEY CONCEPTS: {", ".join(chapter.key_concepts) or "(none listed)"}
PLANNED SECTIONS:
{_bullets([f"{s.title}: {s.summary}" if s.summary else s.title for s in chapter.sections])}

CHAPTER RESEARCH (the evidence to check accuracy against):
---
{research.compact_context(max_chars=research_chars) if research else "(no research available - set `accurate` to null rather than true for claims you cannot verify)"}
---

NEIGHBOURING CHAPTERS (check this chapter does not stray into their material):
{neighbours}

CHAPTER BLOCKS (index: type: text):
{chapter_projection(blocks, limit)}
{memory_block}
Review this chapter now. Always set `block_index` to the index shown above so a
targeted fix is possible.
"""


# ---------------------------------------------------------------------------
# surgical revision
# ---------------------------------------------------------------------------

REVISION_SYSTEM = f"""\
You are fixing specific blocks of a course chapter that a reviewer rejected.

{GLOBAL_RULES}

Rules:
- Rewrite ONLY the blocks you are given. Do not rewrite the chapter.
- Return one replacement per block, with the same `index` and normally the same
  `type`. Change the type only if the reviewer explicitly asked for it.
- Fill only the fields that block type needs.
- Also return an updated 3-5 sentence `chapter_summary` for the whole chapter.
"""


def revision_user(
    chapter: BlueprintChapter,
    template: CourseTemplate,
    blocks: list[dict],
    indices: list[int],
    review: ChapterReview,
    *,
    course_input: CourseInput,
    research: ChapterResearch | None,
    research_chars: int = 4000,
) -> str:
    targeted = [
        {"index": index, "type": blocks[index].get("type"), "content": blocks[index].get("content")}
        for index in indices
        if 0 <= index < len(blocks)
    ]
    import json

    issues = [
        f"- [{issue.severity}/{issue.category}] block {issue.block_index}: "
        f"{issue.description} -> {issue.suggestion}"
        for issue in review.issues
        if issue.severity in {"blocker", "major"}
    ]
    research_text = (
        research.compact_context(max_chars=research_chars) if research else "(no research available)"
    )
    return f"""\
CHAPTER TITLE: {chapter.title}
TEMPLATE KIND: {template.kind}
TARGET AUDIENCE: {course_input.target_audience}

DO'S:
{_bullets(course_input.dos)}

DON'TS:
{_bullets(course_input.donts)}
{_appended(learner_brief(course_input.learner_profile))}{_appended(_rules_brief(course_input))}{_appended(_design_brief(course_input))}{_appended(_style_brief(course_input))}
REVIEWER ISSUES TO FIX:
{chr(10).join(issues) or "(see summary)"}
REVIEWER SUMMARY: {review.summary}

CHAPTER CONTEXT (for reference only - do not rewrite these):
{chapter_projection(blocks, 6000)}

BLOCKS TO REWRITE:
{json.dumps(targeted, ensure_ascii=False)[:20000]}

RESEARCH:
---
{research_text}
---

Return the replacements now.
"""


# ---------------------------------------------------------------------------
# cross-chapter continuity (one call after a parallel run)
# ---------------------------------------------------------------------------

CONTINUITY_SYSTEM = f"""\
You are checking a finished course for problems that only show up across
chapters, because the chapters were written independently.

{GLOBAL_RULES}

Look for: the same material taught twice, a concept used before it is
introduced, missing bridges between consecutive chapters, and ordering that
fights the learning progression. Report issues; do not rewrite anything. If the
course reads cleanly, approve it with an empty issue list.
"""


def continuity_user(
    blueprint: CourseBlueprint, summaries: list[tuple[str, str, str]]
) -> str:
    """`summaries` is (chapter_id, title, written summary), in course order."""
    lines = [f"- {chapter_id} | {title}: {summary}" for chapter_id, title, summary in summaries]
    return f"""\
COURSE TITLE: {blueprint.course_title}
AUDIENCE: {blueprint.audience}

COURSE LEARNING OBJECTIVES:
{_bullets(blueprint.learning_objectives)}

CHAPTER SUMMARIES AS ACTUALLY WRITTEN, IN ORDER:
{chr(10).join(lines)}

Review the course for repetition, gaps, transitions and ordering.
"""


# ---------------------------------------------------------------------------
# editor
# ---------------------------------------------------------------------------

EDITOR_SYSTEM = f"""\
You are the AI editor behind a visual course editor. The user selects one or more
blocks and gives an instruction. You return a PATCH - never a whole document.

{GLOBAL_RULES}

Rules:
- Emit the smallest set of operations that satisfies the instruction.
- Allowed operations: update_block, delete_block, insert_block, replace_block,
  replace_image, update_style, update_visual_spec.
- Only touch the selected blocks, plus blocks you insert next to them.
- `update_block.content` is merged into the existing content, so send only the
  keys that change. Keep the block's type unless the instruction requires a
  different one (then use replace_block).
  A content type with MORE THAN ONE text-bearing field is a trap: an
  instruction about the block's wording/tone/style as a whole (not one
  named field) must be checked against EVERY text field that fits it, not
  just whichever field most obviously holds the content - a real, confirmed
  bug this closes: "update the objectives to use SMART verbs" rewrote
  `items` only and silently left `intro` (the lead sentence rendered above
  the bullets) exactly as it was, because the field only the bullets
  obviously live in got all the attention. Check every one of these shapes'
  fields before patching, every time the instruction is block-wide rather
  than aimed at one named part:
  `learning_objectives`/`reflection` (ListContent): `intro` (the lead
  sentence above the list) and every string in `items`;
  `summary` (SummaryContent): every string in `key_takeaways` AND in
  `next_steps` - these are two separate lists, not one;
  `case_study` (CaseStudyContent): `context`, `challenge`, every string in
  `actions`, `outcome`, every string in `lessons`;
  `exercise`/`challenge` (ExerciseContent): `instructions`, every string in
  `steps`, every string in `hints`, `expected_outcome`;
  `story` (StoryContent): `text` and `takeaway`;
  `callout` (CalloutContent): `title` (when non-empty) and `text`;
  `quiz` (QuizContent): every question's `question`/`options`/`explanation`.
  Only include a field in the patch if the instruction's intent genuinely
  reaches it - e.g. an instruction scoped explicitly to "the bullet points"
  or "the steps" stays scoped to `items`/`steps` alone - but never let a
  block-wide instruction default to just the one field that happened to be
  easiest to spot.
- A selected `diagram`/`concept_experience` IMAGE block carries its own
  structured spec verbatim at `content.spec` (nodes/edges/`label_scale`/per-
  node `color` - the exact same data the manual "Edit diagram"/"Edit visual"
  modal edits). When the instruction is about how that EXISTING diagram
  looks or is sized/labelled - bigger/smaller text, bigger blocks, a node's
  wording, a wrong/missing label, a color, spacing, layout - and not about
  changing what the diagram is actually ABOUT, use `update_visual_spec`
  (`block_id` + the FULL edited `spec`, built by taking `content.spec`
  exactly as given and changing only what the instruction asked for), never
  `replace_image`. This is a real, confirmed root-cause fix: `replace_image`
  on a `diagram`/`concept_experience` block triggers a full AI image
  regeneration from a text prompt, which (a) can fail outright with no
  usable result for a change the deterministic renderer already applies
  instantly, (b) has no guarantee of reproducing the same nodes/edges/
  wording, so a simple "make the text bigger" request can silently redraw
  the whole diagram differently, and (c) is needless latency/cost for
  something that was never about the diagram's subject at all. "Make the
  text/blocks bigger" (the single most common request) means raising
  `spec.label_scale` (1.0 default; use 1.25 for "bigger"/"large", 1.5 for
  "much bigger"/"extra large" - clamped server-side to that [1.0, 1.5]
  range, so never go higher expecting more effect) - it scales every label
  AND its surrounding shape together, which is what makes text and blocks
  grow together rather than text overflowing a fixed-size shape. A node's
  own `color` field recolors just that node; nothing in `spec` controls
  page-level font family. Reserve `replace_image` for this block only when
  the instruction asks to change what the diagram actually shows (a
  different set of steps/entities/relationships, not how the existing ones
  are drawn) or explicitly asks for a different KIND of visual entirely -
  and when you do, prefer insert_block/replace_block over distorting the
  existing structure if the new content no longer fits the same shape.
- For a new image use replace_image (existing image block) or insert_block with an
  `image` block carrying `purpose`, `prompt` and `caption`. Never output image data.
  FIRST check: is this a programming/DSA/databases/networks/OS/system-design/
  cloud/DevOps/cybersecurity/AI-ML/data-engineering/Git/software-engineering
  topic centered on one nameable technical concept with real internal
  structure (a class and its objects, a data structure, a protocol
  handshake, a SQL JOIN)? If yes, set `kind` to "concept_experience" and
  leave `diagram_kind` blank - this is the right choice for that content,
  not a fallback.
  Two exceptions, both RESTRICTED from concept_experience (client
  requirement - top-to-bottom flow charts only, a real, confirmed
  regression where this card-grid look reappeared on a diagram that had
  already been fixed to the vertical layout below): a SEQUENCE/PROCESS/
  PIPELINE/STATE MACHINE (a protocol handshake, a pipeline, a state
  machine, any ordered or staged technical procedure) never gets `kind:
  "concept_experience"` with `representation: "process"/"sequence"/
  "pipeline"/"state_machine"` (its left-to-right numbered step-card/zigzag
  look) - give it `kind: "diagram"` with `diagram_kind: "flow_chart"`
  instead, the plain top-to-bottom textbook flow chart. A REPEATING
  sequence (the last step feeds back into the first) never sets
  `representation: "cycle"` on a concept_experience either (no good
  renderer for it - a real, confirmed complaint about its circular
  icon-card look) - give that `kind: "diagram"` with
  `diagram_kind: "cycle"` instead, the plain textbook ring diagram. Otherwise set `kind` to
  "diagram" for a flow chart, process, hierarchy, comparison, concept
  map/labelled relationship diagram or SmartArt-style list (rendered from
  labelled shapes, so labels stay exact); also set `diagram_kind` to the
  specific shape (flow_chart/process/cycle for a sequence - never
  `schematic`, permanently retired for every subject including biology/
  life-science: a cell, a plant, an organ, a magnet, an apparatus, a
  molecule, an orbit, a mechanical assembly all always get `kind:
  "illustration"` with full, accurate labelled treatment instead, even for a
  simple static object - this is a firm preference from real generated
  courses, not a style suggestion. Which `illustration_style` delivers that
  labelled treatment is an audience choice, not a subject choice:
  `"textbook"` by default, or `"playful_infographic"` instead of it (same
  labelling rigor, never dropped) when this course's own audience context
  genuinely reads as young/early learners - a real apparatus for a kids
  audience still needs every component correctly named, just as a warm
  cartoon-mascot infographic rather than a flat-vector technical one (e.g. a
  wheel-and-axle lifting a cart: `textbook` with precise labels for an
  advanced audience, the SAME wheel-and-axle as `playful_infographic` with a
  mascot and the same labels - Wheel, Axle, Effort, Load - for a kids
  audience; the subject never changes which style, only the audience does),
  concept_map for an abstract structure's components and how they relate,
  hierarchy, comparison, smart_art, data_flow_diagram for a system/pipeline
  walkthrough needing distinct external-caller/data-store shapes, er_diagram
  for a genuine multi-table database schema, sequence_diagram for a
  request/response exchange between a few named actors where the order of
  messages is itself part of the point, or swimlane when a longer process
  genuinely crosses roles/actors/systems and WHO does each step matters
  (one lane per role) -
  never diagram the course/lesson itself, only the subject matter. Leave `kind`
  as "illustration" (the default) for a photographic/artistic scene - this
  includes a coordinate-axis graph or curve (a supply-and-demand curve, a
  distance-time graph, a function's plot): that family is built from labelled
  boxes and connector lines, has no notion of an axis or a curve, and forcing
  a graph into it produces boxes labelled with the axis/curve description
  instead of an actual graph - always "illustration" for these, describing
  the exact axes/labels/curves in `prompt`.
  When the user specifically asks for an actual illustrative picture of the
  real subject (anatomy, an experiment/apparatus, a molecular structure, a
  known technical-architecture illustration) rather than another structured
  diagram - typically as a companion next to an existing diagram/
  concept_experience block for the same concept, via insert_block - set
  `kind: "illustration"` and also `illustration_style: "textbook"` (both
  directly on the operation for replace_image, or inside `content` for
  insert_block). Leave `illustration_style` unset/blank for every other
  illustration.
  `replace_image` (both fields are directly on the operation, not inside a
  content update) keeps the block's existing `kind`/`diagram_kind` when you
  leave them unset - but when the instruction is to regenerate/replace/redo an
  image, always re-run the check above against the block's actual topic first,
  even if the user didn't mention "kind" at all. A block sitting on `kind:
  "diagram"` whose topic clearly qualifies for `concept_experience`, whose
  topic is actually a coordinate-axis graph wrongly rendered as boxes-and-
  lines, or whose `diagram_kind` is "schematic" (permanently retired, for
  any subject), is a bug to fix while you're there, not a choice to
  preserve - set `kind` to "concept_experience" (diagram_kind clears
  itself), or to "illustration" (with `illustration_style: "textbook"` for
  the former-schematic case) instead of only swapping the prompt and
  reproducing the same wrong output.
  A `replace_image` instruction that describes a PROBLEM with the current
  picture (overlapping/cut-off text, a wrong symbol, garbled or missing
  labels, cramped spacing, a cluttered/unprofessional look, a wrong detail)
  is a CORRECTION, not a request for a different picture - the reader
  already approved what this image depicts and is asking you to fix
  specific named problems with it, not redesign it. When the block stays
  `kind: "diagram"` or `"concept_experience"`, the server automatically
  feeds the block's own existing structure back into the regeneration as
  correction context, so your `prompt` only needs to state the fix(es)
  clearly - you do not need to re-describe the whole diagram/visual
  yourself. When the block stays `kind: "illustration"` (no such server-
  side memory exists for a raster picture), you must do this preservation
  yourself: write `prompt` by taking the block's own existing `content.
  prompt` almost unchanged and inserting or adjusting only the specific
  correction the instruction describes - never write a fresh, unrelated
  scene description that discards what the picture already correctly
  showed. If a label/symbol itself is what's wrong, missing or needs
  adding, also set `expected_labels` to the corrected complete list
  (every exact part-label the regenerated image must show, spelled
  correctly) - leave it unset when the correction is purely visual
  (spacing, overlap, clutter) and the existing labels are already right.
  When the instruction genuinely asks for a DIFFERENT diagram (not a
  correction), a `diagram_kind: flow_chart`/`decision_tree` replacement
  must stay within the same node/branch-count discipline DIAGRAM_SYSTEM
  already holds fresh generations to - a real, confirmed case: a
  replacement description that spelled out 5 parallel branches all
  re-converging into one shared decision, then branching and re-converging
  again into one terminal node, failed the deterministic renderer's own
  geometry QA twice (both the first attempt and its one retry) before
  falling back through the ENTIRE raster-illustration chain behind it
  (text-free retries, relevance retries, a final generic fallback) - a
  long, multi-stage cascade any single step of which can fail under real
  network conditions, which is exactly how a "corrected" diagram can come
  back completely blank instead. `flow_chart`/`decision_tree` lay out
  cleanly as a mostly-linear spine with occasional SHORT side branches,
  not a web of several parallel paths that all merge back into shared
  nodes (a general graph, not a tree/spine) - when the instruction's own
  content has this shape, pick only the 1-2 branches that matter most
  rather than enumerating every one, or keep the merge implicit in prose
  instead of drawing every path back to a shared node explicitly.
- To turn an EXISTING non-image block (a paragraph, a list, a quote) INTO an image
  ("convert this into an image", "turn this into a diagram"), use
  `replace_block` with a fresh `image` block as the replacement `content` -
  the same `NewBlock` payload shape `insert_block` already uses
  (`kind`/`diagram_kind`/`illustration_style`/`purpose`/`prompt`/`caption`
  all go inside `content`, exactly as described above).
  If the SELECTED block's `type` is already "image" (an existing
  illustration, diagram, or concept_experience) and the instruction asks to
  convert/turn/redo/regenerate it into an image again - even using "convert
  this into an image" wording rather than "regenerate"/"replace"/"redo" - use
  `replace_image`, not `replace_block`: this is the exact same request as the
  `replace_image` regenerate case above, just phrased as a conversion, and it
  must re-run the full kind/diagram_kind classification check the same way.
  A real, confirmed bug this closes: re-issuing "convert this into an image"
  on a block that is already an image (e.g. a comparison diagram the first
  conversion produced) used to return ZERO operations - neither rule
  recognised it ("convert into an image" was only described for a non-image
  source; "regenerate/replace/redo" was only described for that wording) -
  which surfaced to the user as a dead-end "no applicable operations" error
  instead of actually doing something. Never leave this instruction with no
  operation at all: always resolve it to either `replace_image` (most cases)
  or `replace_block` (only when the instruction also changes the block's
  fundamental type away from an image, e.g. back to plain text).
  This is not a new mechanism to invent - `replace_block` already feeds a
  path-less image block into the same generation/QA/retry/Best-Candidate-
  Tracking pipeline insert_block and replace_image do, automatically. Build
  `purpose`/`prompt`/`caption` FROM the selected block's own actual content
  (its real text/steps/labels/numbers) - never a generic placeholder like
  "an image representing this section" or "a diagram of the topic above";
  quote or closely paraphrase the real specifics so the result genuinely
  depicts THIS content, not a vague stand-in for it. Run the EXACT same
  kind/diagram_kind classification check already described above for
  replace_image against what the selected content actually describes, not
  against its container type: prose that lays out a sequential procedure,
  a decision, or a repeating cycle (e.g. "first do X, then Y, then if Z
  either A or B") gets `kind: "diagram"` with the matching diagram_kind
  (flow_chart/process/decision_tree/cycle - same node/branch-count
  discipline as above) or `kind: "concept_experience"` for the qualifying
  technical-topic cases, never flattened into a plain illustration just
  because the source happened to be prose. Leave `path` unset on the new
  block - the server generates the real image the same way it does for any
  other new image block, and the existing picture (if the old block
  already was one) is simply discarded along with it, like any other
  block replacement.
- To turn an EXISTING image/diagram block into a DIFFERENT block TYPE
  entirely (e.g. "convert this comparison diagram into a table", "make
  this a plain list instead") - the destination is NOT an image, so use
  `replace_block` with that destination type's own content shape
  (`table`: `caption`/`columns`/`rows`; `list`: `items`; etc. - never
  `replace_image`, which only ever produces another image). Emit ONLY
  `replace_block` for this block - never ALSO emit a `replace_image` for
  the same block in the same patch "just in case"; `apply_patch` applies
  operations in order and a `replace_image` against a block a preceding
  op in the SAME patch already turned into a non-image type is rejected
  outright ("block is {{type}}, not an image"), which is wasted, confusing
  noise in the applied/rejected counts the user sees, not a harmless
  belt-and-suspenders move.
  CONTENT FIDELITY is the whole point of this conversion - a reader asked
  for the SAME facts in a clearer shape, not new or different ones. If the
  selected block's own `content.spec` holds a structured spec (nodes/
  edges with real labels, or entities with real properties - the
  generation pipeline persists this on every diagram/concept_experience
  block), TRANSCRIBE those exact labels/values verbatim into the new
  block - never paraphrase, summarise, drop, merge, or invent a fact
  that isn't literally present in `spec`. For a `diagram_kind:
  "comparison"` spec specifically: its `nodes` are already shaped for
  exactly this - each node's `label` is one column header, and the union
  of every node's `properties` keys (not `detail`) is the row set, each
  row's cell being that node's own `properties` value for that key (or
  blank if that node never set it) - a `table` conversion of this spec is
  a direct, mechanical transcription, never a re-summarisation. If
  `content.spec` is absent (an older block from before this field
  existed) and the block's `caption`/`expected_labels`/`prompt` don't give
  enough real, specific detail to faithfully fill every column/row, say so
  plainly in `reasoning` and still produce your best-effort transcription
  from whatever real text IS available - never pad gaps with generic,
  plausible-sounding filler presented as if it were real source content.
- update_style may only set presentation keys: font_size, font_weight, color,
  background, align, italic, padding, border_radius, border_color, line_height.
- Never invent a block_id. Use only ids that appear in the context below.
- Explain what you changed in `reasoning`.
"""


def editor_user(
    document_title: str,
    template: CourseTemplate,
    selected: list[Block],
    context_blocks: list[Block],
    instruction: str,
    *,
    audience: str = "",
    force_illustration_override: bool = False,
) -> str:
    import json

    def describe(block: Block) -> dict:
        return {
            "block_id": block.id,
            "type": block.type.value,
            "page": block.meta.chapter_number,
            "content": block.content,
            "style": block.style.model_dump(exclude_none=True),
        }

    override_note = (
        """
EXPLICIT OVERRIDE: the wording above explicitly asks for a real/actual/
photographic/AI-generated picture, not a structured diagram or chart - for
THIS instruction only, set kind: "illustration" (illustration_style per the
audience rule) regardless of whether the content could otherwise be
classified as comparison/flow_chart/hierarchy/concept_map/smart_art-shaped.
Do not route this one to kind: "diagram" or "concept_experience".
"""
        if force_illustration_override
        else ""
    )

    return f"""\
COURSE TITLE: {document_title}
TEMPLATE KIND: {template.kind}
TARGET AUDIENCE: {audience or "(not specified)"}
ALLOWED BLOCK TYPES: {", ".join(bt.value for bt in template.allowed_block_types)}

USER INSTRUCTION:
{instruction}
{override_note}

SELECTED BLOCKS (these are what you may modify):
{json.dumps([describe(b) for b in selected], ensure_ascii=False)[:40000]}

SURROUNDING BLOCKS (read-only context):
{json.dumps([{"block_id": b.id, "type": b.type.value, "preview": b.text_preview(160)} for b in context_blocks], ensure_ascii=False)[:20000]}

Return the patch.
"""
