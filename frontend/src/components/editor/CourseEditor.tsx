"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { AlertTriangle, Loader2 } from "lucide-react";
import { cn } from "@/lib/utils/cn";
import { AiAssistant } from "./AiAssistant";
import { BlocksPanel } from "./BlocksPanel";
import { CitedSourcesPanel } from "./CitedSourcesPanel";
import { PassageDialog } from "./PassageDialog";
import { CitationContext } from "@/components/blocks/CitationBadge";
import { Canvas } from "./Canvas";
import { CanvasToolbar } from "./CanvasToolbar";
import { EditorToolbar } from "./EditorToolbar";
import { LeftRail, type RailPanel } from "./LeftRail";
import { PageSidebar } from "./PageSidebar";
import { PropertiesPanel } from "./PropertiesPanel";
import { QualityPanel } from "./QualityPanel";
import { UploadsPanel } from "./UploadsPanel";
import { ApiError } from "@/lib/api/client";
import {
  aiEdit,
  exportedDocxDownloadUrl,
  exportedPdfDownloadUrl,
  exportedPptxDownloadUrl,
  generateExportedDocx,
  generateExportedPdf,
  generateExportedPptx,
  getDocument,
  saveDocument,
  updateConceptVisualSpec,
} from "@/lib/api/documents";
import {
  approveCourse,
  getCourseActivity,
  getCourseReview,
  requestCourseChanges,
  submitForReview,
} from "@/lib/api/courses";
import { useAuth } from "@/lib/auth/auth-provider";
import { locateBlock } from "@/lib/editor/blocks";
import { useEditor } from "@/lib/editor/store";
import type { ConceptVisualSpec, CourseDocument } from "@/lib/types/document";
import type { CourseActivityEntry, CourseReview } from "@/lib/types/course";

