"""`Planner._reconcile_chapters` is supposed to treat the user's TOC (from
TocEditor.tsx) as authoritative for a chapter's title, order AND sections -
see that function's own docstring. A real, client-reported bug ("I think TOC
editing will not consider while generation") traced to this reconciliation
only ever honouring the user's edited *sections* when the AI's own planned
chapter happened to have none at all - which, since producing sections is the
planner's whole job, was essentially never. These tests pin the fixed
behaviour directly, with no AI call involved (`_reconcile_chapters` is a pure
staticmethod)."""

from app.agents.planner import PlannerAgent as Planner
from app.schemas.blueprint import BlueprintChapter, ChapterSection, PlannerOutput
from app.schemas.course import CourseInput, TocItem


def _course_input(toc: list[TocItem]) -> CourseInput:
    return CourseInput(
        course_title="Cloud Security & IAM",
        toc=toc,
        target_audience="Backend engineers",
        template="technical",
    )


def test_user_added_section_is_kept_even_though_the_ai_chapter_already_has_sections():
    toc = [
        TocItem(
            title="Identity Fundamentals",
            sections=["What is IAM?", "Authentication vs authorization", "Break-glass access"],
        )
    ]
    output = PlannerOutput(
        chapters=[
            BlueprintChapter(
                title="Identity Fundamentals",
                sections=[
                    ChapterSection(title="What is IAM?", summary="Defines IAM.", key_points=["a"]),
                    ChapterSection(title="Authentication vs authorization", summary="Contrasts the two."),
                ],
            )
        ]
    )
    chapters = Planner._reconcile_chapters(_course_input(toc), output)
    assert len(chapters) == 1
    titles = [s.title for s in chapters[0].sections]
    assert titles == ["What is IAM?", "Authentication vs authorization", "Break-glass access"]


def test_user_removed_section_does_not_reappear():
    toc = [TocItem(title="Identity Fundamentals", sections=["What is IAM?"])]
    output = PlannerOutput(
        chapters=[
            BlueprintChapter(
                title="Identity Fundamentals",
                sections=[
                    ChapterSection(title="What is IAM?", summary="Defines IAM."),
                    ChapterSection(title="A section the user deleted", summary="Should be gone."),
                ],
            )
        ]
    )
    chapters = Planner._reconcile_chapters(_course_input(toc), output)
    titles = [s.title for s in chapters[0].sections]
    assert titles == ["What is IAM?"]


def test_kept_section_keeps_its_ai_generated_summary_and_key_points():
    toc = [TocItem(title="Identity Fundamentals", sections=["What is IAM?"])]
    output = PlannerOutput(
        chapters=[
            BlueprintChapter(
                title="Identity Fundamentals",
                sections=[
                    ChapterSection(
                        title="What is IAM?",
                        summary="Defines IAM for cloud platforms.",
                        key_points=["Identity", "Access", "Management"],
                    )
                ],
            )
        ]
    )
    chapters = Planner._reconcile_chapters(_course_input(toc), output)
    section = chapters[0].sections[0]
    assert section.summary == "Defines IAM for cloud platforms."
    assert section.key_points == ["Identity", "Access", "Management"]


def test_section_title_match_is_case_insensitive():
    toc = [TocItem(title="Identity Fundamentals", sections=["what is iam?"])]
    output = PlannerOutput(
        chapters=[
            BlueprintChapter(
                title="Identity Fundamentals",
                sections=[ChapterSection(title="What Is IAM?", summary="Defines IAM.")],
            )
        ]
    )
    chapters = Planner._reconcile_chapters(_course_input(toc), output)
    section = chapters[0].sections[0]
    assert section.title == "what is iam?"
    assert section.summary == "Defines IAM."


def test_brand_new_section_with_no_ai_match_is_bare_but_present():
    toc = [TocItem(title="Identity Fundamentals", sections=["A brand-new section the user typed"])]
    output = PlannerOutput(
        chapters=[BlueprintChapter(title="Identity Fundamentals", sections=[])]
    )
    chapters = Planner._reconcile_chapters(_course_input(toc), output)
    section = chapters[0].sections[0]
    assert section.title == "A brand-new section the user typed"
    assert section.summary == ""


def test_untouched_toc_with_no_sections_keeps_the_ai_s_own_sections_unchanged():
    """When the user never edited sections for a chapter (TocItem.sections ==
    []), the existing, already-correct behaviour must be unchanged: the AI's
    own planned sections win outright."""
    toc = [TocItem(title="Identity Fundamentals", sections=[])]
    output = PlannerOutput(
        chapters=[
            BlueprintChapter(
                title="Identity Fundamentals",
                sections=[ChapterSection(title="Whatever the AI planned", summary="Kept as-is.")],
            )
        ]
    )
    chapters = Planner._reconcile_chapters(_course_input(toc), output)
    section = chapters[0].sections[0]
    assert section.title == "Whatever the AI planned"
    assert section.summary == "Kept as-is."
