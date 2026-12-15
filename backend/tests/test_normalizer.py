"""`draft_to_content` - how a flat writer DraftBlock becomes a validated
Course Document block's content. Covers the image_kind dispatch specifically
(diagram / concept_experience / illustration fallback) - see the Phase 4 plan
at C:\\Users\\Dell\\.claude\\plans\\linear-wobbling-puppy.md."""

from __future__ import annotations

from app.course.blocks.normalizer import (
    _reads_as_young_learner_audience,
    apply_learning_approach_placement,
    apply_young_audience_apparatus_override,
    draft_to_content,
    move_learning_objectives_next_to_intro,
    tag_section_intro_illustrations,
    to_title_case_heading,
)
from app.schemas.blocks import BlockType
from app.schemas.document import Block, BlockMeta
from app.schemas.draft import DraftBlock


def _image_draft(image_kind: str, *, illustration_style: str = "") -> DraftBlock:
    return DraftBlock(
        type=BlockType.IMAGE,
        image_purpose="A purpose",
        image_prompt="A prompt",
        caption="A caption",
        image_kind=image_kind,
        illustration_style=illustration_style,
    )


def test_image_kind_diagram_passes_through():
    content = draft_to_content(_image_draft("diagram"))
    assert content["kind"] == "diagram"


def test_image_kind_concept_experience_passes_through():
    content = draft_to_content(_image_draft("concept_experience"))
    assert content["kind"] == "concept_experience"


def test_unrecognised_image_kind_falls_back_to_illustration():
    """Regression guard on the existing fallback behaviour - only "diagram"
    and "concept_experience" are real kinds; anything else (including a
    typo, or the "illustration" default itself) must still collapse to
    "illustration", never silently pass through."""
    for kind in ("illustration", "", "photo", "concept_experiencee"):
        content = draft_to_content(_image_draft(kind))
        assert content["kind"] == "illustration", kind


def test_image_kind_is_case_and_whitespace_insensitive():
    content = draft_to_content(_image_draft("  Concept_Experience  "))
    assert content["kind"] == "concept_experience"


def test_illustration_style_textbook_passes_through():
    content = draft_to_content(_image_draft("illustration", illustration_style="  Textbook  "))
    assert content["illustration_style"] == "textbook"


def test_illustration_style_blank_by_default():
    content = draft_to_content(_image_draft("illustration"))
    assert content["illustration_style"] == ""


def test_formula_expression_passes_through():
    """Regression guard: the writer is told to set `image_formula_expression`
    (app/agents/prompts.py) for any block depicting a governing equation, and
    app.services.image_service reads `content["formula_expression"]` to run
    formula_qa - this is the one field connecting the two. It was previously
    missing from DraftBlock entirely, so the model's own output for it was
    silently discarded before draft_to_content ever ran, making formula_qa a
    permanent no-op in production."""
    draft = _image_draft("illustration")
    draft.image_formula_expression = "  F = m * a  "
    content = draft_to_content(draft)
    assert content["formula_expression"] == "F = m * a"


def test_formula_expression_blank_by_default():
    content = draft_to_content(_image_draft("illustration"))
    assert content["formula_expression"] == ""


# ---------------------------------------------------------------------------
# tag_section_intro_illustrations - the structural fallback for the writer's
# own illustration_style: section_intro instruction (see WRITER_SYSTEM)
# ---------------------------------------------------------------------------


def _heading() -> Block:
    return Block(type=BlockType.HEADING, content={"text": "A Section", "level": 2})


def _paragraph() -> Block:
    return Block(type=BlockType.PARAGRAPH, content={"text": "Some text."})


def _illustration(*, illustration_style: str = "") -> Block:
    return Block(type=BlockType.IMAGE, content={"kind": "illustration", "illustration_style": illustration_style})


