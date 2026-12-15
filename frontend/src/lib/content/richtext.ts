/**
 * Inline rich-text formatting markup: `<b>`, `<i>`, `<u>`, `<s>`, `<sup>`,
 * `<sub>`, `<color c="#hex">`, `<hl c="#hex">`, `<size pt="N">`, `<font
 * name="...">` - a closed, nestable tag set stored directly inside the same
 * plain-text content string fields every other marker already lives in
 * (`<jargon term="...">`, `[G2.5]` citation markers). This is the exact
 * TypeScript mirror of `app/render/richtext.py`'s parser - the editor's
 * rich-text toolbar (EditableText.tsx) uses it to read back and re-render
 * this markup while editing, and the backend module renders the identical
 * tree into real HTML (PDF export) and real OOXML runs (PPTX export), so
 * all three surfaces agree on exactly what the markup means.
 *
 * Unlike `<jargon>` (removed entirely at the PDF/export boundary), this
 * markup is meant to survive every surface unchanged - the live editor, the
 * PDF and the PPTX all show the same bold/italic/color/size/font.
 */

export const RICHTEXT_TAGS = new Set([
  "b",
  "i",
  "u",
  "s",
  "sup",
  "sub",
  "color",
  "hl",
  "size",
  "font",
] as const);

export type RichTextTag =
  | "b"
  | "i"
  | "u"
  | "s"
  | "sup"
  | "sub"
  | "color"
  | "hl"
  | "size"
  | "font";

export interface RichRun {
  kind: "run";
  tag: RichTextTag;
  /** The `c`/`pt`/`name` attribute value, not yet validated. "" for b/i/u/s/sup/sub. */
  attr: string;
  children: RichNode[];
}

export type RichNode = string | RichRun;

const TAG_NAME_RE = String.raw`(?:b|i|u|s|sup|sub|color|hl|size|font)\b`;

// Attribute-aware rather than `[^>]*` - mirrors `_ATTRS` in richtext.py.
const ATTRS = String.raw`(?:[^>"']|"[^"]*"|'[^']*')*`;

// Matches both an opening tag (`<b>`, `<color c="#ff0000">`) and a closing
// tag (`</b>`) - the `close` group is defined only for the latter.
const TOKEN = new RegExp(
  String.raw`<(?<close>/)?\s*(?<tag>${TAG_NAME_RE})(?<attrs>${ATTRS})>`,
  "gi",
);

const ATTR_C = /\bc\s*=\s*(?:"([^"]*)"|'([^']*)')/i;
const ATTR_PT = /\bpt\s*=\s*(?:"([^"]*)"|'([^']*)')/i;
const ATTR_NAME = /\bname\s*=\s*(?:"([^"]*)"|'([^']*)')/i;

/** Any recognised tag at all (open or close) - used by `stripRichText`. */
const ANY_TAG = new RegExp(String.raw`<\/?\s*${TAG_NAME_RE}${ATTRS}>`, "gi");

function extractAttr(tag: string, attrs: string): string {
  let match: RegExpExecArray | null = null;
  if (tag === "color" || tag === "hl") match = ATTR_C.exec(attrs);
  else if (tag === "size") match = ATTR_PT.exec(attrs);
  else if (tag === "font") match = ATTR_NAME.exec(attrs);
  if (!match) return "";
  return (match[1] ?? match[2] ?? "").trim();
}

function pushText(children: RichNode[], raw: string): void {
  if (!raw) return;
  const last = children[children.length - 1];
  if (typeof last === "string") {
    children[children.length - 1] = last + raw;
    return;
  }
  children.push(raw);
}

/**
 * Parses `text` into a tree of plain-text runs and nested `RichRun` spans.
 * Tolerant by design, same contract as every other marker parser in this
 * codebase (`parseJargon`): a stray/mismatched closing tag is absorbed
 * (closing every span opened after the matching one) rather than raising or
 * leaking a bare tag into the visible text; an unclosed trailing span is
 * implicitly closed at the end of the string.
 */
