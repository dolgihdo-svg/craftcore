"""Visual Explanation Producer: renders a validated DiagramSpec
(diagram_spec.py) into a safe SVG image — the Artifacts Foundation's
content-aware image producer, distinct from both the diagnostic text
producer and the built-in demo image producer (see
docs/decisions/artifacts-foundation-adr.md §3.1, §3.2).

This exists to help a user and a coding agent reach shared understanding
of architecture, workflow, and project-plan questions visually. It is
NOT an AI/ML image-generation system, NOT a photo editor, and NOT for
artistic/creative output — see main.py's trigger for the narrow, technical
vocabulary that gates reaching this at all, and diagram_spec.py for why
the input shape itself cannot express anything but a labeled-box-and-line
diagram.

Deliberately NOT a general-purpose graph-layout engine: nodes are laid
out as a single ordered row/column (DiagramSpec.direction), grouped nodes
get a labeled background cluster (a cheap approximation of a "lane", not
true swimlanes), and edges are drawn as straight, arrow-marked lines
clipped to each box's rectangular boundary. Good enough to read a
"component A -> component B -> component C" or "milestone 1 -> milestone
2 -> ..." style diagram; not intended for large or densely-connected
graphs — DiagramSpec's own node/edge caps keep that bounded.

Renders only from a strictly validated DiagramSpec — never from agent-
authored markup. Every text value is escaped before being placed in the
SVG (xml.sax.saxutils.escape) as defense in depth, on top of
DiagramSpec's own validation already constraining what a label can be
(a plain, length-capped string).

No third-party imaging/diagramming dependency: SVG is plain XML text, so
this is pure string templating, the same posture already taken for
local_image_producer.py's hand-rolled PNG encoder.
"""

from __future__ import annotations

from xml.sax.saxutils import escape

from .diagram_spec import DiagramEdge, DiagramNode, DiagramSpec

_BOX_WIDTH = 200.0
_BOX_HEIGHT = 60.0
_BOX_GAP = 40.0
_GROUP_PADDING = 20.0
_CANVAS_PADDING = 40.0
_TITLE_HEIGHT = 40.0
_TITLE_FONT_SIZE = 18
_NODE_FONT_SIZE = 14
_LABEL_FONT_SIZE = 12
_NODE_FILL = "#eef2ff"
_NODE_STROKE = "#3b4fd6"
_GROUP_STROKE = "#9aa3e0"
_TEXT_COLOR = "#1c2333"
_EDGE_COLOR = "#5a6472"

Position = tuple[float, float]


def render_diagram_svg(spec: DiagramSpec) -> bytes:
    positions = _layout_nodes(spec)
    group_boxes = _group_bounding_boxes(spec, positions)
    width, height = _canvas_size(positions, group_boxes)

    parts: list[str] = [_svg_open(width, height), _arrow_marker_def()]

    if spec.title:
        parts.append(_title_text(spec.title, width))

    for group_name, bounds in group_boxes.items():
        parts.append(_group_rect(group_name, bounds))

    for edge in spec.edges:
        parts.append(_edge_line(edge, positions))

    for node in spec.nodes:
        parts.append(_node_box(node, positions[node.id]))

    parts.append("</svg>")
    return "\n".join(parts).encode("utf-8")


def _layout_nodes(spec: DiagramSpec) -> dict[str, Position]:
    positions: dict[str, Position] = {}
    top_offset = _CANVAS_PADDING + (_TITLE_HEIGHT if spec.title else 0.0)
    for index, node in enumerate(spec.nodes):
        if spec.direction == "horizontal":
            x = _CANVAS_PADDING + _BOX_WIDTH / 2 + index * (_BOX_WIDTH + _BOX_GAP)
            y = top_offset + _BOX_HEIGHT / 2
        else:
            x = _CANVAS_PADDING + _BOX_WIDTH / 2
            y = top_offset + _BOX_HEIGHT / 2 + index * (_BOX_HEIGHT + _BOX_GAP)
        positions[node.id] = (x, y)
    return positions


def _group_bounding_boxes(
    spec: DiagramSpec, positions: dict[str, Position]
) -> dict[str, tuple[float, float, float, float]]:
    grouped: dict[str, list[str]] = {}
    for node in spec.nodes:
        if node.group:
            grouped.setdefault(node.group, []).append(node.id)

    boxes: dict[str, tuple[float, float, float, float]] = {}
    for group_name, node_ids in grouped.items():
        xs = [positions[node_id][0] for node_id in node_ids]
        ys = [positions[node_id][1] for node_id in node_ids]
        boxes[group_name] = (
            min(xs) - _BOX_WIDTH / 2 - _GROUP_PADDING,
            min(ys) - _BOX_HEIGHT / 2 - _GROUP_PADDING,
            max(xs) + _BOX_WIDTH / 2 + _GROUP_PADDING,
            max(ys) + _BOX_HEIGHT / 2 + _GROUP_PADDING,
        )
    return boxes


