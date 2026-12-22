"""Cache for `PlannerAgent.improve_toc` keyed by the exact request content.

Client bug: generating (or re-generating, e.g. "go back, tweak the input,
generate again") a table of contents from the literal same input returned a
DIFFERENT table of contents every time - the underlying reasoning model has
no temperature/seed control exposed anywhere in `app.services.openai_service`
(these GPT-5-family models mostly don't support one), so there was never any
way to make a single AI call itself deterministic. Instead: the first call for
a given `ImproveTocRequest` is cached by a hash of its own content: the exact
same request (same title, toc, dos/donts, chapter_count, toc_level, user
instruction) short-circuits straight to the previously-returned response
instead of calling the AI again, so repeat generation with unchanged input is
genuinely identical, every time - a change to ANY field is a different
request and gets its own fresh AI call and its own cache entry.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.schemas.course import ImproveTocRequest, ImproveTocResponse
from app.services.storage_service import StorageService

log = get_logger(__name__)


def _cache_key(request: ImproveTocRequest) -> str:
    canonical = request.model_dump_json(exclude_none=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _cache_path(settings: Settings, request: ImproveTocRequest) -> Path:
    return settings.toc_draft_cache_dir / f"{_cache_key(request)}.json"


def get_cached(request: ImproveTocRequest, *, settings: Settings | None = None) -> ImproveTocResponse | None:
    path = _cache_path(settings or get_settings(), request)
    if not path.exists():
        return None
    try:
        return ImproveTocResponse.model_validate(StorageService.read_json(path))
    except Exception:  # noqa: BLE001 - a corrupt/unreadable cache entry just isn't a hit
        log.warning("Unreadable TOC draft cache entry at %s; ignoring it", path)
        return None


def save(
    request: ImproveTocRequest, response: ImproveTocResponse, *, settings: Settings | None = None
) -> None:
    path = _cache_path(settings or get_settings(), request)
    StorageService.write_json(path, response.model_dump(mode="json"))
