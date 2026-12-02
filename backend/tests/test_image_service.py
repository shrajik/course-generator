"""ImageService.build_prompt - the raster illustration prompt. Two fixed,
universal styles (neither depends on the per-template `image_guidance` any
more - see DEFAULT_ILLUSTRATION_GUIDANCE's own docstring for why):
`illustration_style: "textbook"` (a companion picture placed alongside a
diagram/concept_experience visual - see WRITER_SYSTEM/EDITOR_SYSTEM in
app.agents.prompts) uses TEXTBOOK_ILLUSTRATION_GUIDANCE, and every other
illustration uses DEFAULT_ILLUSTRATION_GUIDANCE - a strict, subject-agnostic
"zero text anywhere" rule, the architecturally cleaner fix for AI-garbled
baked-in text than catching it after generation. Also covers the
post-generation text-accuracy check (ImageService._verify_generated_text /
_generate_with_text_check) - a real reported bug: AI-generated illustrations
sometimes misspell or garble baked-in text ("Inducd crrrent" instead of
"Induced current")."""

from __future__ import annotations

from app.core.config import get_settings
from app.core.errors import AIServiceError
from app.course.templates.registry import load_template
from app.schemas.blocks import BlockType
from app.schemas.diagram import DiagramEdge, DiagramNode, DiagramSpec
from app.schemas.document import Block
from app.services import image_service
from app.services import image_text_ocr as ocr_module
from app.services.image_service import (
    DEFAULT_ILLUSTRATION_GUIDANCE,
    MAI_IMAGE_MAX_PROMPT_TOKENS,
    MAX_PROMPT_CHARS,
    PLAYFUL_INFOGRAPHIC_GUIDANCE,
    PROMPT_CHAR_BUDGET,
    SECTION_INTRO_ILLUSTRATION_GUIDANCE,
    TEXTBOOK_ILLUSTRATION_GUIDANCE,
    ImageRelevanceCheck,
    ImageTextCheck,
    ImageService,
    PromptAssemblyResult,
    _assemble_prompt_with_priority,
    _CONSERVATIVE_CHARS_PER_TOKEN,
    _PromptSegment,
    _shorten_to_budget,
    _validate_prompt_assembly,
    chapter_section_context,
    sanitize_expected_labels,
)
from app.services.wikimedia_image_qa import WikimediaCandidateCheck
from app.services.wikimedia_provider import WikimediaCandidate


def _image_block(**content) -> Block:
    return Block(type=BlockType.IMAGE, content={"prompt": "A prompt", **content})


async def _no_missing_labels(image: bytes, expected_labels: list[str]) -> list[str]:
    """A stub for `ImageService._verify_generated_text` that reports every
    expected label as found - for tests whose subject is something OTHER
    than text correctness (e.g. canvas sizing), where the default mock
    vision check's "nothing detected" response would otherwise trip the
    fail-closed publication gate and omit the image."""
    return []


def _real_image_bytes(image_format: str) -> bytes:
    """A genuine, tiny, PIL-decodable image encoded in `image_format`
    ("PNG"/"JPEG"/"WEBP") - unlike the `b"png-bytes"` placeholder the other
    tests in this file use (which deliberately ISN'T a real image, since
    those tests never inspect the saved extension), these are real enough
    for `ImageService._detect_extension`'s own `Image.open(...).format`
    check to genuinely identify."""
    from io import BytesIO

    from PIL import Image

    buffer = BytesIO()
    Image.new("RGB", (4, 4), color=(10, 20, 30)).save(buffer, format=image_format)
    return buffer.getvalue()


def test_default_illustration_uses_the_strict_no_text_guidance():
    template = load_template("technical")
    block = _image_block()
    prompt = ImageService.build_prompt(block, template, "Course Title")
    assert DEFAULT_ILLUSTRATION_GUIDANCE in prompt
    assert TEXTBOOK_ILLUSTRATION_GUIDANCE not in prompt


def test_default_illustration_keeps_the_full_guidance_for_a_realistic_prompt():
    """A real writer-authored `image_prompt` is never as short as the bare
    "A prompt" fixture every other test in this file uses - MAX_PROMPT_CHARS
    must leave enough room for a genuinely long, concrete one (a real
    confirmed case: a ~450-character prompt describing a multi-part
    photosynthesis scene) to coexist with the complete
    DEFAULT_ILLUSTRATION_GUIDANCE, not just a trivial one-liner. A truncated
    guidance could silently drop its own FINAL CHECK section or the
    RELATIONSHIP DIRECTION rule for exactly the prompts that need them most."""
    template = load_template("technical")
    realistic_prompt = (
        "A cross-section of a green leaf showing one large chloroplast with visible "
        "internal membrane layers, sunlight rays entering from above directly into "
        "the chloroplast, a water-droplet shaped cluster and a small gas-bubble "
        "cluster flowing into the chloroplast from opposite sides, and a glucose "
        "ring-molecule shape with a paired two-circle oxygen molecule flowing out "
        "the top. Polished scientific textbook illustration style, bright natural "
        "colors, no text"
    )
    block = _image_block(prompt=realistic_prompt)
    prompt = ImageService.build_prompt(block, template, "Advanced Biology")
    # Audience/style propagation fix: this specific template DOES have its
    # own `image_guidance` text, now intentionally appended (see
    # `template_guidance_line`) - pushing this exact realistic-prompt case
    # past the old, stale `MAX_PROMPT_CHARS` (4500, a different, unrelated
    # QA-brief-truncation budget - see its own module-level comment) for the
    # first time. The real invariant this test checks - full guidance AND
    # the full realistic prompt both survive, untruncated - is the next two
    # assertions; this one now checks against `build_prompt`'s own real,
    # documented, verified budget instead.
    assert len(prompt) < PROMPT_CHAR_BUDGET
    assert DEFAULT_ILLUSTRATION_GUIDANCE in prompt
    assert realistic_prompt in prompt


def test_course_title_always_travels_with_a_do_not_render_instruction():
    """A quoted course/subject name risks being read as a title to render
    literally into the picture (confirmed real case: a "HUMAN BIOLOGY"
    banner baked across an illustration) - no longer dropped entirely (see
    chapter_section_context's own docstring for why it has to be present),
    but it must never appear without the explicit "never render any of this
    as visible text" instruction immediately preceding it."""
    template = load_template("technical")
    block = _image_block()
    prompt = ImageService.build_prompt(block, template, "Human Biology")
    assert "Human Biology" in prompt
    assert "never render any of this as visible text" in prompt
    # The instruction must come BEFORE the subject name, not after.
    assert prompt.index("never render any of this as visible text") < prompt.index("Human Biology")


def test_textbook_illustration_style_uses_fixed_textbook_guidance():
    template = load_template("technical")
    block = _image_block(illustration_style="textbook")
    prompt = ImageService.build_prompt(block, template, "Course Title")
    assert TEXTBOOK_ILLUSTRATION_GUIDANCE in prompt
    assert DEFAULT_ILLUSTRATION_GUIDANCE not in prompt


def test_illustration_style_is_case_and_whitespace_insensitive():
    template = load_template("technical")
    block = _image_block(illustration_style="  Textbook  ")
    prompt = ImageService.build_prompt(block, template, "Course Title")
    assert TEXTBOOK_ILLUSTRATION_GUIDANCE in prompt


def test_diagram_kind_ignored_for_illustration_style():
    """A "diagram" block never reaches build_prompt in real use (see
    ImageService.generate_for_block), but the function itself must not
    special-case anything else about the block - only illustration_style."""
    template = load_template("technical")
    block = _image_block(kind="diagram", illustration_style="textbook")
    prompt = ImageService.build_prompt(block, template, "Course Title")
    assert TEXTBOOK_ILLUSTRATION_GUIDANCE in prompt


def test_textbook_illustration_tells_the_model_to_render_expected_labels():
    """A real, confirmed gap: `expected_labels` was previously used ONLY to
    verify the finished image after the fact, never to actually ask the
    model to draw them - a real case shipped an unlabelled magnetic-flux
    apparatus illustration despite the writer having named the labels it
    needed. The generation prompt itself must now explicitly request them."""
    template = load_template("technical")
    block = _image_block(
        illustration_style="textbook",
        expected_labels=["B", "n̂", "+", "-"],
    )
    prompt = ImageService.build_prompt(block, template, "Course Title")
    assert "B" in prompt
    assert "must include these exact labels" in prompt


def test_expected_labels_are_not_injected_for_the_strict_no_text_styles():
    """section_intro and the default style both carry their own STRICT
    NO-TEXT RULE - injecting a "must include these labels" line there would
    directly contradict it if `expected_labels` were ever populated by
    mistake. Scoped to style == "textbook" only, matching the only style
    this field is actually wired up for (ImageService._generate_illustration's
    `is_textbook and expected_labels` branch)."""
    template = load_template("technical")
    for style in ("section_intro", ""):
        block = _image_block(illustration_style=style, expected_labels=["B", "n"])
        prompt = ImageService.build_prompt(block, template, "Course Title")
        assert "must include these exact labels" not in prompt


def test_textbook_illustration_with_no_expected_labels_has_no_labels_line():
    template = load_template("technical")
    block = _image_block(illustration_style="textbook")
    prompt = ImageService.build_prompt(block, template, "Course Title")
    assert "must include these exact labels" not in prompt


def test_playful_infographic_illustration_style_uses_its_own_guidance():
    """New style for a young/early-learner audience, picked by the writer
    itself (see WRITER_SYSTEM) from the already-propagated audience context -
    never a hardcoded "if audience == 'kids'" branch in this file."""
    template = load_template("technical")
    block = _image_block(illustration_style="playful_infographic")
    prompt = ImageService.build_prompt(block, template, "Course Title")
    assert PLAYFUL_INFOGRAPHIC_GUIDANCE in prompt
    assert TEXTBOOK_ILLUSTRATION_GUIDANCE not in prompt
    assert DEFAULT_ILLUSTRATION_GUIDANCE not in prompt


def test_playful_infographic_guidance_names_its_key_visual_characteristics():
    """The guidance constant itself must actually describe the reference
    look the user asked for, and must not be a license to distort the real
    concept just because the audience is young."""
    for phrase in (
        "mascot",
        "LABELLED, COLOR-CODED BOXES",
        "curved arrows",
        "pastel",
        "SUMMARY STRIP",
        "ACCURACY, NOT A LICENSE TO SIMPLIFY WRONG",
    ):
        assert phrase in PLAYFUL_INFOGRAPHIC_GUIDANCE


def test_playful_infographic_tells_the_model_to_render_expected_labels():
    """Same labelled-style contract as `textbook` - a convincing young-
    learner infographic is built FROM its labels, not despite them."""
    template = load_template("technical")
    block = _image_block(
        illustration_style="playful_infographic",
        expected_labels=["Snacks", "Drinks", "Budget"],
    )
    prompt = ImageService.build_prompt(block, template, "Course Title")
    assert "Snacks" in prompt
    assert "must include these exact labels" in prompt


def test_existing_styles_are_unaffected_by_the_new_playful_infographic_style():
    """Regression guard: adding a new style must not leak into any existing
    style's own prompt."""
    template = load_template("technical")
    for style in ("textbook", "section_intro", ""):
        block = _image_block(illustration_style=style, expected_labels=["B", "n"])
        prompt = ImageService.build_prompt(block, template, "Course Title")
        assert PLAYFUL_INFOGRAPHIC_GUIDANCE not in prompt


async def test_playful_infographic_gets_its_own_style_compliant_question(monkeypatch):
    """`_verify_image_relevance`'s style_compliant question must describe
    THIS style's own required look, not textbook's flat-vector/no-
    photorealism criteria - a real, confirmed risk: reusing the textbook
    wording verbatim would false-flag a correct playful infographic for
    having a mascot/bold shapes the textbook criteria never expected."""
    svc = ImageService()
    captured = {}

    async def fake_structured(*, system, **kwargs):
        captured["system"] = system
        return ImageRelevanceCheck()

    monkeypatch.setattr(svc.ai, "structured", fake_structured)
    await svc._verify_image_relevance(
        b"png-bytes", brief="x", course_title="y", textbook_style=True, style="playful_infographic",
    )
    assert "mascot" in captured["system"]
    assert "flat 2D vector textbook illustration" not in captured["system"]

    await svc._verify_image_relevance(
        b"png-bytes", brief="x", course_title="y", textbook_style=True, style="textbook",
    )
    assert "flat 2D vector textbook illustration" in captured["system"]
    assert "mascot" not in captured["system"]


async def test_schematic_reroute_textbook_style_is_overridden_for_a_kids_audience(monkeypatch):
    """Second override site, real-confirmed gap: `normalize_draft_blocks`'s
    writer-time override (app.course.blocks.normalizer) only sees a block
    before `DiagramService.generate_for_block`'s own retired-`schematic`
    reroute sets `illustration_style: "textbook"` directly - a real course
    ("How a Lever Works") shipped `textbook` under a kids audience because
    of exactly this gap. `generate_for_block` must apply the same
    conservative classifier again right after the diagram attempt returns,
    using `course_audience` and/or the template's own stated audience."""
    svc = ImageService()
    block = _image_block(kind="diagram", diagram_kind="schematic")

    async def fake_diagram_generate(**kwargs):
        # Simulate the real reroute: sets illustration_style directly on the
        # block and reports failure, exactly like DiagramService does.
        kwargs["block"].content = {**kwargs["block"].content, "kind": "illustration", "illustration_style": "textbook"}
        return False

    async def fake_generate_illustration(**kwargs):
        return True

    monkeypatch.setattr(svc.diagrams, "generate_for_block", fake_diagram_generate)
    monkeypatch.setattr(svc, "_generate_illustration", fake_generate_illustration)

    template = load_template("technical")
    ok = await svc.generate_for_block(
        course_id="c1", block=block, template=template, course_title="t",
        course_audience="Children aged 6 to 9 (early primary school)",
    )
    assert ok is True
    assert block.content["illustration_style"] == "playful_infographic"


async def test_schematic_reroute_textbook_style_unaffected_for_non_kids_audience(monkeypatch):
    svc = ImageService()
    block = _image_block(kind="diagram", diagram_kind="schematic")

    async def fake_diagram_generate(**kwargs):
        kwargs["block"].content = {**kwargs["block"].content, "kind": "illustration", "illustration_style": "textbook"}
        return False

    async def fake_generate_illustration(**kwargs):
        return True

    monkeypatch.setattr(svc.diagrams, "generate_for_block", fake_diagram_generate)
    monkeypatch.setattr(svc, "_generate_illustration", fake_generate_illustration)

    template = load_template("technical")
    await svc.generate_for_block(
        course_id="c1", block=block, template=template, course_title="t",
        course_audience="Senior engineers and researchers",
    )
    assert block.content["illustration_style"] == "textbook"


# ---------------------------------------------------------------------------
# sanitize_expected_labels - a raster image model cannot reliably bake in a
# multi-symbol equation ("τ = μ·γ̇", "Kn = λ / L_c") as legible text, nor more
# than a handful of labels at once. A real, confirmed case: a fluid-
# mechanics course's textbook illustrations, each asked for 9-15
# `expected_labels` including several full equations, failed the text check
# on nearly every attempt and shipped as generic, off-topic placeholder
# images for most of a chapter - this is the permanent fix, applied once at
# every point `expected_labels` is read so the prompt and the verification
# step always agree on the same (shortened, renderable) list.
# ---------------------------------------------------------------------------


def test_sanitize_expected_labels_drops_multi_symbol_equations():
    labels = [
        "ρ (density)", "τ (shear stress)", "τ = μ·γ̇ (Newtonian)",
        "ν = μ/ρ", "Kn = λ / L_c", "σ (surface tension)",
    ]
    assert sanitize_expected_labels(labels) == ["ρ (density)", "τ (shear stress)", "σ (surface tension)"]


def test_sanitize_expected_labels_keeps_a_simple_symbol_equals_definition():
    """The writer prompt's own template example ("ε = induced emf") - one
    '=' pairing a symbol with a plain-word meaning is exactly what a raster
    model CAN render, unlike a relationship between several symbols."""
    assert sanitize_expected_labels(["ε = induced emf"]) == ["ε = induced emf"]


def test_sanitize_expected_labels_drops_combining_marks_and_superscripts():
    """A real, confirmed case: plain Greek letters (ρ, μ, σ, τ) rendered
    perfectly in a real generation, but "γ̇" (gamma with a COMBINING DOT
    ABOVE - standard shear-rate notation) kept failing text verification
    in every attempt even as the only non-trivial symbol in an otherwise
    maximally simple label set - a floating combining mark, or a tiny
    raised/lowered superscript/subscript digit, is not something a raster
    model can reliably reproduce as legible text, however short the label
    around it otherwise is."""
    labels = [
        "ρ (density)", "γ̇ (shear rate)", "τ–γ̇ curve",
        "Significant drop between 10² and 10⁴ s⁻¹", "μ (dynamic viscosity)",
    ]
    assert sanitize_expected_labels(labels) == ["ρ (density)", "μ (dynamic viscosity)"]


def test_sanitize_expected_labels_drops_a_clause_after_a_colon():
    """A real, confirmed case: these two entries have at most one operator-
    set character each (slipping past the equation check) but read as a
    caption or a verdict, not a short "term: definition" label - every
    extra word after the colon compounds the chance a raster model garbles
    or drops one, and both garbled on nearly every attempt in a real
    course. A short genuine definition ("ε: induced emf") still survives."""
    labels = [
        "Compressible: variable-density model warranted",
        "Rheogram: Apparent viscosity μ_app vs shear rate γ̇",
        "ε: induced emf",
    ]
    assert sanitize_expected_labels(labels) == ["ε: induced emf"]


def test_sanitize_expected_labels_caps_the_count_at_twenty_four():
    """Raised from 6 (visual-generation-quality fix): the count ceiling was
    never what prevented garbling (per-label quality rules above already
    catch that) - a content-rich apparatus can genuinely need more than a
    handful of labels. 24 is a generous ceiling, not a target."""
    labels = [f"Label {i}" for i in range(40)]
    out = sanitize_expected_labels(labels)
    assert out == labels[:24]


def test_sanitize_expected_labels_keeps_a_long_plain_english_phrase():
    """Length alone was never the actual problem in the confirmed failures
    (several equations were under 20 characters) - a genuinely long but
    operator-free descriptive phrase is still a label a raster model can
    attempt, and must not be dropped just for its length."""
    long_phrase = "Induced current creates opposing field (Lenz)"
    assert sanitize_expected_labels([long_phrase]) == [long_phrase]


def test_sanitize_expected_labels_is_applied_in_the_generation_prompt():
    template = load_template("technical")
    block = _image_block(
        illustration_style="textbook",
        expected_labels=["ρ (density)", "Kn = λ / L_c", "τ = μ·γ̇ (Newtonian)"],
    )
    prompt = ImageService.build_prompt(block, template, "Course Title")
    assert "ρ (density)" in prompt
    assert "Kn = λ / L_c" not in prompt
    assert "τ = μ·γ̇" not in prompt


# ---------------------------------------------------------------------------
# post-generation text accuracy check
# ---------------------------------------------------------------------------


async def test_verify_generated_text_skips_the_check_when_no_labels_expected():
    """No expected_labels means no text was promised - nothing to verify,
    and no AI call spent checking for it."""
    svc = ImageService()
    missing = await svc._verify_generated_text(b"png-bytes", [])
    assert missing == []


async def test_verify_generated_text_reports_a_simulated_garbled_read(monkeypatch):
    """Patch the AI client to simulate a real garbled read (the offline mock
    itself always returns an empty transcription - see mock_ai._image_text_check)
    and confirm the mismatch is correctly reported."""
    svc = ImageService()

    async def fake_structured(*, schema, **kwargs):
        assert schema is ImageTextCheck
        return ImageTextCheck(detected_text=["Inducd crrrent", "Lenz's law"])

    monkeypatch.setattr(svc.ai, "structured", fake_structured)
    missing = await svc._verify_generated_text(b"png-bytes", ["Induced current", "Lenz's law"])
    assert missing == ["Induced current"]  # found verbatim; the garbled one is reported


async def test_verify_generated_text_never_shows_the_model_what_the_labels_should_say(monkeypatch):
    """A real, confirmed failure: a rendered "Chlo-rlorphyit" was reported
    back as the clean "Chloroplast" because the verification prompt told the
    model what the text was supposed to say right before asking it to read
    the text - a textbook confirmation-bias / priming setup. Neither the
    expected labels themselves, nor any indication of what "correct" looks
    like, may appear anywhere in the prompt sent to the transcribing call."""
    svc = ImageService()
    captured: dict[str, str] = {}

    async def fake_structured(*, schema, system, user, **kwargs):
        captured["system"] = system
        captured["user"] = user
        return ImageTextCheck(detected_text=[])

    monkeypatch.setattr(svc.ai, "structured", fake_structured)
    await svc._verify_generated_text(b"png-bytes", ["Chloroplast", "Sunlight", "Glucose (C6H12O6)"])

    combined = captured["system"] + captured["user"]
    assert "Chloroplast" not in combined
    assert "Sunlight" not in combined
    assert "Glucose" not in combined


async def test_verify_generated_text_never_raises_on_a_vision_call_failure(monkeypatch):
    """Production risk follow-up: a vision-call exception must never be
    silently treated the same as a genuine pass (`[]`) - it is reported as
    `None` (inconclusive), a distinct, never-accidentally-falsy-into-"clean"
    outcome every caller must check for explicitly."""
    svc = ImageService()

    async def fake_structured(*, schema, **kwargs):
        raise RuntimeError("vision call failed")

    monkeypatch.setattr(svc.ai, "structured", fake_structured)
    missing = await svc._verify_generated_text(b"png-bytes", ["Some label"])
    assert missing is None  # inconclusive - never confirmed correct, never confirmed wrong