export function CourseEditor({ documentId }: { documentId: string }) {
  const router = useRouter();
  const editor = useEditor();
  const { user } = useAuth();
  const [panel, setPanel] = useState<RailPanel>("pages");
  // The citation badge whose source passage is open ([G2.5], [S1.3]).
  const [openCitation, setOpenCitation] = useState<string | null>(null);
  const citations = useMemo(() => ({ open: (ref: string) => setOpenCitation(ref) }), []);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [reloading, setReloading] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [exportingPptx, setExportingPptx] = useState(false);
  const [exportingDocx, setExportingDocx] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [justSaved, setJustSaved] = useState(false);

  const [review, setReview] = useState<CourseReview | null>(null);
  const [reviewBusy, setReviewBusy] = useState(false);
  const [reviewError, setReviewError] = useState<string | null>(null);

  // null = not loaded / no access (e.g. viewer isn't the owner or admin) -
  // the toolbar hides the Activity button in that case rather than showing
  // an empty or broken list.
  const [activity, setActivity] = useState<CourseActivityEntry[] | null>(null);

  const [instruction, setInstruction] = useState("");
  const [aiBusy, setAiBusy] = useState(false);
  const [aiMessage, setAiMessage] = useState<string | null>(null);
  const [aiError, setAiError] = useState<string | null>(null);
  const assistantRef = useRef<HTMLInputElement>(null);

  const [visualSpecBusy, setVisualSpecBusy] = useState(false);
  const [visualSpecError, setVisualSpecError] = useState<string | null>(null);

  const { load, sync, reconcile } = editor;

  // --- load the document --------------------------------------------------
  useEffect(() => {
    let cancelled = false;
    const controller = new AbortController();
    (async () => {
      try {
        const doc = await getDocument(documentId, controller.signal);
        if (!cancelled) load(doc);
      } catch (caught) {
        if (cancelled || caught instanceof DOMException) return;
        setLoadError(
          caught instanceof ApiError
            ? caught.message
            : "The course document could not be loaded.",
        );
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [documentId, load]);

  // --- review/approval workflow --------------------------------------------
  const courseId = editor.document?.course_id ?? null;

  useEffect(() => {
    if (!courseId) return;
    let cancelled = false;
    getCourseReview(courseId)
      .then((info) => {
        if (!cancelled) setReview(info);
      })
      .catch(() => {
        // Review info is supplementary (e.g. filesystem/offline mode has no
        // review workflow at all) - a failure here shouldn't block editing.
      });
    return () => {
      cancelled = true;
    };
  }, [courseId]);

  // --- activity log ---------------------------------------------------------
  const refreshActivity = useCallback((id: string) => {
    getCourseActivity(id)
      .then((response) => setActivity(response.activities))
      .catch(() => setActivity(null)); // e.g. 403 - not the owner/admin
  }, []);

  useEffect(() => {
    if (courseId) refreshActivity(courseId);
  }, [courseId, refreshActivity]);

  const handleSubmitForReview = useCallback(async () => {
    if (!courseId) return;
    setReviewBusy(true);
    setReviewError(null);
    try {
      setReview(await submitForReview(courseId));
      refreshActivity(courseId);
    } catch (caught) {
      setReviewError(caught instanceof ApiError ? caught.message : "Could not submit for review.");
    } finally {
      setReviewBusy(false);
    }
  }, [courseId, refreshActivity]);

  const handleApprove = useCallback(async () => {
    if (!courseId) return;
    setReviewBusy(true);
    setReviewError(null);
    try {
      setReview(await approveCourse(courseId));
      refreshActivity(courseId);
    } catch (caught) {
      setReviewError(caught instanceof ApiError ? caught.message : "Could not approve the course.");
    } finally {
      setReviewBusy(false);
    }
  }, [courseId, refreshActivity]);

  const handleRequestChanges = useCallback(async () => {
    if (!courseId) return;
    const reason = window.prompt("What changes are needed?");
    if (reason === null) return; // cancelled
    if (!reason.trim()) {
      setReviewError("A reason is required when requesting changes.");
      return;
    }
    setReviewBusy(true);
    setReviewError(null);
    try {
      setReview(await requestCourseChanges(courseId, reason.trim()));
      refreshActivity(courseId);
    } catch (caught) {
      setReviewError(caught instanceof ApiError ? caught.message : "Could not request changes.");
    } finally {
      setReviewBusy(false);
    }
  }, [courseId, refreshActivity]);

  const handleReload = useCallback(async () => {
    setReloading(true);
    try {
      const doc = await getDocument(documentId);
      sync(doc);
    } catch (caught) {
      setLoadError(caught instanceof ApiError ? caught.message : "Reload failed.");
    } finally {
      setReloading(false);
    }
  }, [documentId, sync]);

  // --- save manual edits ----------------------------------------------------
  /** Persists the in-memory document as-is (no reflow - layout was already
   *  computed client-side) and adopts the server's response as the new
   *  baseline, so `dirty` clears and later saves version off the right base. */
  const saveManualEdits = useCallback(
    async (doc: CourseDocument) => {
      const saved = await saveDocument(documentId, doc);
      reconcile(saved);
      return saved;
    },
    [documentId, reconcile],
  );

  const handleSave = useCallback(async () => {
    if (!editor.document) return;
    setSaving(true);
    setSaveError(null);
    try {
      await saveManualEdits(editor.document);
      setJustSaved(true);
      if (courseId) refreshActivity(courseId);
    } catch (caught) {
      setSaveError(caught instanceof ApiError ? caught.message : "Save failed.");
    } finally {
      setSaving(false);
    }
  }, [editor.document, saveManualEdits, courseId, refreshActivity]);

  useEffect(() => {
    if (!justSaved) return;
    const timer = setTimeout(() => setJustSaved(false), 2500);
    return () => clearTimeout(timer);
  }, [justSaved]);

  // --- AI edit ------------------------------------------------------------
  /**
   *  select blocks -> instruction -> POST /ai-edit -> patch -> apply locally
   *                -> reconcile with the backend's persisted document
   *
   * The backend applies and persists the patch itself, so after applying the
   * operations optimistically we adopt its copy (which also carries the
   * re-pagination and any regenerated image).
   */
  const runAiEdit = useCallback(
    async (text: string, blockIds?: string[]) => {
      const ids = blockIds ?? editor.selectedIds;
      if (ids.length === 0 || !text.trim()) return;
      const hadLocalEdits = editor.dirty;

      setAiBusy(true);
      setAiError(null);
      setAiMessage(null);
      try {
        const response = await aiEdit(documentId, {
          selected_block_ids: ids,
          instruction: text,
        });

        const result = editor.applyDocumentPatch(response.patch);

        // The patch applied above is only the STRUCTURAL edit (e.g. a
        // `replace_image` op pointing at a new prompt) - the actual image
        // generation the backend runs right after persisting that patch
        // (DocumentService.ai_edit's `generate_missing` call) is never part
        // of `response.patch`, so the locally-applied copy never carries
        // the real generated `path`/`asset_id`, even on success. Root cause
        // of a real, confirmed bug: with unsaved local edits elsewhere on
        // the page, this used to skip reconciling entirely, so a
        // successfully regenerated image (confirmed persisted server-side)
        // stayed invisible in the editor - and a later manual Save, built
        // from that stale local copy, could even overwrite the server's
        // successful regeneration with the old "withheld" state.
        const authoritative = await getDocument(documentId);
        if (!hadLocalEdits) {
          // Safe to adopt the server copy verbatim.
          reconcile(authoritative);
        } else {
          // Other unsaved edits must survive - adopt the server's full,
          // authoritative copy of just the block(s) this edit targeted
          // (the real generated image among them), without touching
          // anything else the user is mid-editing. Root-cause fix for a
          // real, confirmed bug: merging only `content` (via
          // `updateContent`) could never surface a block-TYPE change
          // (e.g. an AI edit that converts an image block into a table
          // via `replace_block`) - the backend genuinely applied and
          // persisted it, but the screen kept rendering the old block
          // type until a manual reload. `replaceBlock` adopts the whole
          // block (type/content/style/layout), so a type change becomes
          // visible immediately, same as the no-local-edits `reconcile`
          // path already gets for free.
          for (const blockId of ids) {
            const found = locateBlock(authoritative, blockId);
            if (found) {
              editor.replaceBlock(blockId, found.block);
            }
          }
        }

        const appliedCount = result?.applied.length ?? response.applied_operations.length;
        const rejected = [
          ...(result?.rejected ?? []),
          ...response.rejected_operations,
        ].length;
        const imagesFailed = response.images_failed.length;
        // Which content fields actually changed value, named explicitly so
        // a block-wide instruction that only reached SOME of a multi-field
        // block's text (e.g. Learning Objectives' `items` but not its
        // `intro` lead line) is visible here instead of a blanket "applied"
        // that reads the same whether every relevant field changed or not.
        const changedFieldNames = Array.from(
          new Set(Object.values(response.changed_fields).flat()),
        ).sort();

        setAiMessage(
          [
            `${appliedCount} change${appliedCount === 1 ? "" : "s"} applied.`,
            changedFieldNames.length ? `Changed: ${changedFieldNames.join(", ")}.` : "",
            rejected ? `${rejected} rejected.` : "",
            // A real, confirmed gap this closes: the patch itself can apply
            // cleanly (so the line above says "applied") while the image
            // generation it triggers fails every bounded attempt under real
            // network conditions - without this, the reader was told
            // "applied" and then found the block still showing "Image not
            // generated yet" (or its old picture silently restored) with no
            // indication anything went wrong.
            imagesFailed
              ? `${imagesFailed} image${imagesFailed === 1 ? "" : "s"} could not be generated - try again or adjust the prompt.`
              : "",
            response.patch.reasoning,
            // Accurate now that the targeted block(s) are fully reconciled
            // (see `replaceBlock` above, not just `updateContent`) - this
            // no longer needs to warn that the just-requested change
            // itself might be invisible, only that OTHER, unrelated
            // unsaved edits elsewhere on the page were left alone.
            hadLocalEdits
              ? "Your other unsaved edits on this page were kept."
              : "",
          ]
            .filter(Boolean)
            .join(" "),
        );
        setInstruction("");
      } catch (caught) {
        setAiError(
          caught instanceof ApiError ? caught.message : "The AI edit could not be applied.",
        );
      } finally {
        setAiBusy(false);
      }
    },
    [documentId, editor, reconcile],
  );

  const handleReplaceImage = useCallback(
    (blockId: string, description: string) => {
      void runAiEdit(`Replace this image with: ${description}`, [blockId]);
    },
    [runAiEdit],
  );

  // --- editable diagram text ------------------------------------------------
  // No AI call, no patch - a direct server-side re-render (see
  // DocumentService.update_concept_visual_spec). Adopts the server's copy
  // afterward the same way runAiEdit does, and for the same reason: the
  // re-render can reflow every block after this one on the page.
  const handleUpdateConceptVisualSpec = useCallback(
    async (blockId: string, spec: ConceptVisualSpec) => {
      const hadLocalEdits = editor.dirty;
      setVisualSpecBusy(true);
      setVisualSpecError(null);
      try {
        await updateConceptVisualSpec(documentId, blockId, spec);
        if (!hadLocalEdits) {
          const authoritative = await getDocument(documentId);
          reconcile(authoritative);
        } else {
          setVisualSpecError(
            "Saved, but you have other unsaved edits on this page - reload to see the updated visual.",
          );
        }
      } catch (caught) {
        setVisualSpecError(
          caught instanceof ApiError ? caught.message : "Could not save the change.",
        );
      } finally {
        setVisualSpecBusy(false);
      }
    },
    [documentId, editor.dirty, reconcile],
  );

  // --- export -------------------------------------------------------------
  const handleExport = useCallback(async () => {
    setExporting(true);
    setSaveError(null);
    try {
      // The saved document is the single source of truth for both the editor
      // and the PDF - export a stale backend copy while edits are only in
      // the browser and the PDF wouldn't match what's on screen.
      if (editor.dirty && editor.document) {
        await saveManualEdits(editor.document);
      }
      // Real, confirmed, REPEATABLE (not just a one-off blip) failure this
      // project's own 50+ page course hit: fetch().blob() needs a large
      // (10+ MB) response to arrive as one unbroken stream before it
      // resolves, and a connection hiccup partway through over a local
      // Docker port-forward broke that 3 times in a row even though the
      // server itself finished successfully every single time (its own
      // logs showed 200 OK each time). Retrying the same fetch().blob()
      // approach more didn't help - the fix is to not need an unbroken
      // single JS-buffered transfer at all. generateExportedPdf (POST) does
      // the actual rendering and returns a small, reliable JSON response;
      // the real file then comes down via a NATIVE browser download
      // (exportedPdfDownloadUrl, a GET navigation) - the OS/browser's own
      // download manager streams straight to disk and tolerates exactly
      // this kind of mid-transfer blip, unlike fetch().blob().
      await generateExportedPdf(documentId);
      const link = document.createElement("a");
      link.href = exportedPdfDownloadUrl(documentId);
      link.download = `${(editor.document?.course_title ?? "course")
        .toLowerCase()
        .replace(/[^a-z0-9]+/g, "-")
        .replace(/^-|-$/g, "")}.pdf`;
      document.body.appendChild(link);
      link.click();
      link.remove();
      if (courseId) refreshActivity(courseId);
    } catch (caught) {
      // A real, confirmed gap: this used to show the generic "PDF export
      // failed." for ANY non-ApiError exception - including a real Error
      // thrown by the save step, or by the generate/link-click code right
      // above - discarding whatever `.message` it actually carried.
      // Broadened to any Error instance so the real cause surfaces instead
      // of a dead end, and logged in full (with its stack) so a future
      // recurrence is diagnosable from the browser console even when the
      // on-screen message is still generic (e.g. a thrown non-Error value).
      console.error("PDF export failed:", caught);
      setAiError(caught instanceof Error ? caught.message : "PDF export failed.");
    } finally {
      setExporting(false);
    }
  }, [documentId, editor.dirty, editor.document, saveManualEdits, courseId, refreshActivity]);

  // Same shape/reasoning as handleExport above, for the PPTX path
  // (backend/app/services/pptx_service.py) - one real PowerPoint deck.
  const handleExportPptx = useCallback(async () => {
    setExportingPptx(true);
    setSaveError(null);
    try {
      if (editor.dirty && editor.document) {
        await saveManualEdits(editor.document);
      }
      await generateExportedPptx(documentId);
      const link = document.createElement("a");
      link.href = exportedPptxDownloadUrl(documentId);
      link.download = `${(editor.document?.course_title ?? "course")
        .toLowerCase()
        .replace(/[^a-z0-9]+/g, "-")
        .replace(/^-|-$/g, "")}.pptx`;
      document.body.appendChild(link);
      link.click();
      link.remove();
      if (courseId) refreshActivity(courseId);
    } catch (caught) {
      console.error("PPTX export failed:", caught);
      setAiError(caught instanceof Error ? caught.message : "PPTX export failed.");
    } finally {
      setExportingPptx(false);
    }
  }, [documentId, editor.dirty, editor.document, saveManualEdits, courseId, refreshActivity]);

  // Same shape/reasoning as handleExport above, for the DOCX path
  // (backend/app/services/docx_service.py) - one real, editable Word document.
  const handleExportDocx = useCallback(async () => {
    setExportingDocx(true);
    setSaveError(null);
    try {
      if (editor.dirty && editor.document) {
        await saveManualEdits(editor.document);
      }
      await generateExportedDocx(documentId);
      const link = document.createElement("a");
      link.href = exportedDocxDownloadUrl(documentId);
      link.download = `${(editor.document?.course_title ?? "course")
        .toLowerCase()
        .replace(/[^a-z0-9]+/g, "-")
        .replace(/^-|-$/g, "")}.docx`;
      document.body.appendChild(link);
      link.click();
      link.remove();
      if (courseId) refreshActivity(courseId);
    } catch (caught) {
      console.error("DOCX export failed:", caught);
      setAiError(caught instanceof Error ? caught.message : "DOCX export failed.");
    } finally {
      setExportingDocx(false);
    }
  }, [documentId, editor.dirty, editor.document, saveManualEdits, courseId, refreshActivity]);

  // --- keyboard shortcuts --------------------------------------------------
  useEffect(() => {
    const handler = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      const typing =
        target?.isContentEditable ||
        target?.tagName === "INPUT" ||
        target?.tagName === "TEXTAREA" ||
        target?.tagName === "SELECT";

      const modifier = event.metaKey || event.ctrlKey;
      if (modifier && event.key.toLowerCase() === "z") {
        event.preventDefault();
        if (event.shiftKey) editor.redo();
        else editor.undo();
        return;
      }
      if (modifier && event.key.toLowerCase() === "y") {
        event.preventDefault();
        editor.redo();
        return;
      }
      if (typing) return;
      if ((event.key === "Delete" || event.key === "Backspace") && editor.selectedIds[0]) {
        event.preventDefault();
        editor.deleteBlock(editor.selectedIds[0]);
      }
      if (event.key === "Escape") editor.select([]);
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [editor]);

  if (loading) {
    return (
      <div className="editor-shell flex items-center justify-center gap-2 text-[13px] text-ink-500">
        <Loader2 size={16} className="animate-spin text-brand-600" />
        Loading course document…
      </div>
    );
  }

  if (loadError || !editor.document) {
    return (
      <div className="editor-shell flex flex-col items-center justify-center gap-3 px-6 text-center">
        <AlertTriangle size={20} className="text-danger" />
        <p className="text-[13px] text-ink">{loadError ?? "No document available."}</p>
        <button
          type="button"
          onClick={() => router.push("/")}
          className="text-[12.5px] font-medium text-brand-600 hover:underline"
        >
          Start a new course
        </button>
      </div>
    );
  }

  return (
    <div className="editor-shell flex flex-col overflow-hidden bg-white">
      <EditorToolbar
        onPreview={() => router.push(`/preview/${documentId}`)}
        onExport={handleExport}
        onExportPptx={handleExportPptx}
        onExportDocx={handleExportDocx}
        onReload={handleReload}
        onSave={handleSave}
        exporting={exporting}
        exportingPptx={exportingPptx}
        exportingDocx={exportingDocx}
        reloading={reloading}
        saving={saving}
        saveError={saveError}
        justSaved={justSaved}
        review={review}
        currentUserId={user?.id ?? null}
        currentUserRole={user?.role ?? null}
        reviewBusy={reviewBusy}
        reviewError={reviewError}
        onSubmitForReview={handleSubmitForReview}
        onApproveCourse={handleApprove}
        onRequestChanges={handleRequestChanges}
        activity={activity}
      />

      <CitationContext.Provider value={citations}>
      <div className="flex min-h-0 flex-1">
        <LeftRail panel={panel} onPanelChange={setPanel} />

        <div
          className={cn(
            "shrink-0 border-r border-line bg-white",
            panel === "quality" || panel === "sources" ? "w-[280px]" : "w-[128px]",
          )}
        >
          {panel === "pages" ? <PageSidebar /> : null}
          {panel === "blocks" ? <BlocksPanel /> : null}
          {panel === "uploads" ? <UploadsPanel /> : null}
          {panel === "sources" ? <CitedSourcesPanel /> : null}
          {panel === "quality" ? <QualityPanel /> : null}
        </div>

        <div className="flex min-w-0 flex-1 flex-col">
          <CanvasToolbar />
          <div className="min-h-0 flex-1">
            <Canvas />
          </div>
          <AiAssistant
            ref={assistantRef}
            value={instruction}
            onChange={setInstruction}
            onSubmit={(text) => void runAiEdit(text)}
            busy={aiBusy}
            message={aiMessage}
            error={aiError}
          />
        </div>

        <PropertiesPanel
          onReplaceImage={handleReplaceImage}
          busy={aiBusy}
          onUpdateConceptVisualSpec={handleUpdateConceptVisualSpec}
          visualSpecBusy={visualSpecBusy}
          visualSpecError={visualSpecError}
        />
      </div>
      </CitationContext.Provider>
      <PassageDialog courseId={courseId} refId={openCitation} onClose={() => setOpenCitation(null)} />
    </div>
  );
}
