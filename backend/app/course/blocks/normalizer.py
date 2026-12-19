"""Convert flat writer draft blocks into validated Course Document blocks."""

from __future__ import annotations

import re
from typing import Any

from app.core.ids import block_id as new_block_id
from app.core.logging import get_logger
from app.course.document.code_cell import canonical_language
from app.schemas.blocks import BlockType, validate_content
from app.schemas.document import Block, BlockLayout, BlockMeta, BlockStyle
from app.schemas.draft import DraftBlock
from app.schemas.template import CourseTemplate

log = get_logger(__name__)

# Every built-in template (technical_v1.json/non_technical_v1.json) defines
# exactly ONE flat "heading" style (font_size 26) applied to every HEADING
# block regardless of level - `CourseTemplate.style_for` has no notion of
# "per level" at all, so a level-3 subsection heading has always rendered
# at the identical 26px size as the level-1 chapter title. This map gives
# each level its own real size, always overriding whatever flat size the
# template's shared "heading" style carries; level 1 keeps 26.0 exactly
# (the template's own existing value), so chapter titles are pixel-
# identical to every course generated before this fix.
_HEADING_FONT_SIZE: dict[int, float] = {1: 26.0, 2: 21.0, 3: 18.0, 4: 15.5}

# Defense-in-depth (real, confirmed production case): a course generated
# against an uploaded "Kids Course Template" shipped "SME VERIFICATION"
# callouts carrying bracket tags like "[G2.1]" scattered through learner-
# facing pages. The real, defined citation system (see app.course.fact_
# check's own `_REF_TOKEN_RE = re.compile(r"[SG]\d+\.\d+")`) technically
# recognises a "G" prefix shape alongside the genuinely-wired-up "S" prefix
# (an `[S1.3]`-style reference to an uploaded source excerpt, resolved
# against a real `SourceLibrary` passage) - but nowhere in this codebase is
# a "G" reference ever POPULATED with real backing content (no registry, no
# grounding step comparable to source-excerpt retrieval). A thorough search
# turned up no legitimate producer of a "G" tag at all, which means every
# "[G...]" token actually seen in output is the writer model independently
# inventing a citation-shaped tag (echoing the `[S1.3]` convention it WAS
# taught, applied to the course's own "every claim needs SME sign-off"
# brief) with nothing behind it - never a real, resolvable reference the
# way an `[S...]` tag is. Stripped here, at the single chokepoint every
# draft block's free text passes through before becoming persisted content,
# rather than taught as a new rule to the writer (a prompt instruction is
# not a guarantee - this is the enforcement backstop). `[S...]` tags are
# deliberately left completely untouched: they are the real, working
# citation mechanism and must survive to reach the editor's citation UI.
#
# NOT widened to "A" (checked, real distinction, do not "fix" this again
# without re-reading this comment): an `[A7.2]`-style tag is a genuinely
# wired-up citation too - `render_artifact_excerpts` (app.schemas.research)
# populates it with real approved-prior-course material, and the editor's
# own citation UI (frontend/src/lib/editor/citations.ts's `originOf`,
# "A" -> "memory"/"Approved earlier material") fully resolves and renders
# it, exactly like "S". Stripping it here would silently delete a real,
# working citation rather than a fabricated one - the actual bug behind an
# "[A14.1]" tag confusing a client in a FINAL exported course is that the
# exported HTML/PDF render path has no citation UI at all (unlike the
# editor) and so shows the raw bracket marker verbatim; that is fixed at
# the render layer (see `strip_citation_markers`/`_strip_render_only_markers`
# in app.render.html_renderer), not by deleting the citation at the storage
# layer the editor still depends on.
_FAKE_CITATION_TAG_RE = re.compile(r"\[G\d+(?:\.\d+)?\]")


def _strip_fake_citation_tags(value: Any) -> Any:
    if isinstance(value, str):
        return _FAKE_CITATION_TAG_RE.sub("", value)
    if isinstance(value, list):
        return [_strip_fake_citation_tags(item) for item in value]
    if isinstance(value, dict):
        return {key: _strip_fake_citation_tags(item) for key, item in value.items()}
    return value


# Heading-case enforcement (real, confirmed production inconsistency): a DB
# scan of real generated headings found a genuine mix of Title Case and
# sentence case, including directly-contradictory sibling headings ("Quiz:
# Quick Polarity Checks" vs "Quiz: Scope, use and verification") - the writer
# model has no single, reliably-followed convention. A prompt instruction
# alone is not a guarantee (see `_strip_fake_citation_tags` above for the
# same principle applied to a different defect) - this is the enforcement
# backstop, applied at the same single chokepoint every heading's text
# passes through before becoming persisted content. Client-confirmed
# convention (real feedback on a delivered course: "Heading casing is not
# right"): Title Case, not sentence case - every "major" word capitalized,
# a small set of short articles/conjunctions/prepositions kept lowercase
# (the classic "titlecase" convention most style guides and word processors
# already use), the first and last word of each clause always capitalized
# regardless.
#
# The approach: capitalize every word of the heading except a small,
# well-known list of short function words (`_SMALL_WORDS` - "and", "of",
# "the", "in"...), which stay lowercase UNLESS they open or close the
# heading (or a ": " clause, e.g. "Quiz: Quick polarity checks" -> "Quiz:
# Quick Polarity Checks") - UNLESS the model's own original text already
# signals the word is a proper noun/acronym/technical term: ALL-CAPS ("SQL",
# "DNA"), internal mixed case ("NoSQL", "iPhone"), a small curated list of
# demonyms/months/days ("French", "January") that English grammar always
# capitalizes, the single-letter pronoun "I", or a capitalized word
# immediately following a preserved demonym/month/day (so "French
# Revolution" stays "French Revolution", never lowercased mid-phrase).
_HEADING_WORD_RE = re.compile(r"[A-Za-z]+")

