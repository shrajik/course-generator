"""Document-level operations: AI patch editing and PDF export."""

from __future__ import annotations

import copy
from pathlib import Path

from app.agents.editor import EditorAgent
from app.core.config import Settings, get_settings
from app.core.errors import NotFoundError, ValidationFailedError
from app.core.ids import course_id_for_document, utc_now_iso
from app.core.logging import get_logger
from app.course.document.builder import reflow_document
from app.course.document.figure_numbering import assign_figure_numbers
from app.course.document.patcher import apply_patch
from app.course.document.visual_repair import audit_and_repair_visuals
from app.course.templates.registry import ensure_template_loaded, load_template
from app.schemas.visual_review import VisualReviewReport
from app.services.visual_review import VisualReviewService
from app.db.service import get_database_service
from app.render.concept_experience_renderer import estimate_pixel_size, render_concept_experience_html
from app.render.diagram_renderer import render_diagram_svg
from app.schemas.blocks import BlockType, merge_content
from app.schemas.course import CourseRecord
from app.schemas.diagram import DiagramSpec
from app.schemas.document import (
    CourseDocument,
    RegenerateVisualsResponse,
    RepairVisualsResponse,
    UpdateConceptVisualSpecResponse,
)
from app.schemas.patch import AiEditRequest, AiEditResponse
from app.services.image_service import ImageService
from app.services.openai_service import AIClient, get_ai_client
from app.services.docx_service import DocxService
from app.services.pdf_service import PdfService
from app.services.pptx_service import PptxService
from app.services.storage_service import StorageService, get_storage

log = get_logger(__name__)


def _replace_image_regenerated_to_nothing(old_content: dict, new_content: dict) -> bool:
    """True when `old_content` had a genuinely working image and
    `new_content` (the SAME block, after a `replace_image` regeneration
    attempt) does not - the signal `ai_edit` uses to restore the previous,
    working image instead of leaving the block blank. A block with no
    working image to begin with (`old_content` itself has no `path`/
    `generated`) has nothing worth falling back to, so this is always
    False for it - restoring would just replace one blank state with
    another, identical one."""
    had_image = bool(old_content.get("path")) and bool(old_content.get("generated"))
    has_image_now = bool(new_content.get("path")) and bool(new_content.get("generated"))
    return had_image and not has_image_now


def _replace_image_still_has_no_working_image(new_content: dict) -> bool:
    """True when a `replace_image` regeneration attempt ended with no
    working image at all, regardless of whether the block had one before -
    a real, confirmed gap `_replace_image_regenerated_to_nothing` above
    leaves open: that check is a REGRESSION detector (had a working image,
    now doesn't), so it is always False for a block that never had one to
    begin with (e.g. its own earlier automatic generation was withheld
    after a QA failure, or simply never attempted). A real reported case:
    the user clicks "Replace Image" on exactly such a block, generation
    fails every bounded attempt under real network conditions, and the API
    response still said "applied" (the patch itself always applies cleanly)
    with nothing in `images_failed` - the reader was left looking at an
    unchanged "Image not generated yet" placeholder with no indication
    anything had gone wrong. There is nothing to restore here (the old
    content was already blank), so this never triggers the snapshot
    restore above - it only adds the block to `images_failed` so the chat
    reply reports the failure instead of silently repeating "applied"."""
    return not (bool(new_content.get("path")) and bool(new_content.get("generated")))