def test_an_untagged_illustration_opening_a_section_gets_tagged():
    blocks = [_heading(), _illustration(), _paragraph()]
    tag_section_intro_illustrations(blocks)
    assert blocks[1].content["illustration_style"] == "section_intro"


def test_an_untagged_illustration_as_the_very_first_block_gets_tagged():
    """No heading before it at all - the chapter's own opening image."""
    blocks = [_illustration(), _paragraph()]
    tag_section_intro_illustrations(blocks)
    assert blocks[0].content["illustration_style"] == "section_intro"


def test_an_explicit_textbook_style_is_never_overwritten():
    blocks = [_heading(), _illustration(illustration_style="textbook"), _paragraph()]
    tag_section_intro_illustrations(blocks)
    assert blocks[1].content["illustration_style"] == "textbook"


# ---------------------------------------------------------------------------
# Deterministic kids-audience apparatus override (code-level backstop for the
# prompt-level "real apparatus -> textbook by default, playful_infographic
# for a young audience" instruction, which real multi-sample testing showed
# the writer follows inconsistently - roughly 1 in 6 real apparatus blocks).
# ---------------------------------------------------------------------------


def test_young_learner_audience_classifier_positive_cases():
    assert _reads_as_young_learner_audience("Children aged 6 to 9 (early primary school)")
    assert _reads_as_young_learner_audience("Kids who love science")
    assert _reads_as_young_learner_audience("Students in grades 1-5")
    assert _reads_as_young_learner_audience("Young learners, age 7")
    assert _reads_as_young_learner_audience("Elementary school students")
    assert _reads_as_young_learner_audience("", "A kindergarten class")  # second text arg matches


def test_young_learner_audience_classifier_negative_cases():
    assert not _reads_as_young_learner_audience("Senior engineers and researchers")
    assert not _reads_as_young_learner_audience("Advanced practitioners seeking expert-level depth")
    assert not _reads_as_young_learner_audience("Professionals aged 25 to 60")
    assert not _reads_as_young_learner_audience("")
    assert not _reads_as_young_learner_audience("General audience with no prior experience")


def test_young_learner_age_range_requires_both_bounds_to_read_young():
    # A range where only one bound happens to be a small number must not
    # false-positive just because a number under 13 appears somewhere.
    assert not _reads_as_young_learner_audience("Professionals with 5 to 40 years of experience")


def _apparatus_illustration(*, illustration_style: str = "textbook") -> Block:
    return Block(
        type=BlockType.IMAGE,
        content={
            "kind": "illustration",
            "illustration_style": illustration_style,
            "expected_labels": ["Wheel", "Axle", "Effort", "Load"],
        },
    )


def test_override_fires_for_kids_audience_textbook_apparatus():
    blocks = [_apparatus_illustration(illustration_style="textbook")]
    apply_young_audience_apparatus_override(blocks, "Children aged 6 to 9")
    assert blocks[0].content["illustration_style"] == "playful_infographic"
    # Labels and every other field must survive untouched - this overrides
    # the style choice only, never the content.
    assert blocks[0].content["expected_labels"] == ["Wheel", "Axle", "Effort", "Load"]


def test_override_does_not_fire_for_non_kids_audience():
    blocks = [_apparatus_illustration(illustration_style="textbook")]
    apply_young_audience_apparatus_override(blocks, "Senior engineers and researchers")
    assert blocks[0].content["illustration_style"] == "textbook"


def test_override_does_not_fire_for_non_apparatus_content_under_kids_audience():
    """A decorative/default-style or section_intro image is never touched -
    `illustration_style == "textbook"` is the one signal this override acts
    on, confirmed to be the only reliable apparatus proxy in this pipeline."""
    blocks = [_apparatus_illustration(illustration_style=""), _apparatus_illustration(illustration_style="section_intro")]
    apply_young_audience_apparatus_override(blocks, "Children aged 6 to 9")
    assert blocks[0].content["illustration_style"] == ""
    assert blocks[1].content["illustration_style"] == "section_intro"


