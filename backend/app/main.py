"""FastAPI application entrypoint."""

from __future__ import annotations

import asyncio
import contextlib
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api import (
    activity,
    admin,
    artifacts,
    auth,
    code,
    course_templates,
    courses,
    documents,
    health,
    memory,
    pedagogy,
    kb,
    knowledge,
    notifications,
    sources,
    tasks,
    templates,
)
from app.core.config import get_settings
from app.core.errors import CourseCreatorError
from app.core.logging import configure_logging, get_logger
from app.course.templates.registry import (
    refresh_db_templates,
    refresh_templates_periodically,
    refresh_uploaded_templates,
)
from app.db.engine import dispose_engine
from app.db.pgvector_check import log_pgvector_status

settings = get_settings()
configure_logging(settings.log_level)
log = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.courses_dir.mkdir(parents=True, exist_ok=True)
    log.info(
        "%s v%s starting - data_dir=%s ai=%s research_mode=%s",
        settings.app_name,
        settings.app_version,
        settings.data_dir,
        "mock" if settings.use_mock_ai else "azure",
        settings.research_mode,
    )
    if settings.use_mock_ai:
        log.warning(
            "No Azure text-model deployment configured (or MOCK_OPENAI=true): "
            "generation will return offline placeholder content."
        )
    # Best-effort: an unreachable database at startup must not block the app -
    # it just means DB-backed templates aren't available until the next write
    # or a manual refresh (see app.course.templates.registry).
    await refresh_db_templates()
    # Same best-effort contract: an unavailable database just means uploaded
    # templates resolve again after the next upload or restart.
    await refresh_uploaded_templates()
    if settings.use_database:
        await log_pgvector_status()
    # Crash recovery: a course left "queued"/"running" when the PREVIOUS
    # process stopped is orphaned, not actually in flight (self._jobs, the
    # in-memory task registry, is always empty on a fresh process) - find
    # and mark them "interrupted", auto-resuming up to the configured retry
    # limit. Best-effort: an unreachable database/storage must not block
    # startup (same contract as the template refresh above).
    try:
        from app.services.course_service import get_course_service

        recovered = await get_course_service().recover_interrupted_courses()
        if recovered:
            log.warning("Crash recovery: found %s interrupted course(s): %s", len(recovered), recovered)
    except Exception:  # noqa: BLE001
        log.exception("Crash-recovery scan failed at startup")
    # Each worker caches templates in memory; this keeps a worker in step
    # with templates created, edited or deleted through another one.
    refresher = (
        asyncio.create_task(refresh_templates_periodically(settings.template_refresh_seconds))
        if settings.use_database and settings.template_refresh_seconds > 0
        else None
    )
    # The PostgreSQL knowledge base: its item numbers must stay above every one ever issued
    # (a restored backup can rewind the sequence), and its ingestion jobs need a worker.
    kb_stop: asyncio.Event | None = None
    kb_worker: asyncio.Task | None = None
    if settings.use_database and (settings.kb_backend == "postgres" or settings.kb_worker_enabled):
        from app.kb.service import KbService
        from app.kb.worker import KbWorker

        try:
            await KbService(settings=settings).ensure_number_sequence()
        except Exception:  # noqa: BLE001 - an unreachable database must not block startup
            log.exception("Could not verify the knowledge item number sequence")
        kb_stop = asyncio.Event()
        kb_worker = asyncio.create_task(KbWorker(settings=settings).run_forever(kb_stop))
    # Task Management System: flags tasks that crossed their own due_at and
    # notifies the owner once - see app/services/task_overdue_worker.py's
    # own docstring on why reading "is this overdue?" needs no worker by
    # itself, only the notification does.
    task_overdue_stop: asyncio.Event | None = None
    task_overdue_worker: asyncio.Task | None = None
    if settings.use_database and settings.task_overdue_poll_seconds > 0:
        from app.services.task_overdue_worker import TaskOverdueWorker

        task_overdue_stop = asyncio.Event()
        task_overdue_worker = asyncio.create_task(
            TaskOverdueWorker(settings=settings).run_forever(task_overdue_stop)
        )
    yield
    if task_overdue_stop is not None and task_overdue_worker is not None:
        task_overdue_stop.set()
        with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
            await asyncio.wait_for(task_overdue_worker, 10)
    if kb_stop is not None and kb_worker is not None:
        kb_stop.set()
        with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
            await asyncio.wait_for(kb_worker, 10)
    if refresher is not None:
        refresher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await refresher
    if settings.use_database:
        await dispose_engine()


app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description=(
        "Backend POC for the AI Course Creation Platform.\n\n"
        "Pipeline: input -> planner -> blueprint -> research -> writer -> reviewer "
        "-> course document JSON -> images -> PDF.\n\n"
        "The Course Document JSON is the source of truth; the PDF is only an export."
    ),
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.frontend_origin],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(CourseCreatorError)
async def handle_domain_error(request: Request, exc: CourseCreatorError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
    )


app.include_router(health.router)
app.include_router(auth.router)
app.include_router(code.router)
app.include_router(admin.router)
app.include_router(activity.router)
app.include_router(courses.router)
app.include_router(documents.router)
app.include_router(kb.router)
app.include_router(artifacts.router)
app.include_router(templates.router)
app.include_router(course_templates.router)
app.include_router(memory.router)
app.include_router(pedagogy.router)
app.include_router(sources.router)
app.include_router(notifications.router)
app.include_router(knowledge.router)
app.include_router(tasks.router)
