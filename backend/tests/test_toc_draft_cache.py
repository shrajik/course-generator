"""Client bug: generating a table of contents again from the exact same
input (e.g. "go back", change nothing, generate again) came back different
every time. The underlying reasoning model has no temperature/seed knob
exposed anywhere in this codebase to make one call deterministic, so the fix
caches `PlannerAgent.improve_toc` by the request's own content: the same
request short-circuits to the first response instead of calling the AI
again; any real change to the request gets a fresh call of its own.
"""

from __future__ import annotations

from app.agents.planner import PlannerAgent
from app.schemas.course import ImproveTocRequest, TocItem
from app.services import toc_draft_cache
from app.services.openai_service import AIClient


class _CountingToggleAIClient(AIClient):
    """Returns a different `suggested_toc` on every call, so a test can
    prove whether the planner actually reached the AI a second time or
    short-circuited to the cache - a mock that happened to be deterministic
    itself (like `app.services.mock_ai`) couldn't tell the two apart."""

    is_mock = True

    def __init__(self) -> None:
        self.calls = 0

    async def structured(self, *, schema, system, user, **kwargs):  # noqa: ANN001 - test double
        self.calls += 1
        return schema(
            suggested_toc=[TocItem(title=f"Call {self.calls} result")],
            changes=[],
            reasoning=f"call {self.calls}",
        )

    async def research(self, **kwargs):  # noqa: ANN001 - unused by this test
        raise NotImplementedError

    async def image(self, **kwargs):  # noqa: ANN001 - unused by this test
        raise NotImplementedError

    async def image_edit(self, **kwargs):  # noqa: ANN001 - unused by this test
        raise NotImplementedError

    async def embed(self, **kwargs):  # noqa: ANN001 - unused by this test
        raise NotImplementedError


def _request(**overrides) -> ImproveTocRequest:
    fields = {
        "course_title": "Cloud Security & IAM Architecture",
        "toc": [],
        "template": "technical",
        "chapter_count": 1,
    }
    fields.update(overrides)
    return ImproveTocRequest(**fields)


async def test_the_same_request_returns_the_identical_toc_without_a_second_ai_call():
    ai = _CountingToggleAIClient()
    planner = PlannerAgent(ai=ai)
    request = _request()

    first = await planner.improve_toc(request)
    second = await planner.improve_toc(request)

    assert ai.calls == 1, "the second identical request must be served from the cache"
    assert second.model_dump(mode="json") == first.model_dump(mode="json")


async def test_a_genuinely_different_request_is_not_served_from_another_requests_cache():
    ai = _CountingToggleAIClient()
    planner = PlannerAgent(ai=ai)

    await planner.improve_toc(_request(chapter_count=1))
    await planner.improve_toc(_request(chapter_count=2))

    assert ai.calls == 2, "a different chapter_count is a different request, not a cache hit"


async def test_cache_get_and_save_round_trip_through_the_filesystem():
    request = _request(user_instruction="make it beginner friendly")
    assert toc_draft_cache.get_cached(request) is None

    first = await PlannerAgent(ai=_CountingToggleAIClient()).improve_toc(request)
    cached = toc_draft_cache.get_cached(request)

    assert cached is not None
    assert cached.model_dump(mode="json") == first.model_dump(mode="json")