# The classic short-function-word list most "Title Case" tools (and most
# style guides) lowercase unless the word opens or closes the title/clause -
# articles, coordinating conjunctions, and a handful of short prepositions.
_SMALL_WORDS = frozenset(
    {
        "a", "an", "and", "as", "at", "but", "by", "en", "for", "if", "in",
        "nor", "of", "on", "or", "the", "to", "v", "via", "vs",
    }
)

_HEADING_CASE_ALLOWLIST = frozenset(
    {
        # Demonyms / nationalities / languages / major religions - always
        # capitalized in English regardless of sentence position.
        "french", "german", "english", "american", "chinese", "japanese",
        "russian", "indian", "british", "european", "african", "asian",
        "australian", "spanish", "italian", "dutch", "greek", "roman",
        "arab", "arabic", "hebrew", "jewish", "christian", "islamic",
        "muslim", "buddhist", "hindu", "catholic", "protestant", "latin",
        "mexican", "canadian", "korean", "vietnamese", "thai", "persian",
        "egyptian", "brazilian", "portuguese", "swedish", "norwegian",
        "polish", "turkish", "israeli", "irish", "scottish", "welsh",
        # Months and days - always capitalized.
        "january", "february", "march", "april", "may", "june", "july",
        "august", "september", "october", "november", "december",
        "monday", "tuesday", "wednesday", "thursday", "friday", "saturday",
        "sunday",
    }
)


def _heading_word_preserve_reason(word: str) -> str | None:
    if len(word) >= 2 and word.isupper():
        return "acronym"
    if any(ch.isupper() for ch in word[1:]):
        return "mixed_case"
    lower = word.lower()
    if lower == "i":
        return "pronoun"
    if lower in _HEADING_CASE_ALLOWLIST:
        return "allowlist"
    return None


def to_title_case_heading(text: str) -> str:
    """Rewrite a heading's text to Title Case - see the module comment above
    `_HEADING_WORD_RE` for the full rule and its accepted limitation."""
    if not text:
        return text
    matches = list(_HEADING_WORD_RE.finditer(text))
    if not matches:
        return text
    # A word starts a new clause if it's the heading's very first word, or
    # the text right before it ends with a ": " label (e.g. "Quiz: Quick").
    clause_starts = [
        i == 0 or bool(re.search(r":\s*$", text[(matches[i - 1].end() if i else 0) : match.start()]))
        for i, match in enumerate(matches)
    ]
    # A word ends its clause if the NEXT word starts a new one, or it's the
    # heading's very last word - Title Case always capitalizes a clause's
    # first and last word, small-word or not ("What To Look For").
    clause_ends = [
        i == len(matches) - 1 or clause_starts[i + 1] for i in range(len(matches))
    ]

    out: list[str] = []
    pos = 0
    prev_reason: str | None = None
    for i, match in enumerate(matches):
        out.append(text[pos : match.start()])
        word = match.group()
        force_cap = clause_starts[i] or clause_ends[i]
        reason = _heading_word_preserve_reason(word)
        if reason is None and prev_reason == "allowlist" and word[:1].isupper():
            reason = "chained"
        if reason is not None:
            piece = word[0].upper() + word[1:] if force_cap and word[0].islower() else word
        elif not force_cap and word.lower() in _SMALL_WORDS:
            piece = word.lower()
        else:
            piece = word[0].upper() + word[1:].lower()
        out.append(piece)
        prev_reason = reason
        pos = match.end()
    out.append(text[pos:])
    return "".join(out)


def _first(*values: str) -> str:
    for value in values:
        if value:
            return value
    return ""


def draft_to_content(draft: DraftBlock) -> dict[str, Any]:
    """Map the superset draft fields onto the content model for its type.

    Every returned value passes through `_strip_fake_citation_tags` before
    reaching the caller - see that function's own comment for why."""
    return _strip_fake_citation_tags(_draft_to_content(draft))


