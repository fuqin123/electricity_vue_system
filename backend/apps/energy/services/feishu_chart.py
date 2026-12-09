"""飞书卡片图表（v1.9.0）—— 纯标准库生成 PNG，不引入 matplotlib。

为什么不用 matplotlib：
  · 现场是 4GB 工控机，matplotlib 会再拉进几十 MB 依赖；
  · 只需要一张「24 小时用电柱 + 产量折线」的简单图，纯 stdlib 足够；
  · 这样飞书异常卡片不依赖额外系统库 / 字体，容器里也不会因缺字体画不出中文。

图里不画文字：具体时间、用量、产量都写在卡片 markdown 里。PNG 只负责
直观展示趋势与当前异常小时的位置（红色高亮柱）。
"""

from __future__ import annotations

import struct
import zlib
from typing import Iterable

WIDTH = 720
HEIGHT = 320
PAD_LEFT = 28
PAD_RIGHT = 20
PAD_TOP = 18
PAD_BOTTOM = 28


def _chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def _png(width: int, height: int, pixels: bytearray) -> bytes:
    """pixels = RGB 逐行（无 filter 前缀），返回完整 PNG。"""
    raw = bytearray()
    stride = width * 3
    for y in range(height):
        raw.append(0)  # filter type 0
        raw.extend(pixels[y * stride : (y + 1) * stride])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(bytes(raw), 6))
        + _chunk(b"IEND", b"")
    )


class _Canvas:
    def __init__(self, width: int, height: int) -> None:
        self.width = width
        self.height = height
        self.buf = bytearray(b"\xff" * (width * height * 3))

    def pixel(self, x: int, y: int, color: tuple[int, int, int]) -> None:
        if 0 <= x < self.width and 0 <= y < self.height:
            i = (y * self.width + x) * 3
            self.buf[i : i + 3] = bytes(color)

    def rect(self, x0: int, y0: int, x1: int, y1: int, color: tuple[int, int, int]) -> None:
        x0, x1 = max(0, min(x0, x1)), min(self.width - 1, max(x0, x1))
        y0, y1 = max(0, min(y0, y1)), min(self.height - 1, max(y0, y1))
        for y in range(y0, y1 + 1):
            i = (y * self.width + x0) * 3
            self.buf[i : i + (x1 - x0 + 1) * 3] = bytes(color) * (x1 - x0 + 1)

    def line(self, x0: int, y0: int, x1: int, y1: int, color: tuple[int, int, int], width: int = 2) -> None:
        dx = abs(x1 - x0)
        dy = -abs(y1 - y0)
        sx = 1 if x0 < x1 else -1
        sy = 1 if y0 < y1 else -1
        err = dx + dy
        while True:
            self.rect(x0 - width // 2, y0 - width // 2, x0 + width // 2, y0 + width // 2, color)
            if x0 == x1 and y0 == y1:
                break
            e2 = 2 * err
            if e2 >= dy:
                err += dy
                x0 += sx
            if e2 <= dx:
                err += dx
                y0 += sy


def _normalize(values: Iterable[float | None]) -> list[float]:
    return [float(v) if v is not None else 0.0 for v in values]


def render_usage_chart_png(
    usages: Iterable[float | None],
    outputs: Iterable[float | None],
    *,
    highlight_index: int | None = None,
    width: int = WIDTH,
    height: int = HEIGHT,
) -> bytes:
    """画「用量柱 + 产量线」，高亮异常小时（0—23）。"""
    usage = _normalize(usages)[:24]
    output = _normalize(outputs)[:24]
    usage += [0.0] * (24 - len(usage))
    output += [0.0] * (24 - len(output))

    cv = _Canvas(width, height)
    left, right = PAD_LEFT, width - PAD_RIGHT
    top, bottom = PAD_TOP, height - PAD_BOTTOM
    # 坐标轴
    axis = (180, 188, 198)
    cv.line(left, top, left, bottom, axis, 1)
    cv.line(left, bottom, right, bottom, axis, 1)

    max_u = max(usage) if any(usage) else 1.0
    max_o = max(output) if any(output) else 1.0
    plot_w = max(1, right - left)
    plot_h = max(1, bottom - top)
    slot = plot_w / 24.0
    bar_w = max(3, int(slot * 0.55))

    blue = (56, 123, 255)
    blue_dim = (156, 194, 255)
    red = (215, 49, 42)
    green = (42, 129, 75)

    for i, v in enumerate(usage):
        h = int(plot_h * (v / max_u)) if max_u > 0 else 0
        x0 = int(left + i * slot + (slot - bar_w) / 2)
        y0 = bottom - h
        color = red if highlight_index == i else blue
        cv.rect(x0, y0, x0 + bar_w, bottom - 1, color)
        if highlight_index == i:
            # 异常小时再描一条浅色底，便于一眼定位
            cv.rect(int(left + i * slot) + 1, top, int(left + (i + 1) * slot) - 1, bottom - 1, blue_dim)
            cv.rect(x0, y0, x0 + bar_w, bottom - 1, red)

    # 产量折线（绿色）
    prev: tuple[int, int] | None = None
    for i, v in enumerate(output):
        x = int(left + i * slot + slot / 2)
        y = bottom - int(plot_h * (v / max_o)) if max_o > 0 else bottom
        if prev is not None:
            cv.line(prev[0], prev[1], x, y, green, 2)
        prev = (x, y)

    return _png(width, height, cv.buf)