class DocumentService:
    def __init__(
        self,
        ai: AIClient | None = None,
        storage: StorageService | None = None,
        settings: Settings | None = None,
        use_db: bool | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.storage = storage or get_storage()
        self.ai = ai or get_ai_client()
        # PostgreSQL is the primary store for document/course records; tests
        # without a live database flip this off (see conftest.py).
        self.use_db = self.settings.use_database if use_db is None else use_db
        self.editor = EditorAgent(self.ai, self.settings)
        self.images = ImageService(self.ai, self.storage, self.settings)
        self.pdf = PdfService(self.storage, self.settings)
        self.pptx = PptxService(self.storage)
        self.docx = DocxService(self.storage)

    # --- persistence: same short-lived-session pattern as CourseService.
    # Each call opens its own session rather than holding one on the instance,
    # since this service is a long-lived singleton shared across requests. ---
    def resolve_course_id(self, document_id: str) -> str:
        if self.use_db:
            # Document/course ids are a deterministic pair (see app.core.ids),
            # so no filesystem lookup is needed once Postgres is primary.
            return course_id_for_document(document_id)
        return self.storage.resolve_course_id_for_document(document_id)

    async def _save_document(self, document: CourseDocument) -> None:
        if self.use_db:
            async with get_database_service() as db:
                await db.save_document(document)
            return
        self.storage.save_document(document)

    async def _load_course(self, course_id: str) -> CourseRecord:
        if self.use_db:
            async with get_database_service() as db:
                return await db.load_course_record(course_id)
        return self.storage.load_course(course_id)

    async def _save_course(self, record: CourseRecord) -> None:
        if self.use_db:
            async with get_database_service() as db:
                await db.save_course_record(record)
            return
        self.storage.save_course(record)

    # --- loading ----------------------------------------------------------
    async def load(self, document_id: str) -> CourseDocument:
        if self.use_db:
            async with get_database_service() as db:
                document = await db.load_document(document_id)
        else:
            course_id = self.storage.resolve_course_id_for_document(document_id)
            document = self.storage.load_document(course_id)
        # Recomputed fresh on every load (never trusted from storage) so a
        # figure inserted, removed or reordered since the last save can
        # never leave a stale "Figure N" label behind - see
        # figure_numbering's own docstring for the full rationale.
        assign_figure_numbers(document)
        return document

    # --- manual editor saves ------------------------------------------------
    async def save(self, document_id: str, incoming: CourseDocument) -> CourseDocument:
        """Persist the editor's full document state as the new source of truth.

        Unlike `ai_edit`, this never reflows pagination: the editor already
        computed every block's absolute layout client-side (the same A4
        coordinate system the PDF renderer uses), so re-flowing here would
        discard the very edit being saved. `document_id`/`course_id` are
        always taken from the server, never the request body, so a client
        can't redirect a save onto a different document/course by editing
        the JSON it sends.
        """
        if not incoming.pages:
            raise ValidationFailedError("A document must have at least one page")

        # Re-validates the template exists; a document can only ever have
        # been created against a real template, so a bad id here means a
        # corrupt or tampered payload.
        try:
            await ensure_template_loaded(incoming.template_id)
            load_template(incoming.template_id)
        except NotFoundError as exc:
            raise ValidationFailedError(f"Unknown template '{incoming.template_id}'") from exc

        try:
            existing = await self.load(document_id)
        except NotFoundError:
            existing = None

        document = incoming.model_copy(deep=True)
        document.document_id = document_id
        if existing is not None:
            document.course_id = existing.course_id
            document.created_at = existing.created_at
            document.version = existing.version + 1
        else:
            document.course_id = self.resolve_course_id(document_id)
            document.version = 1
        document.updated_at = utc_now_iso()

        await self._save_document(document)
        log.info("Saved manual edits to %s (v%s)", document_id, document.version)
        # The editor's own response, not just the next GET, must reflect any
        # figure the save just added/removed/reordered.
        assign_figure_numbers(document)
        return document

    # --- AI editing -------------------------------------------------------
    async def ai_edit(self, document_id: str, request: AiEditRequest) -> AiEditResponse:
        document = await self.load(document_id)
        await ensure_template_loaded(document.template_id)
        template = load_template(document.template_id)

        patch = await self.editor.edit(
            document=document,
            selected_block_ids=request.selected_block_ids,
            instruction=request.instruction,
        )

        if not request.apply:
            return AiEditResponse(
                document_id=document.document_id,
                version=document.version,
                applied=False,
                patch=patch,
                pages=len(document.pages),
            )

        # Snapshot every `replace_image` target's content BEFORE the patch
        # touches it (never `insert_block` - a brand new block has no prior
        # image worth falling back to). `replace_image` on a block staying
        # `kind: "diagram"`/`"concept_experience"` can fail every bounded
        # attempt (the structured spec AND the raster-illustration fallback
        # chain behind it - a real, confirmed case: an ambitious
        # replacement diagram failed the deterministic renderer's own
        # geometry QA twice, fell back through text-free illustration
        # retries, relevance retries, and finally a generic fallback, any
        # one of which can fail under real network conditions). `apply_
        # patch` clears the OLD, perfectly good `path`/`generated`
        # unconditionally, before generation even starts - without this
        # snapshot, a total regeneration failure left the block with no
        # image at all ("Image not generated yet") even though the reader
        # had a working picture a moment earlier, while the chat reply
        # still said "applied" because the PATCH itself (not the
        # generation it triggers) is what a patch result's own `applied`
        # list reflects.
        snapshots: dict[str, dict] = {}
        for operation in patch.operations:
            if operation.type == "replace_image":
                found = document.find_block(operation.block_id)
                if found is not None:
                    snapshots[operation.block_id] = copy.deepcopy(found[1].content)

        result = apply_patch(document, patch, template)

        if result.images_to_generate and request.regenerate_images:
            generated = await self.images.generate_missing(
                document=document,
                template=template,
                only_block_ids=result.images_to_generate,
                force=True,
            )
            if generated:
                reflow_document(document, template)

        images_failed: list[str] = []
        for block_id, old_content in snapshots.items():
            found = document.find_block(block_id)
            if found is None:
                continue
            _, block = found
            if _replace_image_regenerated_to_nothing(old_content, block.content):
                log.warning(
                    "replace_image regeneration for %s failed every bounded attempt - "
                    "restoring its previous working image instead of leaving it blank",
                    block_id,
                )
                block.content = old_content
                images_failed.append(block_id)
            elif _replace_image_still_has_no_working_image(block.content):
                log.warning(
                    "replace_image regeneration for %s failed every bounded attempt - "
                    "it had no prior working image to restore, reporting the failure "
                    "instead of silently claiming success",
                    block_id,
                )
                images_failed.append(block_id)
        if images_failed:
            reflow_document(document, template)

        # `update_visual_spec` operations: render each validated spec
        # `apply_patch` already queued (see PatchResult.visual_specs_to_
        # apply's own docstring for why rendering is deferred to here
        # rather than done inside apply_patch itself) with the exact same
        # deterministic path the manual "Edit diagram"/"Edit visual" modal
        # uses. A render failure leaves the block's previous, working
        # visual untouched (never corrupted mid-write) and is reported
        # rather than silently claimed as a success - same contract as
        # images_failed just above.
        visual_specs_failed: list[str] = []
        if result.visual_specs_to_apply:
            for block_id, spec in result.visual_specs_to_apply.items():
                found = document.find_block(block_id)
                if found is None:
                    continue
                _, block = found
                kind = block.content.get("kind")
                try:
                    self._render_and_apply_visual_spec(document, template, block, kind, spec)
                except Exception:  # noqa: BLE001 - reported, never a 500 or a corrupted block
                    log.exception(
                        "update_visual_spec render failed for %s - leaving its previous visual untouched",
                        block_id,
                    )
                    visual_specs_failed.append(block_id)
            reflow_document(document, template)

        if result.changed:
            await self._save_document(document)
            log.info(
                "Applied %s operation(s) to %s (v%s)",
                len(result.applied),
                document.document_id,
                document.version,
            )

        return AiEditResponse(
            document_id=document.document_id,
            version=document.version,
            applied=result.changed,
            patch=patch,
            applied_operations=result.applied,
            rejected_operations=result.rejected,
            images_failed=images_failed,
            visual_specs_failed=visual_specs_failed,
            changed_fields=result.changed_fields,
            pages=len(document.pages),
        )

    # --- visual review ----------------------------------------------------------
    async def review_visuals(self, document_id: str, *, fix: bool = True) -> VisualReviewReport:
        """Check every picture and diagram of an existing document against its
        text (app.services.visual_review). With `fix`, a failed one is
        regenerated once and the pages re-flowed; nothing else changes."""
        document = await self.load(document_id)
        await ensure_template_loaded(document.template_id)
        template = load_template(document.template_id)
        report = await VisualReviewService(
            ai=self.ai, settings=self.settings, storage=self.storage, images=self.images
        ).review_document(
            document, template, fix=fix
        )
        if report.counts()["regenerated"]:
            reflow_document(document, template)
        # The verdicts are stored on the blocks too, so the document is saved either way.
        await self._save_document(document)
        return report

    # --- bulk visual regeneration -------------------------------------------
    async def regenerate_all_visuals(
        self, document_id: str, kinds: list[str] | None = None
    ) -> RegenerateVisualsResponse:
        """Re-render every image block in an EXISTING document with today's
        renderer/prompt code, regardless of whether it already has a `path` -
        the missing mechanism this document's whole visual-consistency
        problem traces back to: a rendered diagram is a static SVG/PNG file
        saved once at generation time, so a later renderer change (new
        colours, new shapes, a fixed layout bug) never touches a course
        that was already generated - only a fresh generation, or an explicit
        regenerate like this one, does. Reuses `ImageService.generate_missing`
        with `force=True` (the exact mechanism `ai_edit` already uses per-block
        after a patch), just scoped to every matching block in the whole
        document instead of a specific patch's own block ids - same
        concurrency limiting, same per-block failure isolation (one bad
        regeneration never aborts the rest)."""
        document = await self.load(document_id)
        await ensure_template_loaded(document.template_id)
        template = load_template(document.template_id)

        wanted_kinds = {k.strip() for k in (kinds or []) if k.strip()}
        target_ids = [
            block.id
            for _, block in document.iter_blocks()
            if block.type is BlockType.IMAGE
            and (not wanted_kinds or block.content.get("kind", "illustration") in wanted_kinds)
        ]

        regenerated = await self.images.generate_missing(
            document=document, template=template, only_block_ids=target_ids, force=True
        )
        failed = [
            block.id
            for _, block in document.iter_blocks()
            if block.id in target_ids and block.content.get("error")
        ]
        if regenerated or failed:
            reflow_document(document, template)
            await self._save_document(document)

        return RegenerateVisualsResponse(
            document_id=document.document_id,
            version=document.version,
            regenerated=regenerated,
            failed=failed,
        )

    # --- post-pagination visual audit and repair ----------------------------
    async def repair_visual_coverage(self, document_id: str) -> RepairVisualsResponse:
        """Runs the same post-pagination visual audit/repair every newly
        generated course already gets (see
        app.course.document.visual_repair.audit_and_repair_visuals) against
        an EXISTING document - the explicit "repair a course I already
        generated" mechanism: loads it, audits every page, generates and
        inserts a relevant visual for each one that's still deficient,
        re-paginates, and saves - never touching a page that already meets
        the target, never silently claiming success on one that couldn't be
        repaired within the bounded number of passes."""
        document = await self.load(document_id)
        await ensure_template_loaded(document.template_id)
        template = load_template(document.template_id)

        report = await audit_and_repair_visuals(document, template, images=self.images, ai=self.ai)
        if report.repaired:
            await self._save_document(document)
            log.info(
                "Visual repair for %s: %s page(s) repaired, %s still deficient",
                document_id, len(report.repaired), len(report.still_deficient),
            )

        return RepairVisualsResponse(
            document_id=document.document_id,
            version=document.version,
            passes_run=report.passes_run,
            repaired=report.repaired,
            skipped=report.skipped,
            failed=report.failed,
            still_deficient=report.still_deficient,
            validation_findings=report.validation_findings,
        )

    # --- editable diagram text (no AI call) --------------------------------
    # Edit Visuals (flowchart editor, Part 1): generalized from a prior,
    # concept_experience-only version of this method. Covers both families
    # that render from a structured DiagramSpec with no AI call - the
    # node/edge diagram family (flow_chart/process/cycle/hierarchy/
    # comparison/smart_art/concept_map/data_flow_diagram/er_diagram/
    # swimlane - never "graph", which has no discrete nodes/edges to edit
    # this way, or "schematic", permanently retired) and concept_experience.
    _EDITABLE_KINDS = ("concept_experience", "diagram")

    async def _load_editable_block(
        self, document_id: str, block_id: str, spec_update: dict
    ) -> tuple[CourseDocument, object, object, str, DiagramSpec]:
        document = await self.load(document_id)
        await ensure_template_loaded(document.template_id)
        template = load_template(document.template_id)

        found = document.find_block(block_id)
        if found is None:
            raise NotFoundError(f"Block '{block_id}' not found in document '{document_id}'")
        _, block = found
        kind = block.content.get("kind")
        if block.type is not BlockType.IMAGE or kind not in self._EDITABLE_KINDS:
            raise ValidationFailedError(f"Block '{block_id}' is not an editable visual")

        try:
            spec = DiagramSpec.model_validate(spec_update)
        except Exception as exc:  # noqa: BLE001 - surfaced as a 422, not a 500
            raise ValidationFailedError(f"Invalid visual spec: {exc}") from exc

        return document, template, block, kind, spec

    def _render_spec(self, kind: str, spec: DiagramSpec, template) -> tuple[str, bytes, int, int]:
        """(extension, raw_bytes, width, height) - rendering only, never
        touches storage; the two callers below decide whether to persist
        (update_visual_spec) or just hand the bytes back (preview_visual_spec)."""
        if kind == "concept_experience":
            html_bytes = render_concept_experience_html(spec, template.theme)
            width, height = estimate_pixel_size(spec)
            return "html", html_bytes, width, height
        svg_bytes, width, height = render_diagram_svg(spec, template.theme)
        return "svg", svg_bytes, width, height

    def _render_and_apply_visual_spec(
        self, document: CourseDocument, template, block, kind: str, spec: DiagramSpec
    ) -> None:
        """Render `spec` and merge the result into `block.content` - the one
        piece of `update_visual_spec` that doesn't need the document reloaded
        or the block re-located, so `ai_edit`'s `update_visual_spec` patch
        operation (already holding both, from its own single load) can reuse
        it directly instead of a second, racing load-modify-save of the same
        document. Mutates `block`/`document` in place; does not reflow or
        save - the caller decides when (both current callers reflow/save
        once, after every change in a batch has been applied, not per-block)."""
        extension, raw_bytes, width, height = self._render_spec(kind, spec, template)
        relative = self.storage.save_asset(document.course_id, raw_bytes, extension=extension)
        block.content = merge_content(
            block.type,
            block.content,
            {
                "path": relative,
                "asset_id": relative.rsplit("/", 1)[-1],
                "generated": True,
                "error": None,
                "width": width,
                "height": height,
                "spec": spec.model_dump(mode="json"),
            },
        )

    async def update_visual_spec(
        self, document_id: str, block_id: str, spec_update: dict
    ) -> UpdateConceptVisualSpecResponse:
        """Re-render a `concept_experience` or `diagram` block from an
        edited copy of its own spec - a label/color/node-order fix, not a
        new concept, so this never calls the AI planner. Same renderer each
        kind's own generation path already uses (`render_concept_experience_
        html`/`render_diagram_svg`), so the result is exactly as reliable;
        `reflow_document` repositions any later block if this one's height
        changed, the same way a freshly generated visual already does."""
        document, template, block, kind, spec = await self._load_editable_block(
            document_id, block_id, spec_update
        )
        self._render_and_apply_visual_spec(document, template, block, kind, spec)
        reflow_document(document, template)
        document.touch()
        await self._save_document(document)
        log.info("Updated %s spec for block %s in %s", kind, block_id, document_id)

        return UpdateConceptVisualSpecResponse(
            document_id=document.document_id, version=document.version, block=block
        )

    async def preview_visual_spec(
        self, document_id: str, block_id: str, spec_update: dict
    ) -> dict[str, str]:
        """Render `spec_update` exactly as `update_visual_spec` would,
        WITHOUT persisting anything - no saved asset file, no document
        write, no reflow. The live-preview call a flowchart/concept editor
        makes on every edit (debounced client-side); the document's own
        saved version is guaranteed untouched by this call."""
        _document, template, _block, kind, spec = await self._load_editable_block(
            document_id, block_id, spec_update
        )
        extension, raw_bytes, _width, _height = self._render_spec(kind, spec, template)
        key = "html" if extension == "html" else "svg"
        return {key: raw_bytes.decode("utf-8")}

    async def reconstruct_diagram_spec(self, document_id: str, block_id: str) -> dict:
        """For a `kind=="diagram"` block generated before spec persistence
        existed (no `content["spec"]` yet - every course generated before
        this feature): reconstruct a real, editable spec from the block's
        own already-stored brief (`purpose`/`prompt`/`caption`/
        `diagram_kind`), via the exact same one-shot structured-spec
        request every first-time diagram generation already makes
        (`DiagramService._request_spec`, `pin_kind=True` so the
        reconstructed spec keeps today's diagram kind) - deliberately NOT a
        literal parse of the rendered SVG's geometry, which has no reliable
        way to recover node ids, edge directions or roles from drawn shapes
        alone, whereas the original brief is already a richer, already-
        trusted source for this exact call. Returns the spec WITHOUT saving
        it - the editor seeds itself from the result and only persists via
        `update_visual_spec` once reviewed, same as a fresh spec."""
        document = await self.load(document_id)
        found = document.find_block(block_id)
        if found is None:
            raise NotFoundError(f"Block '{block_id}' not found in document '{document_id}'")
        _, block = found
        if block.type is not BlockType.IMAGE or block.content.get("kind") != "diagram":
            raise ValidationFailedError(f"Block '{block_id}' is not a diagram visual")

        existing_spec = block.content.get("spec")
        if existing_spec:
            return existing_spec

        spec = await self.images.diagrams._request_spec(
            purpose=str(block.content.get("purpose") or ""),
            prompt=str(block.content.get("prompt") or ""),
            caption=str(block.content.get("caption") or ""),
            course_title=document.course_title,
            memory="",
            kind_hint=str(block.content.get("diagram_kind") or ""),
            pin_kind=True,
            block_id=block_id,
        )
        return spec.model_dump(mode="json")

    # --- export -----------------------------------------------------------
    async def export_pdf(self, document_id: str) -> tuple[Path, CourseDocument]:
        document = await self.load(document_id)
        path = await self.pdf.export_pdf(document)
        record = await self._load_course(document.course_id)
        record.pdf_path = path.relative_to(self.storage.course_dir(document.course_id)).as_posix()
        await self._save_course(record)
        return path, document

    async def export_pptx(self, document_id: str) -> tuple[Path, CourseDocument]:
        document = await self.load(document_id)
        path = await self.pptx.export_pptx_to_disk(document)
        return path, document

    async def export_docx(self, document_id: str) -> tuple[Path, CourseDocument]:
        document = await self.load(document_id)
        path = await self.docx.export_docx_to_disk(document)
        return path, document


_service: DocumentService | None = None


def get_document_service() -> DocumentService:
    global _service
    if _service is None:
        _service = DocumentService()
    return _service


def reset_document_service() -> None:
    global _service
    _service = None