def _draft_to_content(draft: DraftBlock) -> dict[str, Any]:
    t = draft.type

    if t is BlockType.HEADING:
        return {
            "text": to_title_case_heading(_first(draft.text, draft.title)),
            "level": draft.level or 2,
        }

    if t is BlockType.PARAGRAPH:
        return {"text": _first(draft.text, draft.intro)}

    if t is BlockType.IMAGE:
        kind = draft.image_kind.strip().lower()
        content = {
            "purpose": _first(draft.image_purpose, draft.title, draft.text),
            "prompt": _first(draft.image_prompt, draft.text),
            "caption": _first(draft.caption, draft.title),
            "alt": _first(draft.alt_text, draft.caption, draft.title),
            "kind": kind if kind in ("diagram", "concept_experience") else "illustration",
            "diagram_kind": draft.diagram_kind.strip().lower().replace(" ", "_"),
            "illustration_style": draft.illustration_style.strip().lower(),
            "expected_labels": [label.strip() for label in draft.image_expected_labels if label.strip()],
            "formula_expression": draft.image_formula_expression.strip(),
        }
        # Blueprint links: only written when set, so blocks for templates
        # without a blueprint carry exactly the keys they always did.
        aspect = draft.image_aspect.strip().lower()
        if draft.template_visual.strip():
            content["blueprint_rule"] = draft.template_visual.strip()[:12]
        if aspect in ("landscape", "portrait", "square"):
            content["aspect"] = aspect
        if draft.template_asset.strip():
            content["template_asset"] = draft.template_asset.strip()[:12]
            content["kind"] = "illustration"
        return content

    if t is BlockType.QUOTE:
        return {"text": draft.text, "attribution": draft.attribution}

    if t is BlockType.CALLOUT:
        return {
            "title": draft.title,
            "text": _first(draft.text, draft.intro),
            "variant": draft.variant or "info",
        }

    if t is BlockType.CODE:
        return {
            "language": draft.language or "text",
            "code": _first(draft.code, draft.text),
            "caption": _first(draft.caption, draft.title),
        }

    if t is BlockType.CODE_CELL:
        # No `execution`, ever: a freshly written cell has not been run, and
        # output only comes from the Run action. The writer cannot fabricate
        # results because there is no field for it to put them in.
        return {
            "language": canonical_language(draft.language) or "python",
            "code": _first(draft.code, draft.text),
            "caption": _first(draft.caption, draft.title),
        }

    if t is BlockType.TABLE:
        return {
            "caption": _first(draft.caption, draft.title),
            "columns": draft.columns,
            "rows": [{"cells": row.cells} for row in draft.rows],
        }

    if t is BlockType.QUIZ:
        return {
            "title": draft.title or "Knowledge Check",
            "questions": [q.model_dump() for q in draft.questions],
        }

    if t in (BlockType.EXERCISE, BlockType.CHALLENGE):
        default_title = "Challenge" if t is BlockType.CHALLENGE else "Exercise"
        return {
            "title": draft.title or default_title,
            "instructions": _first(draft.instructions, draft.text, draft.intro),
            "steps": draft.steps or draft.items,
            "hints": draft.hints,
            "expected_outcome": draft.expected_outcome,
            "difficulty": draft.difficulty or ("hard" if t is BlockType.CHALLENGE else "medium"),
        }

    if t is BlockType.CASE_STUDY:
        return {
            "title": draft.title or "Case Study",
            "context": _first(draft.context, draft.text),
            "challenge": draft.challenge,
            "actions": draft.actions or draft.steps or draft.items,
            "outcome": draft.outcome,
            "lessons": draft.lessons or draft.key_takeaways,
        }

    if t is BlockType.STORY:
        return {
            "title": draft.title,
            "text": _first(draft.text, draft.context),
            "takeaway": _first(draft.takeaway, draft.outcome),
        }

    if t is BlockType.TIP:
        return {"title": draft.title or "Pro Tip", "text": _first(draft.text, draft.intro)}

    if t is BlockType.WARNING:
        return {
            "title": draft.title or "Common Mistake",
            "text": _first(draft.text, draft.intro),
        }

    if t is BlockType.SUMMARY:
        return {
            "title": draft.title or "Summary",
            "key_takeaways": draft.key_takeaways or draft.items,
            "next_steps": draft.next_steps,
        }

    if t is BlockType.DIVIDER:
        return {}

    if t in (BlockType.LEARNING_OBJECTIVES, BlockType.REFLECTION):
        default_title = (
            "Learning Objectives" if t is BlockType.LEARNING_OBJECTIVES else "Reflection"
        )
        return {
            "title": draft.title or default_title,
            "items": draft.items or draft.key_takeaways or draft.steps,
            "intro": _first(draft.intro, draft.text),
        }

    if t is BlockType.LIST:
        # Unlike LEARNING_OBJECTIVES/REFLECTION, `title` genuinely defaults
        # to "" (not a fixed heading) - a mid-chapter enumeration usually
        # needs no title at all; the lead-in sentence belongs in `intro`
        # instead (rendered as a plain paragraph right above the list).
        return {
            "title": draft.title,
            "items": draft.items or draft.steps or draft.key_takeaways,
            "intro": _first(draft.intro, draft.text),
            "ordered": draft.ordered,
        }

    # Unknown-but-registered type: pass the obvious fields through.
    return {"text": draft.text, "title": draft.title, "items": draft.items}


