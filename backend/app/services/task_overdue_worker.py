"""Background job: flag tasks that crossed their own `due_at` and notify
their owner once. See docs/TASK_MANAGEMENT_DESIGN.md §5.

Reading `status == 'overdue'` never needs this worker by itself - any list/
detail endpoint can already compute "is this one overdue?" live
(`due_at is not None and due_at < now() and status == 'ongoing'`), the same
way `Course.review_status` is read directly today. This worker exists only
for the NOTIFICATION half: someone must be told a task went overdue, not
just see it next time they happen to look - the exact same `run_forever`/
`stop: asyncio.Event` shape `app.kb.worker.KbWorker` already uses, started
from `lifespan()` in app/main.py the same way.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.db.repositories.tasks import TaskRepository
from app.db.repositories.users import UserRepository
from app.db.session import get_session_factory
from app.services.notification_service import Recipient, get_notification_service

log = get_logger(__name__)


class TaskOverdueWorker:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    async def run_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.run_once()
            except Exception:  # noqa: BLE001 - the loop must outlive any one failure
                log.exception("Task-overdue worker iteration failed")
            try:
                await asyncio.wait_for(stop.wait(), self.settings.task_overdue_poll_seconds)
            except asyncio.TimeoutError:
                pass

    async def run_once(self) -> int:
        """Flag every task that just crossed `due_at`, notify its owner once.
        Returns how many were flagged (useful for tests)."""
        now = datetime.now(timezone.utc)
        flagged = 0
        async with get_session_factory()() as session:
            async with session.begin():
                task_repo = TaskRepository(session)
                user_repo = UserRepository(session)
                candidates = await task_repo.list_overdue_candidates(now=now)
                for task in candidates:
                    task.status = "overdue"
                    task.updated_at = now
                    owner = await user_repo.get_by_id(task.owner_id) if task.owner_id else None
                    flagged += 1
                    if owner is not None:
                        try:
                            await get_notification_service().notify(
                                [Recipient(str(owner.id), owner.email)],
                                "task_overdue",
                                f'Task overdue: "{task.title}"',
                                "This task has passed its own deadline.",
                                link=f"/tasks/{task.id}",
                            )
                        except Exception as exc:  # noqa: BLE001 - never blocks the flag itself
                            log.warning("Could not notify owner of overdue task %s: %s", task.id, exc)
        if flagged:
            log.info("Flagged %s task(s) as overdue", flagged)
        return flagged