async def test_generate_with_text_check_returns_the_first_attempt_when_it_already_passes():
    svc = ImageService()
    calls = {"n": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        calls["n"] += 1
        return b"first-attempt-bytes"

    async def fake_verify(image, expected_labels):
        return []

    svc.ai.image = fake_image  # type: ignore[method-assign]
    svc._verify_generated_text = fake_verify  # type: ignore[method-assign]

    data, verified, missing_labels = await svc._generate_with_text_check("a prompt", ["Label A"], block_id="b1")
    assert data == b"first-attempt-bytes"
    assert verified is True
    assert missing_labels == []
    assert calls["n"] == 1


async def test_generate_with_text_check_retries_once_then_accepts_a_corrected_attempt():
    svc = ImageService()
    prompts_used: list[str] = []
    verify_calls = {"n": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        prompts_used.append(prompt)
        return f"attempt-{len(prompts_used)}".encode()

    async def fake_verify(image, expected_labels):
        verify_calls["n"] += 1
        # first attempt fails, the retry (second call) passes
        return ["Label A"] if verify_calls["n"] == 1 else []

    svc.ai.image = fake_image  # type: ignore[method-assign]
    svc._verify_generated_text = fake_verify  # type: ignore[method-assign]

    data, verified, missing_labels = await svc._generate_with_text_check("a prompt", ["Label A"], block_id="b1")
    assert data == b"attempt-2"
    assert verified is True
    assert missing_labels == []
    assert len(prompts_used) == 2
    assert "Label A" in prompts_used[1]  # the retry's prompt names the exact mistake


async def test_generate_with_text_check_falls_back_to_a_verified_text_free_image():
    """If two real (labelled) attempts both come back wrong, the third asks
    for no text at all - but that attempt is VERIFIED too, not trusted on
    faith (a real, confirmed case: a "text-free" request still rendered a
    garbled "Oxgeen"). Here the text-free attempt comes back clean, so it's
    accepted as verified without needing the fourth, most-emphatic attempt."""
    svc = ImageService()
    prompts_used: list[str] = []
    verify_calls = {"n": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        prompts_used.append(prompt)
        return f"attempt-{len(prompts_used)}".encode()

    async def fake_verify(image, expected_labels):
        verify_calls["n"] += 1
        # first two labelled attempts fail, the text-free (3rd) attempt is clean
        return ["Label A"] if verify_calls["n"] <= 2 else []

    svc.ai.image = fake_image  # type: ignore[method-assign]
    svc._verify_generated_text = fake_verify  # type: ignore[method-assign]

    data, verified, missing_labels = await svc._generate_with_text_check("a prompt", ["Label A"], block_id="b1")
    assert data == b"attempt-3"
    assert verified is True
    assert missing_labels == []
    assert len(prompts_used) == 3
    assert "do not render any text" in prompts_used[2].lower()
    # 4, not 3: the text-free attempt's first "clean" verdict (call 3) is
    # itself double-checked with one independent second opinion (call 4)
    # before being trusted - see _confirm_labels_correct's own docstring.
    assert verify_calls["n"] == 4


async def test_verify_image_has_no_text_reports_whatever_text_was_detected(monkeypatch):
    svc = ImageService()

    async def fake_structured(*, schema, **kwargs):
        assert schema is ImageTextCheck
        return ImageTextCheck(detected_text=["coan oicts", "medership"])

    monkeypatch.setattr(svc.ai, "structured", fake_structured)
    found = await svc._verify_image_has_no_text(b"png-bytes")
    assert found == ["coan oicts", "medership"]


async def test_verify_image_has_no_text_returns_empty_when_genuinely_clean(monkeypatch):
    svc = ImageService()

    async def fake_structured(*, schema, **kwargs):
        return ImageTextCheck(detected_text=[])

    monkeypatch.setattr(svc.ai, "structured", fake_structured)
    found = await svc._verify_image_has_no_text(b"png-bytes")
    assert found == []


async def test_verify_image_has_no_text_never_raises_on_a_vision_call_failure(monkeypatch):
    """Production risk follow-up: a vision-call exception is never treated
    as "it has text" (that was never the risk here), but it must ALSO never
    be treated as "confirmed genuinely text-free" - `None` is a third,
    explicitly distinct, inconclusive outcome."""
    svc = ImageService()

    async def fake_structured(*, schema, **kwargs):
        raise RuntimeError("vision call failed")

    monkeypatch.setattr(svc.ai, "structured", fake_structured)
    found = await svc._verify_image_has_no_text(b"png-bytes")
    assert found is None  # inconclusive - never confirmed clean, never confirmed "has text"


async def test_no_text_prompt_distinguishes_symbols_from_actual_writing_without_loosening_the_standard():
    """Root-cause fix for a real, confirmed gap (production-oriented QA
    audit): the system prompt used to ask for "anything resembling
    writing" with no carve-out for a drawn geometric shape, icon glyph, or
    an intentional mathematical/scientific symbol used AS the icon's own
    subject - this course generator explicitly supports scientific/
    mathematical illustration topics, so a vision model with no guidance
    either way could plausibly flag a legitimate single symbol as "text"
    and reject a genuinely correct icon. This locks in BOTH halves: the
    new carve-out exists, and the zero-tolerance standard for real text
    (even one garbled word) is never loosened alongside it - this is a
    static string check on the actual prompt text sent to the model, not
    a live judgment of model behaviour (that needs real API access, which
    this environment does not have - see the completion report)."""
    svc = ImageService()
    captured = {}

    async def fake_structured(*, system, **kwargs):
        captured["system"] = system
        return ImageTextCheck(detected_text=[])

    svc.ai.structured = fake_structured  # type: ignore[method-assign]
    await svc._verify_image_has_no_text(b"png-bytes")

    prompt = captured["system"]
    assert "mathematical" in prompt or "scientific" in prompt
    assert "geometric shape" in prompt or "icon-style glyph" in prompt
    # The exemption is narrow - any ACTUAL caption/label/multi-character
    # text must still count in full, never silently excused alongside it.
    assert "caption" in prompt and "label" in prompt
    assert "ANY readable" in prompt  # the original zero-tolerance ask survives verbatim


async def test_verify_image_relevance_never_raises_on_a_vision_call_failure(monkeypatch):
    """The third (of three) vision-based QA calls in this class - alongside
    _verify_generated_text/_verify_image_has_no_text, both already proven
    above. Updated (production risk follow-up): `on_topic`/
    `genuinely_educational` still default to True on a vision-call
    exception (a false "confirmed off-topic" claim the image never earned
    would be just as wrong as a false pass) - but `errored=True` now
    explicitly, separately marks this as inconclusive, never a genuine
    pass, so the caller's fail-closed publication gate still catches it."""
    svc = ImageService()

    async def fake_structured(*, schema, **kwargs):
        raise RuntimeError("vision call failed")

    monkeypatch.setattr(svc.ai, "structured", fake_structured)
    result = await svc._verify_image_relevance(b"png-bytes", brief="Explain photosynthesis", course_title="Biology")
    assert result.on_topic is True
    assert result.genuinely_educational is True
    assert result.errored is True


async def test_generate_text_free_illustration_returns_the_first_attempt_when_already_clean():
    svc = ImageService()
    calls = {"n": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        calls["n"] += 1
        return b"first-attempt-bytes"

    async def fake_verify(image):
        return []

    svc.ai.image = fake_image  # type: ignore[method-assign]
    svc._verify_image_has_no_text = fake_verify  # type: ignore[method-assign]

    data, verified = await svc._generate_text_free_illustration("a prompt", block_id="b1")
    assert data == b"first-attempt-bytes"
    assert verified is True
    assert calls["n"] == 1


async def test_generate_text_free_illustration_retries_once_if_text_survives(monkeypatch):
    """The exact real bug this hardens: a flowchart-shaped prompt's
    "text-free" fallback still rendered garbled labels ("coan oicts",
    "medership" - a real, confirmed case) because the old code never
    checked. The first text-free attempt is verified; if text survived
    anyway, one more, more emphatic attempt is made and verified too."""
    svc = ImageService()
    prompts_used: list[str] = []
    verify_calls = {"n": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        prompts_used.append(prompt)
        return f"attempt-{len(prompts_used)}".encode()

    async def fake_verify(image):
        verify_calls["n"] += 1
        # first attempt still has text, the emphatic retry comes back clean
        return ["coan oicts"] if verify_calls["n"] == 1 else []

    svc.ai.image = fake_image  # type: ignore[method-assign]
    svc._verify_image_has_no_text = fake_verify  # type: ignore[method-assign]

    data, verified = await svc._generate_text_free_illustration("a prompt", block_id="b1")
    assert data == b"attempt-2"
    assert verified is True
    assert len(prompts_used) == 2
    assert "zero text" in prompts_used[1].lower()  # the retry is the more emphatic prompt
    # 3, not 2: the retry's first "clean" verdict (call 2) is itself
    # double-checked with one independent second opinion (call 3) before
    # being trusted - see _confirm_text_free's own docstring.
    assert verify_calls["n"] == 3


async def test_generate_text_free_illustration_makes_a_third_attempt_if_both_earlier_ones_still_have_text(
    monkeypatch,
):
    """Root-cause fix for a real, confirmed client complaint: a plain
    decorative icon with no text requirement at all was still getting
    withheld because FLUX.2-flex hallucinated unwanted text on BOTH of the
    previous two bounded attempts. FLUX.2-flex generation is cheap (see
    app.core.pricing) compared to the labelled gpt-image path, so a third,
    further-simplified attempt is worth making before giving up - this
    locks in that the retry actually happens and actually succeeds when
    the third attempt comes back clean."""
    svc = ImageService()
    prompts_used: list[str] = []
    verify_calls = {"n": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        prompts_used.append(prompt)
        return f"attempt-{len(prompts_used)}".encode()

    async def fake_verify(image):
        verify_calls["n"] += 1
        # first two attempts still have text, the third (simplified) attempt is clean
        return ["coan oicts"] if verify_calls["n"] <= 2 else []

    svc.ai.image = fake_image  # type: ignore[method-assign]
    svc._verify_image_has_no_text = fake_verify  # type: ignore[method-assign]

    data, verified = await svc._generate_text_free_illustration("a prompt", block_id="b1")
    assert data == b"attempt-3"
    assert verified is True
    assert len(prompts_used) == 3
    assert "zero text" in prompts_used[1].lower()
    assert "zero text" in prompts_used[2].lower()
    assert "simplify" in prompts_used[2].lower()  # the third attempt is the simplified one


async def test_generate_text_free_illustration_honestly_reports_unverified_if_still_has_text():
    """Bounded at 3 attempts, never unlimited - whatever the final attempt
    produces ships, but with an HONEST verified=False if text is still
    there, never silently accepted as correct just because attempts ran
    out (the same contract _generate_with_text_check already keeps)."""
    svc = ImageService()
    prompts_used: list[str] = []

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        prompts_used.append(prompt)
        return f"attempt-{len(prompts_used)}".encode()

    async def fake_verify(image):
        return ["coan oicts"]  # every attempt, including both retries, still has text

    svc.ai.image = fake_image  # type: ignore[method-assign]
    svc._verify_image_has_no_text = fake_verify  # type: ignore[method-assign]

    data, verified = await svc._generate_text_free_illustration("a prompt", block_id="b1")
    assert data == b"attempt-3"
    assert verified is False  # honestly reported as unverified, not claimed correct
    assert len(prompts_used) == 3  # bounded - never a fourth attempt


async def test_a_false_clean_verdict_on_the_first_check_is_caught_by_the_second_opinion():
    """Root-cause fix (production course audit, ThermoDynamics/
    doc_a2f5625a7fd9): a real, confirmed case shipped a diagram-fallback
    illustration with "Precise language & coniJt consistent sign
    conventions" and "undergraduate thermodynamics; mullivtrabile
    calculus" plainly baked in, yet persisted with `text_verified: true`.
    Re-running the exact same vision check against the exact same image
    bytes afterwards correctly detected all the garbled text on every
    fresh call - proving the check itself works, and that the original
    generation's single pass-or-fail call simply got a lucky "clean"
    reading once (LLM vision-judgment variance). This simulates exactly
    that: the first check call reports clean, the second (independent)
    opinion correctly reports the real garbled text - the double-check
    must side with the second, more thorough reading, not the first."""
    svc = ImageService()
    calls = {"n": 0}

    async def fake_verify(image):
        calls["n"] += 1
        # First call: a false "clean" reading. Second call: the garbled
        # text is actually detected - matching the real, confirmed case.
        return [] if calls["n"] == 1 else ["Precise language & coniJt consistent sign conventions"]

    svc._verify_image_has_no_text = fake_verify  # type: ignore[method-assign]
    found = await svc._confirm_text_free(b"the-garbled-image-bytes")
    assert found != []
    assert calls["n"] == 2


async def test_confirm_labels_correct_also_catches_a_false_clean_verdict():
    """The `_verify_generated_text` sibling of the test above - same
    false-negative risk, same double-check fix."""
    svc = ImageService()
    calls = {"n": 0}

    async def fake_verify(image, expected_labels):
        calls["n"] += 1
        return [] if calls["n"] == 1 else ["Label A"]

    svc._verify_generated_text = fake_verify  # type: ignore[method-assign]
    missing = await svc._confirm_labels_correct(b"the-garbled-image-bytes", ["Label A"])
    assert missing != []
    assert calls["n"] == 2


async def test_confirm_text_free_only_spends_one_extra_call_when_genuinely_clean():
    """The happy path (a genuinely clean image) costs exactly one extra
    verification call, not an unbounded chain - both opinions agree, so
    the double-check stops there."""
    svc = ImageService()
    calls = {"n": 0}

    async def fake_verify(image):
        calls["n"] += 1
        return []

    svc._verify_image_has_no_text = fake_verify  # type: ignore[method-assign]
    found = await svc._confirm_text_free(b"a-genuinely-clean-image")
    assert found == []
    assert calls["n"] == 2


async def test_confirm_text_free_skips_the_second_call_when_the_first_already_fails():
    """Asymmetric cost: a first result that already found text is accepted
    immediately - it has already failed, so there is nothing a second
    opinion would usefully change, and no extra call is spent."""
    svc = ImageService()
    calls = {"n": 0}

    async def fake_verify(image):
        calls["n"] += 1
        return ["some text"]

    svc._verify_image_has_no_text = fake_verify  # type: ignore[method-assign]
    found = await svc._confirm_text_free(b"an-image-with-text")
    assert found == ["some text"]
    assert calls["n"] == 1


async def test_generate_with_text_check_makes_one_final_emphatic_attempt_if_text_free_still_fails():
    """The exact real bug this hardens: a "text-free" attempt that still
    renders incorrect text (a confirmed real case - "Oxygen" survived as
    "Oxgeen" on what was meant to be a text-free image). One further,
    more emphatic text-free attempt is made - bounded at 4 total, never
    unlimited - and whatever it produces ships with an HONEST
    `verified=False` if it's still wrong, never silently accepted as
    correct just because attempts ran out."""
    svc = ImageService()
    prompts_used: list[str] = []

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        prompts_used.append(prompt)
        return f"attempt-{len(prompts_used)}".encode()

    async def fake_verify(image, expected_labels):
        return ["Label A"]  # every single attempt, including both text-free ones, still fails

    svc.ai.image = fake_image  # type: ignore[method-assign]
    svc._verify_generated_text = fake_verify  # type: ignore[method-assign]

    data, verified, missing_labels = await svc._generate_with_text_check("a prompt", ["Label A"], block_id="b1")
    assert data == b"attempt-4"
    assert verified is False  # honestly reported as unverified, not claimed correct
    assert missing_labels == ["Label A"]  # real ground truth for a later correction pass
    assert len(prompts_used) == 4  # bounded - never a fifth attempt
    assert "zero text" in prompts_used[3].lower()


# ---------------------------------------------------------------------------
# force_text_free - the raster fallback from a failed diagram/concept_experience
# must never risk baked-in, unverified text (the confirmed cause of real
# garbled diagrams like "Balid prompt", "eparates prompt text", "Fallute")
# ---------------------------------------------------------------------------


async def test_generate_illustration_forces_a_text_free_prompt_on_a_structured_fallback():
    svc = ImageService()
    prompts_used: list[str] = []

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        prompts_used.append(prompt)
        return b"png-bytes"

    svc.ai.image = fake_image  # type: ignore[method-assign]

    block = _image_block(
        kind="diagram", diagram_kind="flow_chart",
        purpose="Show the RAG request pipeline", prompt="User query, retrieve, LLM, answer",
    )
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_force_text_free", block=block, template=template,
        course_title="Test Course", force_text_free=True,
    )

    assert ok is True
    assert len(prompts_used) == 1
    assert "do not render any text" in prompts_used[0].lower()
    # The mock AI client's own structured() call reports no text detected,
    # so this clean first attempt is genuinely verified, not left at the
    # old None ("nothing was checked") - see _generate_text_free_illustration.
    assert block.content.get("text_verified") is True


async def test_default_style_illustration_is_now_verified_text_free_too():
    """A real, confirmed gap: the default (blank `illustration_style`)
    picture carries its own STRICT NO-TEXT RULE (see
    DEFAULT_ILLUSTRATION_GUIDANCE) but previously had ZERO verification,
    unlike the force-text-free diagram-fallback case - trusted on faith
    even though it's exactly as checkable. It must now route through the
    same verified text-free path."""
    svc = ImageService()
    prompts_used: list[str] = []

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        prompts_used.append(prompt)
        return b"png-bytes"

    svc.ai.image = fake_image  # type: ignore[method-assign]

    block = _image_block()  # illustration_style unset - the default style
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_default_verified", block=block, template=template, course_title="Test Course",
    )

    assert ok is True
    assert "do not render any text" in prompts_used[0].lower()
    assert block.content.get("text_verified") is True


async def test_section_intro_illustration_is_now_verified_text_free_too():
    """The exact real, confirmed case: small section-intro icons shipped
    with "sourrces", "Fraith magntised field", "toleente", "Teretore",
    "Mechanician" baked in, because this style previously had ZERO
    verification despite its own STRICT NO-TEXT RULE (see
    SECTION_INTRO_ILLUSTRATION_GUIDANCE). It must now route through the
    same verified text-free path as every other no-text style."""
    svc = ImageService()
    prompts_used: list[str] = []

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        prompts_used.append(prompt)
        return b"png-bytes"

    svc.ai.image = fake_image  # type: ignore[method-assign]

    block = _image_block(illustration_style="section_intro")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_section_intro_verified", block=block, template=template, course_title="Test Course",
    )

    assert ok is True
    assert "do not render any text" in prompts_used[0].lower()
    assert block.content.get("text_verified") is True


async def test_a_generic_pedagogical_section_opener_never_calls_the_image_model(monkeypatch):
    """Root-cause fix (production course audit, ThermoDynamics/
    doc_a2f5625a7fd9): every one of this course's 10 image-generation
    failures was a `section_intro` opener for one of these subject-agnostic
    sections - MAI-Image-2.6 baking garbled pseudo-text into a "strictly no
    text" icon prompt. These now resolve to a deterministic, theme-coloured
    SVG glyph and must never reach the image model (or Wikimedia) at all -
    proven by an AI/search client that raises if ever invoked."""

    async def exploding_image(*, prompt, size=None, phase="image", provider=None):
        raise AssertionError("the image model must never be called for a generic section opener")

    async def exploding_search(query, *, limit, settings, transport=None):
        raise AssertionError("Wikimedia must never be consulted for a generic section opener")

    monkeypatch.setattr(image_service.wikimedia_provider, "search_commons", exploding_search)
    template = load_template("technical")

    for section_title in (
        "Quiz", "Summary", "Common Mistakes", "Best Practices", "Learning Objectives",
        "Challenge", "Exercise: Interpolation and Dimensional Check",
    ):
        svc = ImageService()
        svc.ai.image = exploding_image  # type: ignore[method-assign]
        block = _image_block(illustration_style="section_intro")
        ok = await svc._generate_illustration(
            course_id="course_generic_icon", block=block, template=template, course_title="Test Course",
            section_title=section_title,
        )

        assert ok is True, section_title
        assert block.content["generated"] is True, section_title
        assert block.content["error"] is None, section_title
        assert block.content["path"].endswith(".svg"), section_title
        assert block.content["image_source"] == "static_icon", section_title
        assert block.content["width"] == 400 and block.content["height"] == 300, section_title
        assert block.content["visual_qa_findings"] == [], section_title


async def test_a_subject_specific_section_opener_still_uses_the_ai_path():
    """The generic-icon short-circuit is narrowly scoped - a section that
    isn't one of the fixed pedagogical names (a course's actual subject
    matter) must keep going through the ordinary AI illustration path
    exactly as before."""
    svc = ImageService()
    calls: list[str] = []

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        calls.append(prompt)
        return b"png-bytes"

    svc.ai.image = fake_image  # type: ignore[method-assign]
    block = _image_block(illustration_style="section_intro")
    template = load_template("technical")
    ok = await svc._generate_illustration(
        course_id="course_subject_specific", block=block, template=template, course_title="Test Course",
        section_title="Core Concepts",
    )
    assert ok is True
    assert calls  # the image model WAS called
    assert block.content.get("image_source") != "static_icon"


async def test_a_content_safety_rejection_retries_once_with_a_generic_safe_prompt_and_succeeds():
    """Real, confirmed bug: Azure's FLUX.2-flex rejected a real illustration
    request with `content_safety_violation` (RAI policy's DallEBlockList_Prompt
    filter) and the block shipped with no image at all for the rest of that
    course's lifetime (`generated: False`), because the old except-block
    treated every exception identically - no retry, no mitigation. This is
    the exact failure this fix addresses: ONE bounded retry with a generic,
    topic-only, explicitly policy-conscious prompt that drops the writer's
    own (most-likely-triggering) free text entirely."""
    svc = ImageService()
    prompts_used: list[str] = []
    calls = {"n": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        calls["n"] += 1
        prompts_used.append(prompt)
        if calls["n"] == 1:
            raise AIServiceError(
                'Azure FLUX.2-flex request failed with status 400: '
                '{"error":{"code":"content_safety_violation","message":'
                '"Content violated RAI policy blocking criteria (DallEBlockList_Prompt)."}}'
            )
        return b"png-bytes"

    svc.ai.image = fake_image  # type: ignore[method-assign]

    block = _image_block(purpose="A graphic depiction of a factory accident")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_safety_retry", block=block, template=template,
        course_title="Industrial Safety 101", chapter_title="Hazard Recognition",
    )

    assert ok is True
    assert calls["n"] == 2
    # The SAME rejected prompt is never resent - the second attempt is a
    # different, generic, safety-conscious one, grounded only in the topic.
    assert prompts_used[0] != prompts_used[1]
    assert "industrial safety 101" in prompts_used[1].lower()
    assert "nothing graphic, violent, political" in prompts_used[1].lower()
    assert block.content.get("generated") is True
    assert block.content.get("error") is None
    # The persisted prompt reflects what was ACTUALLY sent, not the rejected one.
    assert block.content.get("prompt") == prompts_used[1]


async def test_the_safety_fallback_prompt_is_block_specific_not_shared_per_chapter():
    """Visual-generation policy fix, real confirmed bug (Atomic Theory
    course, doc_81d0b1d44cae): `key_concept` is computed once per CHAPTER,
    so before this fix, several structurally-unrelated blocks in the same
    chapter that all hit the content-safety fallback received the exact
    same generic topic and ended up as the same generic image (three
    different decision workflows all rendered as one identical abstract
    picture). The fallback topic must come from the block's OWN purpose/
    caption first, so two different blocks in the same chapter - sharing
    the same chapter_title/key_concept - get two different, block-specific
    fallback images."""
    svc = ImageService()
    template = load_template("technical")
    prompts_by_block: dict[str, str] = {}

    async def run_once(block_id: str, purpose: str) -> None:
        captured: list[str] = []

        async def fake_image(*, prompt, size=None, phase="image", provider=None):
            captured.append(prompt)
            if len(captured) == 1:
                raise AIServiceError(
                    'Azure FLUX.2-flex request failed with status 400: '
                    '{"error":{"code":"content_safety_violation","message":"Content violated RAI policy."}}'
                )
            return b"png-bytes"

        svc.ai.image = fake_image  # type: ignore[method-assign]
        block = _image_block(purpose=purpose)
        await svc._generate_illustration(
            course_id=f"course_{block_id}", block=block, template=template, course_title="Atomic Theory",
            chapter_title="Chapter 2", key_concept="Atomic units eliminate clutter.",
        )
        prompts_by_block[block_id] = captured[1]

    await run_once("units_workflow", "Step-by-step workflow for choosing and applying atomic units.")
    await run_once("eigen_solver", "Decision tree selecting iterative versus direct eigen-solvers.")

    # Two different blocks, same chapter/key_concept - the fallback topic
    # must still differ, each reflecting its OWN block's purpose.
    assert prompts_by_block["units_workflow"] != prompts_by_block["eigen_solver"]
    assert "atomic units" in prompts_by_block["units_workflow"].lower()
    assert "eigen-solvers" in prompts_by_block["eigen_solver"].lower()


async def test_a_content_safety_rejection_that_fails_again_ships_as_failed_not_crashed():
    """The retry is bounded at exactly one attempt - if the generic
    safety-fallback prompt is ALSO rejected, this must still fail safely
    (mark the block ungenerated) rather than raising or looping."""
    svc = ImageService()
    calls = {"n": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        calls["n"] += 1
        raise AIServiceError(
            'Azure FLUX.2-flex request failed with status 400: '
            '{"error":{"code":"content_safety_violation","message":"Content violated RAI policy."}}'
        )

    svc.ai.image = fake_image  # type: ignore[method-assign]

    block = _image_block(purpose="Something that keeps getting rejected")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_safety_retry_fails", block=block, template=template, course_title="Test Course",
    )

    assert ok is False
    assert calls["n"] == 2  # the original attempt plus exactly one safety retry, never more
    assert block.content.get("generated") is False
    assert "content safety" in (block.content.get("error") or "").lower() or \
        "rai policy" in (block.content.get("error") or "").lower()


async def test_a_content_safety_rejection_on_a_labelled_textbook_illustration_preserves_and_verifies_its_labels():
    """Real, confirmed gap in the first version of this fix: the safety
    fallback always forced a text-free image, silently losing a textbook
    illustration's essential part-labels (e.g. "Nucleus", "Cell wall") the
    moment the ORIGINAL request happened to trip a content-safety filter -
    an illustration that still needed those labels shipped as a generic,
    unlabelled placeholder instead, with no way to tell the difference.
    The fallback must still ask for (and verify) the exact same labels."""
    svc = ImageService()
    prompts_used: list[str] = []
    calls = {"n": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        calls["n"] += 1
        prompts_used.append(prompt)
        if calls["n"] == 1:
            raise AIServiceError(
                'Azure FLUX.2-flex request failed with status 400: '
                '{"error":{"code":"content_safety_violation","message":"Content violated RAI policy."}}'
            )
        return b"png-bytes"

    svc.ai.image = fake_image  # type: ignore[method-assign]

    block = _image_block(
        illustration_style="textbook", purpose="A labelled depiction of a dangerous machine failure",
        expected_labels=["Pressure Valve", "Safety Interlock"],
    )
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_safety_retry_labelled", block=block, template=template,
        course_title="Industrial Safety 101",
    )

    # Confirmed-wrong required text from the safety-fallback retry is never
    # published AS a labelled image - the safety-fallback retry is not a
    # special exemption from text verification. Fallback-cascade root-cause
    # fix: this used to then draw a further, deliberately generic/label-free
    # picture and publish it; the image is now withheld instead (no
    # unrelated generic picture in its place).
    assert ok is False
    assert calls["n"] == 2  # original + labelled safety-fallback, never a further generic draw
    # The safety-fallback prompt (attempt 2) still carried the essential
    # labels, not just the generic safety-conscious depiction - proving they
    # were never silently dropped, even though that specific attempt is
    # still correctly rejected on its own merits.
    assert "Pressure Valve" in prompts_used[1] and "Safety Interlock" in prompts_used[1]
    # No image is being published at all, so there is nothing left to make
    # a text claim about - text_verified resets to None, not a stale False.
    assert block.content.get("text_verified") is None
    assert block.content.get("generated") is False
    assert block.content.get("path") is None
    assert block.content.get("omitted_after_qa_failure") is True
    assert block.content.get("error") is None  # a confirmed QA failure, not a technical/provider failure
    findings = block.content.get("visual_qa_findings")
    assert any(f["type"] == "image_withheld_after_qa_failure" for f in findings)


async def test_a_correct_formula_expression_is_verified_and_shipped_clean():
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    svc.ai.image = fake_image  # type: ignore[method-assign]

    block = _image_block(formula_expression="F = m * a")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_formula_correct", block=block, template=template, course_title="Physics",
    )

    assert ok is True
    assert block.content.get("formula_verified") is True
    assert block.content.get("visual_qa_findings") == []


async def test_a_confirmed_incorrect_formula_is_withheld_not_shipped():
    """Conditional-shipping policy fix (formula-correctness gap): a
    CONFIRMED (`verifiable=True`) formula mismatch is a genuine scientific
    error with a picture baked in that would actively teach the wrong
    equation - critical, withheld, structurally unable to be downgraded to
    `image_shipped_with_quality_flag`. The defect is still fully recorded
    via `visual_qa_findings`, never silently lost."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    svc.ai.image = fake_image  # type: ignore[method-assign]

    block = _image_block(formula_expression="F = m / a")  # wrong operator
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_formula_wrong", block=block, template=template, course_title="Physics",
    )

    assert ok is False
    assert block.content.get("path") is None
    assert block.content.get("omitted_after_qa_failure") is True
    assert block.content.get("formula_verified") is False
    findings = block.content.get("visual_qa_findings")
    types = {f["type"] for f in findings}
    assert "formula_mismatch" in types
    assert "image_withheld_after_qa_failure" in types
    formula_finding = next(f for f in findings if f["type"] == "formula_mismatch")
    assert formula_finding["resolution"] == "formula_verification_failed"
    assert formula_finding["deterministic"] is True
    assert not any(f["resolution"] == "image_shipped_with_quality_flag" for f in findings)


async def test_an_unverifiable_formula_still_ships_flagged_not_withheld():
    """The genuinely-uncertain case must NOT be force-withheld: a
    malformed/unparseable formula expression is `verifiable=False` (nothing
    to confirm it wrong against), so it keeps the pre-existing, unchanged
    `formula_verification_failed` treatment - flagged, never silently
    accepted, but not withheld either, consistent with this pipeline's
    "never guess either direction when genuinely unverifiable" pattern used
    everywhere else (OCR low-coverage, unsupported_claims, etc.)."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    svc.ai.image = fake_image  # type: ignore[method-assign]

    block = _image_block(formula_expression="F == m * a")  # malformed (double equals)
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_formula_malformed", block=block, template=template, course_title="Physics",
    )

    assert ok is True
    assert block.content.get("formula_verified") is False
    findings = block.content.get("visual_qa_findings")
    assert findings and findings[0]["type"] == "malformed_expression"
    assert findings[0]["resolution"] == "formula_verification_failed"
    assert not any(f["type"] == "image_withheld_after_qa_failure" for f in findings)


async def test_a_formula_with_no_matching_reference_is_unverifiable_and_ships(monkeypatch):
    """Another genuinely-uncertain case: a well-formed formula whose
    variable set matches no registry entry is honestly `verifiable=False`
    (nothing to compare against, never silently treated as correct OR
    wrong) - ships without any formula finding at all, exactly as before
    this fix."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    svc.ai.image = fake_image  # type: ignore[method-assign]

    block = _image_block(formula_expression="q = x_1 * y_1")  # well-formed, no registry match
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_formula_unverifiable", block=block, template=template, course_title="Physics",
    )

    assert ok is True
    assert block.content.get("formula_verified") is False
    assert block.content.get("visual_qa_findings") == []


async def test_a_mathematically_equivalent_alternate_notation_ships_clean():
    """Never reject a legitimate algebraic rearrangement of a known
    reference formula - "a = F / m" is the exact same physical law as
    Newton's second law ("F = m * a"), just solved for a different
    variable (see `formula_qa._rearranged_forms`)."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    svc.ai.image = fake_image  # type: ignore[method-assign]

    block = _image_block(formula_expression="a = F / m")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_formula_rearranged", block=block, template=template, course_title="Physics",
    )

    assert ok is True
    assert block.content.get("formula_verified") is True
    assert block.content.get("visual_qa_findings") == []


async def test_a_correct_formula_plus_a_cosmetic_issue_ships_flagged(monkeypatch):
    """A correct, confirmed formula co-occurring with a non-critical
    cosmetic finding composes correctly with the ship+flag policy - the
    cosmetic issue ships flagged, exactly as it would with no formula on
    the block at all."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck(
                genuinely_educational=False, educational_detail="reads as decorative",
            )
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(formula_expression="F = m * a", purpose="A correct, decorative-looking diagram")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_formula_correct_plus_cosmetic", block=block, template=template,
        course_title="Physics",
    )

    assert ok is True
    assert block.content.get("formula_verified") is True
    findings = block.content.get("visual_qa_findings")
    assert any(
        f["type"] == "decorative_not_educational" and f["resolution"] == "image_shipped_with_quality_flag"
        for f in findings
    )


async def test_an_incorrect_formula_plus_a_cosmetic_issue_still_withholds(monkeypatch):
    """Critical always wins on co-occurrence, consistent with how every
    other critical/non-critical pair is handled: an incorrect formula
    together with a merely-cosmetic vision finding still withholds the
    whole image - the cosmetic finding never "rescues" a scientifically
    wrong picture into shipping."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck(
                genuinely_educational=False, educational_detail="reads as decorative",
            )
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(formula_expression="F = m / a", purpose="A wrong, decorative-looking diagram")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_formula_wrong_plus_cosmetic", block=block, template=template,
        course_title="Physics",
    )

    assert ok is False
    assert block.content.get("omitted_after_qa_failure") is True
    findings = block.content.get("visual_qa_findings")
    assert not any(f["resolution"] == "image_shipped_with_quality_flag" for f in findings)
    assert any(f["type"] == "formula_mismatch" for f in findings)


async def test_formula_verification_never_erases_an_existing_diagram_fallback_finding():
    """Real, confirmed bug this guards against: `visual_qa_findings` is a
    shallow-merged list - persisting this attempt's (empty) formula
    findings on top of a block that ALREADY carries a finding from
    app.services.diagram_service's own fallback (the normal path a
    'diagram' kind block takes into THIS illustration generator) must never
    silently wipe that earlier, unrelated finding out."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    svc.ai.image = fake_image  # type: ignore[method-assign]

    block = _image_block(
        visual_qa_findings=[
            {"type": "off_topic", "detail": "unrelated to the brief",
             "resolution": "fell_back_to_illustration", "deterministic": False}
        ],
    )
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_formula_preserves_existing", block=block, template=template, course_title="Test Course",
    )

    assert ok is True
    findings = block.content.get("visual_qa_findings")
    assert len(findings) == 1
    assert findings[0]["type"] == "off_topic"  # the diagram's own finding survived untouched


async def test_a_stale_formula_finding_is_replaced_not_duplicated_on_a_resolved_re_render():
    """The mirror case: a re-render that FIXES a previously-wrong formula
    must not leave the old 'formula_mismatch' finding stacked alongside
    nothing new - merge_content's shallow-merge contract means this has to
    be handled explicitly, the same reasoning diagram_service.py's own
    identical fix already documents."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    svc.ai.image = fake_image  # type: ignore[method-assign]

    block = _image_block(
        formula_expression="F = m * a",  # now correct
        visual_qa_findings=[
            {"type": "formula_mismatch", "detail": "stale from an earlier, wrong attempt",
             "resolution": "formula_verification_failed", "deterministic": True}
        ],
    )
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_formula_resolved", block=block, template=template, course_title="Physics",
    )

    assert ok is True
    assert block.content.get("formula_verified") is True
    assert block.content.get("visual_qa_findings") == []