def _canvas_size(
    positions: dict[str, Position],
    group_boxes: dict[str, tuple[float, float, float, float]],
) -> tuple[float, float]:
    max_x = max((x + _BOX_WIDTH / 2 for x, _ in positions.values()), default=0.0)
    max_y = max((y + _BOX_HEIGHT / 2 for _, y in positions.values()), default=0.0)
    for _, _, x1, y1 in group_boxes.values():
        max_x = max(max_x, x1)
        max_y = max(max_y, y1)
    return max_x + _CANVAS_PADDING, max_y + _CANVAS_PADDING


def _svg_open(width: float, height: float) -> str:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width:.0f}" '
        f'height="{height:.0f}" viewBox="0 0 {width:.0f} {height:.0f}">'
        f'<rect width="100%" height="100%" fill="#ffffff" />'
    )


def _arrow_marker_def() -> str:
    return (
        '<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" '
        'markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
        f'<path d="M0,0 L10,5 L0,10 z" fill="{_EDGE_COLOR}" /></marker></defs>'
    )


def _title_text(title: str, width: float) -> str:
    return (
        f'<text x="{width / 2:.0f}" y="{_CANVAS_PADDING:.0f}" font-family="sans-serif" '
        f'font-size="{_TITLE_FONT_SIZE}" font-weight="600" fill="{_TEXT_COLOR}" '
        f'text-anchor="middle">{escape(_truncate(title, 60))}</text>'
    )


def _group_rect(name: str, bounds: tuple[float, float, float, float]) -> str:
    x0, y0, x1, y1 = bounds
    return (
        f'<rect x="{x0:.0f}" y="{y0:.0f}" width="{(x1 - x0):.0f}" height="{(y1 - y0):.0f}" '
        f'rx="10" fill="none" stroke="{_GROUP_STROKE}" stroke-width="1.5" '
        'stroke-dasharray="4 3" />'
        f'<text x="{(x0 + 8):.0f}" y="{(y0 + 16):.0f}" font-family="sans-serif" '
        f'font-size="{_LABEL_FONT_SIZE}" fill="{_GROUP_STROKE}">{escape(_truncate(name, 40))}</text>'
    )


def _node_box(node: DiagramNode, position: Position) -> str:
    cx, cy = position
    x0, y0 = cx - _BOX_WIDTH / 2, cy - _BOX_HEIGHT / 2
    return (
        f'<rect x="{x0:.0f}" y="{y0:.0f}" width="{_BOX_WIDTH:.0f}" height="{_BOX_HEIGHT:.0f}" '
        f'rx="8" fill="{_NODE_FILL}" stroke="{_NODE_STROKE}" stroke-width="1.5" />'
        f'<text x="{cx:.0f}" y="{(cy + 5):.0f}" font-family="sans-serif" '
        f'font-size="{_NODE_FONT_SIZE}" fill="{_TEXT_COLOR}" text-anchor="middle">'
        f"{escape(_truncate(node.label, 28))}</text>"
    )


def _edge_line(edge: DiagramEdge, positions: dict[str, Position]) -> str:
    x1, y1 = positions[edge.source]
    x2, y2 = positions[edge.target]
    start_x, start_y = _clip_to_box_edge(x1, y1, x2, y2, _BOX_WIDTH / 2, _BOX_HEIGHT / 2)
    end_x, end_y = _clip_to_box_edge(x2, y2, x1, y1, _BOX_WIDTH / 2 + 8, _BOX_HEIGHT / 2 + 8)

    line = (
        f'<line x1="{start_x:.0f}" y1="{start_y:.0f}" x2="{end_x:.0f}" y2="{end_y:.0f}" '
        f'stroke="{_EDGE_COLOR}" stroke-width="1.5" marker-end="url(#arrow)" />'
    )
    if edge.label:
        mid_x, mid_y = (start_x + end_x) / 2, (start_y + end_y) / 2
        line += (
            f'<text x="{mid_x:.0f}" y="{(mid_y - 6):.0f}" font-family="sans-serif" '
            f'font-size="{_LABEL_FONT_SIZE}" fill="{_EDGE_COLOR}" text-anchor="middle">'
            f"{escape(_truncate(edge.label, 24))}</text>"
        )
    return line


def _clip_to_box_edge(
    cx: float, cy: float, tx: float, ty: float, half_width: float, half_height: float
) -> Position:
    """Point where a ray from (cx, cy) toward (tx, ty) exits the
    axis-aligned box of the given half-extents centered at (cx, cy).

    Plain rectangle/ray intersection — no trig, no sqrt, and safe against
    dx == 0 or dy == 0 (a purely vertical or horizontal edge).
    """
    dx, dy = tx - cx, ty - cy
    if dx == 0 and dy == 0:
        return cx, cy

    candidates = []
    if dx != 0:
        candidates.append(half_width / abs(dx))
    if dy != 0:
        candidates.append(half_height / abs(dy))
    t = min(min(candidates), 1.0)
    return cx + dx * t, cy + dy * t


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"
