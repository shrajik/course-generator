"""Thin wrapper around the Graphviz ``dot`` binary for DAG layout.

Graphviz implements the same Sugiyama-style layered-drawing pipeline
(rank assignment via network-simplex, crossing minimization, Brandes-
Koepf coordinate assignment) that tools such as Mermaid's dagre/ELK
engines use. We shell out to the installed ``dot`` binary rather than
reimplementing that pipeline ourselves, and ask it for geometry only -
node positions and edge waypoints - never for drawing. Callers keep
doing their own box sizing and SVG drawing exactly as before; only the
*positions* fed into that drawing code change.

Every function here is best-effort: if the ``dot`` binary is missing,
times out, or produces output we can't parse, we return ``None`` and
the caller falls back to its existing hand-rolled layout. Nothing here
ever raises for a missing binary - that is the point of the fallback.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

# Points-per-inch, Graphviz's own internal unit for -Tplain output.
_POINTS_PER_INCH = 72.0

# Common Windows install locations, for local dev convenience when the
# installer didn't (yet) land on PATH. Production (Linux/Docker) relies
# on `apt-get install graphviz`, which puts `dot` on PATH directly, so
# this list is never consulted there.
_FALLBACK_WINDOWS_PATHS = (
    r"C:\Program Files\Graphviz\bin\dot.exe",
    r"C:\Program Files (x86)\Graphviz\bin\dot.exe",
)


def _dot_binary() -> str | None:
    found = shutil.which("dot")
    if found:
        return found
    for candidate in _FALLBACK_WINDOWS_PATHS:
        if Path(candidate).is_file():
            return candidate
    return None


@dataclass(frozen=True)
class DotLayout:
    """Geometry Graphviz computed, in SVG pixel coordinates (top-left origin)."""

    node_positions: dict[str, tuple[float, float]]
    node_sizes: dict[str, tuple[float, float]]
    edge_waypoints: dict[tuple[str, str], list[tuple[float, float]]]
    width: float
    height: float


def _escape_dot_id(node_id: str) -> str:
    return '"' + node_id.replace("\\", "\\\\").replace('"', '\\"') + '"'


def run_dot(
    nodes: list[tuple[str, float, float]],
    edges: list[tuple[str, str]],
    *,
    direction: str = "TB",
    node_sep: float = 0.4,
    rank_sep: float = 0.6,
    same_rank_groups: list[list[str]] | None = None,
    timeout: float = 10.0,
) -> DotLayout | None:
    """Lay out a DAG with Graphviz and return pixel-space geometry.

    ``nodes`` is ``(id, width_px, height_px)`` triples - callers compute
    width/height with their own existing box-sizing logic; Graphviz is
    told to respect them exactly (``fixedsize=true``), so text wrapping
    never changes. ``edges`` is ``(source_id, target_id)`` pairs.

    ``same_rank_groups``, when given, forces each listed group of node
    ids onto the same Graphviz rank (``{rank=same; ...}``) - used when a
    caller already has its own authoritative level/row assignment (e.g.
    a longest-path level computation that must stay in sync with other,
    non-geometry decisions such as badge placement) and only wants
    Graphviz's crossing-minimization and coordinate assignment WITHIN
    that fixed rank structure, not its own rank assignment.

    Returns ``None`` (never raises) if the ``dot`` binary is unavailable
    or the call fails for any reason - callers must fall back to their
    existing layout in that case.
    """
    binary = _dot_binary()
    if binary is None:
        return None

    node_ids = {node_id for node_id, _, _ in nodes}
    lines = [f"digraph G {{", f'  rankdir="{direction}";', f"  nodesep={node_sep};", f"  ranksep={rank_sep};"]
    for node_id, width_px, height_px in nodes:
        width_in = max(width_px, 1.0) / _POINTS_PER_INCH
        height_in = max(height_px, 1.0) / _POINTS_PER_INCH
        lines.append(
            f"  {_escape_dot_id(node_id)} "
            f'[shape=box, width={width_in:.4f}, height={height_in:.4f}, fixedsize=true];'
        )
    for source, target in edges:
        if source not in node_ids or target not in node_ids:
            continue
        lines.append(f"  {_escape_dot_id(source)} -> {_escape_dot_id(target)};")
    for group in same_rank_groups or []:
        members = [_escape_dot_id(nid) for nid in group if nid in node_ids]
        if len(members) >= 2:
            lines.append("  { rank=same; " + "; ".join(members) + "; }")
    lines.append("}")
    dot_source = "\n".join(lines)

    try:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".dot", delete=False, encoding="utf-8"
        ) as handle:
            handle.write(dot_source)
            dot_path = handle.name
        try:
            result = subprocess.run(
                [binary, "-Tplain", dot_path],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        finally:
            Path(dot_path).unlink(missing_ok=True)
    except (OSError, subprocess.SubprocessError):
        return None

    if result.returncode != 0 or not result.stdout:
        return None

    return _parse_plain_output(result.stdout)


def _parse_plain_output(text: str) -> DotLayout | None:
    """Parse ``dot -Tplain`` output into pixel-space geometry.

    The format (one directive per line, fields space-separated, all
    sizes in inches): ``graph <scale> <width> <height>``, ``node <name>
    <x> <y> <width> <height> ...``, ``edge <tail> <head> <n> <x1> <y1>
    ... <xn> <yn> ...``. Graphviz's own coordinate origin is bottom-left
    with y increasing upward; SVG's is top-left with y increasing
    downward, so every y is flipped against the overall graph height.
    """
    graph_width = graph_height = 0.0
    node_positions: dict[str, tuple[float, float]] = {}
    node_sizes: dict[str, tuple[float, float]] = {}
    edge_waypoints: dict[tuple[str, str], list[tuple[float, float]]] = {}

    for raw_line in text.splitlines():
        parts = raw_line.split()
        if not parts:
            continue
        kind = parts[0]
        try:
            if kind == "graph":
                graph_width = float(parts[2]) * _POINTS_PER_INCH
                graph_height = float(parts[3]) * _POINTS_PER_INCH
            elif kind == "node":
                name = parts[1].strip('"')
                x = float(parts[2]) * _POINTS_PER_INCH
                y = float(parts[3]) * _POINTS_PER_INCH
                width = float(parts[4]) * _POINTS_PER_INCH
                height = float(parts[5]) * _POINTS_PER_INCH
                node_positions[name] = (x, y)
                node_sizes[name] = (width, height)
            elif kind == "edge":
                tail = parts[1].strip('"')
                head = parts[2].strip('"')
                point_count = int(parts[3])
                coords = parts[4 : 4 + 2 * point_count]
                points = [
                    (float(coords[i]) * _POINTS_PER_INCH, float(coords[i + 1]) * _POINTS_PER_INCH)
                    for i in range(0, len(coords), 2)
                ]
                edge_waypoints[(tail, head)] = points
        except (ValueError, IndexError):
            return None

    if graph_height <= 0 or not node_positions:
        return None

    def flip(point: tuple[float, float]) -> tuple[float, float]:
        return (point[0], graph_height - point[1])

    node_positions = {name: flip(pos) for name, pos in node_positions.items()}
    edge_waypoints = {
        key: [flip(point) for point in points] for key, points in edge_waypoints.items()
    }

    return DotLayout(
        node_positions=node_positions,
        node_sizes=node_sizes,
        edge_waypoints=edge_waypoints,
        width=graph_width,
        height=graph_height,
    )