async def test_a_stale_generic_fallback_finding_is_cleared_on_a_later_clean_success(monkeypatch):
    """A real, confirmed bug: a block that fell back to a generic image
    once kept its 'generic_fallback_used' finding forever, even after a
    LATER regeneration succeeded cleanly with the real, on-topic image -
    misreporting a defect that no longer existed. Mirrors `test_a_stale_
    formula_finding_is_replaced_not_duplicated_on_a_resolved_re_render`
    for the `generic_fallback_published` resolution."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck()  # clean pass this time
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(
        purpose="A labelled diagram of the water cycle",
        visual_qa_findings=[
            {"type": "generic_fallback_used", "detail": "stale from an earlier failed attempt",
             "resolution": "generic_fallback_published", "deterministic": False}
        ],
    )
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_fallback_resolved", block=block, template=template, course_title="Earth Science",
    )

    assert ok is True
    assert block.content.get("visual_qa_findings") == []


async def test_an_off_topic_image_retries_once_and_succeeds_on_a_more_specific_retry(monkeypatch):
    """The gap behind "a visually attractive but irrelevant image must not
    pass merely because an image file exists": the first generation is
    judged off-topic, triggers exactly one regeneration with the brief
    re-emphasised, and the SECOND attempt passes - ships clean, no finding
    persisted."""
    svc = ImageService()
    image_calls = {"n": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        image_calls["n"] += 1
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            if image_calls["n"] == 1:
                return ImageRelevanceCheck(on_topic=False, on_topic_detail="shows an unrelated stock scene")
            return ImageRelevanceCheck(on_topic=True, genuinely_educational=True)
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="A labelled diagram of the water cycle")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_relevance_retry", block=block, template=template, course_title="Earth Science",
    )

    assert ok is True
    assert image_calls["n"] == 2  # exactly one retry, never unbounded
    assert block.content.get("visual_qa_findings") == []


async def test_a_style_noncompliant_image_gets_a_second_retry_before_falling_back(monkeypatch):
    """A real, confirmed case: `style_compliant` (MAI-Image-2.6 has no
    negative-prompt/style parameter at the API level) failed BOTH the
    original attempt AND its one retry on most of a chapter's textbook
    illustrations, even after `sanitize_expected_labels` fixed their text-
    legibility failures - a single retry wasn't enough to overcome this
    provider's genuine per-attempt style-drift rate. The THIRD attempt
    (second retry) must still be tried before giving up - still bounded,
    never unbounded, but no longer stopping one attempt short of recovery."""
    svc = ImageService()
    image_calls = {"n": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        image_calls["n"] += 1
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            if image_calls["n"] <= 2:
                return ImageRelevanceCheck(
                    style_compliant=False,
                    style_compliant_detail="drifted photorealistic with soft shading",
                )
            return ImageRelevanceCheck()
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="A labelled diagram of density and viscosity", illustration_style="textbook")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_style_second_retry", block=block, template=template, course_title="Fluid Mechanics",
    )

    assert ok is True
    assert image_calls["n"] == 3  # the original attempt plus BOTH bounded retries, never more
    assert block.content.get("visual_qa_findings") == []


async def test_an_image_that_fails_relevance_after_retry_is_withheld_not_replaced_with_a_generic_picture(
    monkeypatch,
):
    """Fallback-cascade root-cause fix: a confirmed relevance failure (every
    bounded attempt at the real brief judged off-topic/decorative, no
    Wikimedia match either - checked before any of this, at the top of
    `_generate_illustration`) used to get one final, deliberately generic/
    unverified AI picture published in its place. That is exactly the
    "generic decorative placeholder...as a substitute for educational
    content" rule this pipeline must never violate - a reader cannot tell
    an unrelated generic picture apart from a real, verified one. The image
    is now withheld instead (no asset, `omitted_after_qa_failure=True`,
    same compact placeholder a technical failure already gets) - the
    defect is still fully visible via `visual_qa_findings`, just never
    papered over with a picture that doesn't actually depict anything
    real."""
    svc = ImageService()
    draw_calls = {"n": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        draw_calls["n"] += 1
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck(
                on_topic=False, on_topic_detail="depicts an unrelated generic office scene",
                genuinely_educational=False, educational_detail="purely decorative, teaches nothing",
            )
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="A labelled diagram of the water cycle")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_relevance_fails", block=block, template=template, course_title="Earth Science",
    )

    assert ok is False
    assert block.content.get("generated") is False
    assert block.content.get("path") is None
    assert block.content.get("omitted_after_qa_failure") is True
    assert block.content.get("error") is None  # a confirmed QA failure, not a technical/provider failure
    # 1 original + _MAX_RELEVANCE_RETRIES (2) retries = 3 total `_draw`
    # calls, never a further "generic fallback" draw on top of that.
    assert draw_calls["n"] == 3
    findings = block.content.get("visual_qa_findings")
    types = {f["type"] for f in findings}
    # The original image's own relevance findings are KEPT, not replaced -
    # nothing else is shipped in their place, so they are exactly why the
    # image was withheld.
    assert types == {"off_topic_image", "decorative_not_educational", "image_withheld_after_qa_failure"}
    assert all(
        f["resolution"] in ("image_relevance_unverified", "image_withheld_after_qa_failure") for f in findings
    )


async def test_a_confirmed_source_text_contradiction_is_withheld_like_any_other_relevance_failure(monkeypatch):
    """Canonical Visual Spec milestone: `contradicts_source_text=True` must
    feed the SAME `confirmed_relevance_failure`/withholding mechanism every
    other relevance failure already uses - never a softer outcome just
    because the defect is about source-consistency rather than on-topic-ness."""
    svc = ImageService()
    draw_calls = {"n": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        draw_calls["n"] += 1
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck(
                contradicts_source_text=True,
                contradicts_source_text_detail="Shows the valve opening when the text says it stays closed.",
            )
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="A diagram of the safety valve")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_contradiction", block=block, template=template, course_title="Engineering",
        source_excerpt="During a pressure spike, the safety valve remains closed until manually released.",
    )

    assert ok is False
    assert block.content.get("generated") is False
    assert block.content.get("omitted_after_qa_failure") is True
    findings = block.content.get("visual_qa_findings")
    types = {f["type"] for f in findings}
    assert "contradicts_source_text" in types
    assert "image_withheld_after_qa_failure" in types


async def test_an_unsupported_claim_ships_the_image_flagged_for_review_not_withheld(monkeypatch):
    """The softer, genuinely-different case: a claim the source excerpt
    simply doesn't address (neither confirms nor contradicts) must NOT
    withhold the image - it ships normally, with a separate, non-blocking
    `source_grounding_unsupported` finding for a human reviewer."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return _real_image_bytes("PNG")

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck(unsupported_claims=["the valve is rated for 300 PSI"])
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)
    monkeypatch.setattr(svc, "_verify_generated_text", _no_missing_labels)

    block = _image_block(purpose="A diagram of the safety valve")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_unsupported", block=block, template=template, course_title="Engineering",
        source_excerpt="During a pressure spike, the safety valve remains closed until manually released.",
    )

    assert ok is True
    assert block.content.get("generated") is True
    assert block.content.get("omitted_after_qa_failure") is False
    findings = block.content.get("visual_qa_findings")
    matching = [f for f in findings if f["type"] == "source_grounding_unsupported"]
    assert len(matching) == 1
    assert matching[0]["resolution"] == "source_grounding_unsupported"
    assert "300 PSI" in matching[0]["detail"]


async def test_section_intro_illustrations_skip_source_grounding_entirely(monkeypatch):
    """A `section_intro` illustration is deliberately generic/decorative -
    see `_generate_illustration`'s own `grounding_excerpt` short-circuit -
    so it must never be asked the grounding question at all, regardless of
    how real `source_excerpt` is."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return _real_image_bytes("PNG")

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            assert kwargs.get("user", "") == "" or "COURSE'S OWN TEXT" not in kwargs.get("user", "")
            return ImageRelevanceCheck()
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)
    monkeypatch.setattr(svc, "_verify_generated_text", _no_missing_labels)

    block = _image_block(purpose="A scene-setting illustration", illustration_style="section_intro")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_section_intro", block=block, template=template, course_title="Engineering",
        source_excerpt="Some completely unrelated real chapter prose that must never be checked here.",
    )
    assert ok is True


async def test_numeric_contradiction_in_the_brief_withholds_without_an_llm_confirmed_contradiction(monkeypatch):
    """Phase 2/5: the deterministic numeric check must fire even when the
    vision model's OWN judgment call says everything else is clean - it is
    a separate, independent signal, not a duplicate of `contradicts_source_
    text`."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck()  # a clean pass on every LLM-judged dimension
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="The reaction yield was 75% under these conditions")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_numeric", block=block, template=template, course_title="Chemistry",
        source_excerpt="Under these exact conditions, the reaction yield was only 25%.",
    )

    assert ok is False
    findings = block.content.get("visual_qa_findings")
    types = {f["type"] for f in findings}
    assert "numeric_contradicts_source_text" in types


async def test_the_full_fallback_cascade_tries_wikimedia_before_withholding(monkeypatch):
    """The exact cascade the fallback system must follow, end to end: (1)
    Wikimedia Commons is tried FIRST, before any AI model call at all; (2)
    when it has no suitable candidate, MAI-Image-2.6 generation is tried,
    with its own bounded verification retries; (3) when every one of THOSE
    also fails its relevance check, the image is withheld - never a further,
    unrelated generic AI picture - with a clear, honest finding explaining
    why. This is the single test that exercises every stage of that cascade
    together, rather than each stage's own dedicated test in isolation."""
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=_wikimedia_settings())
    wikimedia_search_calls = {"n": 0}
    draw_calls = {"n": 0}

    async def no_wikimedia_candidates(query, *, limit, settings, transport=None):
        wikimedia_search_calls["n"] += 1
        return []

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        draw_calls["n"] += 1
        return b"png-bytes"

    async def always_off_topic(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck(on_topic=False, on_topic_detail="depicts an unrelated scene")
        return schema()

    monkeypatch.setattr(image_service.wikimedia_provider, "search_commons", no_wikimedia_candidates)
    svc.ai.image = fake_image  # type: ignore[method-assign]
    svc.ai.structured = always_off_topic  # type: ignore[method-assign]

    block = _image_block(purpose="A labelled diagram of the nitrogen cycle")
    ok = await svc._generate_illustration(
        course_id="course_full_cascade", block=block, template=load_template("technical"),
        course_title="Earth Science",
    )

    # (1) Wikimedia was genuinely tried, not skipped.
    assert wikimedia_search_calls["n"] > 0
    # (2) MAI-Image-2.6 was tried, with its bounded retries (1 original + 2
    # relevance retries) - never an unbounded number of attempts.
    assert draw_calls["n"] == 3
    # (3) No image published at all - never a generic, unrelated picture.
    assert ok is False
    assert block.content.get("generated") is False
    assert block.content.get("path") is None
    assert block.content.get("omitted_after_qa_failure") is True
    findings = block.content.get("visual_qa_findings")
    withheld = next(f for f in findings if f["type"] == "image_withheld_after_qa_failure")
    # The message is honest and specific about what happened, not generic.
    assert "wikimedia" in withheld["detail"].lower()
    assert "generic" in withheld["detail"].lower()
    assert not any(f["type"] == "generic_fallback_used" for f in findings)


async def test_a_persistently_style_noncompliant_image_still_stops_at_two_retries(monkeypatch):
    """The bounded retry loop must still be BOUNDED - a check that never
    passes gets the original attempt plus exactly `_MAX_RELEVANCE_RETRIES`
    (2) retries, never more (3 total `_draw` calls), regardless of what the
    final decision does with the result. Conditional-shipping policy fix:
    persistent style drift ALONE (no scientific/off-topic/contradiction
    issue) is a non-critical, cosmetic finding - "slightly less textbook-
    like appearance" is explicitly allowed to ship, flagged, rather than
    withheld - but the retry budget itself is unchanged either way."""
    svc = ImageService()
    image_calls = {"n": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        image_calls["n"] += 1
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck(
                style_compliant=False, style_compliant_detail="persistently photorealistic",
            )
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="A labelled diagram", illustration_style="textbook")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_style_bounded", block=block, template=template, course_title="Fluid Mechanics",
    )

    assert ok is True
    assert block.content.get("omitted_after_qa_failure") is False
    # 1 original + 2 retries that all fail the style check = 3 total `_draw`
    # calls, never more - the bounded retry budget is unchanged by this fix.
    assert image_calls["n"] == 3
    findings = block.content.get("visual_qa_findings")
    assert any(
        f["type"] == "textbook_style_not_followed" and f["resolution"] == "image_shipped_with_quality_flag"
        for f in findings
    )


async def test_overlapping_labels_retry_once_and_succeed_on_a_cleaner_retry(monkeypatch):
    """A real, confirmed gap: `_verify_generated_text` only checks that each
    expected label's text appears SOMEWHERE in the image, verbatim - it has
    no notion of where, so a labelled illustration whose callouts collide
    with each other (confirmed on a real generated "rigid-body rotation"
    diagram - "omega (axis)" drawn directly on top of "omega") passed that
    check anyway. `labels_legible` closes that gap via the same bounded
    retry-once contract as on_topic/genuinely_educational."""
    svc = ImageService()
    image_calls = {"n": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        image_calls["n"] += 1
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            if image_calls["n"] == 1:
                return ImageRelevanceCheck(
                    labels_legible=False,
                    labels_legible_detail="the 'omega (axis)' and 'Point P' callouts overlap",
                )
            return ImageRelevanceCheck()
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="A labelled diagram of rigid-body rotation")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_legibility_retry", block=block, template=template, course_title="Physics",
    )

    assert ok is True
    assert image_calls["n"] == 2  # exactly one retry, never unbounded
    assert block.content.get("visual_qa_findings") == []


async def test_persistently_overlapping_labels_on_a_textbook_image_are_withheld(monkeypatch):
    """Conditional-shipping policy fix: illegible/overlapping labels on a
    `textbook`-style image are CRITICAL, not cosmetic - `expected_labels`
    there are real, declared, load-bearing content (apparatus parts,
    formula variables), so an illegible one means a specific piece of
    intended information is genuinely unreadable. It is withheld, flagged
    for review, never papered over with an unrelated generic picture."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck(
                labels_legible=False,
                labels_legible_detail="every callout overlaps at least one other label",
            )
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="A labelled diagram of rigid-body rotation", illustration_style="textbook")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_legibility_fails", block=block, template=template, course_title="Physics",
    )

    assert ok is False
    assert block.content.get("generated") is False
    assert block.content.get("omitted_after_qa_failure") is True
    findings = block.content.get("visual_qa_findings")
    types = {f["type"] for f in findings}
    assert types == {"overlapping_or_illegible_labels", "image_withheld_after_qa_failure"}
    assert not any(f["resolution"] == "generic_fallback_published" for f in findings)
    assert not any(f["resolution"] == "image_shipped_with_quality_flag" for f in findings)


async def test_persistently_overlapping_labels_on_a_decorative_image_ship_flagged(monkeypatch):
    """Conditional-shipping policy fix: the SAME `labels_legible=False`
    finding on a non-`textbook` illustration (default/decorative style,
    which carries its own STRICT NO-TEXT RULE - any text present was never
    requested/load-bearing in the first place) is cosmetic, not critical -
    nothing here is scientifically wrong, off-topic, or contradicts the
    course's own text, so the best available candidate ships, flagged for
    human review, instead of being withheld."""
    svc = ImageService()
    image_calls = {"n": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        image_calls["n"] += 1
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck(
                labels_legible=False,
                labels_legible_detail="every callout overlaps at least one other label",
            )
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="A decorative scene-setter for rigid-body rotation")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_legibility_cosmetic", block=block, template=template, course_title="Physics",
    )

    assert ok is True
    assert image_calls["n"] == 3
    assert block.content.get("omitted_after_qa_failure") is False
    findings = block.content.get("visual_qa_findings")
    assert any(
        f["type"] == "overlapping_or_illegible_labels" and f["resolution"] == "image_shipped_with_quality_flag"
        for f in findings
    )


async def test_style_noncompliant_textbook_image_retries_once_and_succeeds_on_a_cleaner_retry(monkeypatch):
    """MAI-Image-2.6 (and every other raster provider this pipeline uses)
    has no negative-prompt/style parameter at the API level - the flat 2D
    vector, no-photorealism, no-3D-render style contract
    (TEXTBOOK_ILLUSTRATION_GUIDANCE) lives entirely in prompt text with no
    model-level enforcement. `style_compliant` is the only check that can
    catch the model drifting toward a photorealistic/3D result despite
    that instruction - same bounded retry-once contract as on_topic/
    labels_legible, and only ever asked about for a `textbook`-style
    generation."""
    svc = ImageService()
    image_calls = {"n": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        image_calls["n"] += 1
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            if image_calls["n"] == 1:
                return ImageRelevanceCheck(
                    style_compliant=False,
                    style_compliant_detail="rendered as a photorealistic 3D scene with studio lighting",
                )
            return ImageRelevanceCheck()
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="A simple pulley system", illustration_style="textbook")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_style_retry", block=block, template=template, course_title="Physics",
    )

    assert ok is True
    assert image_calls["n"] == 2  # exactly one retry, never unbounded
    assert block.content.get("visual_qa_findings") == []


async def test_persistently_style_noncompliant_textbook_image_ships_flagged_not_withheld(monkeypatch):
    """Conditional-shipping policy fix: a confirmed, persistent style-
    compliance failure ALONE (no scientific/off-topic/contradiction issue)
    is cosmetic ("slightly less textbook-like appearance", explicitly
    allowed to ship per the conditional-shipping policy) - the best
    available candidate now ships, flagged for human review, instead of
    being withheld."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck(
                style_compliant=False, style_compliant_detail="still a 3D render after retry",
            )
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="A simple pulley system", illustration_style="textbook")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_style_fails", block=block, template=template, course_title="Physics",
    )

    assert ok is True
    assert block.content.get("omitted_after_qa_failure") is False
    findings = block.content.get("visual_qa_findings")
    assert any(
        f["type"] == "textbook_style_not_followed" and f["resolution"] == "image_shipped_with_quality_flag"
        for f in findings
    )
    assert not any(f["type"] == "image_withheld_after_qa_failure" for f in findings)


async def test_style_compliant_is_never_checked_for_a_non_textbook_illustration(monkeypatch):
    """A plain/default-style illustration never had a style CONTRACT to
    begin with - `style_compliant` must stay unasked (and so never fail
    the publication gate) for anything other than `illustration_style:
    "textbook"`, even if a model answered it false anyway."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck(style_compliant=False, style_compliant_detail="irrelevant here")
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="A scenic photo-style illustration")  # no illustration_style set
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_style_irrelevant", block=block, template=template, course_title="Geography",
    )

    assert ok is True
    assert block.content.get("visual_qa_findings") == []  # never flagged - the check never applied


async def test_misspelled_textbook_image_retries_once_and_succeeds_on_a_cleaner_retry(monkeypatch):
    """Visual-generation-quality fix: `text_accurately_spelled` closes the
    real gap where a `textbook`-style image with no `image_expected_labels`
    populated (the writer's own field, not always filled in) previously
    shipped with its baked-in text completely unverified - this reuses the
    SAME existing relevance call (zero new LLM calls) so spelling is checked
    regardless of whether an expected-labels list was ever given."""
    svc = ImageService()
    image_calls = {"n": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        image_calls["n"] += 1
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            if image_calls["n"] == 1:
                return ImageRelevanceCheck(
                    text_accurately_spelled=False, text_accurately_spelled_detail="'Irrlstior' instead of 'Indicator'",
                )
            return ImageRelevanceCheck()
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    # Deliberately no `expected_labels` - the whole point of this test.
    block = _image_block(purpose="A simple pulley system", illustration_style="textbook")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_spelling_retry", block=block, template=template, course_title="Physics",
    )

    assert ok is True
    assert image_calls["n"] == 2  # exactly one retry, never unbounded
    assert block.content.get("visual_qa_findings") == []


async def test_persistently_misspelled_but_scientifically_sound_textbook_image_ships_flagged_not_withheld(monkeypatch):
    """Best Candidate Image Tracking / Strategy D (text-preservation fix):
    a confirmed, persistent HOLISTIC spelling failure on an otherwise
    scientifically/structurally sound image (every other `ImageRelevanceCheck`
    field at its clean default) is now shipped anyway, flagged for human
    review, rather than withheld - a good diagram must never be destroyed
    over one bad word. (Behaviour intentionally changed from the previous
    "withheld, not shipped garbled" contract - see the task that introduced
    Best Candidate Image Tracking.)"""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck(
                text_accurately_spelled=False, text_accurately_spelled_detail="still garbled after retry",
            )
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="A simple pulley system", illustration_style="textbook")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_spelling_fails", block=block, template=template, course_title="Physics",
    )

    assert ok is True  # shipped, not withheld - the good diagram is preserved
    assert block.content.get("generated") is True
    assert block.content.get("omitted_after_qa_failure") is False
    findings = block.content.get("visual_qa_findings")
    types = {f["type"] for f in findings}
    assert types == {"text_misspelled_or_garbled"}
    finding = next(f for f in findings if f["type"] == "text_misspelled_or_garbled")
    assert finding["resolution"] == "text_defect_preserved_with_mapping"
    assert finding["deterministic"] is False  # a vision judgment, never claimed independently verified
    assert "still garbled after retry" in finding["detail"]


async def test_declared_label_failure_ships_via_the_existing_text_unverified_finding_not_a_new_one(monkeypatch):
    """Best Candidate Image Tracking / Strategy D, declared-label variant:
    a confirmed, persistent DECLARED-LABEL mismatch on an otherwise
    scientifically/structurally sound image ships anyway - no NEW finding
    is needed for this specific case, since the pre-existing
    `image_text_unverified` quality_framework finding (keyed off
    `content['text_verified']` directly, and already naming the correct
    expected labels) already does exactly this job."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    async def fake_verify_generated_text(image, expected_labels):
        return ["Occupy"]  # confirmed wrong/missing on every bounded attempt

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck()  # scientifically AND holistically clean
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    svc._verify_generated_text = fake_verify_generated_text  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(
        purpose="Atomic model energy-level panel", illustration_style="textbook",
        expected_labels=["Occupy", "Electron"],
    )
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_declared_label_fails", block=block, template=template, course_title="Chemistry",
    )

    assert ok is True
    assert block.content.get("generated") is True
    assert block.content.get("omitted_after_qa_failure") is False
    assert block.content.get("text_verified") is False  # honestly recorded, never reset to None
    # No new `visual_qa_findings` entry - the existing `image_text_unverified`
    # mechanism (reading `text_verified` directly) already covers this.
    assert block.content.get("visual_qa_findings") == []


async def test_a_retry_that_fixes_spelling_but_breaks_style_loses_to_the_original_scientific_candidate(monkeypatch):
    """Best Candidate Image Tracking: scientific/structural correctness
    strictly outranks text correctness. A retry that happens to fix the
    original's spelling defect must still LOSE the comparison if it
    introduces a confirmed scientific/structural regression (here, drifting
    out of the required flat-vector textbook style) the original didn't
    have - this is also the concrete case for a retry that "fixes text but
    changes composition/style": `style_compliant` is exactly the signal
    that catches a composition/rendering drift, so it is already part of
    the scientific/structural axis this comparison protects."""
    svc = ImageService()
    image_calls = {"n": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        image_calls["n"] += 1
        return f"attempt-{image_calls['n']}".encode()

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            if image_calls["n"] == 1:
                # original: scientifically/structurally clean, text defect only
                return ImageRelevanceCheck(
                    text_accurately_spelled=False, text_accurately_spelled_detail="'oucupy' instead of 'occupy'",
                )
            # every retry: text now clean, but drifted out of the required style
            return ImageRelevanceCheck(
                style_compliant=False, style_compliant_detail="rendered as a photorealistic 3D scene",
            )
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="Atomic model energy-level panel", illustration_style="textbook")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_candidate_priority", block=block, template=template, course_title="Chemistry",
    )

    assert ok is True
    assert image_calls["n"] == 3  # 1 original + 2 bounded retries, both worse, never a 4th
    findings = block.content.get("visual_qa_findings")
    types = {f["type"] for f in findings}
    # The ORIGINAL (scientifically clean, text defect) is selected and
    # shipped - never a retry whose "fix" cost real structural correctness.
    assert types == {"text_misspelled_or_garbled"}
    assert not any(f["type"] == "textbook_style_not_followed" for f in findings)


async def test_a_middle_retry_is_selected_over_a_worse_final_retry_no_recency_bias(monkeypatch):
    """Best Candidate Image Tracking: explicitly proves no recency bias -
    the middle attempt (scientifically clean, only a text defect) is
    selected over the final, scientifically-worse retry, even though the
    final one was generated most recently and nothing in this comparison
    ever simply takes "whatever was drawn last"."""
    svc = ImageService()
    image_calls = {"n": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        image_calls["n"] += 1
        return f"attempt-{image_calls['n']}".encode()

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            if image_calls["n"] == 1:
                return ImageRelevanceCheck(on_topic=False, on_topic_detail="unrelated scene")
            if image_calls["n"] == 2:
                return ImageRelevanceCheck(
                    text_accurately_spelled=False, text_accurately_spelled_detail="minor garble",
                )
            return ImageRelevanceCheck(on_topic=False, on_topic_detail="drifted off-topic again")
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="A labelled diagram of the water cycle", illustration_style="textbook")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_middle_best", block=block, template=template, course_title="Earth Science",
    )

    assert ok is True  # the best (middle) candidate ships, flagged, not withheld
    assert image_calls["n"] == 3  # full bound reached - no candidate was ever fully clean
    findings = block.content.get("visual_qa_findings")
    types = {f["type"] for f in findings}
    assert types == {"text_misspelled_or_garbled"}  # the MIDDLE candidate's own defect
    assert not any(f["type"] == "off_topic_image" for f in findings)  # never the LAST attempt's defect


async def test_a_scientific_defect_never_wins_even_as_the_only_clean_text_candidate(monkeypatch):
    """Best Candidate Image Tracking: a candidate with a confirmed
    scientific/structural defect must never be selected as best merely
    because it is the only one with clean text - proven with the clean-
    text-but-scientifically-bad candidate generated FIRST and the garbled-
    text-but-scientifically-clean candidate generated SECOND, so neither a
    naive "prefer clean text" nor a naive "prefer whatever's first" rule
    would land on the correct answer by accident."""
    svc = ImageService()
    image_calls = {"n": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        image_calls["n"] += 1
        return f"attempt-{image_calls['n']}".encode()

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            if image_calls["n"] == 1:
                # clean text, but confirmed off-topic
                return ImageRelevanceCheck(on_topic=False, on_topic_detail="unrelated scene")
            # confirmed garbled text, but scientifically/structurally clean
            return ImageRelevanceCheck(
                text_accurately_spelled=False, text_accurately_spelled_detail="a garbled label",
            )
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="A labelled diagram", illustration_style="textbook")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_scientific_priority", block=block, template=template, course_title="Biology",
    )

    assert ok is True
    findings = block.content.get("visual_qa_findings")
    types = {f["type"] for f in findings}
    # The scientifically-clean candidate wins - never the clean-text-but-
    # off-topic one, regardless of generation order.
    assert types == {"text_misspelled_or_garbled"}
    assert not any(f["type"] == "off_topic_image" for f in findings)


