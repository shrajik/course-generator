"""Regression tests for app.course.text_cleanup (research-report finding G2:
orphaned "<space>." artifacts left behind by stripped citation markers)."""

from app.course.text_cleanup import clean_chapter_prose
from app.schemas.blocks import BlockType
from app.schemas.document import Block


def _block(block_type: BlockType, content: dict) -> Block:
    return Block(id="b1", type=block_type, level=2, content=content)


def test_cleans_the_real_confirmed_defect_pattern_in_a_paragraph():
    blocks = [
        _block(
            BlockType.PARAGRAPH,
            {"text": "Always get sign-off before changing guardrails ."},
        )
    ]
    cleaned = clean_chapter_prose(blocks)
    assert cleaned[0].content["text"] == "Always get sign-off before changing guardrails."


def test_cleans_the_pattern_inside_nested_list_and_dict_fields():
    blocks = [
        _block(
            BlockType.CASE_STUDY,
            {
                "title": "Rollout",
                "context": "A team shipped a change in any shared environment .",
                "challenge": "x",
                "actions": ["Reviewed the diff .", "Ran the suite"],
                "outcome": "y",
                "lessons": ["Never skip review ."],
            },
        )
    ]
    cleaned = clean_chapter_prose(blocks)
    content = cleaned[0].content
    assert content["context"] == "A team shipped a change in any shared environment."
    assert content["actions"] == ["Reviewed the diff.", "Ran the suite"]
    assert content["lessons"] == ["Never skip review."]


def test_does_not_touch_a_genuine_ellipsis_or_abbreviation():
    blocks = [
        _block(
            BlockType.PARAGRAPH,
            {"text": "To be continued ... as with e.g. this common abbreviation."},
        )
    ]
    cleaned = clean_chapter_prose(blocks)
    assert cleaned[0].content["text"] == "To be continued ... as with e.g. this common abbreviation."


def test_never_touches_code_or_code_cell_blocks():
    code_content = {"language": "python", "code": "assert x == 1 ."}
    blocks = [_block(BlockType.CODE, code_content)]
    cleaned = clean_chapter_prose(blocks)
    assert cleaned[0].content["code"] == "assert x == 1 ."
