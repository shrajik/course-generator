"use client";

/**
 * Edit Visuals, Part 1: a modal editor for a flow_chart/process/etc.
 * diagram's own structured spec - node/edge add/delete/reorder, a per-node
 * role (start/process/decision/end) and color override, and a live preview
 * rendered server-side (deterministic, no AI call, zero disk write - see
 * DocumentService.preview_visual_spec). Save/Reset/Cancel.
 *
 * Self-contained: reads/writes the editor document via useEditor() directly
 * (same reconcile-after-save pattern CourseEditor's own
 * handleUpdateConceptVisualSpec already uses for concept_experience), so no
 * new props thread through CourseEditor/PropertiesPanel - mirrors this
 * codebase's established "self-contained toolbar/panel component" pattern
 * (PhaseApprovalButton, SamIterationButton).
 *
 * A modal, not the Properties sidebar: node/edge graph editing needs more
 * room than the sidebar's ~260px gives the sibling concept_experience
 * editor (ConceptVisualFieldsEditor) for its simpler flat field list.
 */

import { useEffect, useMemo, useRef, useState } from "react";
import { ArrowDown, ArrowUp, Plus, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { IconButton } from "@/components/ui/IconButton";
import { Modal } from "@/components/ui/Modal";
import { ApiError } from "@/lib/api/client";
import { getDocument, previewVisualSpec, reconstructDiagramSpec, updateDiagramSpec } from "@/lib/api/documents";
import { SelectionBox, type HandleId } from "@/components/editor/SelectionBox";
import { blankEdge, blankNode, dropDanglingEdges, moveItem, nextNodeId } from "@/lib/editor/flowchartSpec";
import { useEditor } from "@/lib/editor/store";
import type { DiagramEdge, DiagramNode, FlowchartSpec } from "@/lib/types/document";

/** Kinds whose layout actually respects DiagramNode.width AND height as a
 * full per-shape override (see diagram_renderer.py's
 * `_layout_standard_flowchart`, `_layout_flow_chart_tree`,
 * `_layout_decision_tree` and their shared `_clamp_node_size_override`) -
 * the DRAG-TO-RESIZE overlay (both width and height handles) is offered
 * ONLY for these, so a person is never shown a width handle that silently
 * does nothing once saved. flow_chart/process share the SAME underlying
 * kind - whichever of its several visual styles the content's own
 * title+labels hash happens to pick (standard column vs. tree), both now
 * respect this. architecture_diagram's own leaf boxes (NOT its container
 * header strips, which still have no override) now respect `node.width`
 * too, as a floor over the content-driven width - the same "grows but
 * never shrinks below what the text needs" convention `_node_block`'s own
 * height-override floor already uses for this kind (see
 * `_layout_architecture_diagram`'s `compute_size`).
 *
 * flow_network moved here from NODE_FONT_RESIZE_SUPPORTED_KINDS below -
 * `_flow_network_node_width` now honours `node.width` too (previously every
 * box in this kind drew at one flat, often-cramped shared width with no
 * override possible at all - a real, confirmed gap on a production
 * "Federated sign-in flow" course diagram). data_flow_diagram's own single
 * column (`_layout_dfd`) now honours `node.width` on every shape it draws -
 * an entity/store box fully (as both a widen-past and narrow-below-default
 * override, since this kind's box ordinarily spans the full page width with
 * nothing to share a row with), and a process circle's own diameter floor
 * from EITHER override (`node.width` or `node.height`, whichever is larger -
 * a real, confirmed bug: the circle used to read width alone, AND never got
 * a `data-node-id` attribute at all, so it could never even be selected for
 * a drag in the first place - see `beginNodeResize`'s own `isCircleShape`
 * comment for the matching frontend half of this fix). */
const NODE_RESIZE_SUPPORTED_KINDS = new Set([
  "flow_chart", "process", "decision_tree", "architecture_diagram", "flow_network", "data_flow_diagram",
  // class_diagram's own box (_class_box_size in diagram_renderer.py) honours
  // a per-node width AND height override the exact same way (via
  // _clamp_node_size_override) as every other kind in this set - a real UML
  // box's content-driven size (name/attribute/method compartments) genuinely
  // varies enough that a fixed row/column width would never fit every class.
  "class_diagram",
  // organic_mindmap: ONLY its one centre topic (_draw_process_box, a real
  // <rect>) honours a width+height override via _clamp_node_size_override -
  // every branch is a label riding its own curved line with a plain <circle>
  // dot, no box to drag at all. Listing the kind here still grants it the
  // centre's real drag-resize (and, transitively, the font-size stepper
  // every node - centre and branch alike - genuinely supports, via
  // supportsNodeFontResize below), but `handlePreviewClick` below special-
  // cases this kind so clicking a branch's own circle never offers a drag
  // overlay for it - the same "never show a handle that silently does
  // nothing once saved" principle this set's own docstring already states,
  // applied per-shape instead of per-kind since this is the first kind
  // where ONE node type (not just one axis, like data_flow_diagram's own
  // circle/height gap above) has no box to resize at all.
  "organic_mindmap",
]);

/** Kinds whose shared box-drawing primitive (`_node_block` in
 * diagram_renderer.py) respects DiagramNode.font_size (and, as a floor,
 * height - the box grows to fit a bigger font, the same "block size
 * increases with text size" behaviour NODE_RESIZE_SUPPORTED_KINDS' own
 * drag overlay gives) - but deliberately NEVER a per-node WIDTH override
 * (`_node_block`'s own width stays a shared row/column constant, since
 * several of its callers draw a whole row of boxes at ONE common width -
 * see `_widen_fixed_row_width_for_unbreakable_words`). Only the "Shape
 * text size" +/- stepper is offered for these, never the width/height
 * drag overlay (that would show a width handle that silently does
 * nothing once saved, the exact pitfall NODE_RESIZE_SUPPORTED_KINDS'
 * own docstring above already guards against for its own kinds). Found
 * and fixed as a real, confirmed gap: the backend had already grown to
 * support font_size overrides on all of these kinds, but the editor UI
 * never exposed a control for any of them. */
const NODE_FONT_RESIZE_SUPPORTED_KINDS = new Set([
  "hierarchy", "er_diagram", "canary_deploy", "blue_green_deploy", "swimlane",
  "vertical", "cycle",
  // architecture_diagram and flow_network moved to
  // NODE_RESIZE_SUPPORTED_KINDS above - both now take a full width+height
  // drag overlay, which already implies font-size-stepper support too (see
  // supportsNodeFontResize).
  "feedback_loop_process", "input_process_output", "stage_gate_process",
  "converging_arrows",
  // Standalone-card kinds (not drawn through _node_block itself, but given
  // the same font_size/height-floor override via the diagram_renderer.py
  // _card_font_override/_card_height_override pair) - each one confirmed to
  // genuinely stack its own cards independently (a vertical column/band, not
  // one shared row/arc geometry), the same prerequisite every kind above
  // already has to meet before a control is offered for it. kanban_board/
  // sipoc_diagram cards stack within their own column; staircase_process
  // covers BOTH of its own visual styles (the "bars" kind draws, and the
  // "cubes" kind's own text band) since the style a given diagram gets is
  // chosen by a content hash the editor has no say over - a control that
  // only worked for one of the two would silently do nothing for the
  // other half of real staircase_process diagrams.
  "kanban_board", "sipoc_diagram", "staircase_process",
]);
/** Mirrors diagram_renderer.py's own `_MIN_NODE_FONT_OVERRIDE`/
 * `_MAX_NODE_FONT_OVERRIDE` - purely for clamping the numeric input's
 * own +/- buttons here; the backend clamp is still the authoritative
 * one regardless of what this UI lets someone type. */
const MIN_NODE_FONT_OVERRIDE = 12;
const MAX_NODE_FONT_OVERRIDE = 32;
/** Mirrors diagram_renderer.py's own STANDARD_FLOWCHART_LABEL_SIZE - the
 * size every node already draws at when font_size is unset, so the +/-
 * stepper below has a starting point to step up/down from the very
 * first click rather than jumping straight to some arbitrary value. */
const STANDARD_NODE_FONT_SIZE = 19;

/** Mirrors diagram_renderer.py's own `_MIN_NODE_OVERRIDE_W`/
 * `_MIN_NODE_OVERRIDE_H` - the backend clamp is the authoritative one;
 * this floor only keeps the LIVE drag overlay (computed instantly,
 * before the debounced server re-render lands) from ever visually
 * collapsing to nothing mid-drag. */
const MIN_NODE_OVERRIDE_UNITS_W = 120;
const MIN_NODE_OVERRIDE_UNITS_H = 50;
const MIN_NODE_OVERLAY_PX = 40;
// A branch-condition pill is a much smaller shape than any DiagramNode box
// (its own natural size is barely larger than its own short text) - the
// node floors above are 2-3x too big for it, which would silently stop a
// badge from ever being dragged smaller even though the backend's own
// clamp (_MIN_BADGE_OVERRIDE_W/H, diagram_renderer.py) happily allows it.
const MIN_BADGE_OVERRIDE_UNITS_W = 46;
const MIN_BADGE_OVERRIDE_UNITS_H = 22;

interface NodeBoxMeasurement {
  left: number;
  top: number;
  width: number;
  height: number;
  scaleX: number;
  scaleY: number;
  unitsWidth: number;
  unitsHeight: number;
}

/** Finds the one rendered shape for `nodeId` inside the live SVG preview
 * (its `<g data-node-id>` wrapper's own `.diagram-box` rect/polygon - see
 * diagram_renderer.py's matching comment on that attribute) and returns
 * both its on-screen position/size (container-relative CSS px, for
 * positioning the resize overlay) and its real SVG-user-unit size (for
 * seeding a drag with the box's ACTUAL current size, override or not).
 * `getScreenCTM()` already accounts for the viewBox-to-CSS-pixel scale
 * the preview's own `[&_svg]:w-full` stretch applies, so this stays
 * correct regardless of the modal's current width. */
function measureNodeBox(container: HTMLDivElement, nodeId: string): NodeBoxMeasurement | null {
  const svg = container.querySelector("svg");
  if (!svg) return null;
  const group = svg.querySelector(`[data-node-id="${CSS.escape(nodeId)}"]`);
  const boxEl = group?.querySelector(".diagram-box") as SVGGraphicsElement | null | undefined;
  return boxEl ? measureBoxElement(container, boxEl) : null;
}

/** Shared by `measureNodeBox` (an id'd, resizable shape) and the fixed-size
 * notice (a pill, which has no id to look up by) - both just need one
 * already-found `.diagram-box` element's on-screen rect. */
function measureBoxElement(container: HTMLDivElement, boxEl: SVGGraphicsElement): NodeBoxMeasurement | null {
  if (typeof boxEl.getBBox !== "function" || typeof boxEl.getScreenCTM !== "function") return null;
  const bbox = boxEl.getBBox();
  const ctm = boxEl.getScreenCTM();
  if (!ctm || bbox.width <= 0 || bbox.height <= 0) return null;
  const containerRect = container.getBoundingClientRect();
  const topLeft = new DOMPoint(bbox.x, bbox.y).matrixTransform(ctm);
  const bottomRight = new DOMPoint(bbox.x + bbox.width, bbox.y + bbox.height).matrixTransform(ctm);
  const width = bottomRight.x - topLeft.x;
  const height = bottomRight.y - topLeft.y;
  if (width <= 0 || height <= 0) return null;
  return {
    left: topLeft.x - containerRect.left,
    top: topLeft.y - containerRect.top,
    width,
    height,
    scaleX: width / bbox.width,
    scaleY: height / bbox.height,
    unitsWidth: bbox.width,
    unitsHeight: bbox.height,
  };
}

const ROLE_OPTIONS: { value: string; label: string }[] = [
  { value: "", label: "Auto" },
  { value: "start", label: "Start" },
  { value: "process", label: "Process" },
  { value: "decision", label: "Decision" },
  { value: "end", label: "End" },
];

const TEXT_SIZE_OPTIONS: { value: number; label: string }[] = [
  { value: 1, label: "Normal" },
  { value: 1.25, label: "Large" },
  { value: 1.5, label: "Extra large" },
];

const inputClass =
  "w-full rounded-[7px] border border-line bg-white px-2 py-1.5 text-[12px] text-ink outline-none " +
  "transition focus:border-brand-400 focus:ring-2 focus:ring-brand-100";

function nodeLabelFor(nodes: DiagramNode[], id: string): string {
  const node = nodes.find((n) => n.id === id);
  return node ? node.label || node.id : id;
}

export function FlowchartEditor({
  documentId,
  blockId,
  hasStoredSpec,
  open,
  onClose,
}: {
  documentId: string;
  blockId: string;
  /** False when the block has no `content.spec` yet (a course generated
   * before spec persistence existed) - triggers the one-time AI
   * reconstruction call instead of seeding from a prop. */
  hasStoredSpec: boolean;
  open: boolean;
  onClose: () => void;
}) {
  const editor = useEditor();
  const [spec, setSpec] = useState<FlowchartSpec | null>(null);
  const [original, setOriginal] = useState<FlowchartSpec | null>(null);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [previewSvg, setPreviewSvg] = useState<string | null>(null);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const debounceRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const previewContainerRef = useRef<HTMLDivElement | null>(null);
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  // A click DID land on a real shape (a start/end pill, say), but that
  // shape has no `data-node-id` at all (see `measureNodeBox`'s own
  // docstring: a pill's fixed oval size/font aren't wired to any
  // override, so it's deliberately never made selectable for resize) -
  // tracked separately from `selectedNodeId` so this case still shows a
  // brief, dismissible frame + caption instead of looking IDENTICAL to a
  // click that missed every shape entirely. A real, confirmed gap: a
  // person who happens to click the most visually obvious shape in a
  // flow_chart (its own Start or End pill) got precisely zero visible
  // feedback - indistinguishable from "the whole feature is broken".
  const [fixedSizeRect, setFixedSizeRect] = useState<{ left: number; top: number; width: number; height: number } | null>(
    null,
  );
  const [overlayRect, setOverlayRect] = useState<{ left: number; top: number; width: number; height: number } | null>(
    null,
  );
  // Real, confirmed source of "I dragged it smaller but it bounced back":
  // _clamp_node_size_override (and _layout_dfd's own circle floor) never
  // shrinks a shape below what its OWN label text needs at its current
  // font size - the same "never truncate, box grows to fit text" rule
  // every shape in this module already follows. A drag asking for less
  // than that genuinely can't be granted without shrinking the font too,
  // so the server grows the shape back once the debounced preview lands -
  // which, with NO explanation, looks exactly like "resize doesn't work"
  // rather than "this label needs more room." Set true once per debounced
  // preview landing whenever the real rendered size came back bigger than
  // what was actually requested.
  const [sizeLimitedByContent, setSizeLimitedByContent] = useState(false);
  const dragRef = useRef<{
    nodeId: string;
    handle: HandleId;
    startClientX: number;
    startClientY: number;
    startWidthPx: number;
    startHeightPx: number;
    startWidthUnits: number;
    startHeightUnits: number;
    overlayLeft: number;
    overlayTop: number;
    scaleX: number;
    scaleY: number;
    // True when the dragged shape's own `.diagram-box` is a `<circle>`
    // (today, only data_flow_diagram's process role - see
    // NODE_RESIZE_SUPPORTED_KINDS' own comment: the backend's circle
    // sizing reads ONLY node.width, never node.height). A circle has just
    // ONE true size, diameter, so handleNodeResizeMove below forces both
    // axes to move together for this drag - without it, grabbing a
    // north/south (or diagonal) handle grew the live overlay instantly but
    // then visibly snapped back once the debounced server preview landed,
    // indistinguishable from "resize does nothing" to anyone who happened
    // to grab a vertical handle instead of a horizontal one.
    isCircleShape: boolean;
  } | null>(null);
  const supportsNodeResize = !!spec && NODE_RESIZE_SUPPORTED_KINDS.has(spec.kind);
  // Width+height drag overlay kinds also always support the font-size
  // stepper (same underlying override mechanism, see
  // _clamp_node_font_override); NODE_FONT_RESIZE_SUPPORTED_KINDS adds the
  // font-size-ONLY kinds (own docstring above explains why no drag
  // overlay is offered for them).
  const supportsNodeFontResize =
    supportsNodeResize || (!!spec && NODE_FONT_RESIZE_SUPPORTED_KINDS.has(spec.kind));
  // Which node ids the LIVE preview actually drew with a `data-node-id`
  // attribute - a start/end pill (_draw_pill) never gets one, since its
  // fixed oval size/font aren't wired to DiagramNode.width/height/
  // font_size at all. Gating the per-node "Shape text size"/resize
  // controls on this (rather than on `supportsNodeFontResize` alone)
  // means a person is never shown a control for a shape where it would
  // silently do nothing once saved - the exact same principle
  // NODE_RESIZE_SUPPORTED_KINDS itself already follows one level up.
  // Declared here (before the `if (!open) return null` below), not
  // alongside `dirty` further down, so this hook's own call order never
  // changes between renders - a real bug this fixes: React's "change in
  // the order of Hooks" error, since a conditional early return before a
  // hook call makes that hook's presence itself conditional.
  const resizableNodeIds = useMemo(() => {
    const ids = new Set<string>();
    if (!supportsNodeFontResize || !previewSvg) return ids;
    const pattern = /data-node-id="([^"]*)"/g;
    let match: RegExpExecArray | null;
    while ((match = pattern.exec(previewSvg))) ids.add(match[1]);
    return ids;
  }, [supportsNodeFontResize, previewSvg]);

  // --- load (or reconstruct) the spec once, each time the modal opens ----
  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    setLoading(true);
    setLoadError(null);
    setSpec(null);
    setPreviewSvg(null);
    setSelectedNodeId(null);
    setOverlayRect(null);
    setFixedSizeRect(null);
    (async () => {
      try {
        const loaded = hasStoredSpec
          ? ((await getDocument(documentId)).pages
              .flatMap((p) => p.blocks)
              .find((b) => b.id === blockId)?.content.spec as FlowchartSpec | undefined)
          : await reconstructDiagramSpec(documentId, blockId);
        if (cancelled) return;
        if (!loaded) throw new Error("No diagram spec found for this block.");
        setSpec(loaded);
        setOriginal(loaded);
      } catch (caught) {
        if (!cancelled) {
          setLoadError(
            caught instanceof ApiError ? caught.message : "The diagram's content could not be loaded.",
          );
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [open, documentId, blockId, hasStoredSpec]);

  // --- live preview, debounced, zero disk write ---------------------------
  useEffect(() => {
    if (!spec) return;
    if (debounceRef.current) clearTimeout(debounceRef.current);
    debounceRef.current = setTimeout(() => {
      previewVisualSpec(documentId, blockId, spec)
        .then((result) => {
          setPreviewSvg(result.svg ?? null);
          setPreviewError(null);
        })
        .catch((caught) => {
          setPreviewError(caught instanceof ApiError ? caught.message : "Preview failed.");
        });
    }, 400);
    return () => {
      if (debounceRef.current) clearTimeout(debounceRef.current);
    };
  }, [spec, documentId, blockId]);

  // --- per-shape resize overlay: track the selected node's own on-screen
  // box, re-measured every time the preview re-renders (a label edit, a
  // role change, or the debounced result of a drag below all shift where
  // the real box actually sits) --------------------------------------
  useEffect(() => {
    if (!selectedNodeId || !previewContainerRef.current) {
      setOverlayRect(null);
      setSizeLimitedByContent(false);
      return;
    }
    setFixedSizeRect(null);
    const measured = measureNodeBox(previewContainerRef.current, selectedNodeId);
    setOverlayRect(
      measured ? { left: measured.left, top: measured.top, width: measured.width, height: measured.height } : null,
    );
    // See sizeLimitedByContent's own comment above - compares what this
    // shape's own override actually asked for against what really landed,
    // only once the real (debounced) preview is in, never mid-drag.
    const node = spec?.nodes.find((n) => n.id === selectedNodeId);
    const requested = node ? Math.max(node.width ?? 0, node.height ?? 0) : 0;
    const achieved = measured ? Math.max(measured.unitsWidth, measured.unitsHeight) : 0;
    setSizeLimitedByContent(requested > 0 && achieved > requested + 2);
  }, [selectedNodeId, previewSvg]);

  if (!open) return null;

  const updateNode = (index: number, patch: Partial<DiagramNode>) => {
    setSpec((prev) => {
      if (!prev) return prev;
      const nodes = [...prev.nodes];
      nodes[index] = { ...nodes[index], ...patch };
      return { ...prev, nodes };
    });
  };

  const addNode = () => {
    setSpec((prev) => {
      if (!prev) return prev;
      return { ...prev, nodes: [...prev.nodes, blankNode(nextNodeId(prev.nodes))] };
    });
  };

  const deleteNode = (index: number) => {
    setSpec((prev) => {
      if (!prev) return prev;
      const nodes = prev.nodes.filter((_, i) => i !== index);
      const edges = dropDanglingEdges(prev.edges, new Set(nodes.map((n) => n.id)));
      return { ...prev, nodes, edges };
    });
  };

  const moveNode = (index: number, direction: -1 | 1) => {
    setSpec((prev) => (prev ? { ...prev, nodes: moveItem(prev.nodes, index, direction) } : prev));
  };

  const updateEdge = (index: number, patch: Partial<DiagramEdge>) => {
    setSpec((prev) => {
      if (!prev) return prev;
      const edges = [...prev.edges];
      edges[index] = { ...edges[index], ...patch };
      return { ...prev, edges };
    });
  };

  const addEdge = () => {
    setSpec((prev) => {
      if (!prev || prev.nodes.length < 2) return prev;
      return { ...prev, edges: [...prev.edges, blankEdge(prev.nodes[0].id, prev.nodes[1].id)] };
    });
  };

  const deleteEdge = (index: number) => {
    setSpec((prev) => (prev ? { ...prev, edges: prev.edges.filter((_, i) => i !== index) } : prev));
  };

  const updateLabelScale = (scale: number) => {
    setSpec((prev) => (prev ? { ...prev, label_scale: scale } : prev));
  };

  // --- per-shape resize: click a rendered box to select it, drag one of
  // its handles to resize it directly - "exactly like resizing one shape
  // in Word/PowerPoint" per the client's own request, scoped for now to
  // the one kind whose layout actually honours the override (see
  // NODE_RESIZE_SUPPORTED_KINDS) ---------------------------------------
  const handlePreviewClick = (event: React.MouseEvent<HTMLDivElement>) => {
    if (!spec || !NODE_RESIZE_SUPPORTED_KINDS.has(spec.kind)) return;
    const idGroup = (event.target as HTMLElement).closest("[data-node-id]");
    const nodeId = idGroup?.getAttribute("data-node-id") ?? null;
    if (nodeId && spec.kind === "organic_mindmap") {
      // This kind's centre topic alone is a <rect> (resizable); every
      // branch is a plain <circle> dot with no box to drag - see
      // NODE_RESIZE_SUPPORTED_KINDS' own organic_mindmap comment above.
      // Deselecting rather than falling through to the generic
      // `fixedSizeRect` notice below: that notice specifically means "this
      // shape has NO size control at all," which would be wrong here since
      // a branch's font-size IS still controllable via the per-node
      // "Shape text size" stepper in the list, independent of this click.
      const clickedBox = idGroup?.querySelector(".diagram-box");
      if (clickedBox?.tagName.toLowerCase() !== "rect") {
        setSelectedNodeId(null);
        setFixedSizeRect(null);
        return;
      }
    }
    setSelectedNodeId(nodeId);
    if (nodeId) {
      setFixedSizeRect(null);
      return;
    }
    // No `data-node-id` on the closest group - either the click missed
    // every shape, or it landed on a pill (start/end), which is real but
    // not resizable. Tell the two apart so a pill click still SHOWS
    // something rather than looking like the click did nothing.
    const plainGroup = (event.target as HTMLElement).closest(".diagram-node");
    const boxEl = plainGroup?.querySelector(".diagram-box") as SVGGraphicsElement | null | undefined;
    const measured =
      boxEl && previewContainerRef.current ? measureBoxElement(previewContainerRef.current, boxEl) : null;
    setFixedSizeRect(measured);
  };

  const beginNodeResize = (handle: HandleId, event: React.PointerEvent) => {
    if (!selectedNodeId || !previewContainerRef.current) return;
    const measured = measureNodeBox(previewContainerRef.current, selectedNodeId);
    if (!measured) return;
    const group = previewContainerRef.current
      .querySelector("svg")
      ?.querySelector(`[data-node-id="${CSS.escape(selectedNodeId)}"]`);
    const isCircleShape = group?.querySelector(".diagram-box")?.tagName.toLowerCase() === "circle";
    event.stopPropagation();
    event.preventDefault();
    (event.target as HTMLElement).setPointerCapture?.(event.pointerId);
    dragRef.current = {
      nodeId: selectedNodeId,
      handle,
      startClientX: event.clientX,
      startClientY: event.clientY,
      startWidthPx: measured.width,
      startHeightPx: measured.height,
      startWidthUnits: measured.unitsWidth,
      startHeightUnits: measured.unitsHeight,
      overlayLeft: measured.left,
      overlayTop: measured.top,
      scaleX: measured.scaleX,
      scaleY: measured.scaleY,
      isCircleShape,
    };
  };

  const handleNodeResizeMove = (event: React.PointerEvent) => {
    const drag = dragRef.current;
    if (!drag) return;
    const dxPx = event.clientX - drag.startClientX;
    const dyPx = event.clientY - drag.startClientY;

    // Instant visual feedback, in screen pixels - decoupled from the
    // debounced server re-render below, so the box visibly grows/shrinks
    // under the pointer the same frame it moves, the way a real direct-
    // manipulation handle does; the overlay self-corrects to the exact
    // real box once the debounced preview lands (see the effect above).
    //
    // Real, confirmed bug: a "w"/"n" (west/north) handle grew the box's
    // width/height correctly but always kept `left`/`top` pinned at the
    // drag's STARTING position - so dragging the LEFT edge visibly grew
    // the box out of its RIGHT edge instead (the opposite of what every
    // other resize handle in this codebase does - see Canvas.tsx's own
    // `handlePointerMove`, which already shifts `x`/`y` by exactly
    // `origin.width - next` for the same handles). A west/north drag must
    // move that edge while keeping the OPPOSITE edge fixed: the position
    // shift is derived from the ACTUAL (floor-clamped) width/height change,
    // not the raw unclamped pointer delta, so the box never visually jumps
    // once a drag hits MIN_NODE_OVERLAY_PX.
    let widthPx = drag.startWidthPx;
    let heightPx = drag.startHeightPx;
    let overlayLeft = drag.overlayLeft;
    let overlayTop = drag.overlayTop;
    if (drag.handle.includes("e")) widthPx = Math.max(MIN_NODE_OVERLAY_PX, drag.startWidthPx + dxPx);
    if (drag.handle.includes("w")) {
      widthPx = Math.max(MIN_NODE_OVERLAY_PX, drag.startWidthPx - dxPx);
      overlayLeft = drag.overlayLeft + (drag.startWidthPx - widthPx);
    }
    if (drag.handle.includes("s")) heightPx = Math.max(MIN_NODE_OVERLAY_PX, drag.startHeightPx + dyPx);
    if (drag.handle.includes("n")) {
      heightPx = Math.max(MIN_NODE_OVERLAY_PX, drag.startHeightPx - dyPx);
      overlayTop = drag.overlayTop + (drag.startHeightPx - heightPx);
    }
    // A circle only has one true size (see dragRef's own `isCircleShape`
    // comment) - force the overlay to a square matching whichever axis
    // actually moved further from its start, so the live preview already
    // shows the shape it will actually become instead of a rectangle that
    // would snap back to square once the debounced server render lands.
    if (drag.isCircleShape) {
      const diameterPx =
        Math.abs(heightPx - drag.startHeightPx) > Math.abs(widthPx - drag.startWidthPx) ? heightPx : widthPx;
      if (drag.handle.includes("w")) overlayLeft = drag.overlayLeft + (drag.startWidthPx - diameterPx);
      if (drag.handle.includes("n")) overlayTop = drag.overlayTop + (drag.startHeightPx - diameterPx);
      widthPx = diameterPx;
      heightPx = diameterPx;
    }
    setOverlayRect({ left: overlayLeft, top: overlayTop, width: widthPx, height: heightPx });

    // The actual spec value, in the SVG's own user units (what
    // DiagramNode.width/height and the backend clamp both speak) -
    // screen-pixel delta divided by this box's own current CTM scale.
    const dxUnits = dxPx / drag.scaleX;
    const dyUnits = dyPx / drag.scaleY;
    const isBadgeDrag = drag.nodeId.startsWith("badge::");
    const minW = isBadgeDrag ? MIN_BADGE_OVERRIDE_UNITS_W : MIN_NODE_OVERRIDE_UNITS_W;
    const minH = isBadgeDrag ? MIN_BADGE_OVERRIDE_UNITS_H : MIN_NODE_OVERRIDE_UNITS_H;
    let widthUnits = drag.startWidthUnits;
    let heightUnits = drag.startHeightUnits;
    if (drag.handle.includes("e")) widthUnits = Math.max(minW, drag.startWidthUnits + dxUnits);
    if (drag.handle.includes("w")) widthUnits = Math.max(minW, drag.startWidthUnits - dxUnits);
    if (drag.handle.includes("s")) heightUnits = Math.max(minH, drag.startHeightUnits + dyUnits);
    if (drag.handle.includes("n")) heightUnits = Math.max(minH, drag.startHeightUnits - dyUnits);
    // Same one-true-size rule as the pixel overlay above, applied to the
    // real spec units this time - whichever axis actually moved (a single
    // horizontal or vertical handle leaves the OTHER axis exactly at its
    // start value, so "moved further" unambiguously picks the dragged one;
    // a diagonal corner handle picks whichever component dominates the
    // drag). Both DiagramNode.width and height end up equal, so it no
    // longer matters that the backend's circle sizing reads only width -
    // every handle, from any direction, now visibly and durably resizes
    // the circle once the debounced preview lands.
    if (drag.isCircleShape) {
      const diameterUnits =
        Math.abs(heightUnits - drag.startHeightUnits) > Math.abs(widthUnits - drag.startWidthUnits)
          ? heightUnits
          : widthUnits;
      widthUnits = diameterUnits;
      heightUnits = diameterUnits;
    }

    // A branch-condition pill (flow_network's chain-link badge, see
    // _decision_branch_badge's own `badge_id`) isn't a DiagramNode at all -
    // it's drawn from an EDGE's own label - so its synthetic id
    // ("badge::source::target", the exact format diagram_renderer.py
    // emits) is matched against `spec.edges` by source+target instead of
    // `spec.nodes` by id, and the resize commits to `updateEdge` instead
    // of `updateNode`. Checked FIRST since a badge id can never collide
    // with a real node id (node ids never contain "::").
    const badgeMatch = drag.nodeId.match(/^badge::(.*)::(.*)$/);
    if (badgeMatch) {
      const [, badgeSource, badgeTarget] = badgeMatch;
      const edgeIndex =
        spec?.edges.findIndex((e) => e.source === badgeSource && e.target === badgeTarget) ?? -1;
      if (edgeIndex >= 0) {
        updateEdge(edgeIndex, { width: Math.round(widthUnits), height: Math.round(heightUnits) });
      }
      return;
    }

    const index = spec?.nodes.findIndex((n) => n.id === drag.nodeId) ?? -1;
    if (index >= 0) {
      updateNode(index, { width: Math.round(widthUnits), height: Math.round(heightUnits) });
    }
  };

  const endNodeResize = () => {
    dragRef.current = null;
  };

  const handleReset = () => setSpec(original);

  const handleSave = async () => {
    if (!spec || saving) return;
    setSaving(true);
    setSaveError(null);
    try {
      const response = await updateDiagramSpec(documentId, blockId, spec);
      // Real, confirmed bug (same class already fixed once for the AI-edit
      // path in CourseEditor): with unsaved local edits elsewhere on the
      // page, this used to skip reconciling entirely, so a successfully
      // re-rendered diagram - new path/width/height/spec, confirmed
      // persisted server-side - stayed invisible until a manual reload
      // (this is what made "Extra large" text size look like a no-op).
      // `replaceBlock` adopts just this one block from the save response
      // itself (no extra fetch needed), leaving every other unsaved edit
      // on the page untouched, mirroring the no-local-edits `reconcile`
      // path below for the one block that actually changed.
      if (!editor.dirty) {
        const authoritative = await getDocument(documentId);
        editor.reconcile(authoritative);
      } else {
        editor.replaceBlock(blockId, response.block);
      }
      onClose();
    } catch (caught) {
      setSaveError(caught instanceof ApiError ? caught.message : "Could not save the diagram.");
    } finally {
      setSaving(false);
    }
  };

  const dirty = JSON.stringify(spec) !== JSON.stringify(original);

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="Edit diagram"
      subtitle="Change labels, roles, colors or the node/edge structure - re-rendered instantly, no AI call."
      width="max-w-4xl"
      footer={
        <>
          <Button variant="outline" size="sm" onClick={onClose}>
            Cancel
          </Button>
          <Button variant="outline" size="sm" disabled={!dirty || loading} onClick={handleReset}>
            Reset to original
          </Button>
          <Button size="sm" disabled={!spec || !dirty || saving} onClick={() => void handleSave()}>
            {saving ? "Saving…" : "Save"}
          </Button>
        </>
      }
    >
      {loading ? (
        <p className="py-10 text-center text-[12.5px] text-ink-500">
          {hasStoredSpec ? "Loading…" : "Reconstructing from the original brief…"}
        </p>
      ) : loadError ? (
        <p className="rounded-[8px] border border-red-200 bg-red-50 px-3 py-2 text-[12.5px] text-red-800">
          {loadError}
        </p>
      ) : spec ? (
        <div className="grid gap-5 lg:grid-cols-[minmax(0,1fr)_320px]">
          <div className="space-y-5">
            <div>
              <h3 className="mb-2 text-[11px] font-semibold uppercase tracking-[0.06em] text-ink-400">
                Text size
              </h3>
              <div className="flex gap-1.5">
                {TEXT_SIZE_OPTIONS.map((option) => {
                  const active = (spec.label_scale ?? 1) === option.value;
                  return (
                    <button
                      key={option.value}
                      type="button"
                      onClick={() => updateLabelScale(option.value)}
                      className={
                        "flex-1 rounded-[7px] border px-2 py-1.5 text-[12px] font-medium transition " +
                        (active
                          ? "border-brand-400 bg-brand-50 text-brand-700"
                          : "border-line bg-white text-ink-500 hover:bg-ink-50")
                      }
                    >
                      {option.label}
                    </button>
                  );
                })}
              </div>
              <p className="mt-1.5 text-[11px] text-ink-400">
                Scales every label in this diagram. Use Large or Extra large if text looks cramped in the
                preview.
              </p>
            </div>

            <div>
              <h3 className="mb-2 text-[11px] font-semibold uppercase tracking-[0.06em] text-ink-400">
                Nodes
              </h3>
              <div className="space-y-2">
                {spec.nodes.map((node, index) => (
                  <div key={node.id} className="rounded-[8px] border border-line p-2.5">
                    <div className="flex items-start gap-2">
                      <div className="flex flex-col gap-0.5 pt-0.5">
                        <IconButton
                          aria-label="Move up"
                          disabled={index === 0}
                          onClick={() => moveNode(index, -1)}
                        >
                          <ArrowUp size={12} />
                        </IconButton>
                        <IconButton
                          aria-label="Move down"
                          disabled={index === spec.nodes.length - 1}
                          onClick={() => moveNode(index, 1)}
                        >
                          <ArrowDown size={12} />
                        </IconButton>
                      </div>
                      <div className="flex-1 space-y-1.5">
                        <input
                          className={inputClass}
                          value={node.label}
                          placeholder="Label"
                          onChange={(event) => updateNode(index, { label: event.target.value })}
                        />
                        <input
                          className={inputClass}
                          value={node.detail ?? ""}
                          placeholder="Detail (optional)"
                          onChange={(event) => updateNode(index, { detail: event.target.value })}
                        />
                        <div className="flex items-center gap-1.5">
                          <select
                            className={inputClass}
                            value={node.role ?? ""}
                            onChange={(event) => updateNode(index, { role: event.target.value })}
                          >
                            {ROLE_OPTIONS.map((option) => (
                              <option key={option.value} value={option.value}>
                                {option.label}
                              </option>
                            ))}
                          </select>
                          <input
                            type="color"
                            className="h-[30px] w-10 shrink-0 cursor-pointer rounded-[6px] border border-line bg-white p-0.5"
                            value={/^#[0-9a-fA-F]{6}$/.test(node.color ?? "") ? (node.color as string) : "#bfdbfe"}
                            onChange={(event) => updateNode(index, { color: event.target.value })}
                            title="Custom color (overrides the role default)"
                          />
                          {node.color ? (
                            <button
                              type="button"
                              className="text-[11px] text-ink-400 underline"
                              onClick={() => updateNode(index, { color: "" })}
                            >
                              Clear color
                            </button>
                          ) : null}
                          {node.width != null || node.height != null ? (
                            <button
                              type="button"
                              className="text-[11px] text-ink-400 underline"
                              title="Back to this shape's auto-fit size"
                              onClick={() => {
                                updateNode(index, { width: undefined, height: undefined });
                                if (selectedNodeId === node.id) setSelectedNodeId(null);
                              }}
                            >
                              Reset size
                            </button>
                          ) : null}
                        </div>
                        {resizableNodeIds.has(node.id) ? (
                          <div className="flex items-center gap-1 pt-0.5 text-[11px] text-ink-400">
                            <span>Shape text size</span>
                            <IconButton
                              aria-label="Decrease this shape's text size"
                              onClick={() =>
                                updateNode(index, {
                                  font_size: Math.max(
                                    MIN_NODE_FONT_OVERRIDE,
                                    Math.round(node.font_size ?? STANDARD_NODE_FONT_SIZE) - 1,
                                  ),
                                })
                              }
                            >
                              –
                            </IconButton>
                            <span className="w-7 text-center tabular-nums">
                              {node.font_size != null ? Math.round(node.font_size) : "Auto"}
                            </span>
                            <IconButton
                              aria-label="Increase this shape's text size"
                              onClick={() =>
                                updateNode(index, {
                                  font_size: Math.min(
                                    MAX_NODE_FONT_OVERRIDE,
                                    Math.round(node.font_size ?? STANDARD_NODE_FONT_SIZE) + 1,
                                  ),
                                })
                              }
                            >
                              +
                            </IconButton>
                            {node.font_size != null ? (
                              <button
                                type="button"
                                className="underline"
                                title="Back to this shape's standard text size"
                                onClick={() => updateNode(index, { font_size: undefined })}
                              >
                                Reset text
                              </button>
                            ) : null}
                          </div>
                        ) : null}
                      </div>
                      <IconButton
                        tone="danger"
                        aria-label="Delete node"
                        onClick={() => deleteNode(index)}
                      >
                        <Trash2 size={13} />
                      </IconButton>
                    </div>
                  </div>
                ))}
              </div>
              <Button variant="outline" size="sm" className="mt-2 w-full" onClick={addNode}>
                <Plus size={13} />
                Add node
              </Button>
            </div>

            <div>
              <h3 className="mb-2 text-[11px] font-semibold uppercase tracking-[0.06em] text-ink-400">
                Edges
              </h3>
              <div className="space-y-2">
                {spec.edges.map((edge, index) => (
                  <div key={index} className="flex items-center gap-1.5 rounded-[8px] border border-line p-2">
                    <select
                      className={inputClass}
                      value={edge.source}
                      onChange={(event) => updateEdge(index, { source: event.target.value })}
                    >
                      {spec.nodes.map((n) => (
                        <option key={n.id} value={n.id}>
                          {nodeLabelFor(spec.nodes, n.id)}
                        </option>
                      ))}
                    </select>
                    <span className="shrink-0 text-ink-400">→</span>
                    <select
                      className={inputClass}
                      value={edge.target}
                      onChange={(event) => updateEdge(index, { target: event.target.value })}
                    >
                      {spec.nodes.map((n) => (
                        <option key={n.id} value={n.id}>
                          {nodeLabelFor(spec.nodes, n.id)}
                        </option>
                      ))}
                    </select>
                    <input
                      className={inputClass}
                      value={edge.label ?? ""}
                      placeholder="Label"
                      onChange={(event) => updateEdge(index, { label: event.target.value })}
                    />
                    <IconButton tone="danger" aria-label="Delete edge" onClick={() => deleteEdge(index)}>
                      <Trash2 size={13} />
                    </IconButton>
                  </div>
                ))}
              </div>
              <Button
                variant="outline"
                size="sm"
                className="mt-2 w-full"
                disabled={spec.nodes.length < 2}
                onClick={addEdge}
              >
                <Plus size={13} />
                Add edge
              </Button>
            </div>

            {saveError ? (
              <p className="rounded-[8px] border border-red-200 bg-red-50 px-3 py-2 text-[12px] text-red-800">
                {saveError}
              </p>
            ) : null}
          </div>

          <div className="lg:sticky lg:top-0">
            <h3 className="mb-2 text-[11px] font-semibold uppercase tracking-[0.06em] text-ink-400">
              Preview
            </h3>
            {supportsNodeResize ? (
              <p className="mb-1.5 text-[11px] text-ink-400">
                Click a shape to select it, then drag a handle to resize that one shape directly.
                {fixedSizeRect ? " This shape has a fixed size and can't be resized." : ""}
              </p>
            ) : null}
            {sizeLimitedByContent ? (
              <p className="mb-1.5 rounded-[7px] border border-amber-200 bg-amber-50 px-2 py-1.5 text-[11px] text-amber-800">
                This shape can&rsquo;t go any smaller right now - its label needs more room at the current text
                size. Lower &ldquo;Shape text size&rdquo; below or shorten the label to shrink it further.
              </p>
            ) : null}
            <div
              ref={previewContainerRef}
              className="relative overflow-hidden rounded-[8px] border border-line bg-white p-2"
            >
              {previewError ? (
                <p className="text-[12px] text-red-700">{previewError}</p>
              ) : previewSvg ? (
                <div
                  className="[&_svg]:h-auto [&_svg]:w-full"
                  onClick={handlePreviewClick}
                  dangerouslySetInnerHTML={{ __html: previewSvg }}
                />
              ) : (
                <p className="py-10 text-center text-[12px] text-ink-400">Rendering…</p>
              )}
              {supportsNodeResize && overlayRect ? (
                <div
                  data-testid="shape-resize-overlay"
                  className="absolute z-20"
                  style={{ left: overlayRect.left, top: overlayRect.top, width: overlayRect.width, height: overlayRect.height }}
                  onPointerMove={handleNodeResizeMove}
                  onPointerUp={endNodeResize}
                  onPointerCancel={endNodeResize}
                >
                  <SelectionBox editing={false} onHandlePointerDown={beginNodeResize} />
                </div>
              ) : null}
              {supportsNodeResize && !overlayRect && fixedSizeRect ? (
                <span
                  data-testid="shape-fixed-size-notice"
                  aria-hidden
                  className="absolute z-20 rounded-[3px] border border-dashed border-ink-300"
                  style={{
                    left: fixedSizeRect.left,
                    top: fixedSizeRect.top,
                    width: fixedSizeRect.width,
                    height: fixedSizeRect.height,
                  }}
                />
              ) : null}
            </div>
          </div>
        </div>
      ) : null}
    </Modal>
  );
}