async def test_the_new_text_defect_preserved_finding_lands_in_review_not_approval_blocking(monkeypatch):
    """Reuse-the-existing-framework requirement: the new
    `text_defect_preserved_with_mapping` resolution must route through the
    SAME `QualityFinding`/`QualityReport` severity/verification-status model
    as every other visual QA finding - landing exactly in the existing
    `review_findings` bucket (blocker + unverified: visible to a human,
    never silently invisible) and explicitly NEVER in
    `approval_blocking_findings` (an LLM judgment call must never auto-block
    approval on its own) - no parallel/duplicate decision system."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck(
                text_accurately_spelled=False, text_accurately_spelled_detail="a garbled word",
            )
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="A simple pulley system", illustration_style="textbook")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_review_bucket", block=block, template=template, course_title="Physics",
    )
    assert ok is True

    from app.services.quality_framework import QualityReport, _visual_findings_for_block

    findings = _visual_findings_for_block(f"image:{block.id}", block.content)
    text_finding = next(f for f in findings if f.reason == "visual_qa_text_misspelled_or_garbled")
    assert text_finding.severity == "blocker"
    assert text_finding.verification_status == "unverified"

    report = QualityReport(course_id="c1", findings=findings)
    assert report.review_findings == [text_finding]
    assert report.approval_blocking_findings == []  # never auto-blocks on an LLM opinion alone


# --- OCR phase integration tests -------------------------------------------
# All use synthetic, directly-constructed `OcrResult` fixtures via a
# monkeypatched `image_service.run_ocr` - never a live Tesseract call.


def _ocr_clean(
    text: str = "Occupy", confidence: float = 95.0,
    *, companions: tuple[str, ...] = ("Electrons", "fixed", "levels", "nucleus"),
) -> ocr_module.OcrResult:
    """`companions` are realistic additional words OCR would plausibly also
    read off the same image (matching the standard `source_excerpt` these
    tests use, "Electrons occupy fixed energy levels around the nucleus.")
    - needed so these fixtures clear the OCR coverage-ratio check
    (`image_text_ocr._MIN_COVERAGE_RATIO`) and are correctly treated as a
    genuine, well-covered OCR pass, not the sparse-coverage case that check
    exists to catch (see `test_image_text_ocr.py`'s own coverage tests for
    that real scenario)."""
    words = [ocr_module.OcrWord(text=text, confidence=confidence, left=0, top=0, width=10, height=10)]
    words += [
        ocr_module.OcrWord(text=w, confidence=92.0, left=0, top=0, width=10, height=10) for w in companions
    ]
    return ocr_module.OcrResult(words=words, average_confidence=confidence)


async def test_ocr_confirmed_mismatch_triggers_a_retry_vision_alone_missed(monkeypatch):
    """Case 10/11/12: Vision QA reports the text as accurately spelled on
    every attempt, but OCR independently confirms a real, ground-truth-
    backed mismatch (against the course's own source text, since no
    declared labels exist here) on the first attempt - this must still
    trigger Strategy A's retry (OCR can confirm a text issue Vision QA
    missed), and OCR is genuinely re-run against the retry's own new bytes
    (not reused from the first attempt) to confirm the fix."""
    svc = ImageService()
    image_calls = {"n": 0}
    prompts_used: list[str] = []

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        image_calls["n"] += 1
        prompts_used.append(prompt)
        return f"attempt-{image_calls['n']}".encode()

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck()  # Vision QA reports fully clean every time
        return schema()

    def fake_run_ocr(data: bytes):
        if data == b"attempt-1":
            return _ocr_clean("Oucupy", 90.0)  # a real, confirmable near-miss
        return _ocr_clean("Occupy", 95.0)  # the retry is genuinely clean

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)
    monkeypatch.setattr(image_service, "run_ocr", fake_run_ocr)

    block = _image_block(purpose="Atomic model panel", illustration_style="textbook")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_ocr_triggers_retry", block=block, template=template, course_title="Chemistry",
        source_excerpt="Electrons occupy fixed energy levels around the nucleus.",
    )

    assert ok is True
    assert image_calls["n"] == 2  # Vision alone would have accepted attempt 1; OCR forced a retry
    assert "Oucupy" in prompts_used[1]  # the OCR-confirmed defect was fed into Strategy A's retry prompt
    assert block.content.get("visual_qa_findings") == []  # re-run OCR on the retry confirmed it clean


async def test_ocr_persistent_mismatch_exhausts_retries_then_ships_via_strategy_d(monkeypatch):
    """Case 13: OCR confirms the SAME ground-truth-backed mismatch on every
    bounded attempt (Vision QA stays clean throughout) - retries are
    exhausted (never unbounded), and the scientifically-sound image still
    ships, flagged, via Strategy D - never discarded solely for an OCR-
    confirmed text-only issue. The finding is marked independently verified
    (deterministic), not just an LLM opinion, since real ground truth
    backed it."""
    svc = ImageService()
    image_calls = {"n": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        image_calls["n"] += 1
        return f"attempt-{image_calls['n']}".encode()

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck()
        return schema()

    def fake_run_ocr(_data: bytes):
        return _ocr_clean("Oucupy", 90.0)  # never clears, on any attempt

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)
    monkeypatch.setattr(image_service, "run_ocr", fake_run_ocr)

    block = _image_block(purpose="Atomic model panel", illustration_style="textbook")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_ocr_persistent", block=block, template=template, course_title="Chemistry",
        source_excerpt="Electrons occupy fixed energy levels around the nucleus.",
    )

    assert ok is True  # shipped, not withheld
    assert block.content.get("generated") is True
    assert block.content.get("omitted_after_qa_failure") is False
    assert image_calls["n"] == 3  # 1 original + 2 bounded retries, never more
    findings = block.content.get("visual_qa_findings")
    finding = next(f for f in findings if f["type"] == "text_misspelled_or_garbled")
    assert finding["resolution"] == "text_defect_preserved_with_mapping"
    # OCR backing upgrades this specific finding to deterministic/confirmed
    # - a real severity/confidence upgrade over a vision-only opinion.
    assert finding["deterministic"] is True
    assert "Oucupy" in finding["detail"]


async def test_a_scientific_defect_never_wins_over_an_ocr_only_text_defect(monkeypatch):
    """Case 14: a candidate with a confirmed scientific/structural defect
    must never be selected as best merely because OCR found no text
    problem with it - proven with the scientifically-bad-but-OCR-clean
    candidate generated FIRST and the OCR-confirmed-defective-but-
    scientifically-clean candidate generated SECOND."""
    svc = ImageService()
    image_calls = {"n": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        image_calls["n"] += 1
        return f"attempt-{image_calls['n']}".encode()

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            if image_calls["n"] == 1:
                return ImageRelevanceCheck(on_topic=False, on_topic_detail="unrelated scene")
            return ImageRelevanceCheck()  # scientifically clean
        return schema()

    def fake_run_ocr(data: bytes):
        if data == b"attempt-1":
            return _ocr_clean("Occupy", 95.0)  # OCR-clean, but the image itself is off-topic
        return _ocr_clean("Oucupy", 90.0)  # OCR-confirmed defect, but scientifically sound

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)
    monkeypatch.setattr(image_service, "run_ocr", fake_run_ocr)

    block = _image_block(purpose="A labelled diagram", illustration_style="textbook")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_ocr_scientific_priority", block=block, template=template, course_title="Biology",
        source_excerpt="Electrons occupy fixed energy levels around the nucleus.",
    )

    assert ok is True
    findings = block.content.get("visual_qa_findings")
    types = {f["type"] for f in findings}
    # The scientifically-clean candidate wins, even though OCR flagged its
    # text - never the OCR-clean-but-off-topic first attempt.
    assert types == {"text_misspelled_or_garbled"}
    assert not any(f["type"] == "off_topic_image" for f in findings)


async def test_no_unnecessary_retry_when_vision_and_ocr_both_already_agree_clean(monkeypatch):
    """Case 15: an already-correct image (Vision QA clean AND OCR confirms
    no mismatch) must not trigger any retry - the bounded retry loop exists
    for real defects, never spent on an image that's already fine."""
    svc = ImageService()
    image_calls = {"n": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        image_calls["n"] += 1
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck()
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)
    monkeypatch.setattr(image_service, "run_ocr", lambda _data: _ocr_clean("Occupy", 95.0))

    block = _image_block(purpose="Atomic model panel", illustration_style="textbook")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_already_clean", block=block, template=template, course_title="Chemistry",
        source_excerpt="Electrons occupy fixed energy levels around the nucleus.",
    )

    assert ok is True
    assert image_calls["n"] == 1  # no retry spent
    assert block.content.get("visual_qa_findings") == []


async def test_ocr_unavailable_mid_flow_never_crashes_and_vision_only_behaviour_is_unaffected(monkeypatch):
    """Case 17 (explicit, monkeypatched variant - also proven for real
    against the actual pre-rebuild container, where pytesseract is
    genuinely absent, by this entire test file passing unchanged): if
    `run_ocr` itself is unavailable/fails (returns `None`, the real
    contract `image_text_ocr.run_ocr` guarantees for any failure), the
    pipeline must behave EXACTLY as it did before the OCR phase existed -
    Vision QA's own judgment alone decides the outcome."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck(
                text_accurately_spelled=False, text_accurately_spelled_detail="still garbled after retry",
            )
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)
    monkeypatch.setattr(image_service, "run_ocr", lambda _data: None)  # OCR unavailable

    block = _image_block(purpose="A simple pulley system", illustration_style="textbook")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_ocr_unavailable", block=block, template=template, course_title="Physics",
    )

    assert ok is True  # same outcome as the pre-OCR-phase vision-only test
    findings = block.content.get("visual_qa_findings")
    finding = next(f for f in findings if f["type"] == "text_misspelled_or_garbled")
    assert finding["deterministic"] is False  # never falsely upgraded when OCR gave no real backing
    assert finding["resolution"] == "text_defect_preserved_with_mapping"


async def test_text_accurately_spelled_is_never_checked_for_a_non_textbook_illustration(monkeypatch):
    """A plain/default-style illustration is already required to be
    completely text-free (and separately confirmed so by `_confirm_text_
    free`) - `text_accurately_spelled` must stay unasked (and so never fail
    the publication gate) for anything other than `illustration_style:
    "textbook"`, even if a model answered it false anyway."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck(
                text_accurately_spelled=False, text_accurately_spelled_detail="irrelevant here",
            )
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="A scenic photo-style illustration")  # no illustration_style set

    async def no_text_found(self, data):
        return []

    monkeypatch.setattr(ImageService, "_confirm_text_free", no_text_found)
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_spelling_irrelevant", block=block, template=template, course_title="Geography",
    )

    assert ok is True
    assert block.content.get("visual_qa_findings") == []  # never flagged - the check never applied


async def test_a_qa_failure_is_still_omitted_when_the_relevance_retry_also_fails_technically(monkeypatch):
    """The relevance-recheck retry is one more bounded attempt, not an
    unlimited guarantee - if the provider itself is genuinely unreachable
    on that retry, the loop still exits cleanly on the ORIGINAL confirmed
    defect (fallback-cascade root-cause fix: there is no further "generic
    last-resort" draw call to even attempt any more) and that defect's own
    finding must survive into the final omission."""
    svc = ImageService()
    calls = {"n": 0}

    async def always_failing_image(*, prompt, size=None, phase="image", provider=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return b"png-bytes"
        raise RuntimeError("provider unreachable for the fallback attempt too")

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck(on_topic=False, on_topic_detail="unrelated scene")
        return schema()

    svc.ai.image = always_failing_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="A labelled diagram of the water cycle")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_fallback_also_fails", block=block, template=template, course_title="Earth Science",
    )

    assert ok is False
    # original attempt, then the relevance-recheck retry (raises instead of
    # returning) - the retry loop catches that and exits on the original
    # confirmed defect; no further draw call is ever attempted.
    assert calls["n"] == 2
    assert block.content.get("generated") is False
    assert block.content.get("path") is None
    assert block.content.get("omitted_after_qa_failure") is True
    assert block.content.get("error") is None  # a confirmed QA failure, not a provider error message
    findings = block.content.get("visual_qa_findings")
    # The ORIGINAL defect is what's recorded, plus the new withheld-image
    # finding - never a "generic fallback" finding, since no such attempt
    # is ever made any more.
    assert any(f["type"] == "off_topic_image" for f in findings)
    assert any(f["type"] == "image_withheld_after_qa_failure" for f in findings)
    assert not any(f["type"] == "generic_fallback_used" for f in findings)


async def test_the_content_safety_fallback_still_runs_the_educational_relevance_check():
    """Visual-generation policy fix: the emergency safety-fallback image is
    deliberately generic/abstract by design (see `_safety_fallback_prompt`'s
    own docstring), but it is no longer shipped unchecked - a single,
    un-retried `genuinely_educational`/`on_topic` check still runs on it (a
    real, confirmed gap: this image is exactly the one most likely to read
    as generic decorative art, and used to be the one case nothing ever
    verified). A clean check (the default mock result) ships the image with
    no finding and no wasted retry-and-redraw."""
    svc = ImageService()
    calls = {"image": 0, "structured": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        calls["image"] += 1
        if calls["image"] == 1:
            raise AIServiceError(
                'Azure FLUX.2-flex request failed with status 400: '
                '{"error":{"code":"content_safety_violation","message":"Content violated RAI policy."}}'
            )
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            calls["structured"] += 1
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    svc.ai.structured = fake_structured  # type: ignore[method-assign]

    block = _image_block(purpose="A depiction of a dangerous industrial failure")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_safety_skips_relevance", block=block, template=template, course_title="Safety",
    )

    assert ok is True
    assert calls["image"] == 2  # the original attempt plus the safety retry
    assert calls["structured"] == 1  # one un-retried relevance check, now run on this path too
    assert not block.content.get("visual_qa_findings")  # clean check, no finding


async def test_a_failing_safety_fallback_relevance_check_ships_flagged_for_review():
    """Visual-generation policy fix: when the safety-fallback image's own
    `genuinely_educational`/`on_topic` check fails, there is no better
    alternative to ship (this is already the last-resort emergency path) -
    it ships anyway, with a review-findings-bucket finding attached, rather
    than either silently shipping clean or discarding the only image the
    block has."""
    svc = ImageService()
    calls = {"image": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        calls["image"] += 1
        if calls["image"] == 1:
            raise AIServiceError(
                'Azure FLUX.2-flex request failed with status 400: '
                '{"error":{"code":"content_safety_violation","message":"Content violated RAI policy."}}'
            )
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return schema(on_topic=False, on_topic_detail="generic abstract shapes, no real subject")
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    svc.ai.structured = fake_structured  # type: ignore[method-assign]

    block = _image_block(purpose="A depiction of a dangerous industrial failure")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_safety_fallback_flagged", block=block, template=template, course_title="Safety",
    )

    assert ok is True  # shipped anyway - no better alternative after a content-safety rejection
    assert block.content.get("path") is not None
    findings = block.content.get("visual_qa_findings")
    assert any(f["type"] == "safety_fallback_relevance_unconfirmed" for f in findings)


async def test_a_garbled_diagram_never_reaches_the_raster_illustration_path(monkeypatch):
    """Visual-generation policy fix: a structured diagram kind (flow_chart,
    decision_tree, etc.) must never silently become an unrelated AI
    illustration, under any QA-failure mode - including confirmed garbled/
    misspelled text, which used to be the one failure mode this exact test
    proved DID fall back (see this test's own history). Through the real
    `ImageService.generate_for_block` entrypoint (not the DiagramService
    unit alone), this proves the raster `image()` call is never invoked at
    all for this case - the block is withheld, with the diagram stage's own
    finding preserved, confirmed via a real, legible 2-node flow_chart spec
    whose text is confirmed garbled."""
    svc = ImageService()
    image_calls = {"n": 0}

    def _garbled_diagram_spec() -> DiagramSpec:
        return DiagramSpec(
            kind="flow_chart",
            nodes=[DiagramNode(id="a", label="Step 1"), DiagramNode(id="b", label="Step 2")],
            edges=[DiagramEdge(source="a", target="b")],
        )

    async def fake_structured(*, schema, **kwargs):
        if schema.__name__ == "DiagramSpec":
            return _garbled_diagram_spec()
        if schema.__name__ == "ContentCritique":
            # diagram_content_qa: labels confirmed misspelled/garbled, even
            # after its own one bounded retry inside DiagramService.
            # generate_for_block - withheld, never a reason to fall back.
            return schema(
                on_topic=True, specific_enough=True, missing_concepts=[],
                text_legible=False, text_legible_detail="'Stpe 1' is garbled",
            )
        return schema()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        image_calls["n"] += 1
        return b"png-bytes"

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(
        kind="diagram", diagram_kind="flow_chart",
        purpose="Explain the water cycle", prompt="Evaporation, condensation, precipitation, collection",
    )
    template = load_template("technical")

    ok = await svc.generate_for_block(
        course_id="course_fallback_integrity", block=block, template=template, course_title="Earth Science",
    )

    # Handled (withheld) - never a raster illustration standing in for the
    # diagram, and the raster image provider is never even called.
    assert ok is True
    assert image_calls["n"] == 0
    assert block.content.get("generated") is False
    assert block.content.get("path") is None
    assert block.content.get("omitted_after_qa_failure") is True
    assert block.content.get("error") is None  # a confirmed QA failure, not a technical/provider failure
    findings = block.content.get("visual_qa_findings")
    assert any(f["type"] == "misspelled_or_garbled_text" for f in findings)
    assert any(f["type"] == "image_withheld_after_qa_failure" for f in findings)


async def test_the_real_induced_current_garble_now_ships_preserved_via_the_existing_text_unverified_finding(monkeypatch):
    """Release-readiness audit, item 3, UPDATED for Best Candidate Image
    Tracking / Strategy D (text-preservation fix): the EXACT real, confirmed
    artifact this session found on disk (a genuine Azure-generated textbook
    illustration whose caption rendered as "Inducd crrrent creates opposing
    field (Lenz)" instead of "Induced current creates opposing field
    (Lenz)"). This image is scientifically/structurally sound throughout
    (the relevance check's own fields all default clean - only the
    declared-label check ever fails) - exactly the case Strategy D exists
    for: the diagram itself is good, only one caption's spelling is wrong,
    so it now SHIPS (flagged for review) instead of being thrown away.

    INTENTIONAL BEHAVIOUR CHANGE from this test's previous assertions (it
    used to assert `ok is False`/withheld): this is not a weakened check -
    the defect is still just as confirmed and still just as visibly flagged,
    via the SAME pre-existing `image_text_unverified` quality_framework
    finding (which already names the correct expected text), just no
    longer destroying an otherwise-good diagram to do so."""
    svc = ImageService()
    real_garbled = "Inducd crrrent creates opposing field (Lenz)"
    real_correct = "Induced current creates opposing field (Lenz)"

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageTextCheck:
            # Every attempt (including the retry) still renders the same
            # real garbled text - the documented worst case this test
            # exists to prove is still handled honestly, not silently
            # accepted.
            return ImageTextCheck(detected_text=[real_garbled, "Lenz's law"])
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(
        illustration_style="textbook",
        purpose="A bar magnet moving toward a coil, inducing a current read on a meter",
        expected_labels=[real_correct, "Lenz's law"],
    )
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_real_induced_current_garble", block=block, template=template,
        course_title="Electromagnetic Induction",
    )

    # Shipped, not withheld - the diagram itself is good, only the caption's
    # spelling is confirmed wrong, and Strategy D preserves it.
    assert ok is True
    assert block.content.get("generated") is True
    assert block.content.get("path") is not None
    assert block.content.get("omitted_after_qa_failure") is False
    # The real, honest signal - never silently reset to None/True just
    # because the image shipped.
    assert block.content.get("text_verified") is False

    # The persisted state is exactly what app.services.quality_framework
    # reads to build a real, human-visible finding - confirmed by feeding
    # this exact block through the same function the quality report uses.
    from app.services.quality_framework import _visual_findings_for_block

    findings = _visual_findings_for_block(f"image:{block.id}", block.content)
    # The pre-existing `image_text_unverified` finding (reads `text_verified`
    # directly, independent of `visual_qa_findings`) is what surfaces this -
    # no new resolution was needed for the declared-label case specifically.
    text_findings = [f for f in findings if f.reason == "image_text_unverified"]
    assert len(text_findings) == 1
    # Names the CORRECT text (the one real, known ground truth available
    # without OCR) - "Induced current creates opposing field (Lenz)" - so a
    # reviewer knows exactly what the caption should say, even though the
    # exact garbled variant actually rendered isn't independently confirmed.
    assert real_correct in text_findings[0].description
    # Never silently indistinguishable from a genuinely verified image - a
    # vision-model judgment call, never claimed independently verified.
    assert text_findings[0].verification_status == "unverified"
    # No image was withheld this time.
    assert not any(f.reason == "visual_qa_image_withheld_after_qa_failure" for f in findings)


async def test_an_ordinary_generation_failure_is_not_mistaken_for_a_content_safety_rejection():
    """Regression guard: an everyday failure (timeout, 500, bad config) must
    NOT trigger the safety-fallback retry - only a confirmed content-policy
    rejection should ever spend that extra call. Asserts exactly one attempt
    is made, matching the pre-existing behaviour for ordinary failures."""
    svc = ImageService()
    calls = {"n": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        calls["n"] += 1
        raise AIServiceError("Azure FLUX.2-flex request timed out after 4 attempt(s)")

    svc.ai.image = fake_image  # type: ignore[method-assign]

    block = _image_block()
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_ordinary_failure", block=block, template=template, course_title="Test Course",
    )

    assert ok is False
    assert calls["n"] == 1  # no safety-retry spent on an unrelated failure
    assert block.content.get("generated") is False
    assert "timed out" in (block.content.get("error") or "").lower()


async def test_textbook_style_with_no_expected_labels_still_uses_the_plain_unverified_path():
    """Regression guard: `textbook` is the one style genuinely allowed to
    carry essential labels - when the writer didn't name any
    (`expected_labels` empty), there is nothing to verify, so it must keep
    using the plain, single, unverified call - never the text-FREE path
    (which would wrongly strip labels a textbook picture is allowed to
    have), and never left with a false "nothing was checked" blurred into
    a False/True verdict."""
    svc = ImageService()
    prompts_used: list[str] = []

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        prompts_used.append(prompt)
        return b"png-bytes"

    svc.ai.image = fake_image  # type: ignore[method-assign]

    block = _image_block(illustration_style="textbook")  # no expected_labels
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_textbook_no_labels", block=block, template=template, course_title="Test Course",
    )

    assert ok is True
    assert len(prompts_used) == 1
    assert "do not render any text" not in prompts_used[0].lower()
    assert block.content.get("text_verified") is None


async def test_a_content_rich_textbook_illustration_gets_a_wider_canvas():
    """A real, confirmed bug: a 4-label composition (several icons side by
    side) got drawn wider than a square 1024x1024 canvas could hold,
    slicing the first and last items off at the edges mid-label. Giving a
    content-rich textbook illustration (4+ expected labels) real extra
    width up front - not just hoping the model rearranges into a grid on
    its own - is the more reliable fix."""
    svc = ImageService()
    sizes_used: list[str | None] = []

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        sizes_used.append(size)
        return b"png-bytes"

    svc.ai.image = fake_image  # type: ignore[method-assign]
    # This test is about canvas sizing, not text correctness - the fail-
    # closed publication gate (production risk follow-up) would otherwise
    # omit this image, since the default mock vision check reports no text
    # detected at all against any `expected_labels`. Stub a clean pass so
    # `ok`/`sizes_used` reflect the sizing behaviour under test.
    svc._verify_generated_text = _no_missing_labels  # type: ignore[method-assign]

    block = _image_block(
        illustration_style="textbook",
        expected_labels=["A", "B", "C", "D"],  # 4 labels - the threshold
    )
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_wide_canvas", block=block, template=template, course_title="Test Course",
    )

    assert ok is True
    assert sizes_used[0] == "1536x1024"


async def test_a_sparse_textbook_illustration_still_gets_the_landscape_default():
    """Visual-generation-quality fix: landscape is now the DEFAULT for every
    textbook-style image (the old expected_labels-count/prompt-length
    heuristic was itself unreliable - see the wide-canvas test above) - even
    a modest 1-3 label picture gets the same real breathing room a genuine
    textbook/Playground-style diagram is actually composed with. Only the
    genuinely simple, single-panel case (no labels, no formula, short
    prompt - see the test below) falls back to a square canvas."""
    svc = ImageService()
    sizes_used: list[str | None] = []

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        sizes_used.append(size)
        return b"png-bytes"

    svc.ai.image = fake_image  # type: ignore[method-assign]
    svc._verify_generated_text = _no_missing_labels  # type: ignore[method-assign]

    block = _image_block(illustration_style="textbook", expected_labels=["N", "S", "B"])
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_default_canvas", block=block, template=template, course_title="Test Course",
    )

    assert ok is True
    assert sizes_used[0] == "1536x1024"


async def test_a_genuinely_simple_single_panel_textbook_illustration_keeps_the_square_canvas():
    """Regression guard for the one case that should still default small:
    no expected labels, no governing formula, and a short writer prompt - a
    single centred subject with nothing to label doesn't need the extra
    width, and forcing every textbook image to landscape regardless of
    content would be wasteful for a picture that was never cramped."""
    svc = ImageService()
    sizes_used: list[str | None] = []

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        sizes_used.append(size)
        return b"png-bytes"

    svc.ai.image = fake_image  # type: ignore[method-assign]

    block = _image_block(illustration_style="textbook", prompt="A single leaf cell.")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_simple_square_canvas", block=block, template=template, course_title="Test Course",
    )

    assert ok is True
    assert sizes_used[0] != "1536x1024"


# ---------------------------------------------------------------------------
# Visual-generation-density fix (agents.prompts.WRITER_SYSTEM): a writer now
# instructed to name a multi-faceted topic's real facets (working principle,
# governing law, characteristic output, energy conversion, ...) in its own
# `image_prompt`. These tests exercise the OTHER half of that fix - the
# downstream prompt-assembly pipeline (build_prompt/TEXTBOOK_ILLUSTRATION_
# GUIDANCE's own multi-panel rule) genuinely carries a facet-rich prompt
# through intact rather than trimming or diluting it, and does not inflate a
# genuinely simple, single-facet prompt. There is no mocked LLM call here -
# WRITER_SYSTEM is prompt TEXT, not code - so these simulate what a
# well-instructed writer's own `image_prompt` output now looks like (the
# same AC generator worked example WRITER_SYSTEM itself now gives) and
# confirm the rest of the pipeline treats it correctly; see
# test_diagram_service.py for the instruction-text-level regression guards.
# ---------------------------------------------------------------------------

_FACET_RICH_AC_GENERATOR_PROMPT = (
    "A textbook working-principle diagram of an AC generator (alternator), covering its real "
    "facets: (1) the apparatus itself - a rectangular coil rotating between a north (N) and "
    "south (S) pole magnet, connected via slip rings and carbon brushes to an external circuit; "
    "(2) the governing law - Faraday's law of electromagnetic induction; (3) its characteristic "
    "output - the resulting sinusoidal voltage/current waveform over time; (4) the energy "
    "conversion involved - mechanical rotation converted into electrical energy."
)


def test_a_facet_rich_writer_prompt_survives_build_prompt_completely_intact():
    """Every real facet a well-instructed writer names (per WRITER_SYSTEM's
    new AC generator worked example) must reach the final generation prompt
    untouched - the whole point of enriching `image_prompt` upstream is
    wasted if the facets get trimmed or diluted downstream."""
    template = load_template("technical")
    block = _image_block(
        illustration_style="textbook",
        prompt=_FACET_RICH_AC_GENERATOR_PROMPT,
        expected_labels=["N pole", "S pole", "Coil", "Slip rings", "Carbon brushes"],
    )
    prompt = ImageService.build_prompt(block, template, "Electromagnetic Induction")
    assert _FACET_RICH_AC_GENERATOR_PROMPT in prompt
    # The multi-panel composition rule must also be present - this is what
    # lets the model actually turn 4 named facets into 4 real panels.
    assert "MULTI-PANEL COMPOSITIONS" in prompt
    assert "Use as many panels as the subject genuinely organizes into" in prompt


def test_a_simple_single_facet_prompt_is_not_artificially_expanded():
    """The other half of the same fix: nothing in this pipeline inflates a
    genuinely simple, single-facet description - a plain one-sentence
    writer prompt must reach the final generation prompt byte-for-byte, with
    nothing appended or injected around it. (The fixed style guidance's own
    generic worked example legitimately uses words like "governing law" for
    every textbook request regardless of topic - that's pre-existing, fixed
    boilerplate, not something this fix adds per-topic, so the real
    invariant to check is that the writer's own prompt text is never
    rewritten, not that certain words can never appear anywhere else in the
    assembled prompt.)"""
    template = load_template("technical")
    simple_prompt = "A single plant cell with a visible nucleus and cell wall."
    block = _image_block(illustration_style="textbook", prompt=simple_prompt)
    prompt = ImageService.build_prompt(block, template, "Cell Biology")
    # The writer's own sentence appears exactly once, verbatim - nothing
    # appended directly after it to pad it into multiple facets.
    assert prompt.count(simple_prompt) == 1
    tail = prompt.split(simple_prompt, 1)[1]
    assert tail.strip() == "" or tail.lstrip().startswith("Educational context")


