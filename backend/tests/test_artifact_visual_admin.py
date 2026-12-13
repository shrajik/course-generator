"""End-to-end proof that a VISUAL artifact specifically - not just chapter/question-set text - can be
reviewed one version at a time through the admin API, and that approving it actually makes it reusable:
offered back to a new chapter's own query, exactly as `app.artifacts.reuse.ArtifactReuse.offer` does for
real generation. This is the backend the new `/admin/visuals` fine-grained review screen is built on.
"""

from __future__ import annotations

import os
import uuid
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import text

from app.api.dependencies import get_current_user
from app.artifacts.service import ArtifactService
from app.core.config import get_settings, reset_settings_cache
from app.db.session import get_session_factory
from app.main import app
from app.schemas.blocks import BlockType
from tests.artifact_helpers import wipe_artifact_memory
from tests.test_artifact_extract import block, document

pytestmark = pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL is not configured")

USER = uuid.uuid4()
VISUAL_QUERY = "diagram showing how a refund request flows through the support team"


def _visual_doc(*, caption: str, alt: str, path: str, tag: str, extra_text: str = ""):
    """A one-chapter course whose only reusable child is a single real IMAGE block - the same shape
    `app.artifacts.extract._visual` requires (generated, with a path, not decorative)."""
    return document(
        block(BlockType.HEADING, {"text": f"Refund flow {tag}", "level": 1}, chapter_number=1),
        block(BlockType.PARAGRAPH, {"text": extra_text or "This chapter explains how a refund request is handled."}),
        block(
            BlockType.IMAGE,
            {"caption": caption, "alt": alt, "generated": True, "path": path, "asset_id": path.rsplit("/", 1)[-1], "width": 800, "height": 400},
        ),
    ).model_copy(update={"document_id": f"doc_{tag}", "course_id": f"course_{tag}"})


@pytest.fixture
async def api(db_schema, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", db_schema)
    monkeypatch.setenv("USE_DATABASE", "true")
    reset_settings_cache()
    await wipe_artifact_memory()
    async with get_session_factory()() as session, session.begin():
        await session.execute(
            text(
                "INSERT INTO users (id, email, password_hash, role, is_active, is_verified, created_at, updated_at) "
                "VALUES (:i, :e, 'x', 'editor_reviewer', true, true, now(), now()) ON CONFLICT (id) DO NOTHING"
            ),
            {"i": USER, "e": f"sme-{USER}@example.com"},
        )
        # The artifact summary query joins `courses` for `document_id` - the admin UI's image preview
        # needs that join to resolve to something real, exactly like a genuinely generated course would.
        for tag in ("alpha", "beta", "gamma"):
            await session.execute(
                text(
                    "INSERT INTO courses (id, course_id, document_id, title, status, template_id, owner_id, input_json, metadata_json, created_at, updated_at) "
                    "VALUES (:i, :c, :d, :t, 'created', 't', :o, '{}'::jsonb, '{}'::jsonb, now(), now()) ON CONFLICT (course_id) DO NOTHING"
                ),
                {"i": uuid.uuid4(), "c": f"course_{tag}", "d": f"doc_{tag}", "t": f"Refund Handling {tag}", "o": USER},
            )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://am") as client:
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=USER, role="admin", email="sme@example.com")
        yield client
        app.dependency_overrides.pop(get_current_user, None)
    await wipe_artifact_memory()


async def _sync_and_approve(course_id: str, doc) -> None:
    service = ArtifactService(settings=get_settings())
    await service.sync_course(course_id=course_id, course_title="Refund Handling", document=doc)
    await service.approve_course(course_id, USER)


async def _only_visual(api: httpx.AsyncClient, course_id: str) -> dict:
    page = (await api.get("/api/artifacts", params={"course_id": course_id, "artifact_type": "visual"})).json()
    assert page["total"] == 1, page
    return page["items"][0]


async def test_a_visual_is_listed_with_everything_the_admin_ui_needs_to_preview_and_approve_it(api):
    await _sync_and_approve("course_alpha", _visual_doc(caption="The refund flow", alt="A flowchart", path="assets/flow.png", tag="alpha"))

    item = await _only_visual(api, "course_alpha")
    assert item["artifact_type"] == "visual"
    assert item["document_id"] == "doc_alpha"  # what the UI resolves the picture through
    assert item["review_status"] == "approved" and item["ever_approved"] is True and item["status"] == "active"

    detail = (await api.get(f"/api/artifacts/{item['id']}")).json()
    latest = detail["versions"][0]
    assert latest["asset"] == {"path": "assets/flow.png", "asset_id": "flow.png", "alt": "A flowchart", "caption": "The refund flow", "width": 800, "height": 400}
    assert latest["is_active"] is True and latest["locked"] is True and latest["indexed"] is True


