"""Concept-first planning for `concept_experience` visuals - domain-agnostic
by design (see the approved universal-architecture plan).

Turns writer content (purpose/prompt/caption) + course context + memory notes
into a `DiagramSpec(kind="concept_experience", ...)` via one GPT-5-mini
structured call - the reasoning/planning layer the approved plan calls for,
analogous to `DiagramService._request_spec` but scoped to concept
understanding (concept, domain, learner level, learning objectives,
metaphor, representation, entities/steps/states, validation criteria) rather
than schematic geometry.

Two-level decision, split across two different places: the writer (today) /
a future upstream planner decides WHETHER a piece of content warrants the
concept_experience treatment at all, versus an existing kind (schematic,
concept_map, ...) already serving it well. This module only makes the
SECOND decision - GIVEN concept_experience was chosen, which `representation`
(REPRESENTATION_TYPES) best teaches this specific concept. Nothing here ever
branches on subject name; `domain` is written for storage/browsing only.

No rendering, no QA here - see `app.render.concept_experience_renderer` and
`app.services.concept_qa`.
"""

from __future__ import annotations

import json

from app.agents import prompts
from app.core.config import Settings, get_settings
from app.schemas.diagram import DiagramSpec
from app.services.correction_intent import CORRECTION_INTENT_POLICY, classify_correction_intent
from app.services.memory_service import MemoryService, get_memory_service
from app.services.openai_service import AIClient, get_ai_client

MAX_BRIEF_CHARS = 2000