async def test_generate_for_block_skips_wikimedia_and_clears_the_flag_for_a_replace_image(monkeypatch):
    """End-to-end through the real dispatch (`generate_for_block`, not
    `_generate_illustration` directly): `_skip_wikimedia` set by patcher.py's
    `replace_image` handler must (1) actually stop Wikimedia from being
    queried for this generation, and (2) be cleared off the block afterward
    so a later, unrelated regeneration of this same block never silently
    inherits a stale "skip Wikimedia" instruction that wasn't meant for
    it."""
    svc = ImageService()
    search_calls: list[str] = []

    async def fake_search(query, *, limit, settings, transport=None):
        search_calls.append(query)
        return [_wikimedia_candidate()]

    prompts_used: list[str] = []

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        prompts_used.append(prompt)
        return b"png-bytes"

    monkeypatch.setattr(image_service.wikimedia_provider, "search_commons", fake_search)
    svc.settings.enable_wikimedia_images = True
    svc.ai.image = fake_image  # type: ignore[method-assign]

    block = _image_block(
        purpose="Mitosis stages", prompt="a close-up of anaphase", _skip_wikimedia=True,
    )
    ok = await svc.generate_for_block(
        course_id="course_replace_e2e", block=block, template=load_template("technical"), course_title="Biology",
    )

    assert ok is True
    assert search_calls == []
    assert len(prompts_used) == 1
    assert block.content.get("_skip_wikimedia") is False


async def test_generate_for_block_forces_text_free_when_the_diagram_path_fails(monkeypatch):
    """End-to-end through the real dispatch: a diagram block whose structured
    generation fails must fall back to a TEXT-FREE illustration, never the
    unprotected, label-heavy prompt the raster model reliably garbles."""
    svc = ImageService()
    prompts_used: list[str] = []

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        prompts_used.append(prompt)
        return b"png-bytes"

    async def failing_diagram(self, **kwargs):
        return False

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(type(svc.diagrams), "generate_for_block", failing_diagram)

    block = _image_block(
        kind="diagram", diagram_kind="flow_chart",
        purpose="Show the RAG request pipeline", prompt="User query, retrieve, LLM, answer",
    )
    template = load_template("technical")

    ok = await svc.generate_for_block(
        course_id="course_force_text_free_e2e", block=block, template=template, course_title="Test Course"
    )

    assert ok is True
    assert len(prompts_used) == 1
    assert "do not render any text" in prompts_used[0].lower()


async def test_generate_for_block_forces_text_free_when_diagram_generation_is_disabled(monkeypatch):
    """A real, confirmed gap this fixes: `enable_diagram_generation=False`
    used to leave `structured_fallback` at its default `False`, since the
    block never even reached the "generation was attempted and failed"
    branch - so a labelled flowchart-shaped prompt reached the raster model
    completely unprotected. `structured_fallback` must now start True for
    ANY diagram/concept_experience-kind block, before the feature flag is
    even checked."""
    svc = ImageService()
    svc.settings.enable_diagram_generation = False
    prompts_used: list[str] = []

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        prompts_used.append(prompt)
        return b"png-bytes"

    svc.ai.image = fake_image  # type: ignore[method-assign]

    block = _image_block(
        kind="diagram", diagram_kind="flow_chart",
        purpose="Show the RAG request pipeline", prompt="User query, retrieve, LLM, answer",
    )
    template = load_template("technical")

    ok = await svc.generate_for_block(
        course_id="course_flag_off", block=block, template=template, course_title="Test Course"
    )

    assert ok is True
    assert len(prompts_used) == 1
    assert "do not render any text" in prompts_used[0].lower()


async def test_a_persistent_vision_check_exception_withholds_rather_than_shipping_unverified(monkeypatch):
    """Production risk follow-up, Phase 6: a vision-API exception on EVERY
    bounded attempt (not just one that happens to find wrong text) must
    never be silently treated as a pass - proven end-to-end through the real
    `_generate_illustration` call path, not just the low-level
    `_verify_generated_text` unit tests. The confirmed-unverified labelled
    attempt is never published; fallback-cascade root-cause fix: the image
    is withheld rather than shipping a generic, label-free fallback in its
    place."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    async def always_raising_structured(*, schema, **kwargs):
        raise RuntimeError("vision service unavailable")

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", always_raising_structured)

    block = _image_block(illustration_style="textbook", expected_labels=["Nucleus", "Cell wall"])
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_vision_check_down", block=block, template=template, course_title="Biology",
    )

    assert ok is False
    assert block.content.get("generated") is False
    assert block.content.get("path") is None
    # A genuine operational failure (the provider call itself) would still
    # set `error` - the vision CHECK being unavailable is a QA-step problem,
    # not a generation failure, so `error` stays None throughout.
    assert block.content.get("error") is None
    assert block.content.get("text_verified") is None
    assert block.content.get("omitted_after_qa_failure") is True
    findings = block.content.get("visual_qa_findings")
    assert any(f["type"] == "image_relevance_check_error" for f in findings)
    assert any(f["type"] == "image_withheld_after_qa_failure" for f in findings)


async def test_omitted_after_qa_failure_is_set_only_for_a_qa_omission_not_a_technical_failure(monkeypatch):
    """Layout-defect follow-up: `omitted_after_qa_failure` is the narrow,
    explicit signal app.course.document.layout.image_generation_failed uses
    to give a QA-rejected image the compact placeholder instead of a full
    image-sized blank box (a real, confirmed defect: before this field
    existed, a QA omission measured ~382pt instead of ~36-44pt). Must be
    True ONLY for a confirmed QA omission - never for a genuine provider
    failure (which already gets the compact placeholder via `error` being
    set, a separate, pre-existing mechanism this field must not duplicate
    or interfere with)."""
    svc = ImageService()

    async def failing_image(*, prompt, size=None, phase="image", provider=None):
        raise RuntimeError("provider is down")

    svc.ai.image = failing_image  # type: ignore[method-assign]

    block = _image_block(purpose="Something unrelated to any provider policy")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_technical_failure_not_qa_omission", block=block, template=template,
        course_title="Test Course",
    )

    assert ok is False
    assert block.content.get("error") == "provider is down"
    assert block.content.get("omitted_after_qa_failure") is False


async def test_omitted_after_qa_failure_is_cleared_by_a_later_successful_regeneration(monkeypatch):
    """The mirror case: a block that failed QA on one attempt (flag set
    True, no path) and is later regenerated successfully must not carry the
    stale flag forward - that would wrongly shrink a now-VALID image's
    reserved layout space. `merge_content`'s shallow-merge contract means
    this has to be set explicitly on the success path, the same reasoning
    already established for `visual_qa_findings`'s own stale-entry
    filtering."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    async def always_clean(*, schema, **kwargs):
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    svc.ai.structured = always_clean  # type: ignore[method-assign]

    # Simulate a block left over from an earlier, failed QA omission.
    block = _image_block(
        purpose="A clean, on-topic illustration", omitted_after_qa_failure=True, generated=False, path=None,
    )
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_regeneration_clears_stale_flag", block=block, template=template,
        course_title="Test Course",
    )

    assert ok is True
    assert block.content.get("path", "").endswith(".png")
    assert block.content.get("omitted_after_qa_failure") is False


async def test_a_qa_failure_does_not_break_generate_missing_or_course_text(monkeypatch):
    """Phase 7/8: course text must survive a visual's QA failure (and,
    fallback-cascade root-cause fix, the image being withheld rather than
    replaced with a generic fallback), and it must not crash the broader
    `generate_missing` batch path (real production entry point, not just
    `_generate_illustration` called directly)."""
    from app.schemas.document import CourseDocument, Page

    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    async def always_off_topic(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck(on_topic=False, on_topic_detail="unrelated scene")
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", always_off_topic)

    paragraph = Block(type=BlockType.PARAGRAPH, content={"text": "Mitochondria are the powerhouse of the cell."})
    image_block = _image_block(purpose="A labelled diagram of a mitochondrion")
    document = CourseDocument(
        document_id="d", course_id="course_omission_preserves_text", course_title="Biology",
        template_id="technical", pages=[Page(blocks=[paragraph, image_block])],
    )
    template = load_template("technical")

    count = await svc.generate_missing(document=document, template=template)

    assert count == 0  # withheld, not a successful generation - and the batch still completes cleanly
    assert image_block.content.get("generated") is False
    assert image_block.content.get("path") is None
    assert image_block.content.get("omitted_after_qa_failure") is True
    # Course text is completely unaffected by the adjacent image's omission.
    assert paragraph.content["text"] == "Mitochondria are the powerhouse of the cell."


# ---------------------------------------------------------------------------
# Chapter/section context propagation (see chapter_section_context) - the
# confirmed root cause: `build_prompt` used to accept `course_title` but
# never use it, so an image request could carry NO deterministic
# chapter/subject signal at all if the writer's own free-text `image_prompt`
# happened to be vague.
# ---------------------------------------------------------------------------


def test_context_propagates_subject_chapter_and_section_into_the_final_prompt():
    template = load_template("technical")
    block = _image_block(illustration_style="section_intro")
    prompt = ImageService.build_prompt(
        block, template, "Advanced Python",
        chapter_title="Decorators and Functional Tools", section_title="Learning Objectives",
    )
    assert "Advanced Python" in prompt
    assert "Decorators and Functional Tools" in prompt
    assert "Learning Objectives" in prompt
    assert "never render any of this as visible text" in prompt


def test_context_is_omitted_cleanly_when_not_available():
    """No chapter/section known (e.g. a block outside any chapter) must never
    produce a dangling "Chapter: " with nothing after it."""
    template = load_template("technical")
    block = _image_block()
    prompt = ImageService.build_prompt(block, template, "")
    assert "Chapter:" not in prompt
    assert "Section:" not in prompt
    assert "Course:" not in prompt


def test_a_generic_writer_prompt_still_carries_real_chapter_context():
    """The exact failure mode this fixes: the writer left `image_prompt`
    blank, so `draft_to_content`'s own fallback put a generic section
    heading ("Learning Objectives") into `purpose` - previously the ONLY
    subject signal the image model ever saw. The deterministic context line
    must still carry the REAL chapter/subject regardless."""
    template = load_template("technical")
    block = _image_block(illustration_style="section_intro", prompt="", purpose="Learning Objectives")
    prompt = ImageService.build_prompt(
        block, template, "Advanced Python",
        chapter_title="Preparing Your Development Environment", section_title="Learning Objectives",
    )
    assert "Preparing Your Development Environment" in prompt
    assert "Advanced Python" in prompt


def test_different_chapters_produce_different_prompts_for_identical_block_content():
    """Chapter isolation: the SAME generic block content must still resolve
    to a different final prompt per chapter, so a learner can't end up with
    what is structurally "the same visual request" for two unrelated topics."""
    template = load_template("technical")
    block = _image_block(illustration_style="section_intro", prompt="", purpose="Learning Objectives")
    python_prompt = ImageService.build_prompt(
        block, template, "Advanced Python", chapter_title="Decorators", section_title="Learning Objectives",
    )
    biology_prompt = ImageService.build_prompt(
        block, template, "Human Biology", chapter_title="Photosynthesis", section_title="Learning Objectives",
    )
    assert python_prompt != biology_prompt
    assert "Decorators" in python_prompt and "Decorators" not in biology_prompt
    assert "Photosynthesis" in biology_prompt and "Photosynthesis" not in python_prompt


def test_chapter_section_context_walks_the_document_in_order():
    """Unit test for the helper itself: each block gets the nearest
    preceding level-1 heading as its chapter and the nearest preceding
    heading of any other level as its section - a new chapter heading resets
    the current section back to blank."""
    from app.schemas.document import CourseDocument, Page

    blocks = [
        Block(type=BlockType.HEADING, content={"text": "Chapter 1: Python Basics", "level": 1}),
        Block(type=BlockType.HEADING, content={"text": "Learning Objectives", "level": 2}),
        (img1 := _image_block()),
        Block(type=BlockType.HEADING, content={"text": "Concept", "level": 2}),
        (img2 := _image_block()),
        Block(type=BlockType.HEADING, content={"text": "Chapter 2: Functions", "level": 1}),
        (img3 := _image_block()),
    ]
    document = CourseDocument(
        document_id="d", course_id="c", course_title="Advanced Python", template_id="technical",
        pages=[Page(blocks=blocks)],
    )
    context = chapter_section_context(document)
    assert context[img1.id] == ("Chapter 1: Python Basics", "Learning Objectives", "", "")
    assert context[img2.id] == ("Chapter 1: Python Basics", "Concept", "", "")
    # Chapter 2's own heading resets the section back to blank - no stale
    # section title leaking across a chapter boundary.
    assert context[img3.id] == ("Chapter 2: Functions", "", "", "")


def test_key_concept_is_found_even_when_the_objectives_block_comes_after_the_image():
    """A real, confirmed pattern in generated course data: a section_intro
    image sits BEFORE the chapter's own `learning_objectives` block, not
    after it - a naive "nearest preceding" walk (like chapter/section
    title) would miss it entirely for that image. `key_concept` must still
    resolve it, since it's collected over the whole chapter, not just what
    came before a given block."""
    from app.schemas.blocks import BlockType as BT
    from app.schemas.document import CourseDocument, Page

    blocks = [
        Block(type=BT.HEADING, content={"text": "Newton's Laws of Motion", "level": 1}),
        Block(type=BT.HEADING, content={"text": "Learning Objectives", "level": 2}),
        (img := _image_block(illustration_style="section_intro")),
        Block(
            type=BT.LEARNING_OBJECTIVES,
            content={"items": ["Explain how force relates to acceleration for a fixed mass"]},
        ),
    ]
    document = CourseDocument(
        document_id="d", course_id="c", course_title="Physics Fundamentals", template_id="technical",
        pages=[Page(blocks=blocks)],
    )
    context = chapter_section_context(document)
    assert context[img.id] == (
        "Newton's Laws of Motion", "Learning Objectives",
        "Explain how force relates to acceleration for a fixed mass", "",
    )


def test_source_excerpt_gathers_the_whole_sections_prose_both_before_and_after_the_image():
    """Hard requirement (Canonical Visual Spec milestone): source-grounding
    verification must not incorrectly flag a true claim just because it
    wasn't in the one paragraph immediately before the image - the whole
    section's real prose must be available, regardless of document order
    relative to the image block itself."""
    from app.schemas.blocks import BlockType as BT
    from app.schemas.document import CourseDocument, Page

    blocks = [
        Block(type=BT.HEADING, content={"text": "Thermodynamics", "level": 1}),
        Block(type=BT.HEADING, content={"text": "The First Law", "level": 2}),
        Block(type=BT.PARAGRAPH, content={"text": "Energy cannot be created or destroyed."}),
        (img := _image_block()),
        # This sentence comes AFTER the image in document order - must still
        # be included in img's own source_excerpt.
        Block(type=BT.PARAGRAPH, content={"text": "The total internal energy change equals Q minus W."}),
        Block(type=BT.HEADING, content={"text": "The Second Law", "level": 2}),
        # A DIFFERENT section's prose must NOT leak into img's excerpt.
        Block(type=BT.PARAGRAPH, content={"text": "Entropy of an isolated system never decreases."}),
    ]
    document = CourseDocument(
        document_id="d", course_id="c", course_title="Physics", template_id="technical",
        pages=[Page(blocks=blocks)],
    )
    context = chapter_section_context(document)
    excerpt = context[img.id][3]
    assert "Energy cannot be created or destroyed" in excerpt
    assert "total internal energy change equals Q minus W" in excerpt
    assert "Entropy" not in excerpt


def test_source_excerpt_is_empty_when_the_section_has_no_real_prose():
    from app.schemas.blocks import BlockType as BT
    from app.schemas.document import CourseDocument, Page

    blocks = [
        Block(type=BT.HEADING, content={"text": "Chapter", "level": 1}),
        (img := _image_block()),
    ]
    document = CourseDocument(
        document_id="d", course_id="c", course_title="Course", template_id="technical",
        pages=[Page(blocks=blocks)],
    )
    context = chapter_section_context(document)
    assert context[img.id][3] == ""


def test_key_concept_falls_back_to_summary_key_takeaways_when_no_objectives_exist():
    from app.schemas.blocks import BlockType as BT
    from app.schemas.document import CourseDocument, Page

    blocks = [
        Block(type=BT.HEADING, content={"text": "Cellular Respiration", "level": 1}),
        (img := _image_block()),
        Block(type=BT.SUMMARY, content={"key_takeaways": ["Mitochondria convert glucose and oxygen into ATP"]}),
    ]
    document = CourseDocument(
        document_id="d", course_id="c", course_title="Human Biology", template_id="technical",
        pages=[Page(blocks=blocks)],
    )
    context = chapter_section_context(document)
    assert context[img.id][2] == "Mitochondria convert glucose and oxygen into ATP"


def test_key_concept_flows_into_the_final_prompt():
    template = load_template("technical")
    block = _image_block(illustration_style="section_intro", prompt="", purpose="")
    prompt = ImageService.build_prompt(
        block, template, "Physics Fundamentals",
        chapter_title="Newton's Laws of Motion", section_title="Concept",
        key_concept="Explain how force relates to acceleration for a fixed mass",
    )
    assert "This chapter teaches: Explain how force relates to acceleration for a fixed mass" in prompt


# ---------------------------------------------------------------------------
# Priority-based image-generation prompt budget (see this module's own
# "image-generation prompt budget" section) - replaces a flat
# join-then-`[:MAX_PROMPT_CHARS]`-slice that could silently cut the tail off
# the fixed style guidance, CRITICAL FRAMING RULE included, with no signal
# anything was lost. Covers both the unit-level building blocks
# (`_shorten_to_budget`, `_assemble_prompt_with_priority`,
# `_validate_prompt_assembly`) and `build_prompt` itself under the worst-
# case inputs a real course can produce.
# ---------------------------------------------------------------------------


def test_shorten_to_budget_leaves_short_text_untouched():
    assert _shorten_to_budget("short text", 100) == "short text"


def test_shorten_to_budget_never_cuts_mid_word():
    text = "The quick brown fox jumps over the lazy dog. " * 50
    for limit in (10, 37, 60, 120, 400):
        shortened = _shorten_to_budget(text, limit)
        assert len(shortened) <= limit
        core = shortened.replace(" [...shortened for length]", "")
        # Every word in what survives is a complete word from the source -
        # a bare slice would routinely leave a fragment like "jum" or "laz".
        for word in core.split():
            assert word in text.split() or word in (".", "")


def test_shorten_to_budget_prefers_a_sentence_boundary():
    text = "First sentence is here. Second sentence follows. Third one too."
    shortened = _shorten_to_budget(text, 60)
    assert shortened.startswith("First sentence is here.")
    assert "Second" not in shortened


def test_shorten_to_budget_always_marks_that_something_was_cut():
    text = "word " * 200
    shortened = _shorten_to_budget(text, 50)
    assert "[...shortened for length]" in shortened
    assert len(shortened) <= 50


def test_shorten_to_budget_handles_a_budget_too_small_for_the_marker():
    # The marker itself is longer than the budget - must not crash or
    # return something longer than requested.
    assert len(_shorten_to_budget("anything at all", 5)) <= 5


def test_assemble_prompt_priority_1_always_included_in_full():
    """The one hard invariant: however large Priority 2/3 content is,
    Priority 1 is never shortened or dropped."""
    p1_text = "CRITICAL RULE: " + ("x" * 500)
    segments = [
        _PromptSegment("style", p1_text, priority=1),
        _PromptSegment("labels", "y" * 2000, priority=2),
        _PromptSegment("context", "z" * 2000, priority=3),
        _PromptSegment("writer_prompt", "w" * 50_000, priority=3),
    ]
    result = _assemble_prompt_with_priority(segments, budget=1000)
    assert p1_text in result.prompt
    assert result.mandatory_content_intact is True
    assert result.total_chars <= max(1000, len(p1_text) + 2)  # P1 alone may legitimately exceed a tiny budget


def test_assemble_prompt_priority_3_is_the_only_tier_shortened():
    p1_text = "fixed style rules"
    p2_text = "expected labels: A, B, C"
    p3_long = "writer prompt " * 2000
    segments = [
        _PromptSegment("style", p1_text, priority=1),
        _PromptSegment("labels", p2_text, priority=2),
        _PromptSegment("writer_prompt", p3_long, priority=3),
    ]
    result = _assemble_prompt_with_priority(segments, budget=500)
    assert p1_text in result.prompt
    assert p2_text in result.prompt
    assert "writer_prompt" in result.segments_shortened
    assert result.total_chars <= 500


def test_assemble_prompt_priority_2_degrades_by_dropping_whole_segments():
    """Under real pressure, Priority 2 is shortened by dropping whole
    segments from the end of the list - never a mid-label cut."""
    p1_text = "x" * 50
    segments = [
        _PromptSegment("style", p1_text, priority=1),
        _PromptSegment("label_1", "LABEL_ONE", priority=2),
        _PromptSegment("label_2", "LABEL_TWO", priority=2),
        _PromptSegment("label_3", "LABEL_THREE", priority=2),
    ]
    result = _assemble_prompt_with_priority(segments, budget=70)
    assert p1_text in result.prompt
    # Whatever Priority 2 content survived is a COMPLETE segment, never a
    # fragment like "LABEL_TH".
    for name in ("label_1", "label_2", "label_3"):
        if name not in result.segments_dropped:
            seg_text = {"label_1": "LABEL_ONE", "label_2": "LABEL_TWO", "label_3": "LABEL_THREE"}[name]
            assert seg_text in result.prompt


def test_assemble_prompt_empty_segments_are_dropped_cleanly():
    segments = [
        _PromptSegment("style", "the style rules", priority=1),
        _PromptSegment("labels", "", priority=2),
        _PromptSegment("context", "", priority=3),
    ]
    result = _assemble_prompt_with_priority(segments)
    assert result.prompt == "the style rules"
    assert result.segments_shortened == ()
    assert result.segments_dropped == ()


def test_assemble_prompt_mandatory_content_intact_flag():
    """The pathological, structurally-near-impossible case: Priority 1
    content alone already exceeds the budget. Must still be returned in
    full (never partially), with the flag set so the caller can see it."""
    huge_p1 = "CRITICAL FRAMING RULE: " + ("x" * 10_000)
    segments = [_PromptSegment("style", huge_p1, priority=1)]
    result = _assemble_prompt_with_priority(segments, budget=100)
    assert result.prompt == huge_p1  # never partially dropped
    assert result.mandatory_content_intact is False


def test_validate_prompt_assembly_detects_a_missing_marker():
    result = PromptAssemblyResult(
        prompt="some prompt with no critical marker",
        total_chars=10, budget=100,
        segments_shortened=(), segments_dropped=(), mandatory_content_intact=True,
    )
    missing = _validate_prompt_assembly(result, style="textbook")
    assert missing == ["CRITICAL FRAMING RULE"]


def test_validate_prompt_assembly_passes_when_the_marker_is_present():
    result = PromptAssemblyResult(
        prompt="... CRITICAL FRAMING RULE: every element must ...",
        total_chars=10, budget=100,
        segments_shortened=(), segments_dropped=(), mandatory_content_intact=True,
    )
    assert _validate_prompt_assembly(result, style="textbook") == []


def test_provider_limit_is_verified_and_the_budget_stays_safely_inside_it():
    """MAI_IMAGE_MAX_PROMPT_TOKENS is Microsoft's own documented limit for
    the MAI image generations API `prompt` field (see this module's own
    citation) - not a guess. PROMPT_CHAR_BUDGET must stay comfortably
    inside the character-equivalent ceiling that implies, even under the
    module's own deliberately pessimistic chars-per-token ratio."""
    assert MAI_IMAGE_MAX_PROMPT_TOKENS == 32_000
    theoretical_char_ceiling = MAI_IMAGE_MAX_PROMPT_TOKENS * _CONSERVATIVE_CHARS_PER_TOKEN
    assert PROMPT_CHAR_BUDGET < theoretical_char_ceiling
    # Comfortably, not just technically - real headroom, not a near-miss.
    assert PROMPT_CHAR_BUDGET <= theoretical_char_ceiling / 4


# --- build_prompt under worst-case real-world inputs ------------------------

_MAX_TITLE = "T" * 500  # far past _CONTEXT_FIELD_CHAR_CAP - exercises its own existing per-field cap
_VERY_LONG_WRITER_PROMPT = (
    "A richly detailed scene showing every component of the apparatus in sequence. " * 400
)  # ~32,000 characters - deliberately larger than the entire old 4500-char budget on its own
_MANY_LABELS = [f"Label_{i}" for i in range(80)]


def test_build_prompt_normal_length_titles_no_shortening_needed():
    template = load_template("technical")
    block = _image_block(illustration_style="textbook", expected_labels=["n1", "n2", "theta_i"])
    prompt = ImageService.build_prompt(
        block, template, "Ray Optics",
        chapter_title="Reflection and Refraction", section_title="Core Concepts",
        key_concept="Derive Snell's law from Fermat's principle",
    )
    assert "CRITICAL FRAMING RULE" in prompt
    assert "Ray Optics" in prompt
    assert "Reflection and Refraction" in prompt


def test_build_prompt_maximum_length_titles_critical_rule_survives():
    template = load_template("technical")
    block = _image_block(illustration_style="textbook", expected_labels=["n1", "n2"])
    prompt = ImageService.build_prompt(
        block, template, _MAX_TITLE,
        chapter_title=_MAX_TITLE, section_title=_MAX_TITLE, key_concept=_MAX_TITLE,
    )
    assert "CRITICAL FRAMING RULE" in prompt
    assert TEXTBOOK_ILLUSTRATION_GUIDANCE in prompt  # fully intact, not just the marker


def test_build_prompt_very_long_writer_prompt_critical_rule_survives():
    template = load_template("technical")
    block = _image_block(illustration_style="textbook", prompt=_VERY_LONG_WRITER_PROMPT)
    prompt = ImageService.build_prompt(block, template, "Ray Optics")
    assert "CRITICAL FRAMING RULE" in prompt
    assert TEXTBOOK_ILLUSTRATION_GUIDANCE in prompt
    assert len(prompt) <= PROMPT_CHAR_BUDGET


def test_build_prompt_many_expected_labels_critical_rule_survives():
    template = load_template("technical")
    block = _image_block(illustration_style="textbook", expected_labels=_MANY_LABELS)
    prompt = ImageService.build_prompt(block, template, "Ray Optics")
    assert "CRITICAL FRAMING RULE" in prompt
    assert TEXTBOOK_ILLUSTRATION_GUIDANCE in prompt


def test_build_prompt_combined_worst_case_still_protects_mandatory_content():
    """Every stressor at once: maximum-length titles, a ~32,000-character
    writer prompt, and 80 expected labels - combined, this is roughly 7x
    larger than the entire old 4500-char budget on its own. The CRITICAL
    FRAMING RULE, and the complete style guidance it belongs to, must
    still survive in full."""
    template = load_template("technical")
    block = _image_block(
        illustration_style="textbook",
        prompt=_VERY_LONG_WRITER_PROMPT,
        expected_labels=_MANY_LABELS,
    )
    prompt = ImageService.build_prompt(
        block, template, _MAX_TITLE,
        chapter_title=_MAX_TITLE, section_title=_MAX_TITLE, key_concept=_MAX_TITLE,
    )
    assert "CRITICAL FRAMING RULE" in prompt
    assert TEXTBOOK_ILLUSTRATION_GUIDANCE in prompt
    assert len(prompt) <= PROMPT_CHAR_BUDGET


def test_build_prompt_combined_worst_case_for_every_illustration_style():
    """The same stress test, for the two other styles - each has its own
    mandatory marker (STRICT NO-TEXT RULE for both) that must survive the
    same combined pressure."""
    template = load_template("technical")
    for style, guidance in (
        ("section_intro", SECTION_INTRO_ILLUSTRATION_GUIDANCE),
        ("", DEFAULT_ILLUSTRATION_GUIDANCE),
    ):
        block = _image_block(illustration_style=style, prompt=_VERY_LONG_WRITER_PROMPT)
        prompt = ImageService.build_prompt(
            block, template, _MAX_TITLE,
            chapter_title=_MAX_TITLE, section_title=_MAX_TITLE, key_concept=_MAX_TITLE,
        )
        assert "STRICT NO-TEXT RULE" in prompt
        assert guidance in prompt
        assert len(prompt) <= PROMPT_CHAR_BUDGET


def test_build_prompt_never_exceeds_the_provider_verified_budget():
    """Scenario 6 from this fix's own brief: a prompt whose raw combined
    inputs are FAR larger than the budget must still come out at or under
    it - the structural guarantee `_assemble_prompt_with_priority` exists
    to provide, not just a hope that inputs stay small."""
    template = load_template("technical")
    absurd_prompt = "x" * 200_000
    block = _image_block(illustration_style="textbook", prompt=absurd_prompt, expected_labels=_MANY_LABELS * 5)
    prompt = ImageService.build_prompt(
        block, template, _MAX_TITLE,
        chapter_title=_MAX_TITLE, section_title=_MAX_TITLE, key_concept=_MAX_TITLE,
    )
    assert len(prompt) <= PROMPT_CHAR_BUDGET
    # And that budget itself stays safely inside the real, verified
    # provider limit - see test_provider_limit_is_verified_... above.
    assert PROMPT_CHAR_BUDGET <= MAI_IMAGE_MAX_PROMPT_TOKENS * _CONSERVATIVE_CHARS_PER_TOKEN


def test_build_prompt_logs_an_error_if_a_mandatory_marker_ever_goes_missing(monkeypatch):
    """Defence in depth: if a future edit ever mis-tags Priority 1 content
    (or deletes the marker text itself), `build_prompt` must not silently
    ship the broken prompt - it logs loudly instead (this module's own
    "never fail the whole course" convention applied to prompt validation,
    not swallowed silently)."""
    import app.services.image_service as image_service_module

    errors: list[str] = []
    monkeypatch.setattr(
        image_service_module.log, "error", lambda msg, *args, **kwargs: errors.append(msg % args)
    )
    monkeypatch.setattr(
        image_service_module, "TEXTBOOK_ILLUSTRATION_GUIDANCE",
        "a style guidance block with no framing marker at all",
    )
    template = load_template("technical")
    block = _image_block(illustration_style="textbook")
    ImageService.build_prompt(block, template, "Course Title")
    assert any("missing markers" in message for message in errors)


class _FakeAI:
    def __init__(self, *, is_mock: bool) -> None:
        self.is_mock = is_mock

    async def image(self, *, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    async def structured(self, *, schema, **kwargs):
        # These tests exercise provider selection / mock-vs-real recording,
        # not vision-based QA - a clean schema default (no detected text,
        # on_topic/genuinely_educational both True) lets the no-text/
        # relevance checks every illustration now goes through pass
        # uneventfully, rather than raising AttributeError (this stub never
        # had a real `.structured`) and being caught as an inconclusive
        # vision-check failure by the fail-closed publication gate
        # (production risk follow-up) - which would otherwise omit the
        # image here for a reason unrelated to what each test actually
        # checks.
        return schema()


async def test_mock_generation_is_recorded_as_mock_not_silently_as_real():
    svc = ImageService(ai=_FakeAI(is_mock=True))
    block = _image_block()
    template = load_template("technical")
    ok = await svc._generate_illustration(
        course_id="course_mock_mode", block=block, template=template, course_title="Test Course",
    )
    assert ok is True
    assert block.content["generation_mode"] == "mock"


async def test_real_generation_is_recorded_as_real():
    svc = ImageService(ai=_FakeAI(is_mock=False))
    block = _image_block()
    template = load_template("technical")
    ok = await svc._generate_illustration(
        course_id="course_real_mode", block=block, template=template, course_title="Test Course",
    )
    assert ok is True
    assert block.content["generation_mode"] == "real"


# ---------------------------------------------------------------------------
# textbook-style illustrations override the configured image provider - see
# Settings.textbook_image_provider's own docstring for the real, confirmed
# comparison this is based on (the configured default missed/garbled labels
# on 2 of 3 real topics; the override provider got every label right on all
# 3), so label-carrying textbook illustrations never inherit a weaker
# default just because that's what decorative illustrations are set to use.
# ---------------------------------------------------------------------------


async def test_a_legitimate_anatomy_textbook_illustration_still_generates_normally():
    """Hard requirement for the visual-generation policy fix: none of the
    structured-diagram-fallback changes in this fix may weaken or restrict a
    genuine textbook-style illustration request (anatomy, chemistry,
    physics, geography, mechanical/technical illustrations, molecular
    structures). This is `kind == "illustration"` end to end (never touches
    `DiagramService` at all), with real expected-label text verification,
    exercised through the real `ImageService.generate_for_block` entrypoint,
    not just `_generate_illustration` in isolation."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    svc.ai.image = fake_image  # type: ignore[method-assign]
    svc._verify_generated_text = _no_missing_labels  # type: ignore[method-assign]
    block = _image_block(
        kind="illustration",
        illustration_style="textbook",
        purpose="Show the layered structure of human skin: epidermis, dermis, hypodermis.",
        caption="Layers of human skin.",
        expected_labels=["Epidermis", "Dermis", "Hypodermis"],
    )
    template = load_template("technical")

    ok = await svc.generate_for_block(
        course_id="course_anatomy_textbook", block=block, template=template, course_title="Human Biology",
    )

    assert ok is True
    assert block.content.get("generated") is True
    assert block.content.get("path") is not None
    assert block.content.get("error") is None
    assert not block.content.get("visual_qa_findings")


async def test_textbook_illustration_uses_the_textbook_image_provider_override():
    settings = get_settings().model_copy(
        update={"image_provider": "azure", "textbook_image_provider": "openai"}
    )
    svc = ImageService(ai=_FakeAI(is_mock=False), settings=settings)
    seen_providers = []

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        seen_providers.append(provider)
        return b"png-bytes"

    svc.ai.image = fake_image  # type: ignore[method-assign]
    block = _image_block(illustration_style="textbook")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_textbook_provider", block=block, template=template, course_title="Test Course",
    )
    assert ok is True
    assert seen_providers == ["openai"]


async def test_textbook_illustration_defaults_to_azure_openai_not_gpt_image_1():
    """The migration this test guards: `textbook_image_provider`'s own
    DEFAULT (no override at all) must resolve to "azure_openai" - Azure's
    hosted GPT-Image-2.5-Sunburst - not fall through to the OpenAI
    gpt-image-1 path (retired) or stay on the earlier "azure_mai" default
    (MAI-Image-2.6 was measurably less reliable at precise text in this
    project's own test - see Settings.textbook_image_provider's own
    docstring). Unrelated illustrations are unaffected (see the next
    test) - only this category's default changed."""
    settings = get_settings().model_copy(update={"image_provider": "openai"})
    assert settings.textbook_image_provider == "azure_openai"  # the new default
    svc = ImageService(ai=_FakeAI(is_mock=False), settings=settings)
    seen_providers = []

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        seen_providers.append(provider)
        return b"png-bytes"

    svc.ai.image = fake_image  # type: ignore[method-assign]
    block = _image_block(illustration_style="textbook")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_default_textbook_provider", block=block, template=template, course_title="Test Course",
    )
    assert ok is True
    assert seen_providers == ["azure_openai"]


async def test_non_textbook_illustration_does_not_override_the_provider():
    """Regression guard: the override is scoped to `illustration_style ==
    "textbook"` only - a decorative/section_intro illustration must keep
    using whatever the configured default is (None here means "use
    settings.image_provider", not a forced override)."""
    settings = get_settings().model_copy(
        update={"image_provider": "azure", "textbook_image_provider": "openai"}
    )
    svc = ImageService(ai=_FakeAI(is_mock=False), settings=settings)
    seen_providers = []

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        seen_providers.append(provider)
        return b"png-bytes"

    svc.ai.image = fake_image  # type: ignore[method-assign]
    block = _image_block()  # no illustration_style set
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_default_provider", block=block, template=template, course_title="Test Course",
    )
    assert ok is True
    assert seen_providers == [None]


