"""Phase 1's built-in demo image Artifact producer (Artifacts Foundation).

This is NOT an AI/ML image-generation system, and is not meant to look
like one. It is a deterministic, local placeholder whose only purpose is
validating the complete Artifacts pipeline — declare, register, reference
on an assistant message, Open/Download/Save to Memory, survive a reload —
with a real, decodable image instead of just text bytes. No external/cloud
image-generation API is configured or called anywhere in this project; the
same width/height always produces exactly the same picture, and the
user's request text is never parsed into shapes, colors, or content by
this module (see main.py's trigger detection for what it *is* used for:
deciding whether to call this at all).

A future real image provider (OpenAI Images, Gemini Images, Flux,
ComfyUI, Stable Diffusion, etc.) plugs into the same ProducedArtifact
contract this module's output already flows through — populated from that
provider's own runner — without any change to ArtifactStore, the Artifact
API, the message model, or the frontend card. This module exists to prove
that contract is sufficient; it is not a stand-in for that future work.

No Pillow (or any other imaging library) is installed in this project's
virtualenv (`apps/server/pyproject.toml` lists only fastapi/uvicorn/
pydantic/psycopg). Rather than adding an imaging dependency for a fixed,
simple shape (solid background + a few flat-color triangles/rectangles),
this writes valid PNG bytes directly using only the standard library
(`zlib` for DEFLATE compression and CRC32) — the least invasive option per
the brief for this step. If a future phase needs real photographic/complex
rendering, that is the point to revisit adding Pillow (or a real
image-generation API), not before.
"""

from __future__ import annotations

import struct
import zlib

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

Color = tuple[int, int, int]

_BLUE_BACKGROUND: Color = (37, 99, 235)
_WHITE: Color = (255, 255, 255)


def generate_arrows_logo_png(width: int = 256, height: int = 256) -> bytes:
    """Three white arrows, evenly spaced, on a solid blue background.

    Deterministic: same width/height always produces the same image. The
    request text is not parsed into shapes/colors in Phase 1 — the trigger
    only decides *whether* to produce an image, not what it depicts.
    """
    pixels = _new_canvas(width, height, _BLUE_BACKGROUND)

    arrow_count = 3
    spacing = width // (arrow_count + 1)
    shaft_width = max(6, width // 18)
    shaft_height = height // 3
    head_half_width = max(shaft_width, width // 9)
    head_height = height // 5
    center_y = height // 2

    for index in range(arrow_count):
        center_x = spacing * (index + 1)
        _fill_rect(
            pixels,
            width,
            height,
            left=center_x - shaft_width // 2,
            top=center_y - shaft_height // 2,
            right=center_x + shaft_width // 2,
            bottom=center_y + shaft_height // 2,
            color=_WHITE,
        )
        shaft_top = center_y - shaft_height // 2
        _fill_triangle(
            pixels,
            width,
            height,
            (center_x - head_half_width, shaft_top),
            (center_x + head_half_width, shaft_top),
            (center_x, shaft_top - head_height),
            color=_WHITE,
        )

    return _encode_png(width, height, pixels)


def _new_canvas(width: int, height: int, fill: Color) -> list[bytearray]:
    row = bytearray(fill * width)
    return [bytearray(row) for _ in range(height)]


def _set_pixel(pixels: list[bytearray], width: int, height: int, x: int, y: int, color: Color) -> None:
    if 0 <= x < width and 0 <= y < height:
        offset = x * 3
        pixels[y][offset : offset + 3] = bytes(color)


def _fill_rect(
    pixels: list[bytearray],
    width: int,
    height: int,
    *,
    left: int,
    top: int,
    right: int,
    bottom: int,
    color: Color,
) -> None:
    for y in range(max(0, top), min(height, bottom)):
        for x in range(max(0, left), min(width, right)):
            _set_pixel(pixels, width, height, x, y, color)


def _fill_triangle(
    pixels: list[bytearray],
    width: int,
    height: int,
    point_a: tuple[int, int],
    point_b: tuple[int, int],
    point_c: tuple[int, int],
    *,
    color: Color,
) -> None:
    (ax, ay), (bx, by), (cx, cy) = point_a, point_b, point_c
    min_x = max(0, min(ax, bx, cx))
    max_x = min(width - 1, max(ax, bx, cx))
    min_y = max(0, min(ay, by, cy))
    max_y = min(height - 1, max(ay, by, cy))

    def sign(px: int, py: int, qx: int, qy: int, rx: int, ry: int) -> int:
        return (px - rx) * (qy - ry) - (qx - rx) * (py - ry)

    for y in range(min_y, max_y + 1):
        for x in range(min_x, max_x + 1):
            d1 = sign(x, y, ax, ay, bx, by)
            d2 = sign(x, y, bx, by, cx, cy)
            d3 = sign(x, y, cx, cy, ax, ay)
            has_negative = d1 < 0 or d2 < 0 or d3 < 0
            has_positive = d1 > 0 or d2 > 0 or d3 > 0
            if not (has_negative and has_positive):
                _set_pixel(pixels, width, height, x, y, color)


def _encode_png(width: int, height: int, pixels: list[bytearray]) -> bytes:
    """Truecolor (color type 2), 8 bits/channel, filter type 0 (None) per
    scanline — the simplest valid PNG encoding, decodable by any standard
    PNG reader (browsers included).
    """
    raw = bytearray()
    for row in pixels:
        raw.append(0)
        raw.extend(row)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw), 9)

    return (
        _PNG_SIGNATURE
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + chunk_type
        + data
        + struct.pack(">I", zlib.crc32(chunk_type + data) & 0xFFFFFFFF)
    )
