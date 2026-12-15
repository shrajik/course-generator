"""Reviewer checks from the client's accessibility, Bloom and style standards."""

from __future__ import annotations

from app.agents.reviewer import (
    _bullet_infographic_issues,
    _diagram_context_issues,
    _pedagogy_issues,
    _standards_issues,
)
from app.course.design_models import design_issues
from app.schemas.blocks import BlockType
from app.schemas.design import DesignModels
from app.schemas.document import Block
from app.schemas.learner import LearnerProfile

PROFILE = LearnerProfile()
BLOOM = DesignModels(models=["bloom"])


def _b(block_type: BlockType, **content) -> Block:
    return Block(type=block_type, content=content)


def _objectives(*items: str) -> Block:
    return _b(BlockType.LEARNING_OBJECTIVES, items=list(items))


def _descriptions(issues) -> str:
    return " | ".join(i.description for i in issues)


# --- opt-in -------------------------------------------------------------------


def test_nothing_is_checked_for_a_course_that_never_opted_in():
    blocks = [_b(BlockType.IMAGE, alt=""), _b(BlockType.HEADING, text="A", level=2),
              _b(BlockType.HEADING, text="B", level=4)]
    assert _standards_issues(blocks, None, None) == []
    assert _standards_issues(blocks, None, DesignModels()) == []


def test_a_learner_profile_or_a_design_model_switches_the_checks_on():
    blocks = [_b(BlockType.IMAGE, alt="")]
    assert _standards_issues(blocks, PROFILE, None)
    assert _standards_issues(blocks, None, DesignModels(models=["gagne"]))


# --- alt text -----------------------------------------------------------------


def test_an_image_without_alt_text_is_a_major_accessibility_issue():
    issues = _standards_issues([_b(BlockType.IMAGE, alt="")], PROFILE, None)
    assert issues[0].severity == "major" and issues[0].category == "accessibility"
    assert issues[0].block_index == 0


def test_alt_text_or_the_decorative_mark_satisfies_the_check():
    assert _standards_issues([_b(BlockType.IMAGE, alt="A diagram of the flow")], PROFILE, None) == []
    assert _standards_issues([_b(BlockType.IMAGE, alt="", decorative=True)], PROFILE, None) == []


def test_the_contents_page_image_is_exempt():
    assert _standards_issues([_b(BlockType.IMAGE, kind="toc", alt="")], PROFILE, None) == []


# --- heading hierarchy --------------------------------------------------------


def test_a_skipped_heading_level_is_reported_at_the_offending_heading():
    blocks = [_b(BlockType.HEADING, text="A", level=2), _b(BlockType.HEADING, text="B", level=4)]
    issues = _standards_issues(blocks, PROFILE, None)
    assert "H2 to H4" in issues[0].description and issues[0].block_index == 1


def test_going_back_up_or_down_one_level_is_fine():
    blocks = [_b(BlockType.HEADING, text="A", level=2), _b(BlockType.HEADING, text="B", level=3),
              _b(BlockType.HEADING, text="C", level=2)]
    assert _standards_issues(blocks, PROFILE, None) == []


# --- objectives and assessment ------------------------------------------------


def test_a_verb_outside_the_approved_bank_is_reported():
    issues = _standards_issues([_objectives("Learners will be able to ponder the design.")], PROFILE, None)
    assert "ponder" in _descriptions(issues)


def test_an_unmeasurable_verb_is_left_to_the_existing_check_not_reported_twice():
    blocks = [_objectives("Learners will be able to understand the design.")]
    assert _standards_issues(blocks, PROFILE, None) == []
    assert "understand" in _descriptions(_pedagogy_issues(blocks, PROFILE))


def test_the_verb_bank_is_not_reported_twice_when_bloom_is_selected():
    blocks = [_objectives("Learners will be able to ponder the design.")]
    assert _standards_issues(blocks, PROFILE, BLOOM) == []
    assert "ponder" in _descriptions(design_issues(blocks, BLOOM))


def test_a_create_objective_assessed_only_by_a_quiz_is_flagged():
    blocks = [_objectives("Learners will be able to design a pipeline."), _b(BlockType.QUIZ, questions=[])]
    issues = _standards_issues(blocks, PROFILE, None)
    assert any(i.category == "assessment" and i.severity == "major" for i in issues)


def test_an_evaluate_objective_assessed_only_by_a_quiz_is_flagged():
    blocks = [_objectives("Learners will be able to justify a choice."), _b(BlockType.QUIZ, questions=[])]
    assert any(i.category == "assessment" for i in _standards_issues(blocks, PROFILE, None))


