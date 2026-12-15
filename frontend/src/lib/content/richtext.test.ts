/**
 * Mirrors backend/tests/test_richtext.py's own suite - both parsers must
 * agree on every one of these shapes.
 *
 * Run with `npm test` (Node's built-in runner; no extra dependencies).
 */

import assert from "node:assert/strict";
import { test } from "node:test";

import {
  editableDomToRichText,
  hasRichText,
  parseRichText,
  richTextToPlainText,
  stripRichText,
  wrapInlineFormat,
  type MinimalElement,
  type MinimalNode,
  type RichRun,
} from "./richtext.ts";

// --- fake DOM node builders (no jsdom dependency - see editableDomToRichText's
// own docstring on why MinimalNode/MinimalElement are structural, not the
// real dom-lib types) ---------------------------------------------------------

function text(value: string): MinimalNode {
  return { nodeType: 3, textContent: value, childNodes: [] };
}

function el(tagName: string, children: MinimalNode[], attrs: Record<string, string> = {}): MinimalElement {
  return {
    nodeType: 1,
    textContent: null,
    tagName,
    childNodes: children,
    getAttribute: (name: string) => attrs[name] ?? null,
  };
}

function root(children: MinimalNode[]): MinimalNode {
  return { nodeType: 1, textContent: null, childNodes: children };
}

test("parses a simple tag into a run", () => {
  const nodes = parseRichText("plain <b>bold</b> text");
  assert.equal(nodes[0], "plain ");
  const run = nodes[1] as RichRun;
  assert.equal(run.kind, "run");
  assert.equal(run.tag, "b");
  assert.deepEqual(run.children, ["bold"]);
  assert.equal(nodes[2], " text");
});

test("tags nest correctly", () => {
  const nodes = parseRichText("<b>bold <i>and italic</i></b>");
  const outer = nodes[0] as RichRun;
  assert.equal(outer.tag, "b");
  assert.equal(outer.children[0], "bold ");
  const inner = outer.children[1] as RichRun;
  assert.equal(inner.tag, "i");
  assert.deepEqual(inner.children, ["and italic"]);
});

test("extracts color, size and font attributes", () => {
  const nodes = parseRichText(
    '<color c="#ff0000">red</color><size pt="18">big</size><font name="Georgia">g</font>',
  );
  assert.equal((nodes[0] as RichRun).attr, "#ff0000");
  assert.equal((nodes[1] as RichRun).attr, "18");
  assert.equal((nodes[2] as RichRun).attr, "Georgia");
});

test("a tag name that is a prefix of an unrelated word is not matched", () => {
  // Real, confirmed bug the backend parser hit first (see test_richtext.py):
  // `<script>` must never be parsed as the single-letter "s" tag.
  assert.deepEqual(parseRichText("<script>alert(1)</script>"), ["<script>alert(1)</script>"]);
});

test("a stray unmatched closing tag is dropped, not raised", () => {
  assert.deepEqual(parseRichText("plain </b> text"), ["plain  text"]);
});

test("an unclosed trailing tag is implicitly closed", () => {
  const nodes = parseRichText("<b>bold");
  assert.equal(nodes.length, 1);
  assert.deepEqual((nodes[0] as RichRun).children, ["bold"]);
});

test("stripRichText keeps the visible text only", () => {
  assert.equal(stripRichText("<b>bold</b> and <i>italic</i>"), "bold and italic");
});

test("hasRichText detects a tag and ignores plain text", () => {
  assert.equal(hasRichText("<u>underlined</u>"), true);
  assert.equal(hasRichText("no markup here"), false);
});

test("richTextToPlainText concatenates nested runs in order", () => {
  const nodes = parseRichText("plain <b>bold <i>and italic</i></b> text");
  assert.equal(richTextToPlainText(nodes), "plain bold and italic text");
});