def test_override_is_a_no_op_when_writer_already_chose_playful_infographic():
    blocks = [_apparatus_illustration(illustration_style="playful_infographic")]
    apply_young_audience_apparatus_override(blocks, "Children aged 6 to 9")
    assert blocks[0].content["illustration_style"] == "playful_infographic"


def test_override_checks_every_given_audience_text_source():
    """Both `course_input.target_audience` and a template's own stated
    `audience` are real, independent sources - either one reading as young
    must trigger the override (see normalize_draft_blocks' own call site)."""
    blocks = [_apparatus_illustration(illustration_style="textbook")]
    apply_young_audience_apparatus_override(blocks, "General learners", "Children aged 6 to 9")
    assert blocks[0].content["illustration_style"] == "playful_infographic"


def test_override_is_a_no_op_with_no_audience_signal_at_all():
    blocks = [_apparatus_illustration(illustration_style="textbook")]
    apply_young_audience_apparatus_override(blocks, "", "")
    assert blocks[0].content["illustration_style"] == "textbook"


def test_an_illustration_not_followed_by_a_paragraph_is_left_untagged():
    blocks = [_heading(), _illustration(), _heading()]
    tag_section_intro_illustrations(blocks)
    assert blocks[1].content["illustration_style"] == ""


def test_an_illustration_not_opening_a_section_is_left_untagged():
    blocks = [_paragraph(), _illustration(), _paragraph()]
    tag_section_intro_illustrations(blocks)
    assert blocks[1].content["illustration_style"] == ""


def test_a_diagram_kind_image_is_never_tagged_section_intro():
    """illustration_style only ever means something for kind == "illustration" -
    a diagram/concept_experience block opening a section must never be
    mistaken for a section_intro illustration."""
    blocks = [_heading(), Block(type=BlockType.IMAGE, content={"kind": "diagram"}), _paragraph()]
    tag_section_intro_illustrations(blocks)
    assert blocks[1].content.get("illustration_style") in (None, "")


# Real, confirmed production case: a course generated against an uploaded
# "Kids Course Template" shipped "SME VERIFICATION" callouts carrying
# fabricated citation-shaped tags like "[G2.1]" on learner-facing pages -
# nothing in this codebase ever populates a "G"-prefixed reference with real
# backing content (unlike "[S1.3]", a genuine reference to an uploaded
# source excerpt), so every such tag is the writer model inventing a
# citation shape with nothing behind it.
def test_a_fabricated_g_prefixed_citation_tag_is_stripped():
    draft = DraftBlock(
        type=BlockType.PARAGRAPH,
        text="All claims must be checked by an SME before publication [G2.1].",
    )
    content = draft_to_content(draft)
    assert "[G2.1]" not in content["text"]
    assert content["text"] == "All claims must be checked by an SME before publication ."


def test_a_real_source_citation_tag_survives_the_same_filter():
    draft = DraftBlock(
        type=BlockType.PARAGRAPH,
        text="Refunds take 30 days [S1.3].",
    )
    content = draft_to_content(draft)
    assert "[S1.3]" in content["text"]


# A real "[A7.2]"-style artifact citation (app.schemas.research's
# `render_artifact_excerpts`, resolved by the editor's own citation UI as
# "Approved earlier material" - frontend/src/lib/editor/citations.ts's
# `originOf`) must survive this filter exactly like "[S...]" does - it is
# not a fabricated tag, and stripping it here would silently delete a real
# citation the editor still depends on, at the one chokepoint that feeds
# both the editor and the learner-facing export.
def test_a_real_artifact_citation_tag_survives_the_same_filter():
    draft = DraftBlock(
        type=BlockType.PARAGRAPH,
        text="Use groups/roles to manage permissions by job function [A14.1].",
    )
    content = draft_to_content(draft)
    assert "[A14.1]" in content["text"]