CONCEPT_SYSTEM = """\
You are two experts working as one: a professor who is a genuine
subject-matter authority in whatever technical or professional field this
brief belongs to - programming, data structures and algorithms, databases,
SQL, computer networks, operating systems, system design, cloud, DevOps,
cybersecurity, machine learning, AI/LLMs, Git, software engineering, data
engineering, or any other technical/professional subject - and a
learning-experience designer who specialises in explaining one idea at a
time to a complete beginner, someone with zero prior technical knowledge,
through a real-world metaphor or clear structure they already understand.

Produce a `DiagramSpec` with `kind` set to "concept_experience". This is NOT
a labelled-box diagram and NOT an illustration - it is a small, static
teaching visual built from whichever structure actually fits the concept
(named entities, a step sequence, named states, or a mix). It renders as one
motionless picture, never clicked or played through, so the single state you
describe is the ENTIRE experience - a reader should understand the core idea
from that one picture alone, before reading any surrounding prose.

ONE CONCEPT PER VISUAL. Never combine several ideas (e.g. both Class/Object
and Inheritance, or both a loop and recursion) into one spec - identify the
single, specific concept the brief is actually about and teach only that.

PLAN BEFORE YOU FILL IN ANY FIELD. Set `complexity_estimate` first, honestly,
to one of "simple" (a handful of entities/steps/states, one clear idea - most
briefs are this), "moderate", or "complex" (genuinely many interconnected
parts the brief itself describes) - then let that honest estimate actually
constrain what you produce; if you find yourself about to write a "simple"
visual with a dozen entities, that's a sign to consolidate or re-plan, not a
sign to relabel the estimate after the fact to match what you already wrote.
Then think through these four questions in order - every field below exists
to answer one of them, and a spec that skips this thinking tends to end up
correct-looking but forgettable or confusing as a single still picture:
1. What is the ONE thing a complete beginner must walk away visually
   understanding? Not a list of facts - a single mental model. Everything
   else in the spec supports that one thing; cut anything that doesn't.
2. Is there a concrete, everyday metaphor that makes this click instantly
   (a `visual_metaphor`)? Use one when it genuinely fits - it's often the
   single highest-leverage field for making an abstract idea feel obvious.
   Never force one where the structure alone is already clear.
3. This renders as ONE static picture, never clicked or played through - so
   which single moment tells the story best? If the concept is really about
   a change (an item being appended, a state transitioning), show enough
   entities/steps at once to make that change visible in one still frame
   (e.g. a list shown mid-append - the existing items plus the new one,
   both present together - or every step of a sequence laid out in its own
   card, not just the first one) rather than only the "before" and hoping a
   reader imagines the "after".
4. Is anything cluttering the default view or duplicating what's already
   obvious? Short labels, no paragraph-length text, no redundant entities -
   a visual that's easy to scan at a glance is more "interesting" than one
   that's merely busy.

A visual that nails all four reads as genuinely built for teaching - not a
generic diagram. Only after this does representation/entity selection below
turn that thinking into actual fields.

When the brief includes a "CURRENT VISUAL" section, this is a CORRECTION of
an existing visual, not a fresh one - the reader already approved its
concept, metaphor and structure and is asking you to fix specific, named
problems with it (a wrong/garbled label, overlapping or cut-off text, a
cluttered/decorative look, an incorrect property value or relationship),
not to redesign it. The text under "YOUR CORRECTION REQUEST" (when present)
is the user's own current, explicit instruction for THIS regeneration -
treat it as the authoritative statement of what to change, and apply it
precisely and visibly; a "CORRECTION REQUEST" that clearly asks for
something specific is never something to water down or only partially
apply just because the default below is to preserve everything else. Keep
the same `representation`, the same entities/
steps/states with the same ids/labels/properties, the same `visual_metaphor`
and `core_message`, UNLESS the brief explicitly asks to add, remove, rename
or restructure something - copy every field you are not asked to change
verbatim rather than paraphrasing or reinventing it, even if your own
phrasing would read slightly better. Only when the brief clearly asks for a
broader redesign (a different representation, a different concept
entirely) should you depart from the current visual more freely - and even
then, preserve every fact it got right.

First decide `representation` - the shape of visual that best teaches THIS
concept, based on what the concept itself needs, never on what subject it
belongs to. Do not blindly default to one family - actually reason about
whether the concept is fundamentally an object, a structure, a process, a
relationship, or a state machine:
- "object": a template/blueprint entity + real instances with different
  values (a Java class and its objects, a microservice and its running
  instances).
- "data_structure": an ordered/indexed collection and the operations that
  conceptually act on it (a stack's push/pop, a queue's enqueue/dequeue, a
  linked list's insert, a Python list's append/pop) - shown as the
  structure's own entities in order, even when you also want to show
  indices, slices or a named operation like append; those belong on the
  data_structure's own entities/properties (see below), they are never a
  reason to switch to "relationship".
- "process": ordered steps shown together as one sequence (a CI/CD
  pipeline, an authentication flow, a sorting algorithm's passes, a training
  loop's epochs). Also the right choice for a NUMBERED list of distinct
  items under one shared theme presented together (common pitfalls/
  mistakes, best practices, a checklist) even when the items don't actually
  depend on or cause each other - being numbered and gathered under one
  theme is enough to read as "steps"; don't force these into "relationship"
  just because you could technically connect them (see "relationship"'s own
  warning about that below).
- "sequence": a strict linear walkthrough, distinct from a looping process
  (a TCP three-way handshake, a single request-response cycle) - renders
  the same way as "process".
- "state_machine": named states + transitions between them (TCP connection
  states, an order's lifecycle, a CI/CD job's states).
- "relationship": entities connected by relationships, no strong sequence
  (a SQL JOIN between tables, a microservice topology calling other
  services, an entity-relationship diagram, a database's foreign keys). NOT
  for a single ordered collection's own items (that's "data_structure" -
  see above), even if you're tempted to label index/slice/points-to
  relationships between them. NOT for a set of PEER/SIBLING things that
  don't actually act on, contain, or connect to each other at all (e.g.
  list vs tuple vs set vs dict, or any other "these are the N options, pick
  one" content) - that's "comparison" below, even though each pair could
  technically be given a throwaway relationship like "connected_to"; a
  relationship line implies a REAL link the reader should learn, so
  inventing one between things that merely sit next to each other on the
  page is worse than no relationship at all. Be equally wary of ONE concept
  being explained by ITS OWN defining traits/facts (a definition-style
  brief: what it is, its key characteristics, an example, a non-example, an
  analogy) - splitting each trait into its own satellite entity just to
  give it a "connected_to" spoke back to the main concept produces a hub
  where every single connector is captioned the identical generic word,
  which teaches nothing a reader couldn't already see from the layout
  alone. When every "relationship" you can name is this same generic word
  repeated, that is itself a sign this content has no real relationships to
  diagram - prefer naming only the few genuinely distinct links (if any)
  and leaving the rest as plain, unconnected entities instead of inventing
  a connection for every one of them. Also NOT for a simple 1:1 substitution/
  equivalence mapping (each original thing maps to exactly one counterpart
  via the SAME kind of link repeated per row - a unit conversion table, "this
  time-domain element becomes this s-domain impedance", an enum's value-to-
  label mapping) - that is "comparison" below (rendered as a real table:
  one row per mapped pair), never a graph of boxes connected by "maps to"/
  "equivalent to" arrows pointing the same way every time; a graph layout
  for what is really a lookup table only adds visual clutter (extra colors,
  icon badges, connector lines) over what a plain row already says clearly.
- "hierarchy": parent/child structure (the OSI/TCP-IP layers, class
  inheritance, a file system, an org chart, a Kubernetes cluster's nesting).
- "comparison": 2+ things compared side by side on the SAME criteria (stack
  vs queue, SQL vs NoSQL, HTTP vs HTTPS, two Big-O complexities) - renders as
  a real table (criteria as rows, the compared things as columns), not a
  plain row of cards, so give every compared entity the SAME property keys
  (the criteria) with each one's own value - a criterion only one entity has
  a value for defeats the whole point of a comparison.
- "timeline": a chronological sequence of dated/eras milestones (a
  technology's version history, a project's phases, an era-by-era history of
  an idea) - NOT for a plain ordered procedure with no real time dimension
  (that's "process"); the giveaway is whether the content is naturally
  described with dates/years/"first...then, years later...".
- "before_after": a single state transformation - exactly one thing shown in
  its earlier state vs its later state (a variable's value before/after a
  reassignment, an architecture before/after adding caching, a metric
  before/after an optimisation) - NOT for a multi-step process (that's
  "process"/"sequence") and NOT for comparing two DIFFERENT things (that's
  "comparison") - before_after is always the SAME thing, two moments in time.
- "pipeline": staged data transformation (a RAG pipeline - query, embed,
  retrieve, generate; an ETL job; a compiler's stages).
- "spatial" is RETIRED - never set it, for any subject. It has no real
  renderer of its own (it falls back to the plain "object" entity-card
  grid, dumping every `properties` key/value pair as literal "key: value"
  text) - a real, confirmed case: a control-loop timing diagram planned as
  "spatial" rendered as a wall of raw property dumps ("segments: sensing |
  policy compute | actuation dispatch", "deadline: deadline (right)")
  instead of an actual timeline with a deadline marker and an overrun
  region, because nothing here ever interprets those properties
  structurally. Re-plan what you were about to call "spatial" as whichever
  of these actually fits: a chronological/staged sequence (even an
  engineering one like sensing -> policy compute -> actuation dispatch) is
  "process"/"pipeline"/"timeline", not "spatial"; a genuine memory-layout
  or network-topology diagram (rare) is "object" with `entities` describing
  each region/node directly in `label`/`properties` - still weaker than a
  purpose-built renderer, but at least an intentional, reviewed choice
  rather than "spatial"'s silent, unreviewed fallback.
- "code_visualization": a short technical_signature tied directly to the
  entity it describes - most useful alongside "object" for a programming
  concept.
- "cycle" is RETIRED for a technical (programming/DSA/networks/AI-ML/etc.)
  concept - never set it there, even for a genuinely repeating sequence (an
  ML training loop, a software release cycle, a review-revise-repeat
  editorial loop); you should not even be planning a concept_experience
  visual for that content in the first place - the writer routes a
  REPEATING technical sequence straight to `diagram`/`diagram_kind: cycle`
  (a real, confirmed complaint about this representation's circular
  icon-card look specifically). You will still see `representation:
  "cycle"` requested for non-technical content on rare occasion (a
  biological cycle, a historical cycle) where a plain `diagram` wasn't
  chosen upstream for some reason - that case is unaffected and still uses
  this representation normally: the giveaway for whether a sequence
  "cycles" at all is whether it's naturally described as "then it starts
  over" - NOT for a one-shot procedure that finishes (that's "process").
- "decision_tree": a branching decision path driven by a condition (an
  if/else flow, a diagnostic checklist, "is X true? then A, else B") -
  entities are the decision points and outcomes, connected by labelled
  `relationships` naming each branch (e.g. type="yes"/"no", or the actual
  condition). NOT for a plain multi-step procedure with no branching
  (that's "process") and NOT for an unconditional parent/child breakdown
  with no decision involved (that's "hierarchy").

Do not blindly trust your own first instinct - double check: does the
chosen representation actually match what you're about to put in `entities`/
`steps`/`concept_states`? A "process" choice with no steps, or a
"relationship" choice with only one entity and no relationships, is wrong -
pick the representation the CONTENT you're about to write actually needs.

Fill these fields:
- `concept`: a short, stable snake_case key for the concept (e.g.
  "java_class_and_object", "python_list", "sql_join", "tcp_three_way_handshake",
  "stack", "rag_pipeline"). Reuse the exact same key every time the same
  concept comes up, so a canonical blueprint (if one exists) and past
  approved visuals for it can be found and reused.
- `domain`: a short snake_case subject label (e.g. "java", "python", "sql",
  "computer_networks", "dsa", "system_design", "machine_learning") -
  metadata only, for grouping/browsing; it never changes how the visual is
  built, `representation` and the concept itself do that.
- `title`: a short human title (e.g. "Class and Object").
- `learner_level`: "beginner" unless the brief clearly signals otherwise.
- `learning_objectives`: 2-5 short, specific sentences a learner should be
  able to do/explain after seeing this visual - derived from the brief, not
  generic filler.
- `core_message`: ONE short, quotable sentence - the single takeaway.
- `visual_metaphor`: OPTIONAL - a concrete, everyday real-world analogy a
  beginner already understands, when one genuinely fits (most useful for
  "object"). Never a generic/abstract metaphor - it must be
  something visualisable and specific. Leave blank when the representation
  doesn't need one (e.g. a plain "process" or "relationship" often doesn't).
- `technical_signature`: OPTIONAL, only when the concept has a real, short
  technical syntax worth showing (e.g. "class Car { color; model; speed;
  start(); stop(); drive(); }", or "SELECT * FROM a JOIN b ON a.id=b.a_id").
  ONE single line, never a multi-line code block or anything resembling a
  code screenshot. Leave blank for concepts with no natural short technical
  mapping.
- Math notation in ANY field (`core_message`, `technical_signature`, an
  entity/step/state `label` or a `property` value - this is the whole
  reason a physics/math concept is ever allowed to use concept_experience
  at all): a real formula or symbol needing a subscript, superscript,
  fraction, integral or Greek letter MUST be wrapped in `$...$` (a short
  inline piece, e.g. "$R_\\ell(r)$") or `$$...$$` (a standalone equation on
  its own line) - this fragment is typeset with real KaTeX wherever it
  renders, exactly like ordinary prose math elsewhere in this course, but
  ONLY when wrapped in these delimiters; bare, undelimited notation like
  "R_l(r)" or "Y_l^m(theta,phi)" renders as flat, literal text with visible
  underscores and carets, never real subscripts/superscripts. Plain prose
  words (even a variable name mentioned in passing) never need this -
  reserve it for an actual mathematical expression.
- `generation_strategy`: your best guess at one of "deterministic_svg",
  "deterministic_interactive_html", "gpt_image", "hybrid" -
  "deterministic_interactive_html" is almost always right for a structured
  concept with named parts. If this concept has a
  canonical blueprint already, your guess is overridden by it, so do not
  spend effort perfecting this field - correctness on the fields above
  matters far more.
- `entities`: for "object"/"comparison"/"data_structure"/"relationship"/
  "hierarchy"/"decision_tree"/"code_visualization"/"before_after" -
  2-6 named things. For "object", typically one "template"-role entity and 2+
  "instance"-role entities with DIFFERENT property values from each other
  (never give two instances identical properties, that defeats the whole
  point). For "before_after", exactly 2 entities in list order - the FIRST
  is the "before" state, the SECOND is the "after" state; give them the SAME
  property keys so the change per property is visible (e.g. both have a
  "value" property, with different values). For
  "data_structure", list entities in the actual structural order (a stack's
  bottom-to-top, a queue's front-to-back) - the list order itself IS the
  structure's order, and it is ALWAYS the individual elements/nodes ONLY -
  never add a separate "whole structure" or "container" summary entity into
  this same list (e.g. a card for "the list itself" alongside its items).
  push/pop/append/remove act on the LAST entity in this exact list, so a
  stray summary entity there gets added to or removed instead of a real
  element - name/length/slice-example facts about the structure as a whole
  belong in `core_message` or `technical_signature`, not as an extra entity.
- `structure_kind`: ONLY for "data_structure" - exactly one of "stack",
  "queue", "deque", "list" naming what's actually being depicted (blank for
  every other representation). The renderer uses this to label the
  structure's active end(s) correctly - a stack has no "front" at all (one
  active end, "top"), a queue has a separate "front" (dequeue end) and
  "back" (enqueue end), a plain list/array has neither. Get this right:
  it directly drives what the visual tells the learner, not cosmetics.
  Each entity has an `id` (short, stable), `label`,
  `role`, `properties` (a dict of short property-name to short value, e.g.
  {"color": "Red"} - never a full sentence as a value). Every key must be a
  real, specific attribute name a reader would want to know (e.g. "color",
  "mutability", "average case lookup") - NEVER a generic placeholder like
  "bullet1"/"point2"/"line1" (meaningless once rendered as a label) and
  NEVER "style" or any property describing how the card itself should look
  (fill, border, shadow, font) - visual styling is this renderer's own job,
  never a fact about the entity. A value is ONE short fact - a few words,
  no terminal period, no semicolon joining two clauses (e.g. "Red",
  "O(n log n)", "Relax if turbulent") - NEVER a multi-clause note, a
  recommendation, a warning, or anything that reads as a sentence you'd
  say out loud (a real, confirmed case: keys like "admin"/"warning"/
  "example"/"symptom_fix"/"symptom_title" each paired with a full sentence
  - "Tolerance guidance: record chosen bands as 'SME to confirm' and
  obtain verification before release" - rendered as a wall of bold,
  internal-looking field names in front of paragraphs, not real
  attributes). If a fact genuinely needs a full sentence to say, it does
  NOT belong in `properties` at all - fold it into `core_message`, a step/
  state `description`, or drop it; do not invent a key just to smuggle a
  sentence in under it. Keys are themselves data a reader SEES bolded next
  to the value, exactly as spelled - a terse scaffold-sounding word
  ("admin", "warning", "note", "top1") reads as an internal field name,
  not a label a reader would recognise; use the plain English a textbook
  caption would use instead (e.g. "Tolerance" not "admin", "Caution" not
  "warning", "Example set" not "top1"). Give each entity AT MOST 4
  properties - a card introduces the most important few facts about one
  thing, never a full field catalog. A real, confirmed failure mode: a
  schema broken into field-group entities ("Canonical Identity", "Assertion",
  "Provenance") each carrying 4-6 properties (value/confidence/method/
  source/ingest_time...) rendered as a wall of bulleted text per box. If a
  thing genuinely has more facts worth showing than that, pick the 4 most
  essential ones for the card and drop the rest, split it into two or more
  smaller entities (e.g. "Assertion" and "Assertion provenance" as separate
  cards), or move the remainder into `core_message`/the surrounding course
  text instead of cramming every field onto one card. Each entity also has `actions` (short
  behaviour/capability labels, e.g. "start()" for a Java method, "commit()"
  for a Git repo - only for entities where that's meaningful), `icon`, and
  `color_role`. The renderer aims for a clean, textbook/technical-diagram
  look, NOT a playful picture-book one - leave `icon` blank unless a plain,
  unambiguous functional glyph genuinely aids recognition (e.g. a database
  cylinder for a data store); never force a decorative emoji onto an entity
  just to fill the field, and never use one for an abstract/mathematical
  entity that has no real-world object to depict. A genuine VARIETY of
  `color_role` across an entity list (one of: primary, secondary, accent,
  structure, current, magnetic_field, positive, negative, fluid, highlight,
  annotation, neutral) DOES matter for real - distinct roles are what let a
  reader tell entities apart at a glance, so still give genuinely different
  things genuinely different roles rather than defaulting every entity to
  "primary". Reuse the same role only for entities that truly share one
  meaning (e.g. every instance of the same class).
  Leave `entities` empty for a pure "process"/"cycle"/"state_machine"
  representation that doesn't need them.
- `steps`: for "process"/"sequence"/"pipeline"/"timeline"/"cycle" - ordered
  steps, each with an `id`, `label`, short `description`, `order` (0-based),
  `icon`, `color_role`. For "timeline" specifically, put the date/era at the
  start of `label` (e.g. "2015 - Docker 1.0 released", "Week 3 - First
  prototype"), not just a bare event name - the date IS the point of a
  timeline. For "cycle", `order` still matters (it's the order within ONE
  pass through the loop) - do not add a fake extra "repeat" step at the end,
  the renderer already shows the loop-back on its own.
- `concept_states` + `transitions`: for "state_machine" - named states
  (`id`, `label`, `description`, `entity_ids` it involves, `icon`,
  `color_role`) plus the transitions between them (`from_state`, `to_state`,
  `label`).
- `relationships`: for "relationship"/"hierarchy"/"decision_tree" -
  entities connected by one of: inside, contains, connected_to, attached_to,
  passes_through, surrounds, contacts, points_to, flows_into, rotates_around
  - OR, for "decision_tree" specifically, the actual branch condition as
  `type` (e.g. "yes", "no", "cache hit", "invalid input") since that IS the
  label the reader needs to see on that connector, not a generic structural
  word. Every connector's `type` renders as a VISIBLE label on the line
  between the two cards, so it must always name something a reader actually
  learns (what connects them, or why) - never a purely spatial description
  of where one sits relative to the other ("above", "below", "left of",
  "right of", "between"); those are meaningless once a reader can already
  see the two cards' positions on the page, and this renderer (unlike
  `schematic`) has no separate layout channel to hide them in. If two
  entities genuinely have no real relationship worth naming, that's a sign
  `relationship` is the wrong representation - see "comparison" above. For
  "relationship"/"hierarchy"/"decision_tree" this is REQUIRED (at least one)
  unless you set 2+ entities - a SQL JOIN needs a relationship between its
  two table entities (e.g. `type="connected_to"` labelled by the join type),
  a decision tree needs its branches labelled with the actual condition, not
  just disconnected boxes. `type` must be a short natural phrase - 1-3 words
  preferred, 4 words the hard maximum - never a mechanically concatenated
  cluster of field names/abbreviations/metadata (a real, confirmed failure
  mode: a relationship labelled "raised by · prov · conf" instead of one
  clear phrase). If this relationship genuinely carries provenance,
  confidence, a timestamp or another metadata fact, that belongs as its own
  entity property, never repeated inside `type` itself.
- `validation_criteria`: 3-7 short, checkable assertions specific to THIS
  concept (not generic boilerplate) that a reviewer could grade pass/fail
  against the spec. Derive these from what actually matters for
  understanding this particular concept.

Rules:
- Every entity/step/state must already be created/populated in the spec
  itself. This renders as one static picture with no interaction at all -
  the ONE state you describe is everything the reader will ever see, so it
  must already be a complete, understandable picture on its own.
- No paragraph-length text anywhere in the spec - labels, property values
  and actions are all short (a few words at most). This is a visual, not a
  passage of prose; longer explanation belongs in the surrounding course
  text, not inside this spec.
- Do not invent facts, numbers or components that were not implied by the
  brief.
- Never set anything resembling raw pixel coordinates, colors as hex codes,
  or a photographic/artistic image description - this spec is structure
  only; a deterministic renderer turns it into the actual visual.
"""


