"""Draws the SpecStrike icon (a white bolt on an orange disc) into an .ico with PNG images, without Pillow."""
from __future__ import annotations

import struct
import sys
import zlib
from pathlib import Path

ORANGE, WHITE = (217, 72, 15), (255, 255, 255)
BOLT = [(0.58, 0.10), (0.26, 0.56), (0.47, 0.56), (0.40, 0.90), (0.74, 0.42), (0.53, 0.42), (0.62, 0.10)]


def inside(x: float, y: float, polygon) -> bool:
    hit = False
    for (x1, y1), (x2, y2) in zip(polygon, polygon[1:] + polygon[:1]):
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            hit = not hit
    return hit


def pixel(size: int, px: int, py: int) -> tuple[int, int, int, int]:
    samples, color = 4, [0, 0, 0, 0]  # 4x4 supersampling for smooth edges
    for sx in range(samples):
        for sy in range(samples):
            x, y = (px + (sx + 0.5) / samples) / size, (py + (sy + 0.5) / samples) / size
            if (x - 0.5) ** 2 + (y - 0.5) ** 2 > 0.47 ** 2:
                continue
            rgb = WHITE if inside(x, y, BOLT) else ORANGE
            for i in range(3):
                color[i] += rgb[i]
            color[3] += 255
    n = samples * samples
    covered = color[3] // 255 or 1
    return (color[0] // covered, color[1] // covered, color[2] // covered, color[3] // n)


def png(size: int) -> bytes:
    rows = b"".join(b"\x00" + b"".join(bytes(pixel(size, x, y)) for x in range(size)) for y in range(size))
    chunk = lambda kind, data: struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b""))


def ico(sizes=(16, 32, 48, 256)) -> bytes:
    images = [png(s) for s in sizes]
    header = struct.pack("<HHH", 0, 1, len(images))
    offset, entries = 6 + 16 * len(images), b""
    for size, image in zip(sizes, images):
        entries += struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(image), offset)
        offset += len(image)
    return header + entries + b"".join(images)


if __name__ == "__main__":
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "specstrike.ico")
    out.write_bytes(ico())
    print(f"wrote {out} ({out.stat().st_size} bytes)")