# Real, confirmed client feedback on a delivered course ("Heading casing is
# not right" - the writer had produced sentence case; Title Case is the
# required convention): a DB scan of generated courses earlier also found a
# genuine mix of Title Case and sentence case across headings, including
# directly-contradictory siblings ("Quiz: Quick Polarity Checks" vs "Quiz:
# Scope, use and verification"). `to_title_case_heading` is the
# deterministic enforcement backstop; the three mangling-risk examples below
# (DNA/SQL+NoSQL/French Revolution) are the ones a correct implementation
# must never corrupt.
class TestToTitleCaseHeading:
    def test_small_words_stay_lowercase_mid_heading(self):
        assert to_title_case_heading("Fundamental Concepts and Scale") == (
            "Fundamental Concepts and Scale"
        )

    def test_a_colon_introduced_clause_gets_its_own_capitalised_first_and_last_word(self):
        assert to_title_case_heading("Quiz: Quick Polarity Checks") == "Quiz: Quick Polarity Checks"
        assert to_title_case_heading("Quiz: Scope, use and verification") == (
            "Quiz: Scope, Use and Verification"
        )

    def test_an_acronym_is_never_lowercased(self):
        assert to_title_case_heading("DNA Replication") == "DNA Replication"

    def test_an_acronym_does_not_force_the_next_word_to_stay_capitalized(self):
        """An acronym is a mechanical (ALL-CAPS) signal, not a proper-noun-
        phrase signal - unlike the allowlist-chaining case below, the small
        word right after an acronym still lowercases normally when it isn't
        the heading's own first/last word."""
        assert to_title_case_heading("SQL and NoSQL") == "SQL and NoSQL"

    def test_mixed_internal_case_word_is_preserved(self):
        assert to_title_case_heading("Building With NoSQL Databases") == (
            "Building With NoSQL Databases"
        )

    def test_a_demonym_and_its_proper_noun_phrase_survive_together(self):
        assert to_title_case_heading("The French Revolution Explained") == (
            "The French Revolution Explained"
        )
        assert to_title_case_heading("Topics in the French Revolution") == (
            "Topics in the French Revolution"
        )

    def test_an_ordinary_word_is_capitalised_even_when_already_lowercase(self):
        assert to_title_case_heading("Visualising scale and growth over time") == (
            "Visualising Scale and Growth Over Time"
        )

    def test_the_first_and_last_word_are_always_capitalised_even_if_small(self):
        assert to_title_case_heading("what to look for") == "What to Look For"

    def test_empty_and_none_like_input_is_returned_unchanged(self):
        assert to_title_case_heading("") == ""

    def test_heading_block_content_is_title_cased_end_to_end(self):
        draft = DraftBlock(type=BlockType.HEADING, text="introduction to budgeting", level=2)
        content = draft_to_content(draft)
        assert content["text"] == "Introduction to Budgeting"


# --- apply_learning_approach_placement: deterministic structural reorder ----
# Real before/after generation testing (this session) showed the prompt-only
# STRUCTURAL PLACEMENT instruction (app.agents.prompts) works most, but not
# all, of the time. This mirrors place_template_visuals' own "deterministic,
# so placement never depends on a revision pass the AI may or may not get
# right" guarantee for the already-written block of the right TYPE - it can
# only reposition content that exists; a chapter missing it outright still
# relies on ReviewerAgent._hands_on_issues / _scenario_approach_issues (the
# existing presence-forcing retry gate) to produce it in the first place.


def _b(block_type: BlockType, section_key: str, **content) -> Block:
    return Block(type=block_type, content=content, meta=BlockMeta(section_key=section_key))


def _keys(blocks: list[Block]) -> list[str | None]:
    return [block.meta.section_key for block in blocks]