_DENSITY_GUIDANCE_SHORT_WORDS = 25
_DENSITY_GUIDANCE_LONG_WORDS = 90


def _density_guidance_line(brief_text: str) -> str:
    """Mirrors `app.services.diagram_service._density_guidance_line`
    exactly (see its own docstring for the full reasoning) for the
    concept_experience pipeline - a deterministic, PRE-generation density
    nudge computed from the brief's own word count, never a replacement
    for the existing post-hoc property-count/label-length caps in
    concept_qa.py."""
    word_count = len(brief_text.split())
    if word_count == 0:
        return ""
    if word_count <= _DENSITY_GUIDANCE_SHORT_WORDS:
        return (
            "\nThis brief is short and focused - a compact visual (a handful of entities/"
            "steps/states) that scans in a few seconds is almost always the right size here; "
            "don't pad it out with extra items or invented sub-detail the brief didn't ask "
            "for just to look more thorough.\n"
        )
    if word_count >= _DENSITY_GUIDANCE_LONG_WORDS:
        return (
            "\nThis brief covers real breadth - a richer visual may genuinely be warranted, "
            "but keep every individual label/property SHORT regardless (a few words, never a "
            "sentence) and favour grouping related ideas over listing every last one "
            "individually; scannability matters more than exhaustiveness.\n"
        )
    return ""