async def test_section_intro_and_default_style_illustrations_default_to_azure_flux_not_gpt_image_1():
    """gpt-image-1 is no longer used anywhere by default - the OpenAI
    account's image-generation credit ran out. `image_provider` (what every
    section_intro/default-style illustration resolves to, since they never
    set the textbook override) now defaults to "azure" (FLUX.2-flex), not
    "openai". These categories don't need MAI-Image-2.6's text-rendering
    strength (section_intro enforces a strict no-text rule), so the cheaper
    FLUX.2-flex provider is the right default for them specifically."""
    settings = get_settings()
    assert settings.image_provider == "azure"
    svc = ImageService(ai=_FakeAI(is_mock=False), settings=settings)
    seen_providers = []

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        seen_providers.append(provider)
        return b"png-bytes"

    svc.ai.image = fake_image  # type: ignore[method-assign]
    template = load_template("technical")

    for style in ("section_intro", ""):
        block = _image_block(illustration_style=style) if style else _image_block()
        ok = await svc._generate_illustration(
            course_id="course_unaffected_styles", block=block, template=template, course_title="Test Course",
        )
        assert ok is True
    # None == "use settings.image_provider" (azure) - never forced to
    # azure_openai (textbook-only) or openai (no longer the default anywhere).
    assert seen_providers == [None, None]


# ---------------------------------------------------------------------------
# ImageService._detect_extension / saved-asset extension - the real,
# reported bug: Azure's FLUX.2-flex (see azure_image_provider.py) returns
# JPEG-encoded bytes, but every illustration used to be saved under a
# hardcoded ".png" regardless of its actual encoding. OpenAI's gpt-image-1
# already reliably returns PNG, so its own behaviour is unaffected either
# way - these tests confirm that explicitly too.
# ---------------------------------------------------------------------------


def test_detect_extension_identifies_png():
    assert ImageService._detect_extension(_real_image_bytes("PNG")) == "png"


def test_detect_extension_identifies_jpeg_as_jpg():
    assert ImageService._detect_extension(_real_image_bytes("JPEG")) == "jpg"


def test_detect_extension_identifies_webp():
    assert ImageService._detect_extension(_real_image_bytes("WEBP")) == "webp"


def test_detect_extension_falls_back_to_png_for_unrecognised_bytes():
    assert ImageService._detect_extension(b"not a real image at all") == "png"


async def test_jpeg_bytes_from_the_provider_are_saved_with_a_jpg_extension():
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return _real_image_bytes("JPEG")

    svc.ai.image = fake_image  # type: ignore[method-assign]
    block = _image_block()
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_jpeg_extension", block=block, template=template, course_title="Test Course"
    )

    assert ok is True
    assert block.content["path"].endswith(".jpg")
    assert not block.content["path"].endswith(".png")


async def test_png_bytes_from_the_provider_are_still_saved_with_a_png_extension():
    """The existing, still-correct OpenAI behaviour - unchanged."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return _real_image_bytes("PNG")

    svc.ai.image = fake_image  # type: ignore[method-assign]
    block = _image_block()
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_png_extension", block=block, template=template, course_title="Test Course"
    )

    assert ok is True
    assert block.content["path"].endswith(".png")


async def test_webp_bytes_from_the_provider_are_saved_with_a_webp_extension():
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return _real_image_bytes("WEBP")

    svc.ai.image = fake_image  # type: ignore[method-assign]
    block = _image_block()
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_webp_extension", block=block, template=template, course_title="Test Course"
    )

    assert ok is True
    assert block.content["path"].endswith(".webp")


async def test_unrecognised_bytes_fall_back_to_png_without_crashing_generation():
    """Matches the existing error-handling contract: a format this module
    can't identify must never abort the block (the same "never block on
    metadata" philosophy `_dimensions` already follows) - it ships under
    the long-standing, still-safe ".png" default instead."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"this is not a decodable image format"

    svc.ai.image = fake_image  # type: ignore[method-assign]
    block = _image_block()
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_corrupt_extension", block=block, template=template, course_title="Test Course"
    )

    assert ok is True
    assert block.content["generated"] is True
    assert block.content["error"] is None
    assert block.content["path"].endswith(".png")


async def test_the_original_bytes_are_saved_unchanged_not_re_encoded():
    """Extension detection must only INSPECT the bytes, never re-encode
    them - the saved file's own bytes must be byte-for-byte identical to
    what the provider returned."""
    svc = ImageService()
    original = _real_image_bytes("JPEG")

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return original

    svc.ai.image = fake_image  # type: ignore[method-assign]
    block = _image_block()
    template = load_template("technical")

    await svc._generate_illustration(
        course_id="course_bytes_unchanged", block=block, template=template, course_title="Test Course"
    )

    saved_path = svc.storage.asset_abs_path("course_bytes_unchanged", block.content["path"])
    assert saved_path.read_bytes() == original


# ---------------------------------------------------------------------------
# Pipeline reliability follow-up: `missing_image_blocks` (an accurate total
# before the batch starts) and `generate_missing`'s `on_progress` callback
# (real per-image progress, persisted as each image finishes - see
# CourseService._finalise's own `_on_image_done`), plus the `_qa_job_id`
# marker VisualReviewService.review_document uses to skip a redundant
# re-check of an image just validated in this same run.
# ---------------------------------------------------------------------------


def test_missing_image_blocks_counts_without_generating_anything():
    from app.schemas.document import CourseDocument, Page

    missing = _image_block(purpose="needs an image")
    already_has_one = _image_block(purpose="already illustrated", path="assets/existing.png")
    document = CourseDocument(
        document_id="d", course_id="course_missing_count", course_title="Biology",
        template_id="technical", pages=[Page(blocks=[missing, already_has_one])],
    )

    targets = ImageService.missing_image_blocks(document)
    assert [b.id for b in targets] == [missing.id]

    forced = ImageService.missing_image_blocks(document, force=True)
    assert {b.id for b in forced} == {missing.id, already_has_one.id}


async def test_generate_missing_on_progress_fires_once_per_image_as_it_finishes():
    """A crash partway through a batch used to lose every image that had
    already succeeded, because nothing fired until the WHOLE batch
    finished. `on_progress` is the hook the caller uses to persist each
    image immediately instead."""
    from app.schemas.document import CourseDocument, Page

    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    svc.ai.image = fake_image  # type: ignore[method-assign]

    block_a = _image_block(purpose="A diagram of photosynthesis")
    block_b = _image_block(purpose="A diagram of respiration")
    document = CourseDocument(
        document_id="d", course_id="course_progress", course_title="Biology",
        template_id="technical", pages=[Page(blocks=[block_a, block_b])],
    )
    template = load_template("technical")

    seen: list[tuple[str, bool]] = []

    async def on_progress(block, ok):
        seen.append((block.id, ok))

    count = await svc.generate_missing(
        document=document, template=template, on_progress=on_progress
    )

    assert count == 2
    assert {block_id for block_id, _ in seen} == {block_a.id, block_b.id}
    assert all(ok for _, ok in seen)


async def test_generate_missing_tags_successful_blocks_with_the_given_job_id():
    from app.schemas.document import CourseDocument, Page

    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    svc.ai.image = fake_image  # type: ignore[method-assign]

    block = _image_block(purpose="A diagram of photosynthesis")
    document = CourseDocument(
        document_id="d", course_id="course_job_tag", course_title="Biology",
        template_id="technical", pages=[Page(blocks=[block])],
    )
    template = load_template("technical")

    await svc.generate_missing(document=document, template=template, job_id="job-123")

    assert block.content.get("_qa_job_id") == "job-123"


# ---------------------------------------------------------------------------
# Wikimedia Commons - first priority, before any AI model (see the approved
# plan at C:\Users\Dell\.claude\plans\linear-wobbling-puppy.md and
# ImageService._try_wikimedia_image's own docstring). Disabled by default for
# the whole suite (conftest.py sets ENABLE_WIKIMEDIA_IMAGES=false, since it's
# a real HTTP call MOCK_OPENAI never covers) - every test below turns it back
# on explicitly via its own Settings override and mocks
# app.services.wikimedia_provider directly (never the real network).
# ---------------------------------------------------------------------------


def _wikimedia_settings(**overrides):
    values = {"enable_wikimedia_images": True}
    values.update(overrides)
    return get_settings().model_copy(update=values)


def _wikimedia_candidate(**overrides) -> WikimediaCandidate:
    values = dict(
        title="File:Mitosis diagram.svg",
        file_page_url="https://commons.wikimedia.org/wiki/File:Mitosis_diagram.svg",
        image_url="https://upload.wikimedia.org/commons/x/Mitosis.svg",
        width=1200,
        height=900,
        mime="image/png",
        license_short_name="CC BY-SA 4.0",
        license_url="https://creativecommons.org/licenses/by-sa/4.0",
        artist="Jane Doe",
        credit_line="Own work",
        license_ok=True,
    )
    values.update(overrides)
    return WikimediaCandidate(**values)


async def test_wikimedia_hit_skips_the_ai_model_entirely(monkeypatch):
    """Scenario 1: a high-quality, English-labelled candidate is found and
    validated - MAI-Image-2.6 (here, the AI stub's own `.image`) must never
    be called at all."""
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=_wikimedia_settings())

    async def fake_search(query, *, limit, settings, transport=None):
        return [_wikimedia_candidate()]

    async def fake_fetch(url, *, settings, transport=None):
        return _real_image_bytes("PNG")

    ai_image_calls: list[str] = []

    async def fake_ai_image(*, prompt, size=None, phase="image", provider=None):
        ai_image_calls.append(prompt)
        return b"png-bytes"

    monkeypatch.setattr(image_service.wikimedia_provider, "search_commons", fake_search)
    monkeypatch.setattr(image_service.wikimedia_provider, "fetch_image_bytes", fake_fetch)
    svc.ai.image = fake_ai_image  # type: ignore[method-assign]

    block = _image_block(purpose="Depicts mitosis stages")
    ok = await svc._generate_illustration(
        course_id="course_wm_hit", block=block, template=load_template("technical"), course_title="Biology",
    )
    assert ok is True
    assert block.content["image_source"] == "wikimedia"
    assert block.content["generation_mode"] == "wikimedia"
    assert block.content["source_url"] == "https://commons.wikimedia.org/wiki/File:Mitosis_diagram.svg"
    assert block.content["license_name"] == "CC BY-SA 4.0"
    assert block.content["wikimedia_title"] == "File:Mitosis diagram.svg"
    assert "Wikimedia Commons" in block.content["attribution_text"]
    assert block.content["path"]
    assert ai_image_calls == []  # the AI model was never invoked


async def test_skip_wikimedia_sends_a_replace_image_prompt_straight_to_the_ai_model(monkeypatch):
    """Root-cause fix: a user's manual `replace_image` request (patcher.py
    sets `_skip_wikimedia=True` whenever that operation isn't an in-place
    edit) must always reach the AI model with their own exact prompt, never
    get silently swapped for a Wikimedia stock photo - even one that would
    otherwise have been a perfectly eligible hit. `fake_search` here WOULD
    return a valid candidate if it were ever called at all; asserting it's
    never called is the real regression guard, not just that the AI model
    also got called."""
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=_wikimedia_settings())

    search_calls: list[str] = []

    async def fake_search(query, *, limit, settings, transport=None):
        search_calls.append(query)
        return [_wikimedia_candidate()]

    ai_image_calls: list[str] = []

    async def fake_ai_image(*, prompt, size=None, phase="image", provider=None):
        ai_image_calls.append(prompt)
        return b"png-bytes"

    monkeypatch.setattr(image_service.wikimedia_provider, "search_commons", fake_search)
    svc.ai.image = fake_ai_image  # type: ignore[method-assign]

    block = _image_block(purpose="Mitosis stages", prompt="a close-up of anaphase with labelled spindle fibers")
    ok = await svc._generate_illustration(
        course_id="course_replace", block=block, template=load_template("technical"), course_title="Biology",
        skip_wikimedia=True,
    )
    assert ok is True
    assert search_calls == []  # Wikimedia was never even queried
    assert len(ai_image_calls) == 1
    assert ai_image_calls[0].strip() != ""
    assert block.content["image_source"] == "generated"


async def test_manual_replace_folds_actionable_prior_findings_into_the_users_prompt(monkeypatch):
    """A manual `replace_image` (skip_wikimedia=True) on a block that
    already carries a confirmed, actionable finding from a prior failed
    attempt must fold that finding's correction into the final prompt -
    appended AFTER the user's own prompt, never replacing or reordering
    it - so the user never has to manually retype what QA already found."""
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=_wikimedia_settings())

    async def fail_if_wikimedia_called(query, *, limit, settings, transport=None):
        raise AssertionError("Wikimedia must not be queried for a manual replace")

    prompts_used: list[str] = []

    async def fake_ai_image(*, prompt, size=None, phase="image", provider=None):
        prompts_used.append(prompt)
        return b"png-bytes"

    monkeypatch.setattr(image_service.wikimedia_provider, "search_commons", fail_if_wikimedia_called)
    svc.ai.image = fake_ai_image  # type: ignore[method-assign]

    block = _image_block(
        purpose="Mitosis stages",
        prompt="a close-up of anaphase with labelled spindle fibers",
        visual_qa_findings=[
            {
                "type": "text_misspelled_or_garbled",
                "detail": "OCR detected 'force', expected 'forces'",
                "resolution": "text_defect_preserved_with_mapping",
            },
        ],
    )
    ok = await svc._generate_illustration(
        course_id="course_replace_fold", block=block, template=load_template("technical"), course_title="Biology",
        skip_wikimedia=True,
    )
    assert ok is True
    assert len(prompts_used) == 1
    final_prompt = prompts_used[0]
    assert "a close-up of anaphase with labelled spindle fibers" in final_prompt
    # The user's own words must appear BEFORE the folded-in correction.
    assert final_prompt.index("a close-up of anaphase") < final_prompt.index("misspelled or garbled")
    assert "OCR detected 'force', expected 'forces'" in final_prompt


async def test_manual_replace_with_no_prior_findings_leaves_the_prompt_untouched(monkeypatch):
    """The mirror case: no prior `visual_qa_findings` at all - the already-
    fixed skip-Wikimedia behaviour from the earlier replace-image fix is
    unaffected, and nothing extra is appended to the user's prompt."""
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=_wikimedia_settings())
    prompts_used: list[str] = []

    async def fake_ai_image(*, prompt, size=None, phase="image", provider=None):
        prompts_used.append(prompt)
        return b"png-bytes"

    svc.ai.image = fake_ai_image  # type: ignore[method-assign]

    block = _image_block(purpose="Mitosis stages", prompt="a close-up of anaphase")
    ok = await svc._generate_illustration(
        course_id="course_replace_no_findings", block=block, template=load_template("technical"),
        course_title="Biology", skip_wikimedia=True,
    )
    assert ok is True
    assert "a close-up of anaphase" in prompts_used[0]
    assert "A previous attempt on this image also" not in prompts_used[0]


async def test_manual_replace_ignores_non_actionable_findings(monkeypatch):
    """A finding type this module doesn't recognise as actionable (here, an
    infrastructure error with nothing concrete to correct, and a chapter-
    level concern that would never actually appear in this list anyway)
    must never be folded in - only a real, fixable defect description
    is."""
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=_wikimedia_settings())
    prompts_used: list[str] = []

    async def fake_ai_image(*, prompt, size=None, phase="image", provider=None):
        prompts_used.append(prompt)
        return b"png-bytes"

    svc.ai.image = fake_ai_image  # type: ignore[method-assign]

    block = _image_block(
        purpose="Mitosis stages",
        prompt="a close-up of anaphase",
        visual_qa_findings=[
            {"type": "image_relevance_check_error", "detail": "vision call failed", "resolution": "x"},
            {"type": "missing_required_block", "detail": "framework section missing", "resolution": "x"},
        ],
    )
    ok = await svc._generate_illustration(
        course_id="course_replace_non_actionable", block=block, template=load_template("technical"),
        course_title="Biology", skip_wikimedia=True,
    )
    assert ok is True
    assert "a close-up of anaphase" in prompts_used[0]
    assert "A previous attempt on this image also" not in prompts_used[0]
    assert "vision call failed" not in prompts_used[0]
    assert "framework section missing" not in prompts_used[0]


async def test_automatic_generation_never_folds_in_prior_findings(monkeypatch):
    """The existing automatic Strategy-A retry loop and ordinary (non-
    replace) generation must be completely unaffected by the fold-in
    feature: with `skip_wikimedia` unset (the default, ordinary path), a
    block's own prior `visual_qa_findings` must never be appended to the
    prompt, even if present - Wikimedia continues to run normally too."""
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=_wikimedia_settings())

    async def fake_search(query, *, limit, settings, transport=None):
        return []

    prompts_used: list[str] = []

    async def fake_ai_image(*, prompt, size=None, phase="image", provider=None):
        prompts_used.append(prompt)
        return b"png-bytes"

    monkeypatch.setattr(image_service.wikimedia_provider, "search_commons", fake_search)
    svc.ai.image = fake_ai_image  # type: ignore[method-assign]

    block = _image_block(
        purpose="Mitosis stages",
        prompt="a close-up of anaphase",
        visual_qa_findings=[
            {
                "type": "text_misspelled_or_garbled",
                "detail": "OCR detected 'force', expected 'forces'",
                "resolution": "text_defect_preserved_with_mapping",
            },
        ],
    )
    ok = await svc._generate_illustration(
        course_id="course_no_replace", block=block, template=load_template("technical"), course_title="Biology",
    )
    assert ok is True
    assert "OCR detected" not in prompts_used[0]
    assert "a close-up of anaphase" in prompts_used[0]


async def test_wikimedia_miss_falls_through_to_the_ai_model(monkeypatch):
    """Scenario 2: no candidates at all - the existing AI path runs exactly
    as it did before this feature existed."""
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=_wikimedia_settings())

    async def fake_search(query, *, limit, settings, transport=None):
        return []

    ai_image_calls: list[str] = []

    async def fake_ai_image(*, prompt, size=None, phase="image", provider=None):
        ai_image_calls.append(prompt)
        return b"png-bytes"

    monkeypatch.setattr(image_service.wikimedia_provider, "search_commons", fake_search)
    svc.ai.image = fake_ai_image  # type: ignore[method-assign]

    block = _image_block(purpose="A never-matched, extremely niche topic")
    ok = await svc._generate_illustration(
        course_id="course_wm_miss", block=block, template=load_template("technical"), course_title="Test Course",
    )
    assert ok is True
    assert block.content["image_source"] == "generated"
    assert block.content["generation_mode"] == "mock"
    assert len(ai_image_calls) == 1


async def test_wikimedia_candidate_with_non_english_labels_is_rejected(monkeypatch):
    """Scenario 3: a relevant candidate exists but its baked-in labels
    aren't English - rejected by the vision QA check, falls back to the AI
    model rather than shipping a non-English-labelled image."""
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=_wikimedia_settings())

    async def fake_search(query, *, limit, settings, transport=None):
        return [_wikimedia_candidate()]

    async def fake_fetch(url, *, settings, transport=None):
        return _real_image_bytes("PNG")

    async def fake_structured(*, schema, **kwargs):
        if schema is WikimediaCandidateCheck:
            return schema(english_labels_only=False, english_labels_detail="Labels are in Hindi, not English.")
        return schema()

    ai_image_calls: list[str] = []

    async def fake_ai_image(*, prompt, size=None, phase="image", provider=None):
        ai_image_calls.append(prompt)
        return b"png-bytes"

    monkeypatch.setattr(image_service.wikimedia_provider, "search_commons", fake_search)
    monkeypatch.setattr(image_service.wikimedia_provider, "fetch_image_bytes", fake_fetch)
    svc.ai.structured = fake_structured  # type: ignore[method-assign]
    svc.ai.image = fake_ai_image  # type: ignore[method-assign]

    block = _image_block(purpose="Depicts mitosis stages")
    ok = await svc._generate_illustration(
        course_id="course_wm_hindi", block=block, template=load_template("technical"), course_title="Biology",
    )
    assert ok is True
    assert block.content["image_source"] == "generated"
    assert len(ai_image_calls) == 1


async def test_wikimedia_category_a_photo_skips_the_source_grounding_check(monkeypatch):
    """Final Implementation hardening pass: an ordinary photograph
    (`information_bearing=False`, the default) must never be held to the
    source-grounding bar at all, even when the course's own text disagrees
    with something incidental - that's explicitly Category B's job, never
    Category A's."""
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=_wikimedia_settings())

    async def fake_search(query, *, limit, settings, transport=None):
        return [_wikimedia_candidate()]

    async def fake_fetch(url, *, settings, transport=None):
        return _real_image_bytes("PNG")

    async def fake_structured(*, schema, **kwargs):
        if schema is WikimediaCandidateCheck:
            return schema(information_bearing=False)
        return schema()

    monkeypatch.setattr(image_service.wikimedia_provider, "search_commons", fake_search)
    monkeypatch.setattr(image_service.wikimedia_provider, "fetch_image_bytes", fake_fetch)
    svc.ai.structured = fake_structured  # type: ignore[method-assign]

    block = _image_block(purpose="A lab bench with an oscilloscope")
    ok = await svc._generate_illustration(
        course_id="course_wm_category_a", block=block, template=load_template("technical"), course_title="Physics",
        source_excerpt="Nothing in this excerpt matters to an ordinary photograph.",
    )
    assert ok is True
    assert block.content["image_source"] == "wikimedia"
    assert block.content["visual_qa_findings"] == []


