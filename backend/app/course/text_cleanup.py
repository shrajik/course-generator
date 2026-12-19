"""Deterministic post-generation prose cleanup.

Real, confirmed defect found by direct inspection of a stored, genuinely
AI-generated chapter (industry-research audit, docs/
INDUSTRY_RESEARCH_AND_GAP_ANALYSIS.md, finding G2): an orphaned space before
a sentence-ending period - e.g. "...before changing guardrails ." instead of
"...before changing guardrails." - almost certainly left behind when an
inline citation/footnote marker (e.g. "[1]", "*") was stripped out after the
model wrote it, but the space that used to separate the marker from the
period was not. None of the Reviewer's existing checks (accuracy,
completeness, pacing, repetition - see app.agents.reviewer) are designed to
catch this failure mode, since it is a pure formatting artifact, not a
content judgement call - exactly the kind of defect a small, cheap,
deterministic pass should fix with no AI call at all, run once right after
the writer produces a chapter and before the reviewer (or anyone else) ever
reads it.
"""

from __future__ import annotations

import re
from typing import Any

from app.schemas.blocks import BlockType
from app.schemas.document import Block

# A letter, digit, closing bracket or percent sign, then one or more spaces/
# tabs, then a single period not itself followed by another period (so a
# genuine ellipsis - "...", or "word ..." - is never touched: the lookahead
# fails on its own second dot). This is deliberately narrow: it only ever
# COLLAPSES whitespace that sits between real content and a lone full stop,
# never removes or rewrites any actual word.
_ORPHANED_PERIOD_RE = re.compile(r"(?<=[A-Za-z0-9)%])[ \t]+\.(?!\.)")

# Code is the one place a stray "word ." could be meaningful (a string
# literal, a comment, a regex) rather than a formatting artifact - a static
# `code` sample and a runnable `code_cell` are both left completely alone.
_SKIP_BLOCK_TYPES = frozenset({BlockType.CODE, BlockType.CODE_CELL})


def _clean(value: Any) -> Any:
    """Recurses into every string this block's content can hold - a flat
    `text` field, a list of strings (`items`/`steps`/`lessons`/...), or a
    list of nested objects (`QuizContent.questions`, `TableContent.rows`) -
    without hardcoding each content schema's own shape: whatever JSON-like
    structure `validate_content` produced, every string inside it gets the
    same cleanup."""
    if isinstance(value, str):
        return _ORPHANED_PERIOD_RE.sub(".", value)
    if isinstance(value, list):
        return [_clean(item) for item in value]
    if isinstance(value, dict):
        return {key: _clean(item) for key, item in value.items()}
    return value


def clean_chapter_prose(blocks: list[Block]) -> list[Block]:
    """Returns `blocks` with every block's content run through `_clean`,
    skipping `code`/`code_cell` blocks entirely. Reassigns `block.content`
    directly rather than `model_copy` - `Block` has no `validate_assignment`,
    so this never re-triggers `_validate_content` and never risks rejecting
    already-valid content; it mutates and returns the same list, matching
    how a caller like `CourseService._generate_chapter` already treats
    `blocks` as its own local list to finish preparing before it is saved."""
    for block in blocks:
        if block.type in _SKIP_BLOCK_TYPES:
            continue
        block.content = _clean(block.content)
    return blocks