def is_empty_content(block_type: BlockType, content: dict[str, Any]) -> bool:
    """Drop blocks the model left blank instead of rendering empty boxes."""
    if block_type is BlockType.DIVIDER:
        return False
    meaningful = ("text", "code", "instructions", "prompt", "context", "purpose", "template_asset")
    if any(str(content.get(key, "")).strip() for key in meaningful):
        return False
    list_keys = (
        "items",
        "key_takeaways",
        "questions",
        "rows",
        "steps",
        "lessons",
        "actions",
        "next_steps",
    )
    return not any(content.get(key) for key in list_keys)


def build_block(
    draft: DraftBlock,
    *,
    template: CourseTemplate,
    chapter_id: str,
    chapter_number: int,
    origin: str = "generated",
) -> Block | None:
    content = draft_to_content(draft)
    try:
        content = validate_content(draft.type, content)
    except Exception as exc:
        log.warning("Dropping invalid %s block in %s: %s", draft.type, chapter_id, exc)
        return None
    if is_empty_content(draft.type, content):
        return None
    style = BlockStyle.model_validate(template.style_for(draft.type))
    if draft.type is BlockType.HEADING:
        style.font_size = _HEADING_FONT_SIZE.get(int(content.get("level") or 2), 21.0)
    return Block(
        id=new_block_id(),
        type=draft.type,
        content=content,
        style=style,
        layout=BlockLayout(),
        meta=BlockMeta(
            chapter_id=chapter_id,
            chapter_number=chapter_number,
            section_key=draft.section_key or None,
            origin=origin,
        ),
    )


def tag_section_intro_illustrations(blocks: list[Block]) -> None:
    """Structural fallback for the writer's own `illustration_style:
    section_intro` instruction (see WRITER_SYSTEM): re-derives the SAME
    signal from block position when the model forgets to set the field
    explicitly, rather than dropping the section down to an ordinary
    full-width illustration. Every untagged `illustration`-kind image block
    that opens a section (the first content block, or immediately after a
    heading) and is immediately followed by a paragraph gets tagged here -
    exactly the shape `app.course.document.layout.flow_blocks` and
    `app.render.html_renderer.render_document_html` look for to float the
    two together. Mutates `blocks` in place; never re-tags a block the
    writer (or an earlier pass) already gave an explicit style, so a
    deliberate `textbook` companion image is never overwritten."""
    for index, block in enumerate(blocks):
        if block.type != BlockType.IMAGE:
            continue
        content = block.content
        if (content.get("kind") or "illustration") != "illustration":
            continue
        if (content.get("illustration_style") or "").strip():
            continue
        # A picture placed for a template blueprint rule keeps the size and
        # shape the rule asked for; it is not a small section opener.
        if content.get("blueprint_rule") or content.get("template_asset") or content.get("aspect"):
            continue
        opens_a_section = index == 0 or blocks[index - 1].type == BlockType.HEADING
        followed_by_paragraph = index + 1 < len(blocks) and blocks[index + 1].type == BlockType.PARAGRAPH
        if opens_a_section and followed_by_paragraph:
            block.content = {**content, "illustration_style": "section_intro"}


# Kids-audience apparatus-style override: a real, confirmed gap found across
# several real course generations today - WRITER_SYSTEM's own instruction
# ("real apparatus -> `textbook` by default, `playful_infographic` instead
# of it for a young/kids audience") is a prompt-level judgment call the
# model follows inconsistently (roughly 1 in 6 real apparatus blocks across
# repeated real testing, even after two rounds of strengthening the wording
# with a concrete worked example). This is the deterministic backstop:
# conservative text-pattern audience detection (false-negative biased - a
# missed kids phrasing just means the prompt-level instruction is the only
# signal, exactly like today; a false positive on a genuinely non-kids
# audience is the failure mode worth avoiding) combined with the one
# existing, already-reliable proxy for "this is apparatus/mechanism content"
# in this pipeline: `illustration_style == "textbook"` ITSELF. Investigated,
# not guessed - there is no separate stored "is_apparatus" flag anywhere in
# this codebase; `textbook` is ALREADY only ever set for exactly this case
# (the schematic-retired apparatus rule, and the `schematic`-hint reroute in
# diagram_service.py, which exists for the identical reason) - nothing else
# in WRITER_SYSTEM or EDITOR_SYSTEM ever asks for `illustration_style:
# "textbook"` for any other kind of content. So the writer's own `textbook`
# choice already IS the apparatus signal; this override does not need a
# second, independent apparatus classifier.
_YOUNG_LEARNER_KEYWORDS = (
    "kid", "kids", "child", "children", "young learner", "young learners",
    "young reader", "young readers", "young student", "young students",
    "elementary school", "elementary-school", "primary school", "primary-school",
    "kindergarten", "preschool", "pre-school", "grade school", "grade-school",
    "early learner", "early learners", "early-years", "early years",
    "junior school", "nursery",
)
_YOUNG_GRADE_RE = re.compile(r"\bgrades?\s*[1-5]\b", re.IGNORECASE)
_YOUNG_AGE_RANGE_RE = re.compile(r"\bage[sd]?\s*(\d{1,2})\s*(?:to|-|–|—|through)\s*(\d{1,2})\b", re.IGNORECASE)
_YOUNG_AGE_SINGLE_RE = re.compile(r"\bage[sd]?\s+(\d{1,2})\b", re.IGNORECASE)