async def test_wikimedia_category_b_confirmed_contradiction_is_rejected(monkeypatch):
    """Final Implementation hardening pass: an information-bearing
    candidate (a labelled diagram/schematic/periodic table/etc) whose own
    transcribed labels CONTRADICT this course's source text must never be
    published - rejected the same way a non-English-labelled candidate is,
    falling through to the AI model instead."""
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=_wikimedia_settings())

    async def fake_search(query, *, limit, settings, transport=None):
        return [_wikimedia_candidate()]

    async def fake_fetch(url, *, settings, transport=None):
        return _real_image_bytes("PNG")

    async def fake_structured(*, schema, **kwargs):
        if schema is WikimediaCandidateCheck:
            return schema(information_bearing=True, visible_numeric_labels="Si = 28")
        return schema()

    ai_image_calls: list[str] = []

    async def fake_ai_image(*, prompt, size=None, phase="image", provider=None):
        ai_image_calls.append(prompt)
        return b"png-bytes"

    monkeypatch.setattr(image_service.wikimedia_provider, "search_commons", fake_search)
    monkeypatch.setattr(image_service.wikimedia_provider, "fetch_image_bytes", fake_fetch)
    svc.ai.structured = fake_structured  # type: ignore[method-assign]
    svc.ai.image = fake_ai_image  # type: ignore[method-assign]

    block = _image_block(purpose="A periodic table highlighting silicon")
    ok = await svc._generate_illustration(
        course_id="course_wm_category_b_fail", block=block, template=load_template("technical"),
        course_title="Chemistry", source_excerpt="Silicon (Si) has atomic number Si = 14.",
    )
    assert ok is True
    assert block.content["image_source"] == "generated"
    assert len(ai_image_calls) == 1


async def test_wikimedia_category_b_ambiguous_identifier_is_flagged_but_not_rejected(monkeypatch):
    """An information-bearing candidate whose transcribed label only
    conflicts on UNIT (never a confirmed numeric contradiction - see
    numeric_consistency_qa.find_identifier_value_issues' own REVIEW
    contract) must still be used, but with the ambiguity recorded as an
    advisory `visual_qa_findings` entry - never silently treated as
    resolved, and never a hard rejection on a guess."""
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=_wikimedia_settings())

    async def fake_search(query, *, limit, settings, transport=None):
        return [_wikimedia_candidate()]

    async def fake_fetch(url, *, settings, transport=None):
        return _real_image_bytes("PNG")

    async def fake_structured(*, schema, **kwargs):
        if schema is WikimediaCandidateCheck:
            return schema(information_bearing=True, visible_numeric_labels="V1 = 5 ohms")
        return schema()

    monkeypatch.setattr(image_service.wikimedia_provider, "search_commons", fake_search)
    monkeypatch.setattr(image_service.wikimedia_provider, "fetch_image_bytes", fake_fetch)
    svc.ai.structured = fake_structured  # type: ignore[method-assign]

    block = _image_block(purpose="A labelled circuit schematic")
    ok = await svc._generate_illustration(
        course_id="course_wm_category_b_review", block=block, template=load_template("technical"),
        course_title="Electronics", source_excerpt="In this circuit, V1 = 5 volts.",
    )
    assert ok is True
    assert block.content["image_source"] == "wikimedia"
    findings = block.content["visual_qa_findings"]
    assert len(findings) == 1
    assert findings[0]["type"] == "identifier_value_ambiguous_needs_review"
    assert findings[0]["deterministic"] is False


async def test_wikimedia_candidate_below_the_resolution_floor_is_rejected_without_a_vision_call(monkeypatch):
    """Scenario 4 (part 1): a deterministic rejection - too small to be a
    real textbook-quality image - costs zero AI calls; never even
    downloaded."""
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=_wikimedia_settings())

    async def fake_search(query, *, limit, settings, transport=None):
        return [_wikimedia_candidate(width=100, height=80)]

    fetch_calls: list[str] = []

    async def fake_fetch(url, *, settings, transport=None):
        fetch_calls.append(url)
        return _real_image_bytes("PNG")

    async def fake_ai_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    monkeypatch.setattr(image_service.wikimedia_provider, "search_commons", fake_search)
    monkeypatch.setattr(image_service.wikimedia_provider, "fetch_image_bytes", fake_fetch)
    svc.ai.image = fake_ai_image  # type: ignore[method-assign]

    block = _image_block(purpose="Depicts mitosis stages")
    ok = await svc._generate_illustration(
        course_id="course_wm_lowres", block=block, template=load_template("technical"), course_title="Biology",
    )
    assert ok is True
    assert block.content["image_source"] == "generated"
    assert fetch_calls == []  # rejected by the free, deterministic filter - never downloaded


_SAMPLE_SVG = (
    b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg" '
    b'width="800" height="600" viewBox="0 0 800 600">'
    b'<rect width="800" height="600" fill="#fff"/></svg>'
)


async def test_wikimedia_svg_candidate_is_accepted_via_a_rasterised_vision_check(monkeypatch):
    """SVG is a first-class candidate now (not excluded) - a real, confirmed
    check against the live Commons API found most of its best educational
    diagrams are SVG, not JPEG/PNG. The vision model itself can't view raw
    SVG markup, so a rasterised copy (never saved - see
    wikimedia_provider.rasterize_svg_for_vision's own docstring) stands in
    for the vision check only; the ORIGINAL SVG bytes are what actually
    gets saved/served."""
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=_wikimedia_settings())

    async def fake_search(query, *, limit, settings, transport=None):
        return [_wikimedia_candidate(mime="image/svg+xml", width=800, height=600)]

    async def fake_fetch(url, *, settings, transport=None):
        return _SAMPLE_SVG

    rasterize_calls: list[bytes] = []

    async def fake_rasterize(data, *, settings):
        rasterize_calls.append(data)
        return _real_image_bytes("PNG")  # a real decodable image, standing in for the screenshot

    async def fake_ai_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    monkeypatch.setattr(image_service.wikimedia_provider, "search_commons", fake_search)
    monkeypatch.setattr(image_service.wikimedia_provider, "fetch_image_bytes", fake_fetch)
    monkeypatch.setattr(image_service.wikimedia_provider, "rasterize_svg_for_vision", fake_rasterize)
    svc.ai.image = fake_ai_image  # type: ignore[method-assign]

    block = _image_block(purpose="Depicts mitosis stages")
    ok = await svc._generate_illustration(
        course_id="course_wm_svg", block=block, template=load_template("technical"), course_title="Biology",
    )
    assert ok is True
    assert block.content["image_source"] == "wikimedia"
    assert rasterize_calls == [_SAMPLE_SVG]  # the vision check saw a rasterised copy...
    assert block.content["path"].endswith(".svg")  # ...but the ORIGINAL svg is what was saved
    saved_path = svc.storage.asset_abs_path("course_wm_svg", block.content["path"])
    assert saved_path.read_bytes() == _SAMPLE_SVG
    # Dimensions came from the SVG's own markup (width/height), never PIL
    # (which cannot open SVG at all).
    assert block.content["width"] == 800
    assert block.content["height"] == 600


async def test_wikimedia_svg_candidate_falls_back_to_ai_when_rasterisation_fails(monkeypatch):
    """Rasterisation (Playwright not installed, a launch failure, a
    malformed SVG) is best-effort - a failure here skips this one
    candidate exactly like a failed download would, never crashes the
    lookup."""
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=_wikimedia_settings())

    async def fake_search(query, *, limit, settings, transport=None):
        return [_wikimedia_candidate(mime="image/svg+xml", width=800, height=600)]

    async def fake_fetch(url, *, settings, transport=None):
        return _SAMPLE_SVG

    async def fake_rasterize(data, *, settings):
        return None  # rasterisation failed

    ai_image_calls: list[str] = []

    async def fake_ai_image(*, prompt, size=None, phase="image", provider=None):
        ai_image_calls.append(prompt)
        return b"png-bytes"

    monkeypatch.setattr(image_service.wikimedia_provider, "search_commons", fake_search)
    monkeypatch.setattr(image_service.wikimedia_provider, "fetch_image_bytes", fake_fetch)
    monkeypatch.setattr(image_service.wikimedia_provider, "rasterize_svg_for_vision", fake_rasterize)
    svc.ai.image = fake_ai_image  # type: ignore[method-assign]

    block = _image_block(purpose="Depicts mitosis stages")
    ok = await svc._generate_illustration(
        course_id="course_wm_svg_fail", block=block, template=load_template("technical"), course_title="Biology",
    )
    assert ok is True
    assert block.content["image_source"] == "generated"
    assert len(ai_image_calls) == 1


async def test_wikimedia_candidate_with_an_unreusable_license_is_rejected(monkeypatch):
    """Scenario 4 (part 2): a deterministic rejection on licensing - "All
    Rights Reserved" is never usable regardless of visual quality."""
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=_wikimedia_settings())

    async def fake_search(query, *, limit, settings, transport=None):
        return [_wikimedia_candidate(license_short_name="All Rights Reserved", license_ok=False)]

    fetch_calls: list[str] = []

    async def fake_fetch(url, *, settings, transport=None):
        fetch_calls.append(url)
        return _real_image_bytes("PNG")

    async def fake_ai_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    monkeypatch.setattr(image_service.wikimedia_provider, "search_commons", fake_search)
    monkeypatch.setattr(image_service.wikimedia_provider, "fetch_image_bytes", fake_fetch)
    svc.ai.image = fake_ai_image  # type: ignore[method-assign]

    block = _image_block(purpose="Depicts mitosis stages")
    ok = await svc._generate_illustration(
        course_id="course_wm_badlicense", block=block, template=load_template("technical"), course_title="Biology",
    )
    assert ok is True
    assert block.content["image_source"] == "generated"
    assert fetch_calls == []


async def test_wikimedia_picks_the_first_eligible_candidate_that_passes_qa(monkeypatch):
    """Scenario 5: of several search results, the deterministic filter
    excludes the unlicensed one and the first surviving, QA-passing
    candidate is the one actually used."""
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=_wikimedia_settings())
    unlicensed = _wikimedia_candidate(title="File:Unlicensed.png", license_ok=False)
    good = _wikimedia_candidate(title="File:GoodOne.png")

    async def fake_search(query, *, limit, settings, transport=None):
        return [unlicensed, good]

    async def fake_fetch(url, *, settings, transport=None):
        return _real_image_bytes("PNG")

    monkeypatch.setattr(image_service.wikimedia_provider, "search_commons", fake_search)
    monkeypatch.setattr(image_service.wikimedia_provider, "fetch_image_bytes", fake_fetch)

    block = _image_block(purpose="Depicts mitosis stages")
    ok = await svc._generate_illustration(
        course_id="course_wm_multi", block=block, template=load_template("technical"), course_title="Biology",
    )
    assert ok is True
    assert block.content["wikimedia_title"] == "File:GoodOne.png"


async def test_wikimedia_api_failure_falls_back_to_the_ai_model(monkeypatch):
    """Scenario 6: Wikimedia itself errors out - course generation is
    unaffected, the AI model takes over automatically."""
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=_wikimedia_settings())

    async def fake_search(query, *, limit, settings, transport=None):
        raise RuntimeError("Commons is unreachable")

    ai_image_calls: list[str] = []

    async def fake_ai_image(*, prompt, size=None, phase="image", provider=None):
        ai_image_calls.append(prompt)
        return b"png-bytes"

    monkeypatch.setattr(image_service.wikimedia_provider, "search_commons", fake_search)
    svc.ai.image = fake_ai_image  # type: ignore[method-assign]

    block = _image_block(purpose="Depicts mitosis stages")
    ok = await svc._generate_illustration(
        course_id="course_wm_fail", block=block, template=load_template("technical"), course_title="Biology",
    )
    assert ok is True
    assert block.content["image_source"] == "generated"
    assert len(ai_image_calls) == 1


async def test_a_failed_wikimedia_query_does_not_abandon_the_remaining_distinct_queries(monkeypatch):
    """Root-cause fix: a single transient/volume-driven failure on the
    FIRST query (see wikimedia_provider.py's own module docstring on the
    real production 403s this closes) must not give up on Wikimedia
    entirely for this block - the remaining, genuinely different queries
    still each get a real attempt, and a later one succeeding is still
    used instead of falling through to the AI model."""
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=_wikimedia_settings())

    seen_queries: list[str] = []

    async def fake_search(query, *, limit, settings, transport=None):
        seen_queries.append(query)
        if len(seen_queries) == 1:
            raise RuntimeError("simulated transient Wikimedia failure on the first query")
        return [_wikimedia_candidate()]

    async def fake_fetch(url, *, settings, transport=None):
        return _real_image_bytes("PNG")

    async def fail_if_called(*, prompt, size=None, phase="image", provider=None):
        raise AssertionError("the AI model must never be used when a later Wikimedia query succeeds")

    monkeypatch.setattr(image_service.wikimedia_provider, "search_commons", fake_search)
    monkeypatch.setattr(image_service.wikimedia_provider, "fetch_image_bytes", fake_fetch)
    svc.ai.image = fail_if_called  # type: ignore[method-assign]

    block = _image_block(purpose="Depicts mitosis stages")
    ok = await svc._generate_illustration(
        course_id="course_wm_partial_fail", block=block, template=load_template("technical"),
        course_title="Biology", key_concept="Mitosis Stages",
    )
    assert ok is True
    assert block.content["image_source"] == "wikimedia"
    assert len(seen_queries) >= 2  # the first (failed) query didn't stop the second from being tried


def test_wikimedia_concurrency_defaults_to_one_and_is_separate_from_image_concurrency():
    """Root-cause fix: a bursty multi-block concurrent search pattern (up
    to `image_concurrency` simultaneous Commons requests from one IP) was
    itself the actual trigger behind Wikimedia's real production 403s - see
    wikimedia_provider.py's own module docstring. Deliberately kept low and
    independent of image_concurrency."""
    settings = get_settings()
    assert settings.concurrency_for("wikimedia") == 1
    assert settings.concurrency_for("wikimedia") != settings.concurrency_for("image")


async def test_wikimedia_cache_hit_skips_search_and_download(monkeypatch, storage):
    """Scenario 7: an equivalent later request reuses the cached image -
    zero new search/download calls."""
    data = _real_image_bytes("PNG")
    meta = {
        "image_source": "wikimedia",
        "source_url": "https://commons.wikimedia.org/wiki/File:X.png",
        "license_name": "CC BY-SA 4.0",
        "license_url": "https://creativecommons.org/licenses/by-sa/4.0",
        "attribution_text": "Jane Doe — CC BY-SA 4.0, via Wikimedia Commons",
        "wikimedia_title": "File:X.png",
    }
    storage.save_wikimedia_cache_entry("depicts mitosis stages", data, meta, extension="png")

    svc = ImageService(ai=_FakeAI(is_mock=True), settings=_wikimedia_settings(), storage=storage)
    search_calls: list[str] = []

    async def fake_search(query, *, limit, settings, transport=None):
        search_calls.append(query)
        return []

    monkeypatch.setattr(image_service.wikimedia_provider, "search_commons", fake_search)

    block = _image_block(purpose="Depicts mitosis stages")
    ok = await svc._generate_illustration(
        course_id="course_wm_cache", block=block, template=load_template("technical"), course_title="Biology",
    )
    assert ok is True
    assert block.content["image_source"] == "wikimedia"
    assert block.content["wikimedia_title"] == "File:X.png"
    assert search_calls == []  # cache hit - never even searched


class _FakeAIRejectingCachedCandidate(_FakeAI):
    """Like `_FakeAI`, but fails ONLY the `WikimediaCandidateCheck` schema
    (as if the cached image doesn't actually suit THIS course's own brief) -
    every other structured call (text-free/relevance checks on whatever the
    fallback path generates afterward) still gets `_FakeAI`'s normal,
    uneventful passing default, so only the cache re-validation itself is
    under test."""

    async def structured(self, *, schema, **kwargs):
        if schema is WikimediaCandidateCheck:
            return schema(on_topic=False, on_topic_detail="Shows an unrelated diagram for this course's brief.")
        return await super().structured(schema=schema, **kwargs)


async def test_wikimedia_cache_hit_still_relevant_to_this_course_is_served_normally(monkeypatch, storage):
    """Root-cause fix (cross-course cache safety audit): a cache hit is now
    re-validated against THIS course's own brief before being served - the
    common case (the cached image genuinely still fits) must keep working
    exactly as before, just with one extra, passing re-validation call."""
    data = _real_image_bytes("PNG")
    meta = {
        "image_source": "wikimedia",
        "source_url": "https://commons.wikimedia.org/wiki/File:X.png",
        "license_name": "CC BY-SA 4.0",
        "license_url": "https://creativecommons.org/licenses/by-sa/4.0",
        "attribution_text": "Jane Doe — CC BY-SA 4.0, via Wikimedia Commons",
        "wikimedia_title": "File:X.png",
    }
    storage.save_wikimedia_cache_entry("depicts mitosis stages", data, meta, extension="png")

    svc = ImageService(ai=_FakeAI(is_mock=True), settings=_wikimedia_settings(), storage=storage)
    search_calls: list[str] = []

    async def fake_search(query, *, limit, settings, transport=None):
        search_calls.append(query)
        return []

    monkeypatch.setattr(image_service.wikimedia_provider, "search_commons", fake_search)

    block = _image_block(purpose="Depicts mitosis stages")
    ok = await svc._generate_illustration(
        course_id="course_wm_cache_fresh", block=block, template=load_template("technical"), course_title="Biology",
    )
    assert ok is True
    assert block.content["image_source"] == "wikimedia"
    assert block.content["wikimedia_title"] == "File:X.png"
    assert search_calls == []  # still relevant - served from cache, never re-searched


async def test_wikimedia_cache_hit_irrelevant_to_a_different_course_falls_through_to_a_fresh_search(
    monkeypatch, storage
):
    """Root-cause fix (cross-course cache safety audit): this cache is
    course-INDEPENDENT (see `storage.wikimedia_cache_dir`'s own docstring) -
    a later, unrelated course whose query happens to normalise to the exact
    same cache key must NOT be served that image on faith just because the
    bytes were already fetched once for a different course's brief. A
    cache hit that fails re-validation against THIS course's own brief must
    fall through to the ordinary fresh-search path (the same one a genuine
    cache miss already uses), not silently serve the stale image."""
    data = _real_image_bytes("PNG")
    meta = {
        "image_source": "wikimedia",
        "source_url": "https://commons.wikimedia.org/wiki/File:X.png",
        "license_name": "CC BY-SA 4.0",
        "license_url": "https://creativecommons.org/licenses/by-sa/4.0",
        "attribution_text": "Jane Doe — CC BY-SA 4.0, via Wikimedia Commons",
        "wikimedia_title": "File:X.png",
    }
    storage.save_wikimedia_cache_entry("depicts mitosis stages", data, meta, extension="png")

    svc = ImageService(ai=_FakeAIRejectingCachedCandidate(is_mock=True), settings=_wikimedia_settings(), storage=storage)
    search_calls: list[str] = []

    async def fake_search(query, *, limit, settings, transport=None):
        search_calls.append(query)
        return []  # the fresh search also finds nothing suitable here - not what's under test

    monkeypatch.setattr(image_service.wikimedia_provider, "search_commons", fake_search)

    block = _image_block(purpose="Depicts mitosis stages")
    ok = await svc._generate_illustration(
        course_id="course_wm_cache_stale", block=block, template=load_template("technical"), course_title="Biology",
    )
    assert ok is True
    # Rejected the stale cached image instead of serving it...
    assert block.content["image_source"] != "wikimedia"
    # ...and actually fell through to a real fresh search, same as a genuine miss.
    assert search_calls == ["Depicts mitosis stages"]


async def test_wikimedia_is_never_tried_for_a_section_intro_illustration(monkeypatch):
    """A section-intro illustration's own fixed-crop resize only ever
    applies to an AI-generated image today - keeping that path unchanged is
    the lowest-risk scoping choice (see the approved plan)."""
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=_wikimedia_settings())
    search_calls: list[str] = []

    async def fake_search(query, *, limit, settings, transport=None):
        search_calls.append(query)
        return [_wikimedia_candidate()]

    async def fake_ai_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    monkeypatch.setattr(image_service.wikimedia_provider, "search_commons", fake_search)
    svc.ai.image = fake_ai_image  # type: ignore[method-assign]

    block = _image_block(purpose="Depicts mitosis stages", illustration_style="section_intro")
    ok = await svc._generate_illustration(
        course_id="course_wm_section_intro", block=block, template=load_template("technical"), course_title="Biology",
    )
    assert ok is True
    assert block.content["image_source"] == "generated"
    assert search_calls == []  # Wikimedia was never even consulted


def test_a_wikimedia_sourced_block_with_a_path_is_skipped_as_already_generated():
    """Scenario 9: resume/dedup already works for free - `missing_image_
    blocks`'s existing `block.content.get("path")` gate treats a Wikimedia-
    sourced block exactly like an AI-generated one."""
    from app.schemas.document import CourseDocument, Page

    block = _image_block(purpose="Depicts mitosis stages")
    block.content["path"] = "assets/image_001.png"
    block.content["image_source"] = "wikimedia"
    document = CourseDocument(
        document_id="d", course_id="course_resume_wm", course_title="Biology",
        template_id="technical", pages=[Page(blocks=[block])],
    )
    assert ImageService.missing_image_blocks(document) == []


# ---------------------------------------------------------------------------
# Replace Image root-cause fix: genuine image-to-image editing for raster
# illustrations (ImageService._edit_illustration / AIClient.image_edit).
# See app.course.document.patcher's own `_pending_edit` contract: set only
# when an illustration block already has a real picture on disk and is
# staying `kind: "illustration"`.
# ---------------------------------------------------------------------------


def _editable_illustration_block(svc, course_id, **overrides):
    """An illustration block whose `path` points to a REAL saved asset -
    `_edit_illustration` reads this exact file off disk, so a test exercising
    it (not just mocking storage) needs a genuine saved file, not a bare
    string."""
    relative = svc.storage.save_asset(course_id, _real_image_bytes("PNG"), extension="png")
    content = {
        "kind": "illustration",
        "prompt": "fix the overlapping numbers and correct the mathematical symbols",
        "path": relative,
        "asset_id": relative.rsplit("/", 1)[-1],
        "generated": True,
        "width": 64,
        "height": 64,
        "_pending_edit": True,
        **overrides,
    }
    return Block(type=BlockType.IMAGE, content=content), relative


async def test_pending_edit_sends_the_original_image_bytes_to_image_edit():
    """The core requirement: the EXISTING picture's real bytes reach
    `AIClient.image_edit`, not merely a text description of it."""
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=get_settings())
    block, relative = _editable_illustration_block(svc, "course_edit_bytes")
    expected_bytes = svc.storage.asset_abs_path("course_edit_bytes", relative).read_bytes()

    calls: list[dict] = []

    async def fake_image_edit(*, prompt, image, size=None, phase="image", provider=None):
        calls.append({"prompt": prompt, "image": image})
        return _real_image_bytes("PNG")

    svc.ai.image_edit = fake_image_edit  # type: ignore[method-assign]

    ok = await svc.generate_for_block(
        course_id="course_edit_bytes", block=block, template=load_template("technical"), course_title="Course",
    )
    assert ok is True
    assert len(calls) >= 1
    assert calls[0]["image"] == expected_bytes


async def test_pending_edit_sends_the_complete_correction_prompt():
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=get_settings())
    correction = (
        "Correct all mathematical symbols, fix overlapping labels, improve spacing, "
        "preserve the original objects and overall composition, and make the image "
        "professionally designed."
    )
    block, _ = _editable_illustration_block(svc, "course_edit_prompt", prompt=correction)

    calls: list[dict] = []

    async def fake_image_edit(*, prompt, image, size=None, phase="image", provider=None):
        calls.append({"prompt": prompt})
        return _real_image_bytes("PNG")

    svc.ai.image_edit = fake_image_edit  # type: ignore[method-assign]

    await svc.generate_for_block(
        course_id="course_edit_prompt", block=block, template=load_template("technical"), course_title="Course",
    )
    # Every clause of the user's multi-part instruction reaches the provider -
    # never silently dropped by truncation or a conflicting default.
    assert correction in calls[0]["prompt"]


async def test_pending_edit_success_replaces_the_asset_and_clears_the_flag():
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=get_settings())
    block, original_relative = _editable_illustration_block(svc, "course_edit_success")
    edited_bytes = _real_image_bytes("PNG")

    async def fake_image_edit(*, prompt, image, size=None, phase="image", provider=None):
        return edited_bytes

    svc.ai.image_edit = fake_image_edit  # type: ignore[method-assign]

    ok = await svc.generate_for_block(
        course_id="course_edit_success", block=block, template=load_template("technical"), course_title="Course",
    )
    assert ok is True
    assert block.content["generated"] is True
    assert block.content["error"] is None
    assert block.content["_pending_edit"] is False
    assert block.content["path"]
    saved = svc.storage.asset_abs_path("course_edit_success", block.content["path"]).read_bytes()
    assert saved == edited_bytes


async def test_pending_edit_success_clears_stale_findings_from_the_old_picture():
    """Root-cause fix (real course audit, doc_132d5e838e34): a successful
    edit produces a genuinely new picture - the OLD `visual_qa_findings`
    (relevance/OCR/source-grounding judgments about the PREVIOUS image's
    pixels, from before this edit) must not linger and keep wrongly
    blocking approval forever over a picture that no longer exists. No
    `expected_labels` here, so nothing is re-checked - `text_verified`
    correctly stays `None` (nothing to honestly claim either way), while
    the stale findings are still cleared."""
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=get_settings())
    block, _ = _editable_illustration_block(
        svc, "course_edit_clears_stale",
        visual_qa_findings=[
            {
                "type": "text_misspelled_or_garbled",
                "detail": "OCR detected 'force', expected 'forces'",
                "resolution": "text_defect_preserved_with_mapping",
                "deterministic": True,
            },
        ],
    )

    async def fake_image_edit(*, prompt, image, size=None, phase="image", provider=None):
        return _real_image_bytes("PNG")

    svc.ai.image_edit = fake_image_edit  # type: ignore[method-assign]

    ok = await svc.generate_for_block(
        course_id="course_edit_clears_stale", block=block, template=load_template("technical"), course_title="Course",
    )
    assert ok is True
    assert block.content["visual_qa_findings"] == []
    assert block.content["text_verified"] is None


async def test_pending_edit_success_with_clean_labels_marks_text_verified_true():
    """When this edit DOES have declared labels to check and the result is
    clean (first attempt, no retry needed), `text_verified` is honestly set
    to `True` - a real, fresh signal this path genuinely checked, not a
    leftover from before the edit."""
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=get_settings())
    block, _ = _editable_illustration_block(
        svc, "course_edit_labels_clean", expected_labels=["Force", "Voltage"],
        visual_qa_findings=[{"type": "off_topic_image", "detail": "stale", "resolution": "x"}],
    )

    async def fake_image_edit(*, prompt, image, size=None, phase="image", provider=None):
        return _real_image_bytes("PNG")

    svc.ai.image_edit = fake_image_edit  # type: ignore[method-assign]

    async def clean_text_check(image: bytes, expected_labels: list[str]) -> list[str]:
        return []

    svc._verify_generated_text = clean_text_check  # type: ignore[method-assign]

    ok = await svc.generate_for_block(
        course_id="course_edit_labels_clean", block=block, template=load_template("technical"), course_title="Course",
    )
    assert ok is True
    assert block.content["text_verified"] is True
    assert block.content["visual_qa_findings"] == []


async def test_pending_edit_success_with_persistently_wrong_labels_marks_text_verified_false():
    """The retry's OWN final result must be re-checked, not assumed fixed -
    if the label is STILL wrong after the one bounded retry, `text_
    verified` must honestly be `False` (re-triggering quality_framework's
    existing `image_text_unverified` finding, which reads this field
    directly - never a stale `visual_qa_findings` entry doing that job
    instead)."""
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=get_settings())
    block, _ = _editable_illustration_block(svc, "course_edit_labels_still_wrong", expected_labels=["Force"])

    async def fake_image_edit(*, prompt, image, size=None, phase="image", provider=None):
        return _real_image_bytes("PNG")

    svc.ai.image_edit = fake_image_edit  # type: ignore[method-assign]

    async def always_missing(image: bytes, expected_labels: list[str]) -> list[str]:
        return list(expected_labels)

    svc._verify_generated_text = always_missing  # type: ignore[method-assign]

    ok = await svc.generate_for_block(
        course_id="course_edit_labels_still_wrong", block=block, template=load_template("technical"), course_title="Course",
    )
    assert ok is True
    assert block.content["text_verified"] is False
    assert block.content["visual_qa_findings"] == []


