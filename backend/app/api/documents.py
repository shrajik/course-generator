"""Document endpoints: AI patch editing and PDF export."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import FileResponse, HTMLResponse

from app.api.course_authorization import (
    check_document_owner,
    check_document_owner_for_docx_export,
    check_document_owner_for_pdf_export,
    check_document_owner_for_pptx_export,
)
from app.api.dependencies import get_current_user_if_db_enabled
from app.core.ids import slugify
from app.course.companions import companion_deliverables
from app.course.compliance import build_report
from app.course.design_models import design_outputs
from app.db.models import User
from app.schemas.document import (
    CourseDocument,
    RegenerateVisualsRequest,
    RegenerateVisualsResponse,
    RepairVisualsResponse,
    UpdateConceptVisualSpecRequest,
    UpdateConceptVisualSpecResponse,
)
from app.schemas.patch import AiEditRequest, AiEditResponse
from app.services.course_service import CourseService, get_course_service
from app.schemas.visual_review import VisualReviewReport
from app.services.visual_review import load_visual_review
from app.services.document_service import DocumentService, get_document_service

router = APIRouter(prefix="/api/documents", tags=["documents"])


def _service() -> DocumentService:
    return get_document_service()


def _course_service() -> CourseService:
    return get_course_service()


@router.get("/{document_id}", response_model=CourseDocument)
async def get_document(
    document_id: str,
    service: DocumentService = Depends(_service),
    course_service: CourseService = Depends(_course_service),
    current_user: User | None = Depends(get_current_user_if_db_enabled),
) -> CourseDocument:
    await check_document_owner(document_id, current_user, course_service, service)
    return await service.load(document_id)


@router.put("/{document_id}", response_model=CourseDocument)
async def save_document(
    document_id: str,
    document: CourseDocument,
    service: DocumentService = Depends(_service),
    course_service: CourseService = Depends(_course_service),
    current_user: User | None = Depends(get_current_user_if_db_enabled),
) -> CourseDocument:
    """Persist manual editor changes (move/resize/type/insert/delete/style).

    The URL's `document_id` is authoritative: whatever `document_id`/`course_id`
    the body carries is discarded in favour of the server-known values, so a
    user can't redirect a save onto another user's document by editing the
    JSON their browser sends.
    """
    await check_document_owner(document_id, current_user, course_service, service)
    saved = await service.save(document_id, document)
    if current_user is not None:
        await course_service.record_activity(
            saved.course_id, str(current_user.id), current_user.email, "updated"
        )
    return saved


@router.post("/{document_id}/ai-edit", response_model=AiEditResponse)
async def ai_edit(
    document_id: str,
    request: AiEditRequest,
    service: DocumentService = Depends(_service),
    course_service: CourseService = Depends(_course_service),
    current_user: User | None = Depends(get_current_user_if_db_enabled),
) -> AiEditResponse:
    """Ask the AI to change selected blocks. Returns the patch it produced."""
    await check_document_owner(document_id, current_user, course_service, service)
    return await service.ai_edit(document_id, request)


@router.put(
    "/{document_id}/blocks/{block_id}/visual-spec",
    response_model=UpdateConceptVisualSpecResponse,
)
async def update_visual_spec(
    document_id: str,
    block_id: str,
    request: UpdateConceptVisualSpecRequest,
    service: DocumentService = Depends(_service),
    course_service: CourseService = Depends(_course_service),
    current_user: User | None = Depends(get_current_user_if_db_enabled),
) -> UpdateConceptVisualSpecResponse:
    """Edit a concept_experience OR diagram (flow_chart/process/etc.)
    visual's own structured spec (a label/color/node-order fix) and
    re-render it deterministically - no AI call, the exported PDF keeps
    rendering this the same static way it always has."""
    course_id = await check_document_owner(document_id, current_user, course_service, service)
    response = await service.update_visual_spec(document_id, block_id, request.spec)
    if current_user is not None:
        await course_service.record_activity(
            course_id, str(current_user.id), current_user.email, "updated"
        )
    return response


@router.post("/{document_id}/blocks/{block_id}/visual-spec/preview")
async def preview_visual_spec(
    document_id: str,
    block_id: str,
    request: UpdateConceptVisualSpecRequest,
    service: DocumentService = Depends(_service),
    course_service: CourseService = Depends(_course_service),
    current_user: User | None = Depends(get_current_user_if_db_enabled),
) -> dict:
    """Render a DRAFT spec exactly as Save would, without persisting
    anything - the live-preview call a flowchart/concept editor makes on
    every edit. Returns `{"svg": "..."}` or `{"html": "..."}`."""
    await check_document_owner(document_id, current_user, course_service, service)
    return await service.preview_visual_spec(document_id, block_id, request.spec)


@router.post("/{document_id}/blocks/{block_id}/visual-spec/reconstruct")
async def reconstruct_diagram_spec(
    document_id: str,
    block_id: str,
    service: DocumentService = Depends(_service),
    course_service: CourseService = Depends(_course_service),
    current_user: User | None = Depends(get_current_user_if_db_enabled),
) -> dict:
    """For a diagram block generated before spec persistence existed: one
    AI call reconstructing a real, editable spec from the block's own
    stored brief - never saved automatically, the editor seeds itself from
    the result and only persists it via a normal Save."""
    await check_document_owner(document_id, current_user, course_service, service)
    return await service.reconstruct_diagram_spec(document_id, block_id)


@router.post("/{document_id}/regenerate-visuals", response_model=RegenerateVisualsResponse)
async def regenerate_visuals(
    document_id: str,
    request: RegenerateVisualsRequest,
    service: DocumentService = Depends(_service),
    course_service: CourseService = Depends(_course_service),
    current_user: User | None = Depends(get_current_user_if_db_enabled),
) -> RegenerateVisualsResponse:
    """Re-render every image block in this document with the current
    renderer/prompt code, even ones that already have an asset - for an
    existing course generated before a visual-styling change, since a
    rendered diagram/image is a static file that never updates on its own.
    `request.kinds` narrows this to specific image kinds (e.g. ["diagram"]
    to only touch deterministic, free-to-re-render diagrams, not also
    re-spend on every AI-generated illustration) - blank means everything.
    """
    course_id = await check_document_owner(document_id, current_user, course_service, service)
    response = await service.regenerate_all_visuals(document_id, kinds=request.kinds)
    if current_user is not None:
        await course_service.record_activity(
            course_id, str(current_user.id), current_user.email, "updated"
        )
    return response


@router.post("/{document_id}/visual-review", response_model=VisualReviewReport)
async def review_visuals(
    document_id: str,
    fix: bool = True,
    service: DocumentService = Depends(_service),
    course_service: CourseService = Depends(_course_service),
    current_user: User | None = Depends(get_current_user_if_db_enabled),
) -> VisualReviewReport:
    """Check every picture and diagram against the text beside it and, with
    `fix` (the default), regenerate only the ones that fail."""
    course_id = await check_document_owner(document_id, current_user, course_service, service)
    report = await service.review_visuals(document_id, fix=fix)
    if current_user is not None and report.counts()["regenerated"]:
        await course_service.record_activity(course_id, str(current_user.id), current_user.email, "updated")
    return report


@router.get("/{document_id}/visual-review", response_model=VisualReviewReport | None)
async def get_visual_review(
    document_id: str,
    service: DocumentService = Depends(_service),
    course_service: CourseService = Depends(_course_service),
    current_user: User | None = Depends(get_current_user_if_db_enabled),
) -> VisualReviewReport | None:
    """The last visual check of this document, or null if none has run."""
    course_id = await check_document_owner(document_id, current_user, course_service, service)
    return load_visual_review(service.storage, course_id)


@router.post("/{document_id}/repair-visual-coverage", response_model=RepairVisualsResponse)
async def repair_visual_coverage(
    document_id: str,
    service: DocumentService = Depends(_service),
    course_service: CourseService = Depends(_course_service),
    current_user: User | None = Depends(get_current_user_if_db_enabled),
) -> RepairVisualsResponse:
    """Audit every page of this EXISTING document for the 60:40 text/visual
    target and generate+insert a relevant visual for any page that's still
    deficient - the same post-pagination repair pass a newly generated
    course already runs, available here for a course generated before this
    pass existed. Never touches a page that already meets the target;
    anything that couldn't be repaired within the bounded number of passes
    is reported by page number and reason, not silently left as-is.
    """
    course_id = await check_document_owner(document_id, current_user, course_service, service)
    response = await service.repair_visual_coverage(document_id)
    if current_user is not None:
        await course_service.record_activity(
            course_id, str(current_user.id), current_user.email, "updated"
        )
    return response


@router.get("/{document_id}/compliance")
async def compliance_report(
    document_id: str,
    # None (the default) falls back to the course's own stored schema
    # preference (CourseInput.metadata.schema_preference), then "lom" - an
    # explicit query param still overrides either, unchanged.
    schema: str | None = Query(default=None, pattern="^(lom|dublin_core)$"),
    service: DocumentService = Depends(_service),
    course_service: CourseService = Depends(_course_service),
    current_user: User | None = Depends(get_current_user_if_db_enabled),
) -> dict[str, Any]:
    """The end-of-course report card: QA checklist (8 checks), accessibility
    flags and per-asset alt-text requirements, and a LOM or Dublin Core
    metadata block. Computed from the saved document with no AI call."""
    course_id = await check_document_owner(document_id, current_user, course_service, service)
    document = await service.load(document_id)
    record = await course_service.get_course_record(course_id)
    metadata_settings = record.input.metadata
    resolved_schema = schema or (metadata_settings.schema_preference if metadata_settings else None) or "lom"
    report = build_report(
        document,
        schema=resolved_schema,  # type: ignore[arg-type]
        owner=current_user.email if current_user is not None else None,
        language=record.input.language,
        profile=record.input.learner_profile,
        packaging=record.input.packaging,
        accessibility=record.input.accessibility,
        metadata_settings=metadata_settings,
    )
    return report.to_dict()


@router.get("/{document_id}/design-outputs")
async def design_model_outputs(
    document_id: str,
    service: DocumentService = Depends(_service),
    course_service: CourseService = Depends(_course_service),
    current_user: User | None = Depends(get_current_user_if_db_enabled),
) -> dict[str, Any]:
    """The plan documents the selected design models call for: ADDIE's
    implementation and evaluation notes, Kirkpatrick's four-level plan. Built
    from the saved course with no AI call; {} when no model asks for one."""
    course_id = await check_document_owner(document_id, current_user, course_service, service)
    document = await service.load(document_id)
    record = await course_service.get_course_record(course_id)
    return design_outputs(document, record.input)


@router.get("/{document_id}/companions")
async def companion_outputs(
    document_id: str,
    service: DocumentService = Depends(_service),
    course_service: CourseService = Depends(_course_service),
    current_user: User | None = Depends(get_current_user_if_db_enabled),
) -> dict[str, Any]:
    """Job-aid / quick-reference / manager-guide content for whichever companion
    deliverables the brief requested. Built with no AI call; {} when none were requested."""
    course_id = await check_document_owner(document_id, current_user, course_service, service)
    document = await service.load(document_id)
    record = await course_service.get_course_record(course_id)
    return companion_deliverables(document, record.input)


@router.post("/{document_id}/export/pdf")
async def export_pdf(
    document_id: str,
    download: bool = Query(default=True, description="Stream the PDF instead of JSON"),
    service: DocumentService = Depends(_service),
    course_service: CourseService = Depends(_course_service),
    current_user: User | None = Depends(get_current_user_if_db_enabled),
) -> Any:
    """Render the current Course Document JSON to PDF via HTML + Playwright."""
    await check_document_owner_for_pdf_export(document_id, current_user, course_service, service)
    path, document = await service.export_pdf(document_id)
    if current_user is not None:
        await course_service.record_activity(
            document.course_id, str(current_user.id), current_user.email, "exported"
        )
    if not download:
        return {
            "document_id": document.document_id,
            "course_id": document.course_id,
            "version": document.version,
            "pages": len(document.pages),
            "pdf_path": path.as_posix(),
            "size_bytes": path.stat().st_size,
        }
    return FileResponse(
        path=str(path),
        media_type="application/pdf",
        filename=f"{slugify(document.course_title)}.pdf",
    )


@router.get("/{document_id}/export/pdf/download")
async def download_exported_pdf(
    document_id: str,
    service: DocumentService = Depends(_service),
    course_service: CourseService = Depends(_course_service),
    current_user: User | None = Depends(get_current_user_if_db_enabled),
) -> FileResponse:
    """Serve the already-exported PDF (written by `export_pdf` above) as a
    plain GET, for the frontend to trigger as a native browser download
    (an `<a href>`/`window.open` navigation) instead of a `fetch().blob()`.

    A real, confirmed bug this exists to work around: this project's own
    course PDFs run 10+ MB, and `fetch()`'s `.blob()` needs the ENTIRE
    response body to arrive as one unbroken stream before it resolves - a
    connection hiccup partway through a large transfer over a local Docker
    port-forward (seen reproducibly, not just once) throws a bare, generic
    error client-side even though the server had already finished writing
    every byte (its own logs show 200 OK every time). A native browser
    download doesn't have that all-or-nothing requirement - the OS/browser
    download manager streams straight to disk and is far more resilient to
    exactly this kind of mid-transfer blip. POST .../export/pdf (above)
    still does the actual rendering (and still works as a direct download
    for a caller that doesn't need this extra resilience, e.g. a script);
    this endpoint only serves what's already on disk, never regenerates it,
    so GETting it before an export has ever run is a 404, not silent
    nonsense."""
    course_id = await check_document_owner_for_pdf_export(document_id, current_user, course_service, service)
    path = service.storage.pdf_path(course_id)
    if not path.exists():
        from app.core.errors import NotFoundError

        raise NotFoundError("No exported PDF yet for this document - call export/pdf first")
    document = await service.load(document_id)
    return FileResponse(
        path=str(path),
        media_type="application/pdf",
        filename=f"{slugify(document.course_title)}.pdf",
    )


@router.post("/{document_id}/export/pptx")
async def export_pptx(
    document_id: str,
    download: bool = Query(default=True, description="Stream the PPTX instead of JSON"),
    service: DocumentService = Depends(_service),
    course_service: CourseService = Depends(_course_service),
    current_user: User | None = Depends(get_current_user_if_db_enabled),
) -> Any:
    """Render the current Course Document JSON to a real, editable .pptx -
    one slide per page, real PowerPoint shapes (text boxes, tables, pictures),
    positioned from each block's own real layout - see pptx_service.py."""
    await check_document_owner_for_pptx_export(document_id, current_user, course_service, service)
    path, document = await service.export_pptx(document_id)
    if current_user is not None:
        await course_service.record_activity(
            document.course_id, str(current_user.id), current_user.email, "exported"
        )
    if not download:
        return {
            "document_id": document.document_id,
            "course_id": document.course_id,
            "version": document.version,
            "pages": len(document.pages),
            "pptx_path": path.as_posix(),
            "size_bytes": path.stat().st_size,
        }
    return FileResponse(
        path=str(path),
        media_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        filename=f"{slugify(document.course_title)}.pptx",
    )


@router.get("/{document_id}/export/pptx/download")
async def download_exported_pptx(
    document_id: str,
    service: DocumentService = Depends(_service),
    course_service: CourseService = Depends(_course_service),
    current_user: User | None = Depends(get_current_user_if_db_enabled),
) -> FileResponse:
    """Serve the already-exported PPTX (written by `export_pptx` above) as a
    plain GET, mirroring `download_exported_pdf`'s own native-browser-download
    resilience reasoning exactly - never regenerates it, so GETting it before
    an export has ever run is a 404, not silent nonsense."""
    course_id = await check_document_owner_for_pptx_export(document_id, current_user, course_service, service)
    path = service.storage.pptx_path(course_id)
    if not path.exists():
        from app.core.errors import NotFoundError

        raise NotFoundError("No exported PPTX yet for this document - call export/pptx first")
    document = await service.load(document_id)
    return FileResponse(
        path=str(path),
        media_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        filename=f"{slugify(document.course_title)}.pptx",
    )


@router.post("/{document_id}/export/docx")
async def export_docx(
    document_id: str,
    download: bool = Query(default=True, description="Stream the DOCX instead of JSON"),
    service: DocumentService = Depends(_service),
    course_service: CourseService = Depends(_course_service),
    current_user: User | None = Depends(get_current_user_if_db_enabled),
) -> Any:
    """Render the current Course Document JSON to a real, editable .docx -
    one flowing Word document, each block a real paragraph/table/image in
    document order - see docx_service.py."""
    await check_document_owner_for_docx_export(document_id, current_user, course_service, service)
    path, document = await service.export_docx(document_id)
    if current_user is not None:
        await course_service.record_activity(
            document.course_id, str(current_user.id), current_user.email, "exported"
        )
    if not download:
        return {
            "document_id": document.document_id,
            "course_id": document.course_id,
            "version": document.version,
            "pages": len(document.pages),
            "docx_path": path.as_posix(),
            "size_bytes": path.stat().st_size,
        }
    return FileResponse(
        path=str(path),
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        filename=f"{slugify(document.course_title)}.docx",
    )


@router.get("/{document_id}/export/docx/download")
async def download_exported_docx(
    document_id: str,
    service: DocumentService = Depends(_service),
    course_service: CourseService = Depends(_course_service),
    current_user: User | None = Depends(get_current_user_if_db_enabled),
) -> FileResponse:
    """Serve the already-exported DOCX (written by `export_docx` above) as a
    plain GET, mirroring `download_exported_pptx`'s own native-browser-download
    resilience reasoning exactly - never regenerates it, so GETting it before
    an export has ever run is a 404, not silent nonsense."""
    course_id = await check_document_owner_for_docx_export(document_id, current_user, course_service, service)
    path = service.storage.docx_path(course_id)
    if not path.exists():
        from app.core.errors import NotFoundError

        raise NotFoundError("No exported DOCX yet for this document - call export/docx first")
    document = await service.load(document_id)
    return FileResponse(
        path=str(path),
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        filename=f"{slugify(document.course_title)}.docx",
    )


@router.get("/{document_id}/preview", response_class=HTMLResponse)
async def preview_html(
    document_id: str,
    service: DocumentService = Depends(_service),
    course_service: CourseService = Depends(_course_service),
    current_user: User | None = Depends(get_current_user_if_db_enabled),
) -> HTMLResponse:
    """The exact HTML the PDF is rendered from - handy while iterating on styling."""
    await check_document_owner(document_id, current_user, course_service, service)
    document = await service.load(document_id)
    html = service.pdf.render_html(document).replace(
        'src="../assets/', f'src="/api/documents/{document_id}/assets/'
    )
    return HTMLResponse(content=html)


@router.get("/{document_id}/assets/{asset_name}")
async def get_asset(
    document_id: str,
    asset_name: str,
    service: DocumentService = Depends(_service),
    course_service: CourseService = Depends(_course_service),
    current_user: User | None = Depends(get_current_user_if_db_enabled),
) -> FileResponse:
    course_id = await check_document_owner(document_id, current_user, course_service, service)
    path = (service.storage.assets_dir(course_id) / asset_name).resolve()
    assets_root = service.storage.assets_dir(course_id).resolve()
    if not str(path).startswith(str(assets_root)) or not path.exists():
        from app.core.errors import NotFoundError

        raise NotFoundError(f"Asset '{asset_name}' not found")
    return FileResponse(path=str(path))