class TestApplyLearningApproachPlacement:
    def test_no_approaches_selected_is_a_no_op(self):
        blocks = [_b(BlockType.PARAGRAPH, "concept", text="concept text")]
        before = _keys(blocks)
        assert apply_learning_approach_placement(blocks, []) == 0
        assert _keys(blocks) == before

    def test_scenario_based_moves_a_late_case_study_before_concept(self):
        blocks = [
            _b(BlockType.HEADING, "introduction", text="Intro", level=1),
            _b(BlockType.PARAGRAPH, "introduction", text="intro text"),
            _b(BlockType.PARAGRAPH, "concept", text="concept text"),
            _b(BlockType.PARAGRAPH, "how_it_works", text="how it works"),
            _b(BlockType.CASE_STUDY, "case_study", context="c", challenge="ch", outcome="o"),
            _b(BlockType.EXERCISE, "exercise", instructions="do it"),
        ]
        assert apply_learning_approach_placement(blocks, ["scenario_based"]) == 1
        assert _keys(blocks) == [
            "introduction",
            "introduction",
            "case_study",
            "concept",
            "how_it_works",
            "exercise",
        ]

    def test_scenario_based_is_idempotent_once_correctly_placed(self):
        blocks = [
            _b(BlockType.HEADING, "introduction", text="Intro", level=1),
            _b(BlockType.CASE_STUDY, "case_study", context="c", challenge="ch", outcome="o"),
            _b(BlockType.PARAGRAPH, "concept", text="concept text"),
        ]
        assert apply_learning_approach_placement(blocks, ["scenario_based"]) == 0

    def test_scenario_based_is_a_no_op_when_no_case_study_or_story_block_exists(self):
        blocks = [
            _b(BlockType.PARAGRAPH, "introduction", text="intro"),
            _b(BlockType.PARAGRAPH, "concept", text="concept"),
        ]
        assert apply_learning_approach_placement(blocks, ["scenario_based"]) == 0

    def test_situation_based_moves_a_case_study_from_after_exercise_to_right_after_concept(self):
        blocks = [
            _b(BlockType.HEADING, "introduction", text="Intro", level=1),
            _b(BlockType.PARAGRAPH, "concept", text="concept text"),
            _b(BlockType.PARAGRAPH, "how_it_works", text="how it works"),
            _b(BlockType.EXERCISE, "exercise", instructions="do it"),
            _b(BlockType.CASE_STUDY, "case_study", context="c", challenge="ch", outcome="o"),
        ]
        assert apply_learning_approach_placement(blocks, ["situation_based"]) == 1
        assert _keys(blocks) == ["introduction", "concept", "case_study", "how_it_works", "exercise"]

    def test_scenario_and_situation_together_is_left_as_a_documented_conflict(self):
        """Opposite sides of Concept for the same block - a real, stated
        limitation, never silently resolved by guessing."""
        blocks = [
            _b(BlockType.HEADING, "introduction", text="Intro", level=1),
            _b(BlockType.PARAGRAPH, "concept", text="concept text"),
            _b(BlockType.CASE_STUDY, "case_study", context="c", challenge="ch", outcome="o"),
        ]
        before = _keys(blocks)
        assert apply_learning_approach_placement(blocks, ["scenario_based", "situation_based"]) == 0
        assert _keys(blocks) == before

    def test_hands_on_moves_the_only_exercise_from_the_late_section_to_mid_chapter(self):
        blocks = [
            _b(BlockType.HEADING, "introduction", text="Intro", level=1),
            _b(BlockType.PARAGRAPH, "concept", text="concept text"),
            _b(BlockType.PARAGRAPH, "how_it_works", text="how it works"),
            _b(BlockType.PARAGRAPH, "common_mistakes", text="mistakes"),
            _b(
                BlockType.EXERCISE,
                "exercise",
                instructions="do it",
                expected_outcome="works",
                steps=["a", "b"],
            ),
        ]
        assert apply_learning_approach_placement(blocks, ["hands_on"]) == 1
        assert _keys(blocks) == ["introduction", "concept", "how_it_works", "exercise", "common_mistakes"]

    def test_hands_on_leaves_a_second_closing_exercise_in_place(self):
        """The approach's own guidance explicitly allows a harder exercise to
        still close the chapter - only the single first qualifying block is
        ever moved, never a whole same-`section_key` run it shares with a
        separate, later exercise."""
        blocks = [
            _b(BlockType.HEADING, "introduction", text="Intro", level=1),
            _b(BlockType.PARAGRAPH, "concept", text="concept text"),
            _b(BlockType.PARAGRAPH, "how_it_works", text="how it works"),
            _b(BlockType.PARAGRAPH, "common_mistakes", text="mistakes"),
            _b(
                BlockType.EXERCISE,
                "exercise",
                instructions="first",
                expected_outcome="works",
                steps=["a"],
            ),
            _b(
                BlockType.CHALLENGE,
                "exercise",
                instructions="harder one",
                expected_outcome="works too",
                steps=["x"],
            ),
        ]
        assert apply_learning_approach_placement(blocks, ["hands_on"]) == 1
        keys_after = _keys(blocks)
        types_after = [block.type for block in blocks]
        # the first exercise moved to right after how_it_works; the second
        # (challenge) stays exactly where it was, still closing the chapter.
        assert keys_after == [
            "introduction",
            "concept",
            "how_it_works",
            "exercise",
            "common_mistakes",
            "exercise",
        ]
        assert types_after[3] is BlockType.EXERCISE
        assert types_after[-1] is BlockType.CHALLENGE

    def test_hands_on_without_a_worked_exercise_is_a_no_op(self):
        """A bare `exercise` block with no real expected_outcome/steps/hints
        is not a 'worked' exercise yet - nothing here to reposition; the
        existing presence gate (ReviewerAgent._hands_on_issues) is what
        catches this, not this function."""
        blocks = [
            _b(BlockType.PARAGRAPH, "how_it_works", text="how"),
            _b(BlockType.EXERCISE, "exercise", instructions="do it"),
        ]
        assert apply_learning_approach_placement(blocks, ["hands_on"]) == 0

    def test_example_driven_pulls_a_late_code_cell_into_concept(self):
        blocks = [
            _b(BlockType.HEADING, "introduction", text="Intro", level=1),
            _b(BlockType.PARAGRAPH, "concept", text="concept text"),
            _b(BlockType.PARAGRAPH, "how_it_works", text="how it works"),
            _b(BlockType.CODE_CELL, "technical_example", code="print(1)", language="python"),
        ]
        assert apply_learning_approach_placement(blocks, ["example_driven"]) == 1
        assert _keys(blocks) == ["introduction", "concept", "technical_example", "how_it_works"]

    def test_example_driven_is_a_no_op_when_no_code_block_exists(self):
        """Never forces a code-shaped example onto a topic that has none -
        the same 'never force a shape the data doesn't have' standard this
        module already applies elsewhere."""
        blocks = [
            _b(BlockType.PARAGRAPH, "concept", text="concept"),
            _b(BlockType.PARAGRAPH, "how_it_works", text="how"),
        ]
        assert apply_learning_approach_placement(blocks, ["example_driven"]) == 0

    def test_multiple_independent_approaches_all_apply_in_one_pass(self):
        blocks = [
            _b(BlockType.HEADING, "introduction", text="Intro", level=1),
            _b(BlockType.PARAGRAPH, "concept", text="concept text"),
            _b(BlockType.PARAGRAPH, "how_it_works", text="how it works"),
            _b(BlockType.PARAGRAPH, "common_mistakes", text="mistakes"),
            _b(BlockType.CASE_STUDY, "case_study", context="c", challenge="ch", outcome="o"),
            _b(
                BlockType.EXERCISE,
                "exercise",
                instructions="do it",
                expected_outcome="works",
                steps=["a"],
            ),
        ]
        moved = apply_learning_approach_placement(blocks, ["scenario_based", "hands_on"])
        assert moved == 2
        assert _keys(blocks) == [
            "introduction",
            "case_study",
            "concept",
            "how_it_works",
            "exercise",
            "common_mistakes",
        ]

    def test_no_concept_or_how_it_works_section_present_is_a_safe_no_op(self):
        """A custom/uploaded template without these section keys at all must
        never crash - just nothing to anchor against."""
        blocks = [_b(BlockType.CASE_STUDY, "custom_section", context="c", challenge="ch", outcome="o")]
        assert apply_learning_approach_placement(
            blocks, ["scenario_based", "situation_based", "hands_on", "example_driven"]
        ) == 0