test("wrapInlineFormat nests tags in a fixed, deterministic order", () => {
  const wrapped = wrapInlineFormat("x", { bold: true, italic: true, color: "#ff0000" });
  assert.equal(wrapped, '<b><i><color c="#ff0000">x</color></i></b>');
  // Round-trips back through the parser to the same visible text.
  assert.equal(richTextToPlainText(parseRichText(wrapped)), "x");
});

test("wrapInlineFormat with no flags set returns the text unchanged", () => {
  assert.equal(wrapInlineFormat("x", {}), "x");
});

// --- editableDomToRichText -----------------------------------------------------

test("a single line with no block wrappers round-trips to plain text", () => {
  assert.equal(editableDomToRichText(root([text("plain text")])), "plain text");
});

test("bold/italic/underline/strike/sup/sub tags are recognised, including legacy aliases", () => {
  const tree = root([
    el("strong", [text("bold")]),
    text(" "),
    el("em", [text("italic")]),
    text(" "),
    el("u", [text("under")]),
    text(" "),
    el("strike", [text("struck")]),
    text(" "),
    el("sup", [text("up")]),
    text(" "),
    el("sub", [text("down")]),
  ]);
  assert.equal(
    editableDomToRichText(tree),
    "<b>bold</b> <i>italic</i> <u>under</u> <s>struck</s> <sup>up</sup> <sub>down</sub>",
  );
});

test("nested formatting tags round-trip in nested order", () => {
  const tree = root([el("b", [text("bold "), el("i", [text("and italic")])])]);
  assert.equal(editableDomToRichText(tree), "<b>bold <i>and italic</i></b>");
});

test("a span with one recognised style property maps to the matching richtext tag", () => {
  assert.equal(
    editableDomToRichText(root([el("span", [text("x")], { style: "color: #ff0000;" })])),
    '<color c="#ff0000">x</color>',
  );
  assert.equal(
    editableDomToRichText(root([el("span", [text("x")], { style: "background-color: #00ff00;" })])),
    '<hl c="#00ff00">x</hl>',
  );
  assert.equal(
    editableDomToRichText(root([el("span", [text("x")], { style: "font-size: 18pt;" })])),
    '<size pt="18">x</size>',
  );
  assert.equal(
    editableDomToRichText(root([el("span", [text("x")], { style: "font-family: Georgia;" })])),
    '<font name="Georgia">x</font>',
  );
});

test("legacy <font> attributes are recognised too", () => {
  assert.equal(
    editableDomToRichText(root([el("font", [text("x")], { color: "#ff0000" })])),
    '<color c="#ff0000">x</color>',
  );
  assert.equal(
    editableDomToRichText(root([el("font", [text("x")], { face: "Georgia" })])),
    '<font name="Georgia">x</font>',
  );
});

test("a span with no recognised style is left unwrapped", () => {
  assert.equal(
    editableDomToRichText(root([el("span", [text("x")], { style: "font-weight: bold;" })])),
    "x",
  );
});

test("each <div> line after the first gets a newline boundary, the first does not", () => {
  const tree = root([el("div", [text("line one")]), el("div", [text("line two")])]);
  assert.equal(editableDomToRichText(tree), "line one\nline two");
});

test("a <br> becomes a newline", () => {
  assert.equal(
    editableDomToRichText(root([text("line one"), el("br", []), text("line two")])),
    "line one\nline two",
  );
});

test("a line boundary is inserted before the first <div> even after bare top-level text", () => {
  const tree = root([text("hello "), el("div", [text("world")])]);
  assert.equal(editableDomToRichText(tree), "hello \nworld");
});

test("an empty line between two <div>s is preserved", () => {
  const tree = root([el("div", [text("one")]), el("div", []), el("div", [text("three")])]);
  assert.equal(editableDomToRichText(tree), "one\n\nthree");
});

test("a formatting tag wrapping a <div> line break still produces valid round-trippable markup", () => {
  const tree = root([el("b", [el("div", [text("one")]), el("div", [text("two")])])]);
  assert.equal(editableDomToRichText(tree), "<b>one\ntwo</b>");
  assert.deepEqual(richTextToPlainText(parseRichText(editableDomToRichText(tree))), "one\ntwo");
});