def _reads_as_young_learner_audience(*texts: str) -> bool:
    """Conservative, deterministic, zero-LLM-call text classifier - checks
    whatever real audience text is available (course-level `target_audience`
    and/or a template's own stated `audience`, both free text an author
    wrote) for young-learner indicators. Biased toward false negatives: an
    ambiguous or unrecognised phrasing returns False (same as today's
    prompt-only behaviour), never guessed into True. An explicit age range
    only counts as a young-learner signal when BOTH bounds read as a child's
    age (<=13) - "ages 25 to 60" must never match just because it contains
    the word "age" and two numbers."""
    combined = " ".join(t for t in texts if t).lower()
    if not combined.strip():
        return False
    if any(keyword in combined for keyword in _YOUNG_LEARNER_KEYWORDS):
        return True
    if _YOUNG_GRADE_RE.search(combined):
        return True
    range_match = _YOUNG_AGE_RANGE_RE.search(combined)
    if range_match and int(range_match.group(1)) <= 13 and int(range_match.group(2)) <= 13:
        return True
    single_match = _YOUNG_AGE_SINGLE_RE.search(combined)
    if single_match and int(single_match.group(1)) <= 13:
        return True
    return False


def apply_young_audience_apparatus_override(blocks: list[Block], *audience_texts: str) -> None:
    """Mutates `blocks` in place - overrides a writer-chosen `illustration_
    style: "textbook"` to `"playful_infographic"` when the course's own
    audience context deterministically reads as young/early learners (see
    `_reads_as_young_learner_audience`). A no-op whenever that check is
    False (every pre-existing course/template with no stated audience, or a
    non-kids one, is completely unaffected - confirmed by the early return).
    Never touches a block the writer already set to `playful_infographic`
    itself (nothing to override), any other style, or any non-apparatus
    illustration - see this function's own module-level comment for why
    `illustration_style == "textbook"` is already a reliable apparatus
    signal in this pipeline, not a guess. This overrides the STYLE CHOICE
    only - `expected_labels`/`prompt`/every other field the writer set stays
    exactly as authored, so `playful_infographic`'s own existing guidance
    (which already requires the same full, accurate labelling) is what
    actually governs the generated image's content."""
    if not _reads_as_young_learner_audience(*audience_texts):
        return
    for block in blocks:
        if block.type != BlockType.IMAGE:
            continue
        content = block.content
        if content.get("kind") == "illustration" and content.get("illustration_style") == "textbook":
            block.content = {**content, "illustration_style": "playful_infographic"}


# --- learning-approach structural placement (MOM Phase 5 follow-up) -------
#
# `_LEARNING_APPROACH_GUIDANCE` in app.agents.prompts asks the writer to
# place a scenario/worked-example/exercise at a specific point in the
# chapter (e.g. "right after the Introduction, before Concept") via a
# prompt instruction alone - real before/after testing (this session) showed
# that works MOST of the time but not reliably (a `hands_on` + `scenario_
# based` combo only partially applied in one real comparison run). A prompt
# instruction is never a guarantee - exactly the same reasoning
# `place_template_visuals` (app.course.templates.blueprint.checks) already
# acts on for blueprint-placed images ("Deterministic, so placement never
# depends on a revision pass the AI may or may not get right").
#
# This mirrors that function's own approach instead of inventing a new one:
# every block already carries `meta.section_key` (set by the writer per
# WRITER_SYSTEM's "Set `section_key` on every block to the template section
# it belongs to" instruction, and already relied on elsewhere in this
# codebase - ReviewerAgent._apply_structural_checks, place_template_visuals,
# app.render.section_icons), so a contiguous same-`section_key` span can be
# found and relocated by plain index arithmetic, with no LLM call and no
# reliance on the writer having followed the placement instruction.
#
# What this CAN guarantee deterministically: POSITION - moving an
# already-written block of the right TYPE to the right place, every time,
# with zero added cost or latency. What it CANNOT guarantee: that the block
# exists at all (a chapter missing the needed `case_study`/`exercise`
# content outright has nothing here to move - that gap is, and remains,
# ReviewerAgent._hands_on_issues / _scenario_approach_issues' job, a real
# retry-forcing hard gate already wired into the review loop long before
# this function existed), and never the WORDING/phrasing a `conversational`
# approach asks for (a Q&A format is a prose rewrite, not a block to
# reposition - deliberately NOT given a function here; forcing a shape onto
# something that has none would be worse than leaving it prompt-only, see
# this module's own established "never force a shape the data doesn't have"
# standard).
_INTRO_SECTION_KEYS = frozenset({"introduction", "intro"})
_CONCEPT_SECTION_KEYS = frozenset({"concept", "core_concept"})
_HOW_IT_WORKS_SECTION_KEYS = frozenset(
    {"how_it_works", "technical_example", "code_example", "implementation", "visual_explanation", "framework"}
)
_LATE_EXERCISE_SECTION_KEYS = frozenset({"exercise", "quiz", "summary", "challenge"})
_SCENARIO_BLOCK_TYPES = (BlockType.CASE_STUDY, BlockType.STORY)
_WORKED_EXAMPLE_BLOCK_TYPES = (BlockType.CODE, BlockType.CODE_CELL)