async def test_an_approved_visual_is_actually_offered_back_to_a_new_chapters_query(api):
    """The real reuse check: not "is it marked approved" but "would a brand-new chapter's own
    ArtifactMemory.search actually get this visual back" - exactly what the admin UI's probe calls."""
    await _sync_and_approve("course_alpha", _visual_doc(caption="The refund flow", alt="A flowchart of the refund approval process", path="assets/flow.png", tag="alpha"))

    hits = (await api.post("/api/artifacts/search", json={"query": VISUAL_QUERY, "types": ["visual"]})).json()
    assert [h["artifact_type"] for h in hits] == ["visual"]
    assert hits[0]["title"] == "The refund flow"
    assert hits[0]["asset"]["path"] == "assets/flow.png"
    assert hits[0]["course_title"] == "Refund Handling"

    # A query about something unrelated gets nothing: reuse is relevance-gated, not "anything approved".
    unrelated = (await api.post("/api/artifacts/search", json={"query": "how to bake sourdough bread", "types": ["visual"]})).json()
    assert unrelated == []


async def test_a_visual_pending_review_is_not_offered_until_approved_one_version_at_a_time(api):
    """Fine-grained review: approving the WHOLE course is not the only path - a single visual version
    can be approved or sent back on its own via the admin screen's per-version actions."""
    service = ArtifactService(settings=get_settings())
    doc = _visual_doc(caption="The refund flow", alt="A flowchart", path="assets/flow.png", tag="alpha")
    await service.sync_course(course_id="course_alpha", course_title="Refund Handling", document=doc)

    item = await _only_visual(api, "course_alpha")
    assert item["review_status"] == "pending_review" and item["ever_approved"] is False

    # Not yet approved: a new chapter is offered nothing.
    before = (await api.post("/api/artifacts/search", json={"query": VISUAL_QUERY, "types": ["visual"]})).json()
    assert before == []

    approve = await api.post(f"/api/artifacts/versions/{item['latest_version_id']}/approve", json={"comment": "Good diagram"})
    assert approve.status_code == 200 and approve.json() == {"result": "approved"}

    after = (await api.post("/api/artifacts/search", json={"query": VISUAL_QUERY, "types": ["visual"]})).json()
    assert [h["title"] for h in after] == ["The refund flow"]

    refreshed = await _only_visual(api, "course_alpha")
    assert refreshed["review_status"] == "approved" and refreshed["ever_approved"] is True


async def test_requesting_changes_on_one_visual_keeps_it_out_of_reuse_without_touching_others(api):
    await _sync_and_approve("course_alpha", _visual_doc(caption="The refund flow", alt="A flowchart", path="assets/flow.png", tag="alpha"))
    await _sync_and_approve("course_beta", _visual_doc(caption="The escalation flow", alt="Another flowchart", path="assets/escalation.png", tag="beta"))

    bad = await _only_visual(api, "course_alpha")
    # A new, not-yet-approved version is submitted for the same artifact (e.g. the reviewer caught a
    # mistake after an earlier approval) - sent back on its own.
    new_version = await api.post(f"/api/artifacts/{bad['id']}/versions", json={"content": {"kind": "image", "block": {"id": "x", "type": "image", "content": {}}}, "asset": {"path": "assets/flow_v2.png", "alt": "A corrected flowchart", "caption": "The refund flow"}})
    assert new_version.status_code == 201
    version_id = new_version.json()["version_id"]
    rejected = await api.post(f"/api/artifacts/versions/{version_id}/request-changes", json={"comment": "Wrong arrows - fix the diagram"})
    assert rejected.status_code == 200

    refreshed = await _only_visual(api, "course_alpha")
    assert refreshed["review_status"] == "changes_requested"

    # The other course's visual is untouched and still fully reusable.
    hits = (await api.post("/api/artifacts/search", json={"query": "flowchart of how escalation handling works", "types": ["visual"]})).json()
    assert [h["title"] for h in hits] == ["The escalation flow"]


async def test_archiving_a_visual_removes_it_from_reuse_and_restoring_brings_it_back(api):
    await _sync_and_approve("course_alpha", _visual_doc(caption="The refund flow", alt="A flowchart", path="assets/flow.png", tag="alpha"))
    item = await _only_visual(api, "course_alpha")

    assert (await api.post(f"/api/artifacts/{item['id']}/archive")).status_code == 200
    assert (await api.post("/api/artifacts/search", json={"query": VISUAL_QUERY, "types": ["visual"]})).json() == []

    assert (await api.post(f"/api/artifacts/{item['id']}/restore")).status_code == 200
    hits = (await api.post("/api/artifacts/search", json={"query": VISUAL_QUERY, "types": ["visual"]})).json()
    assert [h["title"] for h in hits] == ["The refund flow"]