export function parseRichText(text: string): RichNode[] {
  const source = text ?? "";
  const root: RichNode[] = [];
  // Each stack frame is [tagName, itsOwnChildrenArray]; the root frame uses
  // "" as a tag name no real tag can ever match.
  const stack: Array<[string, RichNode[]]> = [["", root]];
  let cursor = 0;

  TOKEN.lastIndex = 0;
  for (let match = TOKEN.exec(source); match !== null; match = TOKEN.exec(source)) {
    if (match.index > cursor) {
      pushText(stack[stack.length - 1][1], source.slice(cursor, match.index));
    }
    const tag = (match.groups?.tag ?? "").toLowerCase();
    if (match.groups?.close) {
      for (let depth = stack.length - 1; depth > 0; depth--) {
        if (stack[depth][0] === tag) {
          stack.length = depth;
          break;
        }
      }
      // No matching open tag on the stack: a stray close tag, silently dropped.
    } else {
      const attrValue = extractAttr(tag, match.groups?.attrs ?? "");
      const node: RichRun = { kind: "run", tag: tag as RichTextTag, attr: attrValue, children: [] };
      stack[stack.length - 1][1].push(node);
      stack.push([tag, node.children]);
    }
    cursor = match.index + match[0].length;
  }
  if (cursor < source.length) {
    pushText(stack[stack.length - 1][1], source.slice(cursor));
  }
  return root;
}

/** Removes every richtext tag, keeping the text it wrapped. */
export function stripRichText(text: string): string {
  return (text ?? "").replace(ANY_TAG, "");
}

export function hasRichText(text: string): boolean {
  ANY_TAG.lastIndex = 0;
  return ANY_TAG.test(text ?? "");
}

/** Concatenates every visible text run in a parsed tree - the plain text a
 * reader would actually see, with no markup at all. */
export function richTextToPlainText(nodes: RichNode[]): string {
  return nodes
    .map((node) => (typeof node === "string" ? node : richTextToPlainText(node.children)))
    .join("");
}

// --- serialization (building the tag string back from a format+text run) ---

export interface InlineFormat {
  bold?: boolean;
  italic?: boolean;
  underline?: boolean;
  strike?: boolean;
  superscript?: boolean;
  subscript?: boolean;
  /** A validated `#rrggbb`/`#rgb` value, or undefined. */
  color?: string;
  highlight?: string;
  /** Font size in points. */
  sizePt?: number;
  fontFamily?: string;
}

/** The inverse of parsing: wraps `text` in the tag set implied by `format`,
 * nested in a fixed, deterministic order (so round-tripping the same format
 * twice always produces byte-identical markup, which keeps undo/redo diffs
 * and saved-content comparisons stable). Returns `text` unescaped/as-is - a
 * caller must not pass text that itself contains literal "<"/">" meant as
 * plain characters without first escaping them (this module's own parser
 * only recognises the closed tag set above, so stray unrelated angle
 * brackets safely pass through as plain text either way). */
// --- editable-DOM HTML (EditableText's own edit-mode mount) ----------------

const SIMPLE_HTML_TAG: Partial<Record<RichTextTag, string>> = {
  b: "b",
  i: "i",
  u: "u",
  s: "s",
  sup: "sup",
  sub: "sub",
};