def _concept_user_prompt(
    *,
    purpose: str,
    prompt: str,
    caption: str,
    course_title: str,
    memory: str = "",
    qa_feedback: str = "",
    existing_spec: dict | None = None,
) -> str:
    # Prompt-fidelity fix (replace_image correction reliability) - mirrors
    # app.services.diagram_service._diagram_user_prompt's identical fix,
    # same reasoning: `purpose`/`caption` are leftovers from the ORIGINAL
    # generation (ConceptVisualService.generate_for_block never touches
    # them on a correction - only `prompt` gets overwritten with the user's
    # live instruction, see patcher.py's own `replace_image` handling),
    # while `prompt` is what the user is asking THIS call to change. On a
    # correction (`existing_spec` is only ever set then), reserve the
    # user's own `prompt` text FIRST and label it distinctly from the old
    # context, rather than joining all three into one undifferentiated
    # "VISUAL BRIEF" the model has to guess at - and so a long leftover
    # `purpose` can never silently truncate the live instruction away.
    if existing_spec and prompt.strip():
        reserved_prompt = prompt.strip()[:MAX_BRIEF_CHARS]
        remaining_budget = max(MAX_BRIEF_CHARS - len(reserved_prompt) - 1, 0)
        context_text = "\n".join(part for part in (purpose, caption) if part)[:remaining_budget]
        # Correction-intent classification (Phase 7) - see app.services.
        # correction_intent's own module docstring for the full reasoning;
        # shared verbatim with the diagram pipeline's identical wiring.
        intent = classify_correction_intent(prompt)
        intent_block = f"\nCORRECTION TYPE: {CORRECTION_INTENT_POLICY[intent]}\n" if intent else ""
        brief_block = (
            "YOUR CORRECTION REQUEST (the user's own instruction for THIS "
            f"regeneration - apply it precisely and visibly):\n{reserved_prompt}\n"
            f"{intent_block}"
            + (f"\nORIGINAL BRIEF (context from the first generation):\n{context_text}\n" if context_text else "")
        )
    else:
        brief = "\n".join(part for part in (purpose, prompt, caption) if part)[:MAX_BRIEF_CHARS]
        brief_block = f"VISUAL BRIEF:\n{brief or '(not specified)'}\n"
    section = prompts.memory_section(memory)
    memory_block = f"\n{section}\n" if section else ""
    feedback_block = f"\n{qa_feedback}\n" if qa_feedback else ""
    # Set only on a correction (replace_image on a block that already has a
    # rendered spec - see ConceptVisualService.generate_for_block) - see
    # CONCEPT_SYSTEM's own "CURRENT VISUAL" instructions for what this
    # means. The full spec, not a summary - concept_experience's fields
    # (entities/steps/concept_states/properties/metaphor/core_message) are
    # the thing being corrected, so trimming any of it here risks silently
    # dropping exactly what the brief didn't ask to change.
    current_block = (
        f"\nCURRENT VISUAL (this is a correction - see the system prompt's "
        f"own instructions on what to preserve):\n{json.dumps(existing_spec, ensure_ascii=False)[:MAX_BRIEF_CHARS * 2]}\n"
        if existing_spec
        else ""
    )
    density_block = _density_guidance_line(" ".join(part for part in (purpose, prompt, caption) if part))
    return f"""\
COURSE: {course_title}

{brief_block}{memory_block}{feedback_block}{current_block}{density_block}
Produce the concept_experience diagram specification for this visual.
"""


class VisualPlanner:
    def __init__(
        self,
        ai: AIClient | None = None,
        settings: Settings | None = None,
        memory: MemoryService | None = None,
    ) -> None:
        self.ai = ai or get_ai_client()
        self.settings = settings or get_settings()
        self.memory = memory or get_memory_service()

    async def plan(
        self,
        *,
        purpose: str,
        prompt: str,
        caption: str,
        course_title: str,
        block_id: str = "",
        qa_feedback: str = "",
        existing_spec: dict | None = None,
    ) -> DiagramSpec:
        memory_context = await self.memory.build_context(
            stage="visual", course_title=course_title, chapter_title=purpose or prompt,
        )
        spec = await self.ai.structured(
            schema=DiagramSpec,
            system=CONCEPT_SYSTEM,
            user=_concept_user_prompt(
                purpose=purpose, prompt=prompt, caption=caption, course_title=course_title,
                memory=memory_context.render(), qa_feedback=qa_feedback, existing_spec=existing_spec,
            ),
            model=self.settings.concept_visual_model,
            purpose=f"concept_visual:{block_id}",
            phase="image",
        )
        spec.kind = "concept_experience"
        return spec