def _section_key_of(block: Block) -> str:
    return (block.meta.section_key or "").strip().lower()


def _first_index_with_section(blocks: list[Block], keys: frozenset[str]) -> int | None:
    for index, block in enumerate(blocks):
        if _section_key_of(block) in keys:
            return index
    return None


def _section_run(blocks: list[Block], index: int) -> tuple[int, int]:
    """[start, end) - the contiguous span of blocks sharing blocks[index]'s
    own `section_key`, so a block never moves alone and leaves behind a
    heading or companion field the writer grouped with it under the same
    key."""
    key = _section_key_of(blocks[index])
    start = index
    while start > 0 and _section_key_of(blocks[start - 1]) == key:
        start -= 1
    end = index + 1
    while end < len(blocks) and _section_key_of(blocks[end]) == key:
        end += 1
    return start, end


def _move_run(blocks: list[Block], start: int, end: int, target: int) -> None:
    run = blocks[start:end]
    del blocks[start:end]
    if target > start:
        target -= end - start
    blocks[target:target] = run


def _is_worked_hands_on_block(block: Block) -> bool:
    if block.type not in (BlockType.EXERCISE, BlockType.CHALLENGE):
        return False
    content = block.content
    return bool(str(content.get("expected_outcome", "")).strip()) and bool(
        content.get("steps") or content.get("hints")
    )


def _move_scenario_before_concept(blocks: list[Block]) -> bool:
    """`scenario_based`: open the chapter's substantive content with the
    scenario - right after the Introduction, before Concept. Moves the
    single matched block only, never a whole same-`section_key` run - two
    separately-authored blocks that happen to share a key (e.g. a mid-
    chapter exercise and a closing `challenge` both tagged "exercise") must
    never get dragged along together just because one of them moved."""
    concept_idx = _first_index_with_section(blocks, _CONCEPT_SECTION_KEYS)
    if concept_idx is None:
        return False
    for index, block in enumerate(blocks):
        if block.type not in _SCENARIO_BLOCK_TYPES:
            continue
        if index < concept_idx:
            return False  # already before Concept - correctly placed
        _move_run(blocks, index, index + 1, concept_idx)
        return True
    return False  # no scenario/case_study block exists yet - nothing to move


def _move_situation_after_concept(blocks: list[Block]) -> bool:
    """`situation_based`: introduce the situation right after Concept, well
    before the chapter's own later Exercise section."""
    concept_idx = _first_index_with_section(blocks, _CONCEPT_SECTION_KEYS)
    if concept_idx is None:
        return False
    concept_end = _section_run(blocks, concept_idx)[1]
    for index, block in enumerate(blocks):
        if block.type not in _SCENARIO_BLOCK_TYPES:
            continue
        if index < concept_end:
            continue  # part of Concept itself, not a separate situation
        if index == concept_end:
            return False  # already directly after Concept - correctly placed
        _move_run(blocks, index, index + 1, concept_end)
        return True
    return False


def _move_hands_on_mid_chapter(blocks: list[Block]) -> bool:
    """`hands_on`: place at least one real exercise roughly in the middle of
    the chapter - right after How it works/the technical example - rather
    than only in the template's own late Exercise section next to the quiz.
    A second exercise may still close the chapter as usual: only the single
    first qualifying block is ever moved, never the whole same-`section_key`
    run it might share with a later, separate exercise."""
    how_idx = _first_index_with_section(blocks, _HOW_IT_WORKS_SECTION_KEYS)
    if how_idx is None:
        return False
    how_end = _section_run(blocks, how_idx)[1]
    candidates = [index for index, block in enumerate(blocks) if _is_worked_hands_on_block(block)]
    if not candidates:
        return False
    if any(
        index >= how_end and _section_key_of(blocks[index]) not in _LATE_EXERCISE_SECTION_KEYS
        for index in candidates
    ):
        return False  # a qualifying exercise already sits mid-chapter
    first = candidates[0]
    if first == how_end:
        return False
    _move_run(blocks, first, first + 1, how_end)
    return True


