"""Shared structural validation for a nested table-of-contents tree.

Used only by `TocItem`/`TocSection` (`app.schemas.course`) - the one place a
user-supplied TOC tree is validated at the API boundary. `ChapterSection`
(`app.schemas.blueprint`) is AI-structured output that `PlannerAgent.
_reconcile_chapters` always rebuilds FROM an already-validated `TocItem`
when the user's TOC has any sections at all, so an over-deep or duplicate
AI proposal there is discarded by reconciliation, never persisted - adding
a raising validator to that schema would fight its own `extra="ignore"`
leniency, which exists specifically to tolerate imperfect AI output.
"""

from __future__ import annotations

from typing import Protocol

MAX_TOC_DEPTH = 4  # Chapter(1) + Section(2) + Subsection(3) + Topic(4)


class _TocNode(Protocol):
    title: str
    sections: list["_TocNode"]


def validate_section_tree(sections: list[_TocNode], *, level: int = 2) -> None:
    """Enforce the 4-level ceiling (Chapter/Section/Subsection/Topic) and
    sibling-title uniqueness. The SAME title under two DIFFERENT parents is
    fine (e.g. "Examples" under two different sections) - only duplicates
    among one parent's own direct children are rejected."""
    seen: dict[str, str] = {}
    for section in sections:
        key = section.title.strip().lower()
        if key in seen:
            raise ValueError(f"Duplicate section title under the same parent: {seen[key]!r}")
        seen[key] = section.title
        if section.sections:
            if level >= MAX_TOC_DEPTH:
                raise ValueError(
                    "TOC may not nest deeper than 4 levels (Chapter > Section > "
                    "Subsection > Topic)"
                )
            validate_section_tree(section.sections, level=level + 1)