async def test_pending_edit_failure_never_calls_text_to_image_generation():
    """The strict requirement: on an edit failure, the system must NEVER
    silently fall back to a fresh, unrelated text-to-image generation."""
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=get_settings())
    block, _ = _editable_illustration_block(svc, "course_edit_fail")

    async def failing_image_edit(*, prompt, image, size=None, phase="image", provider=None):
        raise AIServiceError("simulated provider edit failure")

    async def fail_if_called(*, prompt, size=None, phase="image", provider=None):
        raise AssertionError("text-to-image generation must never be used as a silent fallback for a failed edit")

    svc.ai.image_edit = failing_image_edit  # type: ignore[method-assign]
    svc.ai.image = fail_if_called  # type: ignore[method-assign]

    ok = await svc.generate_for_block(
        course_id="course_edit_fail", block=block, template=load_template("technical"), course_title="Course",
    )
    assert ok is False
    assert "simulated provider edit failure" in block.content["error"]


async def test_pending_edit_failure_preserves_the_original_image_untouched():
    """The original image must remain in place and valid until a successful
    replacement is ready - never cleared, never silently lost."""
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=get_settings())
    block, original_relative = _editable_illustration_block(svc, "course_edit_preserve")
    original_bytes = svc.storage.asset_abs_path("course_edit_preserve", original_relative).read_bytes()

    async def failing_image_edit(*, prompt, image, size=None, phase="image", provider=None):
        raise AIServiceError("simulated provider edit failure")

    svc.ai.image_edit = failing_image_edit  # type: ignore[method-assign]

    ok = await svc.generate_for_block(
        course_id="course_edit_preserve", block=block, template=load_template("technical"), course_title="Course",
    )
    assert ok is False
    assert block.content["path"] == original_relative
    assert block.content["generated"] is True  # unchanged from before the failed edit
    still_on_disk = svc.storage.asset_abs_path("course_edit_preserve", block.content["path"]).read_bytes()
    assert still_on_disk == original_bytes


async def test_pending_edit_with_a_missing_source_file_fails_clearly_without_calling_the_provider():
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=get_settings())
    block = Block(
        type=BlockType.IMAGE,
        content={
            "kind": "illustration", "prompt": "fix X", "path": "assets/does_not_exist.png",
            "generated": True, "_pending_edit": True,
        },
    )

    async def fail_if_called(*, prompt, image, size=None, phase="image", provider=None):
        raise AssertionError("the provider must never be called when the source image can't be read")

    svc.ai.image_edit = fail_if_called  # type: ignore[method-assign]

    ok = await svc.generate_for_block(
        course_id="course_edit_missing_file", block=block, template=load_template("technical"), course_title="Course",
    )
    assert ok is False
    assert "Could not read" in block.content["error"]


async def test_pending_edit_disabled_by_flag_falls_through_to_fresh_generation():
    """`enable_image_editing=False` reproduces the pre-this-feature
    behaviour exactly: a fresh text-to-image generation, not a failure.
    Also covers a real gap this feature's own fix had to close: this fresh
    generation was STILL triggered by a user's explicit `replace_image`
    request (`_pending_edit` is only ever set by that handler) even though
    the operator-level flag routed it here instead of `_edit_illustration`
    - it must still skip Wikimedia rather than risk swapping the user's
    own prompt for an unrelated stock photo, exactly like the ordinary
    `_skip_wikimedia` branch does."""
    settings = get_settings()
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=settings)
    block, _ = _editable_illustration_block(svc, "course_edit_disabled")

    async def fail_if_edit_called(*, prompt, image, size=None, phase="image", provider=None):
        raise AssertionError("image_edit must never be called while the feature flag is off")

    generate_calls: list[str] = []

    async def fake_generate(*, prompt, size=None, phase="image", provider=None):
        generate_calls.append(prompt)
        return _real_image_bytes("PNG")

    search_calls: list[str] = []

    async def fake_search(query, *, limit, settings, transport=None):
        search_calls.append(query)
        return [_wikimedia_candidate()]

    svc.ai.image_edit = fail_if_edit_called  # type: ignore[method-assign]
    svc.ai.image = fake_generate  # type: ignore[method-assign]
    monkeypatch_target = image_service.wikimedia_provider
    original_search = monkeypatch_target.search_commons
    monkeypatch_target.search_commons = fake_search
    settings.enable_image_editing = False
    try:
        ok = await svc.generate_for_block(
            course_id="course_edit_disabled", block=block, template=load_template("technical"), course_title="Course",
        )
    finally:
        settings.enable_image_editing = True
        monkeypatch_target.search_commons = original_search
    assert ok is True
    assert len(generate_calls) >= 1
    assert search_calls == []  # Wikimedia was never queried for this replace request
    assert block.content["_pending_edit"] is False
    assert block.content.get("_skip_wikimedia") is False  # read and cleared, not left stale


async def test_only_the_selected_block_is_affected_by_an_edit():
    """A successful edit must never touch any OTHER block's content."""
    svc = ImageService(ai=_FakeAI(is_mock=True), settings=get_settings())
    block, _ = _editable_illustration_block(svc, "course_edit_scoped")
    other_block = _image_block(purpose="An unrelated illustration")
    other_snapshot = dict(other_block.content)

    async def fake_image_edit(*, prompt, image, size=None, phase="image", provider=None):
        return _real_image_bytes("PNG")

    svc.ai.image_edit = fake_image_edit  # type: ignore[method-assign]

    ok = await svc.generate_for_block(
        course_id="course_edit_scoped", block=block, template=load_template("technical"), course_title="Course",
    )
    assert ok is True
    assert other_block.content == other_snapshot


# --- audience/style propagation (uploaded templates were never read for
# image/diagram generation - only for the pre-creation audience-compatibility
# gate and the writer's own TEXT prompt; `template` was already in scope in
# `build_prompt` but `template.audience`/`template.image_guidance` were never
# actually read there) --------------------------------------------------------


def test_build_prompt_reflects_a_young_learner_templates_own_audience_and_style():
    young_template = load_template("technical").model_copy(
        update={
            "audience": "Children aged 6 to 11 (Class 1 to 5)",
            "image_guidance": "Simple shapes, bright friendly colors, large readable text.",
        }
    )
    block = _image_block(illustration_style="textbook")
    prompt = ImageService.build_prompt(block, young_template, "Course Title")
    assert "Children aged 6 to 11" in prompt
    assert "Simple shapes, bright friendly colors" in prompt
    assert "firm requirement" in prompt.lower()
    assert 'audience = "children aged 6 to 11' in prompt.lower()


def test_build_prompt_reflects_a_different_templates_own_distinct_audience_and_style():
    """Never a hardcoded audience branch - two different templates' own free
    text must both show up verbatim and differ from each other."""
    professional_template = load_template("technical").model_copy(
        update={
            "audience": "Senior researchers and advanced practitioners",
            "image_guidance": "Precise technical notation, muted professional palette.",
        }
    )
    block = _image_block(illustration_style="textbook")
    prompt = ImageService.build_prompt(block, professional_template, "Course Title")
    assert "Senior researchers and advanced practitioners" in prompt
    assert "Precise technical notation, muted professional palette" in prompt
    assert "Children aged 6 to 11" not in prompt


def test_build_prompt_with_no_template_audience_or_style_is_unchanged():
    """Backward compatibility: a template that states neither `audience` nor
    `image_guidance` (every built-in template has no `audience` - see
    audience_gate.py's own docstring - but `technical`/`non_technical` DO
    have their own `image_guidance`, so both must be explicitly blanked here
    to test the true "nothing to say" case) must produce exactly the prompt
    this app already produced before this fix - no new, empty "firm
    requirement" guidance line appended."""
    template = load_template("technical").model_copy(update={"audience": "", "image_guidance": ""})
    block = _image_block(illustration_style="textbook")
    prompt = ImageService.build_prompt(block, template, "Course Title")
    assert "firm requirement" not in prompt.lower()


def test_build_prompt_with_a_built_in_templates_real_image_guidance_but_no_audience():
    """The realistic, actually-common case: a built-in template states a
    real `image_guidance` but no `audience` at all - only the style half of
    the new guidance line should appear, never an empty "audience: " clause."""
    template = load_template("technical")
    assert not (template.audience or "").strip()
    assert (template.image_guidance or "").strip()
    block = _image_block(illustration_style="textbook")
    prompt = ImageService.build_prompt(block, template, "Course Title")
    assert "firm requirement" in prompt.lower()
    assert 'audience = "' not in prompt.lower()
    assert "style requirement = " in prompt.lower()


def test_build_prompt_audience_guidance_applies_to_every_illustration_style():
    """The propagation must be universal (textbook, section_intro, and the
    default/decorative style alike) - not just the main labelled path."""
    template = load_template("technical").model_copy(update={"audience": "Retirees new to technology"})
    for style in ("textbook", "section_intro", ""):
        block = _image_block(illustration_style=style) if style else _image_block()
        prompt = ImageService.build_prompt(block, template, "Course Title")
        assert "Retirees new to technology" in prompt


def test_build_prompt_template_guidance_is_directive_not_merely_descriptive():
    """Strengthening follow-up: the first version of this line was mild,
    passively-worded context - a real side-by-side generation showed only a
    moderate difference. The instruction must now be a firm, explicit
    DIRECTIVE to actively derive and apply visual decisions - and the
    translation guidance must stay generic (describing HOW to adapt in
    general terms), never a hardcoded audience-category branch, so it works
    for any uploaded template's own wording."""
    template = load_template("technical").model_copy(update={"audience": "Retired hobbyists"})
    block = _image_block(illustration_style="textbook")
    prompt = ImageService.build_prompt(block, template, "Course Title")
    assert "firm requirement" in prompt.lower()
    assert "deliberately and visibly" in prompt.lower()
    assert "noticeably simpler" in prompt.lower()
    assert "noticeably more precise" in prompt.lower()
    # The generic translation sentences describe HOW to adapt, never WHO -
    # the specific audience string appears only once, in the quoted
    # template text itself, never repeated inside the generic guidance.
    assert prompt.lower().count("retired hobbyists") == 1


def test_safety_fallback_prompt_includes_template_audience_and_style():
    prompt = ImageService._safety_fallback_prompt(
        course_title="Course",
        chapter_title="Chapter",
        section_title="Section",
        key_concept="",
        block_topic="A rejected illustration",
        template_audience="Children aged 6 to 11 (Class 1 to 5)",
        template_image_guidance="Simple shapes, bright friendly colors.",
    )
    assert "Children aged 6 to 11" in prompt
    assert "Simple shapes, bright friendly colors" in prompt


def test_safety_fallback_prompt_with_no_template_audience_is_unchanged():
    """Backward compatibility: omitting the new kwargs entirely (as every
    pre-existing caller/test in this file does) must produce byte-identical
    output to before this fix."""
    prompt = ImageService._safety_fallback_prompt(
        course_title="Course", chapter_title="Chapter", section_title="Section",
        key_concept="", block_topic="A rejected illustration",
    )
    assert "this course's own template specifies" not in prompt.lower()


# --- conditional-shipping policy (image-approval-friction fix) -------------
# Case numbering below matches the 7 required cases from the task: (1) clean
# pass, (2) correct-but-decorative ships flagged, (3) minor text defect with
# clear meaning ships flagged (already covered by the pre-existing Strategy D
# tests - `test_persistently_misspelled_but_scientifically_sound_textbook_
# image_ships_flagged_not_withheld` and its siblings - not duplicated here),
# (4) incorrect formula/scientific relationship still withholds, (5) garbled
# CRITICAL (textbook) label still withholds, (6) completely off-topic still
# withholds, (7) multiple failed attempts then a usable candidate (Best
# Candidate Image Tracking interaction).

async def test_case1_a_scientifically_sound_textbook_image_ships_clean(monkeypatch):
    """Case 1: a clean pass is completely unaffected by this fix - no
    finding of either kind, no change in behaviour."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck()
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="A correct, clean apparatus diagram", illustration_style="textbook")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_case1", block=block, template=template, course_title="Physics",
    )

    assert ok is True
    assert block.content.get("visual_qa_findings") == []


async def test_case2_a_correct_but_decorative_illustration_ships_flagged(monkeypatch):
    """Case 2: `genuinely_educational=False` ALONE (correct, on-topic, not
    contradicting anything - just reads as decorative rather than richly
    pedagogical) ships, flagged, per the user's own explicit worked example."""
    svc = ImageService()
    image_calls = {"n": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        image_calls["n"] += 1
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck(
                genuinely_educational=False,
                educational_detail="correct subject, but reads as a generic product shot",
            )
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="A decorative-but-accurate scene")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_case2", block=block, template=template, course_title="Physics",
    )

    assert ok is True
    assert image_calls["n"] == 3
    assert block.content.get("omitted_after_qa_failure") is False
    findings = block.content.get("visual_qa_findings")
    assert any(
        f["type"] == "decorative_not_educational" and f["resolution"] == "image_shipped_with_quality_flag"
        for f in findings
    )


async def test_case4_a_contradicted_scientific_claim_always_withholds(monkeypatch):
    """Case 4 (incorrect formula/scientific relationship, as expressed via
    `contradicts_source_text` - the actual boolean this pipeline's vision
    check uses to flag a misleading/factually-wrong depiction, e.g. a
    misleading meter reading): always critical, always withholds, even
    when a non-critical cosmetic issue is ALSO present on the same
    candidate (proving the two are never conflated into one pass/fail)."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck(
                contradicts_source_text=True,
                contradicts_source_text_detail="shows a 12V reading where the text states 120V was measured",
                genuinely_educational=False,  # a co-occurring NON-critical finding
            )
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="A meter reading during a measurement")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_case4", block=block, template=template, course_title="Electrical Measurement",
    )

    assert ok is False
    assert block.content.get("omitted_after_qa_failure") is True
    findings = block.content.get("visual_qa_findings")
    assert not any(f["resolution"] == "image_shipped_with_quality_flag" for f in findings)
    types = {f["type"] for f in findings}
    assert {"contradicts_source_text", "decorative_not_educational", "image_withheld_after_qa_failure"} == types


async def test_case5_a_garbled_critical_textbook_label_always_withholds(monkeypatch):
    """Case 5: garbled/illegible CRITICAL labels - declared content on a
    `textbook` image - always withhold. Duplicate of the dedicated test
    above, kept here under the case-numbering the task asked for, for a
    quick cross-reference."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck(
                labels_legible=False, labels_legible_detail="the voltage and current labels overlap",
            )
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="A labelled circuit diagram", illustration_style="textbook")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_case5", block=block, template=template, course_title="Circuits",
    )

    assert ok is False
    assert block.content.get("omitted_after_qa_failure") is True


async def test_case6_a_completely_off_topic_image_always_withholds(monkeypatch):
    """Case 6: completely off-topic is always critical, always withholds -
    unaffected by this fix."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck(on_topic=False, on_topic_detail="shows an unrelated kitchen scene")
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="A diagram of a specific chemical reaction")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_case6", block=block, template=template, course_title="Chemistry",
    )

    assert ok is False
    assert block.content.get("omitted_after_qa_failure") is True


async def test_case7_best_candidate_tracking_prefers_a_later_clean_attempt_over_cosmetic_earlier_ones(
    monkeypatch,
):
    """Case 7: multiple failed attempts (all cosmetic) followed by a
    genuinely clean candidate - Best Candidate Image Tracking must still
    select the clean one (rank (0,0) beats (0,1)), and since the FINAL
    decision runs on the selected candidate alone, the clean pick ships
    with zero findings - proving the new ship-with-flag path and Best
    Candidate Image Tracking compose correctly rather than fighting."""
    svc = ImageService()
    attempts = {"n": 0}

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        attempts["n"] += 1
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            if attempts["n"] < 3:
                return ImageRelevanceCheck(
                    genuinely_educational=False, educational_detail="reads as decorative",
                )
            return ImageRelevanceCheck()  # the 3rd (final) attempt is fully clean
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="An apparatus diagram")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_case7", block=block, template=template, course_title="Physics",
    )

    assert ok is True
    assert attempts["n"] == 3
    assert block.content.get("visual_qa_findings") == []


async def test_conditional_shipping_policy_applies_identically_on_the_azure_openai_textbook_path(monkeypatch):
    """Identical policy semantics for the Azure-hosted GPT-Image-2.5-Sunburst
    textbook path (`is_textbook=True` -> `provider = settings.
    textbook_image_provider`, "azure_openai") as for the default FLUX path
    below - one shared decision point (`_scientific_check_failed`'s
    classification inside `_generate_illustration`), never two parallel
    implementations. (`provider` is derived internally from `is_textbook`,
    not an argument of this method - set via the real `illustration_style`
    trigger, not injected directly, so this exercises the real dispatch,
    not a stub of it.)"""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        assert provider == svc.settings.textbook_image_provider == "azure_openai"
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck(
                style_compliant=False, style_compliant_detail="minor style drift",
            )
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="A labelled diagram", illustration_style="textbook")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_parity_azure_openai", block=block, template=template, course_title="Physics",
    )

    assert ok is True
    findings = block.content.get("visual_qa_findings")
    assert any(f["resolution"] == "image_shipped_with_quality_flag" for f in findings)


async def test_conditional_shipping_policy_applies_identically_on_the_default_flux_path(monkeypatch):
    """Same policy, same shared decision point, on the DEFAULT provider
    path (`is_textbook=False` -> `provider=None` -> `ImageService._draw`'s
    own default falls through to `settings.image_provider`, "azure" i.e.
    FLUX.2-flex) - this is `decorative_not_educational`, the one non-
    critical finding that can actually occur on a non-"textbook" image
    (`style_compliant`/`labels_legible`-on-textbook are the other two, each
    already covered by their own dedicated tests above)."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        assert provider is None  # falls through to settings.image_provider (FLUX) inside _draw
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck(
                genuinely_educational=False, educational_detail="reads as decorative",
            )
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="A decorative-but-accurate scene")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_parity_flux", block=block, template=template, course_title="Physics",
    )

    assert ok is True
    findings = block.content.get("visual_qa_findings")
    assert any(f["resolution"] == "image_shipped_with_quality_flag" for f in findings)


async def test_image_shipped_with_quality_flag_lands_in_review_not_approval_blocking(monkeypatch):
    """Observability requirement: the new resolution routes through the
    EXISTING `quality_framework.py` severity/review mechanism, no parallel
    system - `severity="blocker"` + `deterministic=False` ->
    `verification_status="unverified"` lands exactly in `QualityReport.
    review_findings`, visible to a human, and is explicitly EXCLUDED from
    `approval_blocking_findings` (which requires `verification_status !=
    "unverified"`) - so it can never silently auto-block approval."""
    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck(
                genuinely_educational=False, educational_detail="reads as decorative",
            )
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(purpose="A decorative-but-accurate scene")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_quality_flag_review", block=block, template=template, course_title="Physics",
    )
    assert ok is True

    from app.services.quality_framework import QualityReport, _visual_findings_for_block

    findings = _visual_findings_for_block(f"image:{block.id}", block.content)
    flag_finding = next(f for f in findings if f.reason == "visual_qa_decorative_not_educational")
    assert flag_finding.severity == "blocker"
    assert flag_finding.verification_status == "unverified"

    report = QualityReport(course_id="c1", findings=findings)
    assert report.review_findings == [flag_finding]
    assert report.approval_blocking_findings == []  # never auto-blocks on this presentation-quality flag


async def test_section_key_resolves_the_generic_icon_even_when_the_heading_is_paraphrased():
    """Root-cause fix for a real, confirmed bug: a generic pedagogical
    section's own heading can be paraphrased in ways `match_generic_
    section_icon`'s text patterns never catch ("Warning: Common setup
    errors and fixes" - a real, confirmed heading for the `common_mistakes`
    template section, which does not contain the word "mistake" at all).
    That block used to fall through past the deterministic SVG-icon
    bypass straight to the full AI-illustration path, where a subject-
    agnostic warning/gear icon then got judged against the chapter's own
    specific technical source text it was never meant to depict - the
    exact "garbled pseudo-text baked into a strictly-no-text icon prompt"
    failure category app.render.section_icons's own module docstring
    documents, just reached through a different door. `block.meta.
    section_key` (set by the writer from the template's own structured
    section, independent of heading phrasing) must still take the
    deterministic path - confirmed here by asserting the no-AI-call signal
    (a saved .svg with no `generation_mode`), not merely that `ok is True`."""
    from app.schemas.document import BlockMeta

    svc = ImageService()
    block = _image_block(illustration_style="section_intro")
    block.meta = BlockMeta(section_key="common_mistakes")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_section_key_icon", block=block, template=template, course_title="AWS Operations",
        section_title="Warning: Common setup errors and fixes",  # does not match any text pattern
    )
    assert ok is True
    assert block.content["path"].endswith(".svg")
    assert block.content["generated"] is True
    assert "generation_mode" not in block.content  # never reached the AI path at all


async def test_an_explicit_replace_image_request_skips_the_generic_icon_and_reaches_the_ai_model(monkeypatch):
    """Root-cause fix for a real, confirmed gap: the generic-icon bypass
    used to fire unconditionally, even for a user's own explicit
    `replace_image` request (`skip_wikimedia=True` - set only for that
    case, see patcher.py's `replace_image` handler) - so a person asking
    the AI Assistant to replace this exact "Common Mistakes"-section image
    with their own specific prompt silently got back the SAME stock glyph
    every time, indistinguishable from the request being ignored.
    `skip_wikimedia=True` must now reach the real AI model with the
    block's own prompt instead, exactly like it already does for
    Wikimedia - confirmed here by a real (mocked) AI call happening and a
    non-.svg asset shipping, not the deterministic icon."""
    from app.schemas.document import BlockMeta

    svc = ImageService()

    async def fake_image(*, prompt, size=None, phase="image", provider=None):
        return b"png-bytes"

    async def fake_structured(*, schema, **kwargs):
        if schema is ImageRelevanceCheck:
            return ImageRelevanceCheck()
        return schema()

    svc.ai.image = fake_image  # type: ignore[method-assign]
    monkeypatch.setattr(svc.ai, "structured", fake_structured)

    block = _image_block(
        illustration_style="section_intro",
        purpose="A specific, user-requested picture of a CloudWatch billing alarm",
    )
    block.meta = BlockMeta(section_key="common_mistakes")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_explicit_replace", block=block, template=template, course_title="AWS Operations",
        section_title="Warning: Common setup errors and fixes",
        skip_wikimedia=True,
    )
    assert ok is True
    assert not block.content["path"].endswith(".svg")
    assert "generation_mode" in block.content  # went through the real AI path, not the icon shortcut


async def test_automatic_generation_without_an_explicit_replace_still_uses_the_generic_icon():
    """Regression guard for the fix above: ordinary, automatic first-pass
    generation (`skip_wikimedia` defaults False - only patcher.py's
    `replace_image` handler ever sets it True) must still take the cheap,
    always-reliable deterministic icon path, exactly as before."""
    from app.schemas.document import BlockMeta

    svc = ImageService()
    block = _image_block(illustration_style="section_intro")
    block.meta = BlockMeta(section_key="common_mistakes")
    template = load_template("technical")

    ok = await svc._generate_illustration(
        course_id="course_automatic_icon", block=block, template=template, course_title="AWS Operations",
        section_title="Warning: Common setup errors and fixes",
    )
    assert ok is True
    assert block.content["path"].endswith(".svg")
    assert "generation_mode" not in block.content


# ---------------------------------------------------------------------------
# ImageService._crop_to_content_bbox / _resize_section_intro - root-cause fix
# for a real, confirmed client complaint: a section_intro icon's own card
# showed a lot of dead blank space around a small subject. Confirmed NOT a
# layout/box-sizing bug (image_box_height already sizes the box to the real
# image's real aspect ratio correctly) - the blank margin is baked into the
# generated PNG's own pixels (FLUX routinely leaves flat background canvas
# around a small icon even when asked for one clear centred subject).
# ---------------------------------------------------------------------------


def _solid_png(width: int, height: int, background, patch: tuple[int, int, int, int] | None = None) -> bytes:
    """A real PNG: `background` color everywhere, with an optional
    `patch` rect (left, top, right, bottom) filled a different, visibly
    distinct color - a minimal stand-in for "a small icon on a big blank
    canvas" without needing a real generated asset."""
    from io import BytesIO

    from PIL import Image, ImageDraw

    image = Image.new("RGB", (width, height), background)
    if patch is not None:
        ImageDraw.Draw(image).rectangle(patch, fill=(20, 120, 200))
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


class TestCropToContentBbox:
    def test_trims_a_uniform_background_margin_around_a_small_subject(self):
        from PIL import Image

        # A 400x300 canvas, cream background, with a small 100x100 "icon"
        # patch roughly centred - the exact shape of the confirmed real bug.
        data = _solid_png(400, 300, (250, 248, 240), patch=(150, 100, 250, 200))
        image = Image.open(__import__("io").BytesIO(data)).convert("RGB")

        cropped = ImageService._crop_to_content_bbox(image)

        # Tightly cropped (plus padding) - nowhere near the original 400x300
        # canvas, but still comfortably larger than the bare 100x100 patch
        # (padding is added, never a pixel-tight crop).
        assert cropped.size != (400, 300)
        assert cropped.width < 300
        assert cropped.height < 250
        assert cropped.width >= 100 and cropped.height >= 100

    def test_leaves_a_full_bleed_image_untouched(self):
        """No confident background margin to find (content already fills
        the frame) - must never crop into a genuinely full-bleed picture."""
        from PIL import Image

        data = _solid_png(400, 300, (20, 120, 200))  # one solid color, no patch at all
        image = Image.open(__import__("io").BytesIO(data)).convert("RGB")

        result = ImageService._crop_to_content_bbox(image)
        assert result.size == (400, 300)

    def test_leaves_an_image_whose_corners_disagree_untouched(self):
        """Different colors in different corners - never confidently a
        single flat background - so this must not guess and crop."""
        from PIL import Image

        data = _solid_png(400, 300, (250, 248, 240), patch=(0, 0, 400, 150))
        image = Image.open(__import__("io").BytesIO(data)).convert("RGB")

        result = ImageService._crop_to_content_bbox(image)
        assert result.size == (400, 300)


class TestResizeSectionIntro:
    def test_output_is_always_the_fixed_target_size(self):
        data = _solid_png(1024, 1024, (250, 248, 240), patch=(400, 400, 600, 600))
        resized = ImageService._resize_section_intro(data)

        from io import BytesIO

        from PIL import Image

        with Image.open(BytesIO(resized)) as image:
            assert image.size == (ImageService._SECTION_INTRO_WIDTH, ImageService._SECTION_INTRO_HEIGHT)

    def test_a_small_subject_on_a_big_blank_canvas_fills_more_of_the_output_frame(self):
        """The actual, end-to-end regression check: compare how much of the
        final 400x300 output the subject occupies with vs. without the
        content-bbox crop - the real fix must make the subject visibly
        bigger in the final frame, not just change intermediate sizes."""
        from io import BytesIO

        from PIL import Image

        raw = _solid_png(1024, 1024, (250, 248, 240), patch=(450, 450, 574, 574))  # a small, centred 124x124 patch

        resized = ImageService._resize_section_intro(raw)
        with Image.open(BytesIO(resized)) as fixed_image:
            fixed_pixels = sum(
                1 for pixel in fixed_image.getdata() if pixel != fixed_image.getpixel((0, 0))
            )

        # The OLD behaviour (center-crop-to-4:3 + resize, no content-bbox
        # trim first) - reproduced here directly to prove the fix actually
        # changes the outcome, not just that a method runs without error.
        with Image.open(BytesIO(raw)) as old:
            old = old.convert("RGB")
            w, h = old.size
            target_ratio = ImageService._SECTION_INTRO_WIDTH / ImageService._SECTION_INTRO_HEIGHT
            current_ratio = w / h
            if current_ratio > target_ratio:
                new_w = round(h * target_ratio)
                left = (w - new_w) // 2
                old = old.crop((left, 0, left + new_w, h))
            elif current_ratio < target_ratio:
                new_h = round(w / target_ratio)
                top = (h - new_h) // 2
                old = old.crop((0, top, w, top + new_h))
            old = old.resize(
                (ImageService._SECTION_INTRO_WIDTH, ImageService._SECTION_INTRO_HEIGHT), Image.LANCZOS
            )
            old_pixels = sum(1 for pixel in old.getdata() if pixel != old.getpixel((0, 0)))

        assert fixed_pixels > old_pixels

    def test_never_blocks_generation_on_a_resize_failure(self):
        garbage = b"not a real png at all"
        result = ImageService._resize_section_intro(garbage)
        assert result == garbage  # ships the original bytes rather than raising
