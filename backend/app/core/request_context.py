"""Best-effort "who did this, from where" capture for a task action.

Every field here is optional and the whole thing degrades silently: a
missing/unparseable User-Agent, an unresolvable IP, a GeoIP database that
was never configured, or no HTTP request at all (a test, a script, a
background worker) all just leave the corresponding field `None` - never an
error, and never something a caller has to special-case.

`geo_city`/`geo_country` are an IP-based GUESS, not a precise or legal
location record - IP geolocation is routinely wrong behind a VPN, a
corporate proxy, or carrier-grade NAT. Every surface that renders them must
say "(approximate)"; nothing in this codebase should ever treat them as
ground truth.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass

from fastapi import Request

from app.core.config import get_settings
from app.core.logging import get_logger

log = get_logger(__name__)


@dataclass(frozen=True)
class RequestContext:
    ip_address: str | None = None
    user_agent: str | None = None
    device_label: str | None = None
    geo_city: str | None = None
    geo_country: str | None = None


# A small, dependency-free User-Agent reader - enough to show "Chrome on
# Windows" in an audit trail, not a general-purpose UA parser. Order
# matters: Edge/OPR embed "Chrome" in their own UA string, so they must be
# checked before the plain Chrome pattern.
_BROWSER_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"Edg/", "Edge"),
    (r"OPR/|Opera", "Opera"),
    (r"Chrome/", "Chrome"),
    (r"Firefox/", "Firefox"),
    (r"Version/.*Safari/", "Safari"),
)
_OS_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"Windows NT", "Windows"),
    (r"Mac OS X", "macOS"),
    (r"Android", "Android"),
    (r"iPhone|iPad|iOS", "iOS"),
    (r"Linux", "Linux"),
)


def _device_label(user_agent: str | None) -> str | None:
    if not user_agent:
        return None
    browser = next((name for pattern, name in _BROWSER_PATTERNS if re.search(pattern, user_agent)), None)
    os_name = next((name for pattern, name in _OS_PATTERNS if re.search(pattern, user_agent)), None)
    if browser and os_name:
        return f"{browser} on {os_name}"
    return browser or os_name


# geoip2 is an optional dependency (see requirements.txt) - a MaxMind
# account + license key is needed to actually obtain a GeoLite2-City.mmdb
# file, which only the deployer can provision. Importing it lazily/
# defensively means the whole feature (and the rest of the app) works
# identically whether or not it's installed or configured.
try:
    import geoip2.database  # type: ignore[import-untyped]
    import geoip2.errors  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover - exercised by not installing geoip2
    geoip2 = None  # type: ignore[assignment]

_geoip_lock = threading.Lock()
_geoip_reader: object | None = None
_geoip_load_attempted = False


def _get_geoip_reader():
    """Opens the configured `.mmdb` once per process, then reuses it.
    Returns `None` (silently) when `geoip2` isn't installed, no path is
    configured, or the file can't be opened - every one of those is a
    normal, expected state, not a startup failure."""
    global _geoip_reader, _geoip_load_attempted
    if _geoip_reader is not None:
        return _geoip_reader
    if _geoip_load_attempted:
        return None
    with _geoip_lock:
        if _geoip_load_attempted:
            return _geoip_reader
        _geoip_load_attempted = True
        path = get_settings().geoip_database_path
        if not geoip2 or not path:
            return None
        try:
            _geoip_reader = geoip2.database.Reader(path)
        except OSError as exc:
            log.warning("Could not open GeoIP database at %s: %s", path, exc)
            _geoip_reader = None
    return _geoip_reader


def _geo_lookup(ip_address: str | None) -> tuple[str | None, str | None]:
    if not ip_address or not geoip2:
        return None, None
    reader = _get_geoip_reader()
    if reader is None:
        return None, None
    try:
        result = reader.city(ip_address)  # type: ignore[attr-defined]
    except (geoip2.errors.AddressNotFoundError, ValueError, OSError):
        # Private/loopback/VPN ranges and malformed addresses all land
        # here routinely - not a logged warning, just "no guess available".
        return None, None
    return result.city.name, result.country.name


def capture_request_context(request: Request | None) -> RequestContext:
    """Reads what an HTTP request can tell us about its caller, for a Task
    Management completion/action audit row. Safe to call with `request=None`
    (no fields populated) - every caller of this is itself optional, see
    `TaskService`'s own `context` parameters."""
    if request is None:
        return RequestContext()
    ip_address = request.client.host if request.client else None
    user_agent = request.headers.get("user-agent")
    geo_city, geo_country = _geo_lookup(ip_address)
    return RequestContext(
        ip_address=ip_address,
        user_agent=user_agent,
        device_label=_device_label(user_agent),
        geo_city=geo_city,
        geo_country=geo_country,
    )
