"""Make a document safe to print: every page fits its sheet.

A stored document can legitimately contain a page taller than a sheet. The
layout engine grows a page rather than clip a block it cannot split (see the
"Fresh page, unsplittable and taller than a page" fallback in
`layout.flow_blocks`), and the editor grows a page when a code cell's output
pushes the content below it down (`growBlock` in the frontend). That is right
for editing - one cell stays one cell - but a PDF sheet has a fixed size, so
content past its bottom edge is cut off or spills onto an unrelated sheet.

`paginate_for_print` is the step that closes that gap. It works on a COPY, so
the stored document - and what the editor shows - is never altered, and it only
touches the pages that actually overflow: a document where everything fits is
returned as-is, byte for byte.

For an overflowing page the blocks are laid out again with the same engine that
paginated the document in the first place, with one difference: a code cell
too tall for any page may be split between lines (`split_code_cell`). Cells
that merely do not fit the *remaining* space are moved whole to the next page.
"""

from __future__ import annotations

from app.core.ids import page_id
from app.course.document.builder import _page_size_for
from app.course.document.layout import NEAR_FIT_TOLERANCE, flow_blocks
from app.course.document.layout_validator import page_overflow
from app.core.logging import get_logger
from app.schemas.blocks import BlockType
from app.schemas.document import CourseDocument, Page
from app.schemas.template import CourseTemplate, PageGeometry

log = get_logger(__name__)

# Estimates err high by design; a couple of px of drift is not an overflow.
# A genuine math-correctness guard (did a GROWN page's own size round-trip
# cleanly) - not the question NEAR_FIT_TOLERANCE answers below, so this stays
# strict and is never used for the page_overflow check.
_TOLERANCE = 2.0


def _needs_repagination(page: Page, sheet: PageGeometry) -> bool:
    if page.kind != "content":
        return False  # cover and contents pages are generated at sheet size
    if page.size.height > sheet.height + _TOLERANCE:
        return True
    # NEAR_FIT_TOLERANCE (layout.py), not _TOLERANCE: a page whose content
    # lands up to NEAR_FIT_TOLERANCE past its own nominal boundary is
    # exactly what flow_blocks's own placement check already decided was
    # safe to leave there (see that constant's own docstring) - re-flowing
    # it for print would be a no-op (the same engine, the same inputs,
    # reproducing the identical placement) that only wastes a pass. Real,
    # confirmed bug this closes: before NEAR_FIT_TOLERANCE existed this
    # strict a number was never wrong; once flow_blocks started using it,
    # this call site didn't follow, so it kept flagging pages flow_blocks
    # itself already considered print-safe (confirmed via a real export -
    # no clipping, footer renders cleanly below the content either way).
    return page_overflow(page) > NEAR_FIT_TOLERANCE


def _reading_order(page: Page):
    # A section_intro image shares its paragraph's y; the pair is only
    # re-recognised when the image comes first.
    return sorted(
        page.blocks,
        key=lambda b: (b.layout.y, 0 if b.type is BlockType.IMAGE else 1, b.layout.x),
    )


def paginate_for_print(document: CourseDocument, template: CourseTemplate) -> CourseDocument:
    sheet = template.theme.geometry()
    if not any(_needs_repagination(page, sheet) for page in document.pages):
        return document

    printable = document.model_copy(deep=True)
    pages: list[Page] = []
    for page in printable.pages:
        if not _needs_repagination(page, sheet):
            pages.append(page)
            continue

        laid_out = flow_blocks(
            _reading_order(page), geometry=sheet, split_oversized_cells=True
        )
        log.info(
            "PRINT_REPAGINATED page=%s sheets=%s height=%s",
            page.page_number,
            len(laid_out),
            page.size.height,
        )
        for blocks in laid_out:
            resized = _page_size_for(blocks, sheet)
            if resized.height > sheet.height + _TOLERANCE:
                # Visibility backstop for the same bug class `layout.py`'s
                # `_SPLITTABLE_LIST_KEYS` now covers for every known block
                # type: if some OTHER, still-unsplittable block (a future
                # kind, or a single list item too tall on its own) makes it
                # here anyway, this page will still render past the sheet
                # and produce the exact "near/fully-blank physical PDF
                # page, footer riding onto the fragment after it" symptom -
                # logged loudly rather than shipped silently, so it surfaces
                # in production logs instead of only in a client's PDF.
                log.warning(
                    "PRINT_REPAGINATION_STILL_OVERSIZED page=%s height=%s sheet_height=%s",
                    page.page_number,
                    resized.height,
                    sheet.height,
                )
            pages.append(
                page.model_copy(
                    update={
                        "size": resized,
                        "blocks": blocks,
                    }
                )
            )

    # Ids and numbers follow the new order.
    for number, page in enumerate(pages, start=1):
        page.page_number = number
        page.id = page_id(number)
    printable.pages = pages
    return printable