class TestMoveLearningObjectivesNextToIntro:
    """Root-cause fix for a real, confirmed client complaint on a shipped
    course: "Learning objectives should be next to topic introduction. Now
    it is coming after flowchart." - nothing previously pinned a chapter's
    LEARNING_OBJECTIVES block to any particular position."""

    def test_objectives_after_a_diagram_are_moved_right_after_the_intro(self):
        blocks = [
            _b(BlockType.HEADING, "introduction", text="Intro", level=1),
            _b(BlockType.IMAGE, "introduction", kind="illustration", illustration_style="section_intro"),
            _b(BlockType.PARAGRAPH, "introduction", text="topic introduction text"),
            _b(BlockType.IMAGE, "concept", kind="diagram"),
            _b(BlockType.LEARNING_OBJECTIVES, "concept", items=["a", "b"]),
            _b(BlockType.PARAGRAPH, "concept", text="concept text"),
        ]
        assert move_learning_objectives_next_to_intro(blocks) is True
        types = [b.type for b in blocks]
        assert types == [
            BlockType.HEADING,
            BlockType.IMAGE,
            BlockType.PARAGRAPH,
            BlockType.LEARNING_OBJECTIVES,
            BlockType.IMAGE,
            BlockType.PARAGRAPH,
        ]

    def test_already_directly_after_intro_is_a_no_op(self):
        blocks = [
            _b(BlockType.HEADING, "introduction", text="Intro", level=1),
            _b(BlockType.PARAGRAPH, "introduction", text="topic introduction text"),
            _b(BlockType.LEARNING_OBJECTIVES, "concept", items=["a"]),
            _b(BlockType.PARAGRAPH, "concept", text="concept text"),
        ]
        before = [b.type for b in blocks]
        assert move_learning_objectives_next_to_intro(blocks) is False
        assert [b.type for b in blocks] == before

    def test_objectives_grouped_under_the_intro_s_own_section_key_is_a_no_op(self):
        blocks = [
            _b(BlockType.HEADING, "introduction", text="Intro", level=1),
            _b(BlockType.PARAGRAPH, "introduction", text="topic introduction text"),
            _b(BlockType.LEARNING_OBJECTIVES, "introduction", items=["a"]),
            _b(BlockType.PARAGRAPH, "concept", text="concept text"),
        ]
        before = [b.type for b in blocks]
        assert move_learning_objectives_next_to_intro(blocks) is False
        assert [b.type for b in blocks] == before

    def test_no_learning_objectives_block_is_a_safe_no_op(self):
        blocks = [
            _b(BlockType.HEADING, "introduction", text="Intro", level=1),
            _b(BlockType.PARAGRAPH, "introduction", text="intro text"),
            _b(BlockType.PARAGRAPH, "concept", text="concept text"),
        ]
        assert move_learning_objectives_next_to_intro(blocks) is False

    def test_no_introduction_section_present_is_a_safe_no_op(self):
        """A custom/uploaded template without an "introduction"/"intro"
        section key at all must never crash - just nothing to anchor
        against."""
        blocks = [_b(BlockType.LEARNING_OBJECTIVES, "custom_section", items=["a"])]
        assert move_learning_objectives_next_to_intro(blocks) is False