// Mirrors app/render/richtext.py's own `_safe_color`/`_safe_pt`/
// `_safe_font_name` - the same narrow allow-patterns, so a malformed or
// hostile attribute value is dropped rather than ever reaching a generated
// `style="..."` attribute.
const SAFE_COLOR_RE = /^#[0-9a-fA-F]{3,8}$|^[a-zA-Z][a-zA-Z0-9]{1,30}$/;
const SAFE_FONT_NAME_RE = /^[A-Za-z0-9 _.,'-]{1,60}$/;

function escapeHtml(text: string): string {
  return text
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function nodeToEditableHtml(node: RichNode): string {
  if (typeof node === "string") return escapeHtml(node);
  const inner = node.children.map(nodeToEditableHtml).join("");
  const simple = SIMPLE_HTML_TAG[node.tag];
  if (simple) return `<${simple}>${inner}</${simple}>`;
  if (node.tag === "color") {
    const color = node.attr.trim();
    return SAFE_COLOR_RE.test(color) ? `<span style="color:${color}">${inner}</span>` : inner;
  }
  if (node.tag === "hl") {
    const color = node.attr.trim();
    return SAFE_COLOR_RE.test(color) ? `<span style="background:${color}">${inner}</span>` : inner;
  }
  if (node.tag === "size") {
    const pt = Number(node.attr.trim());
    return Number.isFinite(pt) && pt >= 1 && pt <= 400
      ? `<span style="font-size:${pt}pt">${inner}</span>`
      : inner;
  }
  if (node.tag === "font") {
    const name = node.attr.trim();
    return SAFE_FONT_NAME_RE.test(name) ? `<span style="font-family:&quot;${escapeHtml(name)}&quot;">${inner}</span>` : inner;
  }
  return inner;
}

/** Renders richtext markup into a real HTML string - used ONLY to populate
 * EditableText's own contentEditable DOM when it mounts into edit mode, so
 * the user sees their bold/colored/sized text actually styled while typing
 * instead of the raw tag source. Mirrors `app/render/richtext.py`'s
 * `richtext_to_html` (same tag-to-HTML mapping, same leaf-text escaping,
 * same narrow attribute validation) - this is the one place in the
 * frontend that builds raw HTML from content, and it is safe to do so
 * because every leaf text run is escaped first and the only elements/
 * attributes ever produced come from this closed, validated tag set, never
 * from unescaped user input. Jargon/citation/math markup is deliberately
 * NOT resolved here (unlike `RichText`'s display mode) - edit mode shows
 * their raw source, unchanged from the stored content, exactly like the
 * pre-existing (non-richtext) EditableText behaviour. */
export function richTextToEditableHtml(text: string): string {
  return parseRichText(text).map(nodeToEditableHtml).join("");
}

// --- editable-DOM -> richtext (EditableText's own commit-on-blur path) -----

/**
 * A structural subset of the real DOM `Node`/`Element` interfaces - deliberately
 * NOT importing the `dom` lib's `Node`/`Element` types here, so this module stays
 * testable under Node's own test runner (no jsdom dependency): a real browser
 * `Node` already satisfies this shape at runtime with zero adapter, and a test
 * can build a plain object literal instead. `nodeType` uses the same numeric
 * constants the real DOM does (1 = element, 3 = text) rather than the `Node.*`
 * globals, which don't exist outside a browser/jsdom.
 */
export interface MinimalNode {
  nodeType: number;
  textContent: string | null;
  childNodes: ArrayLike<MinimalNode>;
}

export interface MinimalElement extends MinimalNode {
  tagName: string;
  getAttribute(name: string): string | null;
}

const ELEMENT_NODE = 1;
const TEXT_NODE = 3;

// Chrome's default contentEditable behaviour: pressing Enter wraps each line
// in its own <div> (Firefox sometimes still uses <br> for a soft break within
// one block) - both are recognised here, mirroring what `innerText` already
// did automatically for the plain-text editor this replaces.
const BLOCK_LINE_TAGS = new Set(["div", "p"]);

function attrEscape(value: string): string {
  return value.replace(/"/g, "&quot;");
}

const STYLE_COLOR_RE = /(?:^|;)\s*color\s*:\s*([^;]+)/i;
const STYLE_BG_RE = /(?:^|;)\s*background(?:-color)?\s*:\s*([^;]+)/i;
const STYLE_SIZE_RE = /(?:^|;)\s*font-size\s*:\s*([\d.]+)pt/i;
const STYLE_FONT_RE = /(?:^|;)\s*font-family\s*:\s*([^;]+)/i;

/** The richtext tag (if any) a single editable-DOM element corresponds to -
 * tolerant of every shape a real browser is known to produce for the same
 * semantic formatting (`<b>` or legacy `<strong>` for bold, `<i>`/`<em>` for
 * italic, `<strike>`/`<del>` for strikethrough alongside `<s>`, and a plain
 * `<font color="...">`/`<font face="...">` some engines still emit for
 * execCommand's color/font commands) - never just the one shape this
 * module's own `nodeToEditableHtml` happens to produce, since the browser's
 * native editing commands and paste handling can introduce others. A `<span
 * style="...">` is recognised only for the ONE property `EditableText`'s own
 * custom commands ever set (color/background/font-size/font-family) - never
 * a `font-weight`/`text-decoration` style, which this module has no richtext
 * tag for and so correctly leaves as an unwrapped, plain inline container. */
function richTextTagForElement(el: MinimalElement): { tag: RichTextTag; attr: string } | null {
  const tag = el.tagName.toLowerCase();
  if (tag === "b" || tag === "strong") return { tag: "b", attr: "" };
  if (tag === "i" || tag === "em") return { tag: "i", attr: "" };
  if (tag === "u") return { tag: "u", attr: "" };
  if (tag === "s" || tag === "strike" || tag === "del") return { tag: "s", attr: "" };
  if (tag === "sup") return { tag: "sup", attr: "" };
  if (tag === "sub") return { tag: "sub", attr: "" };
  if (tag === "font") {
    const color = el.getAttribute("color");
    if (color) return { tag: "color", attr: ` c="${attrEscape(color)}"` };
    const face = el.getAttribute("face");
    if (face) return { tag: "font", attr: ` name="${attrEscape(face)}"` };
    return null;
  }
  if (tag === "span") {
    const style = el.getAttribute("style") ?? "";
    const color = STYLE_COLOR_RE.exec(style)?.[1]?.trim();
    if (color) return { tag: "color", attr: ` c="${attrEscape(color)}"` };
    const bg = STYLE_BG_RE.exec(style)?.[1]?.trim();
    if (bg) return { tag: "hl", attr: ` c="${attrEscape(bg)}"` };
    const size = STYLE_SIZE_RE.exec(style)?.[1];
    if (size) return { tag: "size", attr: ` pt="${attrEscape(size)}"` };
    const font = STYLE_FONT_RE.exec(style)?.[1]?.trim().replace(/^["']|["']$/g, "");
    if (font) return { tag: "font", attr: ` name="${attrEscape(font)}"` };
    return null;
  }
  return null;
}

/**
 * The inverse of `richTextToEditableHtml`: walks a live (or test-built)
 * editable-DOM tree back into this module's own closed tag markup - the
 * commit-on-blur path `EditableText` uses instead of the old plain
 * `innerText` read. A `<div>`/`<p>` line wrapper (however deeply nested -
 * Chrome can nest one inside a formatting span after certain paste/undo
 * sequences) becomes a "\n" boundary, exactly like `innerText` used to
 * produce automatically; a `<br>` becomes "\n" too. Deliberately tolerant
 * of a genuinely mixed structure (some top-level plain text, then a `<div>`)
 * rather than requiring one consistent shape throughout - `hasContent`
 * tracks whether anything has been emitted yet at ANY point in the walk, not
 * just among immediate siblings, so a line boundary is still correctly
 * inserted before the first `<div>` even if it follows bare top-level text.
 */
export function editableDomToRichText(root: MinimalNode): string {
  let hasContent = false;

  function walk(node: MinimalNode): string {
    if (node.nodeType === TEXT_NODE) {
      const text = node.textContent ?? "";
      if (text) hasContent = true;
      return text;
    }
    if (node.nodeType !== ELEMENT_NODE) return "";
    const el = node as MinimalElement;
    const tag = el.tagName.toLowerCase();
    if (tag === "br") {
      hasContent = true;
      return "\n";
    }
    if (BLOCK_LINE_TAGS.has(tag)) {
      // Capture the prefix decision BEFORE recursing: walking this block's
      // own children below will itself set `hasContent = true`, which must
      // never retroactively change whether THIS block gets a leading "\n".
      const prefix = hasContent ? "\n" : "";
      hasContent = true;
      return prefix + Array.from(el.childNodes).map(walk).join("");
    }
    const children = Array.from(el.childNodes).map(walk).join("");
    const wrap = richTextTagForElement(el);
    return wrap ? `<${wrap.tag}${wrap.attr}>${children}</${wrap.tag}>` : children;
  }

  return Array.from(root.childNodes).map(walk).join("");
}

export function wrapInlineFormat(text: string, format: InlineFormat): string {
  if (!text) return text;
  let out = text;
  if (format.fontFamily) out = `<font name="${format.fontFamily}">${out}</font>`;
  if (format.sizePt) out = `<size pt="${format.sizePt}">${out}</size>`;
  if (format.highlight) out = `<hl c="${format.highlight}">${out}</hl>`;
  if (format.color) out = `<color c="${format.color}">${out}</color>`;
  if (format.subscript) out = `<sub>${out}</sub>`;
  if (format.superscript) out = `<sup>${out}</sup>`;
  if (format.strike) out = `<s>${out}</s>`;
  if (format.underline) out = `<u>${out}</u>`;
  if (format.italic) out = `<i>${out}</i>`;
  if (format.bold) out = `<b>${out}</b>`;
  return out;
}