def _move_example_driven_near_concept(blocks: list[Block]) -> bool:
    """`example_driven`: pull the first worked example forward into/right
    after Concept, instead of leaving it only in the later Technical Example
    section. Only acts when a `code`/`code_cell` block genuinely exists -
    never invents or forces one onto a chapter that has none (a prose
    walkthrough has no comparably reliable block-type signal to key off,
    so those stay prompt-only, same as `conversational`)."""
    concept_idx = _first_index_with_section(blocks, _CONCEPT_SECTION_KEYS)
    if concept_idx is None:
        return False
    concept_end = _section_run(blocks, concept_idx)[1]
    for index, block in enumerate(blocks):
        if block.type not in _WORKED_EXAMPLE_BLOCK_TYPES:
            continue
        if index < concept_end:
            return False  # already inside/immediately after Concept
        _move_run(blocks, index, index + 1, concept_end)
        return True
    return False  # no code/code_cell block in this chapter - nothing to move


def move_learning_objectives_next_to_intro(blocks: list[Block]) -> bool:
    """Real, confirmed client complaint on a shipped course: "Learning
    objectives should be next to topic introduction. Now it is coming after
    flowchart." Nothing previously pinned a chapter's LEARNING_OBJECTIVES
    block to any particular position - it landed wherever the writer
    model's own block order happened to put it, and in that course a
    diagram ended up between the opening paragraph and the objectives.

    Moves the chapter's first LEARNING_OBJECTIVES block to directly after
    its own Introduction section run (heading + section_intro image +
    opening paragraph, whatever that run actually contains), so it always
    sits right next to the topic introduction no matter what the writer
    placed in between. Unconditional - unlike the `_move_*` helpers above,
    this is not gated on a selected `learning_approach`; it is a structural
    expectation for every chapter. Mutates `blocks` in place; returns
    whether anything moved."""
    intro_idx = _first_index_with_section(blocks, _INTRO_SECTION_KEYS)
    if intro_idx is None:
        return False
    intro_end = _section_run(blocks, intro_idx)[1]
    for index, block in enumerate(blocks):
        if block.type is not BlockType.LEARNING_OBJECTIVES:
            continue
        if index <= intro_end:
            return False  # already inside, or directly after, the Introduction
        _move_run(blocks, index, index + 1, intro_end)
        return True
    return False  # no learning_objectives block in this chapter - nothing to move


def apply_learning_approach_placement(blocks: list[Block], learning_approaches: tuple[str, ...] | list[str] = ()) -> int:
    """Deterministically repositions blocks that already match a selected
    learning approach's STRUCTURAL PLACEMENT instruction, independent of
    whether the writer actually followed it (see this section's own
    docstring above). Mutates `blocks` in place; returns how many runs
    moved.

    `scenario_based` and `situation_based` ask for opposite sides of
    Concept (before vs. after) - selecting both at once is a genuine,
    undecidable conflict over a single piece of content, not something this
    function guesses at; it only acts when exactly one of the two is
    selected, leaving the combination exactly as prompt-reliant as before
    this function existed (a real, stated limitation, not silently
    resolved)."""
    moved = 0
    approaches = set(learning_approaches)
    if "scenario_based" in approaches and "situation_based" not in approaches:
        moved += int(_move_scenario_before_concept(blocks))
    if "situation_based" in approaches and "scenario_based" not in approaches:
        moved += int(_move_situation_after_concept(blocks))
    if "hands_on" in approaches:
        moved += int(_move_hands_on_mid_chapter(blocks))
    if "example_driven" in approaches:
        moved += int(_move_example_driven_near_concept(blocks))
    return moved


def normalize_draft_blocks(
    drafts: list[DraftBlock],
    *,
    template: CourseTemplate,
    chapter_id: str,
    chapter_number: int,
    course_audience: str = "",
    learning_approaches: tuple[str, ...] | list[str] = (),
) -> list[Block]:
    blocks: list[Block] = []
    for draft in drafts:
        if not template.is_allowed(draft.type):
            log.info(
                "Block type %s not allowed by template %s - keeping as paragraph fallback",
                draft.type,
                template.template_id,
            )
            draft = draft.model_copy(update={"type": BlockType.PARAGRAPH})
        block = build_block(
            draft,
            template=template,
            chapter_id=chapter_id,
            chapter_number=chapter_number,
        )
        if block is not None:
            blocks.append(block)
    apply_young_audience_apparatus_override(blocks, course_audience, getattr(template, "audience", "") or "")
    return finish_chapter_blocks(blocks, template, learning_approaches)


# Real, confirmed client complaint: a model can still spell a breakdown out
# as literal "1. ... 2. ... 3. ..." text inside a paragraph/callout's `text`
# field despite the explicit writer-prompt rule against it (see
# app.course.pedagogy.information_mapping_brief) - this is the deterministic
# defense-in-depth that catches it anyway, the same "prompt rule + guaranteed
# mechanical guard" pattern this codebase already uses for Title Case
# headings and formal definitions. Only these types ever carry a single
# free-form `text` string a model could stuff an enumeration into -
# HEADING/LIST/EXERCISE/etc. either have no such field or already have a
# real `items`/`steps` array of their own.
_INLINE_ENUM_SPLITTABLE_TYPES = {
    BlockType.PARAGRAPH,
    BlockType.CALLOUT,
    BlockType.QUOTE,
    BlockType.TIP,
    BlockType.WARNING,
    BlockType.STORY,
}