def test_an_open_ended_task_alongside_the_quiz_satisfies_the_rule():
    blocks = [
        _objectives("Learners will be able to design a pipeline."),
        _b(BlockType.QUIZ, questions=[]),
        _b(BlockType.EXERCISE, instructions="Build one."),
    ]
    assert not any(i.category == "assessment" for i in _standards_issues(blocks, PROFILE, None))


def test_a_quiz_is_fine_for_a_remember_objective():
    blocks = [_objectives("Learners will be able to list the stages."), _b(BlockType.QUIZ, questions=[])]
    assert not any(i.category == "assessment" for i in _standards_issues(blocks, PROFILE, None))


def test_the_objective_template_is_checked_for_bloom_and_addie_only():
    plain = [_objectives("Describe the pipeline.")]
    assert any("Learners will be able to" in i.description for i in design_issues(plain, BLOOM))
    assert any("Learners will be able to" in i.description for i in design_issues(plain, DesignModels(models=["addie"])))
    assert not any("Learners will be able to" in i.description for i in design_issues(plain, DesignModels(models=["gagne"])))
    ok = [_objectives("Learners will be able to describe the pipeline.")]
    assert design_issues(ok, BLOOM) == []


# --- house style --------------------------------------------------------------


def _style(text: str) -> str:
    issues = _pedagogy_issues([_b(BlockType.PARAGRAPH, text=text)], PROFILE)
    return " | ".join(i.suggestion for i in issues)


def test_should_for_a_required_action_is_reported():
    assert "must" in _style("You should restart the service.")


def test_thank_you_is_reported():
    assert "thank you" in _style("Thank you for reading.")


def test_clean_text_has_no_style_issue():
    assert _style("You must restart the service.") == ""


# --- decorative images in the PDF --------------------------------------------


def test_a_decorative_image_is_exported_with_empty_alt_text():
    from app.course.templates.registry import load_template
    from app.render.html_renderer import render_document_html
    from app.schemas.document import CourseDocument, Page

    image = _b(BlockType.IMAGE, path="assets/x.png", alt="A pretty swirl", decorative=True, width=400, height=300)
    document = CourseDocument(
        document_id="d", course_id="c", course_title="T", template_id="technical_v1",
        pages=[Page(id="p1", page_number=1, kind="content", blocks=[image])],
    )
    html = render_document_html(document, load_template("technical_v1"), asset_prefix="../")
    assert 'alt=""' in html and "A pretty swirl" not in html


# --- explanatory context around a diagram/flowchart ---------------------------


_LONG_PARAGRAPH = (
    "Before a request is granted, the system checks the caller's identity, "
    "evaluates every attached policy and only then returns a decision."
)
_SHORT_PARAGRAPH = "See below."


def _diagram(**content) -> Block:
    content.setdefault("kind", "diagram")
    return _b(BlockType.IMAGE, **content)


def test_runs_unconditionally_even_without_a_learner_profile_or_design_model():
    blocks = [_b(BlockType.HEADING, text="A", level=2), _diagram(), _b(BlockType.HEADING, text="B", level=2)]
    assert _diagram_context_issues(blocks) == []  # no safe target, not that it's silently approved


def test_a_diagram_with_a_substantial_paragraph_before_it_is_not_flagged():
    blocks = [_b(BlockType.PARAGRAPH, text=_LONG_PARAGRAPH), _diagram()]
    assert _diagram_context_issues(blocks) == []


def test_a_diagram_with_a_substantial_paragraph_after_it_is_not_flagged():
    blocks = [_diagram(), _b(BlockType.PARAGRAPH, text=_LONG_PARAGRAPH)]
    assert _diagram_context_issues(blocks) == []


def test_a_diagram_after_a_too_short_paragraph_is_flagged_at_the_paragraph():
    blocks = [_b(BlockType.PARAGRAPH, text=_SHORT_PARAGRAPH), _diagram()]
    issues = _diagram_context_issues(blocks)
    assert len(issues) == 1
    assert issues[0].severity == "major"
    assert issues[0].block_index == 0  # the paragraph, never the diagram's own index


def test_a_diagram_before_a_too_short_paragraph_is_flagged_at_the_paragraph():
    blocks = [_diagram(), _b(BlockType.PARAGRAPH, text=_SHORT_PARAGRAPH)]
    issues = _diagram_context_issues(blocks)
    assert len(issues) == 1
    assert issues[0].block_index == 1


