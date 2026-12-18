"""GenerationRunRepository.count_model_calls_in_window - the real,
cross-course call count behind the Azure Cost Management reconciliation
feature's measured per-image rate (see app.services.azure_cost_reconciliation
and app.api.admin's MAI-Image-2.6 cost reconciliation endpoint).

Same convention as test_memory_layer.py: gated on TEST_DATABASE_URL so the
default test run (no test database configured) never touches a real
database. Run with TEST_DATABASE_URL set to a disposable Postgres to execute
these for real.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pytest

from app.core.config import reset_settings_cache
from app.core.ids import new_suffix
from app.db.models import Course
from app.db.repositories.courses import CourseRepository
from app.db.service import get_database_service
from app.db.session import get_session_factory

DATABASE_URL = os.getenv("TEST_DATABASE_URL")
_RUN = new_suffix()
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="TEST_DATABASE_URL is not configured")


@pytest.fixture(autouse=True)
def database_schema(db_schema, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", db_schema)
    monkeypatch.setenv("USE_DATABASE", "true")
    reset_settings_cache()


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _make_course(course_id: str) -> Course:
    course_id = f"{course_id}_{_RUN}"
    course = Course(
        course_id=course_id,
        document_id=f"doc_{course_id}",
        title="Cost Window Test Course",
        status="ready",
        template_id="technical_v1",
        input_json={
            "course_title": "Cost Window Test Course",
            "toc": [{"title": "Chapter 1"}],
            "target_audience": "Testers",
            "template": "technical",
        },
        metadata_json={},
        created_at=_now(),
        updated_at=_now(),
    )
    async with get_session_factory()() as session:
        async with session.begin():
            await CourseRepository(session).create(course)
    return course


def _call(model: str, *, timestamp: datetime) -> dict:
    return {
        "kind": "image",
        "purpose": "illustration",
        "model": model,
        "seconds": 1.0,
        "timestamp": timestamp.isoformat(),
    }


async def test_only_calls_inside_the_window_are_counted():
    # Root-cause fix for a real, confirmed bug: this file's own test
    # Postgres is a long-lived container reused across many past runs (not
    # dropped/recreated per run - see db_schema's own docstring), and
    # `count_model_calls_in_window` counts GLOBALLY across every course's
    # generation_runs by design (the real production behaviour this file
    # tests). A literal "MAI-Image-2.6" model name shared by every test in
    # this file collided both with rows left behind by earlier runs of this
    # exact file (confirmed directly against the DB: 41 accumulated rows
    # inflated a window that should have counted 2 calls to 18) AND, even
    # after a first attempt scoped the name to the whole file via a shared
    # `_RUN` suffix, with the OTHER tests below in this SAME run (their
    # `anchor`s are only seconds apart, so one test's "5 days ago" row
    # landed inside another test's own window too). A model name unique to
    # THIS test call, generated fresh here rather than shared at module
    # scope, makes every row this call inserts unmatchable by any other
    # test or run, past, concurrent, or future.
    model = f"MAI-Image-2.6-{new_suffix()}"
    other_model = f"FLUX.2-flex-{new_suffix()}"
    course = await _make_course("crs_cost_window1")
    anchor = _now()
    payload = {
        "model_usage": [
            _call(model, timestamp=anchor - timedelta(days=5)),  # inside
            _call(model, timestamp=anchor - timedelta(days=10)),  # inside
            _call(model, timestamp=anchor - timedelta(days=40)),  # before window
            _call(other_model, timestamp=anchor - timedelta(days=5)),  # wrong model
        ]
    }
    async with get_database_service() as db:
        await db.record_generation_run(
            course.course_id, job_id=f"job_cost_window1_{_RUN}", state="done", payload=payload
        )
        count = await db.count_model_calls_in_window(
            model=model, start=anchor - timedelta(days=30), end=anchor
        )
    assert count == 2


async def test_calls_across_multiple_courses_are_all_counted():
    model = f"MAI-Image-2.6-{new_suffix()}"
    anchor = _now()
    course_a = await _make_course("crs_cost_window2a")
    course_b = await _make_course("crs_cost_window2b")
    async with get_database_service() as db:
        await db.record_generation_run(
            course_a.course_id,
            job_id=f"job_cost_window2a_{_RUN}",
            state="done",
            payload={"model_usage": [_call(model, timestamp=anchor - timedelta(days=1))]},
        )
        await db.record_generation_run(
            course_b.course_id,
            job_id=f"job_cost_window2b_{_RUN}",
            state="done",
            payload={"model_usage": [_call(model, timestamp=anchor - timedelta(days=1))]},
        )
        count = await db.count_model_calls_in_window(
            model=model, start=anchor - timedelta(days=2), end=anchor
        )
    # `model` is unique to this test call (see the identical fix/comment on
    # test_only_calls_inside_the_window_are_counted above) - no other test
    # or run, past or future, can ever add a matching row, so this can now
    # be an exact count instead of the old ">=" workaround for cross-run noise.
    assert count == 2


async def test_an_empty_window_counts_as_zero_not_an_error():
    model = f"MAI-Image-2.6-{new_suffix()}"
    course = await _make_course("crs_cost_window3")
    anchor = _now()
    async with get_database_service() as db:
        await db.record_generation_run(
            course.course_id,
            job_id=f"job_cost_window3_{_RUN}",
            state="done",
            payload={"model_usage": [_call(model, timestamp=anchor - timedelta(days=100))]},
        )
        count = await db.count_model_calls_in_window(
            model=model, start=anchor - timedelta(days=5), end=anchor
        )
    assert count == 0