# A number, a period, then real whitespace - NOT immediately followed by
# another digit (so "1. 5 users" can still match marker "1." but a decimal
# like "1.5" - no space after the dot - never does) and NOT itself preceded
# by a digit (so "12.5" is never misread as marker "2." sitting inside it).
_INLINE_NUMBERED_MARKER_RE = re.compile(r"(?<!\d)(\d+)\.\s+(?!\d)")

# Below this many markers, a lone "1. ..." is far more likely to be an
# ordinary sentence (a step number, a section reference) than a model
# dumping a real multi-point enumeration into prose - conservative on
# purpose, since a false split is worse than leaving a genuine two-point
# list as plain prose.
_MIN_INLINE_LIST_ITEMS = 3


def _inline_numbered_items(text: str) -> tuple[str, list[str]] | None:
    """`(intro, items)` if `text` is a run-on "1. ... 2. ... 3. ..." - the
    exact literal numbering is also required to be sequential starting at 1
    (not just "any 3+ numbers"), since real prose mentioning version/section
    numbers out of order should never be mistaken for an enumeration. `None`
    for ordinary prose, or anything genuinely too ambiguous to split safely
    (an "item" that would come out blank - e.g. two markers back to back)."""
    matches = list(_INLINE_NUMBERED_MARKER_RE.finditer(text))
    if len(matches) < _MIN_INLINE_LIST_ITEMS:
        return None
    numbers = [int(m.group(1)) for m in matches]
    if numbers != list(range(1, len(numbers) + 1)):
        return None
    items: list[str] = []
    for i, match in enumerate(matches):
        start = match.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        item = text[start:end].strip()
        if not item:
            return None
        items.append(item)
    intro = text[: matches[0].start()].strip()
    return intro, items


def split_inline_enumerations(blocks: list[Block]) -> list[Block]:
    """Mechanically convert a "1. ... 2. ... 3. ..." run-on paragraph/callout
    into a real intro + BlockType.LIST pair - see `_INLINE_ENUM_SPLITTABLE_TYPES`
    and `_inline_numbered_items` for the detection rule and why this exists.

    A PARAGRAPH whose ENTIRE text was the enumeration (no lead-in sentence)
    is replaced outright by the LIST block, rather than left behind as a
    content-free paragraph box - a plain paragraph has nothing else worth
    keeping (no title/variant), unlike a CALLOUT/TIP/WARNING/STORY, which
    always keeps its own block (even with an empty `text`) so its
    title/styling is never silently discarded."""
    result: list[Block] = []
    for block in blocks:
        if block.type not in _INLINE_ENUM_SPLITTABLE_TYPES:
            result.append(block)
            continue
        parsed = _inline_numbered_items(str(block.content.get("text") or ""))
        if parsed is None:
            result.append(block)
            continue
        intro, items = parsed
        list_block = Block(
            type=BlockType.LIST,
            content={"title": "", "items": items, "intro": "", "ordered": True},
            style=block.style.model_copy(deep=True),
            layout=block.layout.model_copy(deep=True),
            meta=block.meta.model_copy(deep=True),
        )
        if not intro and block.type is BlockType.PARAGRAPH:
            result.append(list_block)
            continue
        head = Block(
            id=block.id,
            type=block.type,
            content={**block.content, "text": intro},
            style=block.style.model_copy(deep=True),
            layout=block.layout.model_copy(deep=True),
            meta=block.meta.model_copy(deep=True),
        )
        result.append(head)
        result.append(list_block)
    return result


def finish_chapter_blocks(
    blocks: list[Block],
    template: CourseTemplate,
    learning_approaches: tuple[str, ...] | list[str] = (),
) -> list[Block]:
    """Last structural pass over a chapter's blocks, after writing or revising.

    Without a template blueprint this is exactly the section_intro tagging it
    always was. With one: images tagged for a blueprint rule are moved to the
    place the rule names, and when the template forbids decorative pictures
    any section-opening illustration is dropped (and none is derived).
    """
    if template.is_allowed(BlockType.LIST):
        blocks = split_inline_enumerations(blocks)
    if template.blueprint is None:
        tag_section_intro_illustrations(blocks)
        move_learning_objectives_next_to_intro(blocks)
        apply_learning_approach_placement(blocks, learning_approaches)
        return blocks
    from app.course.templates.blueprint.checks import place_template_visuals

    if template.blueprint.section_intro_images is False:
        blocks = [
            block
            for block in blocks
            if not (
                block.type is BlockType.IMAGE
                and (block.content.get("illustration_style") or "") == "section_intro"
            )
        ]
    else:
        tag_section_intro_illustrations(blocks)
    place_template_visuals(blocks, template)
    move_learning_objectives_next_to_intro(blocks)
    apply_learning_approach_placement(blocks, learning_approaches)
    return blocks