def test_a_diagram_flanked_only_by_headings_has_no_safe_surgical_target_and_is_skipped():
    """No adjacent block is even TEXTUAL_BLOCK_TYPES - a surgical revision can
    only REPLACE an existing block, never insert a new paragraph, so there is
    nothing safe to point this at (see _diagram_context_issues's own
    docstring)."""
    blocks = [
        _b(BlockType.HEADING, text="A", level=2), _diagram(),
        _b(BlockType.HEADING, text="B", level=2),
    ]
    assert _diagram_context_issues(blocks) == []


def test_a_concept_experience_visual_is_also_checked():
    blocks = [_diagram(kind="concept_experience"), _b(BlockType.PARAGRAPH, text=_SHORT_PARAGRAPH)]
    assert len(_diagram_context_issues(blocks)) == 1


def test_a_photographic_illustration_is_never_flagged():
    blocks = [_diagram(kind="illustration"), _b(BlockType.PARAGRAPH, text=_SHORT_PARAGRAPH)]
    assert _diagram_context_issues(blocks) == []


def test_a_decorative_diagram_is_never_flagged():
    blocks = [_diagram(decorative=True), _b(BlockType.PARAGRAPH, text=_SHORT_PARAGRAPH)]
    assert _diagram_context_issues(blocks) == []


def test_a_diagram_at_the_very_start_or_end_of_the_chapter_only_checks_its_one_real_neighbour():
    blocks = [_diagram(), _b(BlockType.PARAGRAPH, text=_LONG_PARAGRAPH)]
    assert _diagram_context_issues(blocks) == []
    blocks = [_b(BlockType.PARAGRAPH, text=_LONG_PARAGRAPH), _diagram()]
    assert _diagram_context_issues(blocks) == []


# --- bullets that should be infographics ---------------------------------------


def _bullets_block(*items: str, numbered: bool = False) -> Block:
    if numbered:
        text = "\n".join(f"{i}. {item}" for i, item in enumerate(items, start=1))
    else:
        text = "\n".join(f"- {item}" for item in items)
    return _b(BlockType.PARAGRAPH, text=text)


def test_nothing_is_checked_for_a_course_that_never_opted_in_either():
    # Unconditional, same as _diagram_context_issues - no profile/design needed.
    blocks = [_bullets_block("Principal", "Action", "Resource", "Effect")]
    assert len(_bullet_infographic_issues(blocks)) == 1


def test_a_short_bulleted_list_of_named_items_is_flagged_as_an_infographic_candidate():
    blocks = [_bullets_block("Principal", "Action", "Resource", "Effect")]
    issues = _bullet_infographic_issues(blocks)
    assert len(issues) == 1
    assert issues[0].block_index == 0
    assert "honeycomb" in issues[0].suggestion
    assert "Principal" in issues[0].suggestion and "Effect" in issues[0].suggestion


def test_a_numbered_short_list_is_flagged_with_chevron_process_instead():
    blocks = [_bullets_block("Validate input", "Check permissions", "Log request", numbered=True)]
    issues = _bullet_infographic_issues(blocks)
    assert len(issues) == 1
    assert "chevron_process" in issues[0].suggestion


def test_an_ordinary_paragraph_with_no_bullets_is_never_flagged():
    blocks = [_b(BlockType.PARAGRAPH, text=_LONG_PARAGRAPH)]
    assert _bullet_infographic_issues(blocks) == []


def test_a_paragraph_with_just_one_incidental_dash_is_never_flagged():
    blocks = [_b(BlockType.PARAGRAPH, text="This step - the critical one - must run first, then the rest follow.")]
    assert _bullet_infographic_issues(blocks) == []


def test_a_bulleted_list_of_full_sentences_is_never_flagged():
    """Real explanatory steps (long sentences), not short named items - converting
    these to a diagram would paraphrase/compress real content, which this check
    must never risk."""
    blocks = [_bullets_block(
        "Open the configuration file and locate the database connection section",
        "Update the hostname to match your new server's address",
        "Restart the service so the new configuration takes effect",
    )]
    assert _bullet_infographic_issues(blocks) == []


def test_too_few_or_too_many_bullet_items_is_never_flagged():
    blocks = [_bullets_block("Only one item")]
    assert _bullet_infographic_issues(blocks) == []
    blocks = [_bullets_block(*[f"Item {i}" for i in range(7)])]
    assert _bullet_infographic_issues(blocks) == []


def test_only_paragraph_blocks_are_checked_not_learning_objectives_or_summary():
    blocks = [_objectives("Principal", "Action", "Resource", "Effect")]
    assert _bullet_infographic_issues(blocks) == []
