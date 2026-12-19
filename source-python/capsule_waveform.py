"""Display-only 4-bar purple waveform & 3-dot processing history.

Specification:
- Waveform: 4 bars, width 3pt, radius 1.5pt, gaps 3pt, gradient #C9A9FF -> #8F63F5.
- Heights: 4pt to 22pt, modulated by volume.
- Processing: 3 purple dots, diameter 5pt, cycling opacity.
- Canvas: 28x44 logical points.
"""
from collections import deque
import math


class CapsuleWaveform:
    """A compact 4-bar volume envelope travelling across bars."""
    def __init__(self):
        self._history = deque(maxlen=64)

    def heights(self, level, now):
        level = float(level)
        level = max(0.0, min(1.0, level)) if math.isfinite(level) else 0.0
        now = float(now)
        if not math.isfinite(now):
            return (4.0, 4.0, 4.0, 4.0)
        if self._history and now < self._history[-1][0]:
            self._history.clear()
        if self._history and now == self._history[-1][0]:
            self._history.pop()
        self._history.append((now, level))
        history = tuple(self._history)

        def sample(target):
            if not history or target < history[0][0]:
                return 0.0
            for i in range(1, len(history)):
                if target <= history[i][0]:
                    a, b = history[i - 1], history[i]
                    if b[0] - a[0] > 0.15:
                        return a[1] if target - a[0] <= 0.06 else 0.0
                    ratio = (target - a[0]) / (b[0] - a[0])
                    return a[1] + ratio * (b[1] - a[1])
            return history[-1][1]

        # 4 bars with delay offsets: [0.0, 0.04, 0.08, 0.12]
        return tuple(
            max(4.0, min(22.0, 4.0 + 18.0 * sample(now - i * 0.04) * (0.85 + 0.15 * (i % 2))))
            for i in range(4)
        )


def primitives(heights, processing=False, phase=0):
    """Immutable rounded paths in a 28x44 logical-point canvas."""
    if processing:
        p = int(phase) % 3
        opacities = (
            (1.0, 0.45, 0.25) if p == 0 else
            (0.25, 1.0, 0.45) if p == 1 else
            (0.45, 0.25, 1.0)
        )
        return tuple(
            (0.5 + i * 11.0, 19.5, 5.0, 5.0, 2.5, (201 / 255, 169 / 255, 255 / 255, opacities[i]))
            for i in range(3)
        )
    if len(heights) != 4:
        heights = tuple(heights[:4]) if len(heights) >= 4 else (4.0, 4.0, 4.0, 4.0)

    colors = (
        (201 / 255, 169 / 255, 255 / 255, 1.0),
        (182 / 255, 146 / 255, 252 / 255, 1.0),
        (163 / 255, 123 / 255, 249 / 255, 1.0),
        (143 / 255, 99 / 255, 245 / 255, 1.0),
    )
    return tuple(
        (3.5 + i * 6.0, (44.0 - float(h)) / 2.0, 3.0, float(h), 1.5, colors[i])
        for i, h in enumerate(heights)
    )


def make_image(appkit, shapes, size=(28.0, 44.0)):
    """Native offscreen drawing recipe; AppKit is supplied by caller."""
    frozen = tuple(tuple(shape[:-1]) + (tuple(shape[-1]),) for shape in shapes)

    def draw(_rect):
        for x, y, width, height, radius, color in frozen:
            appkit.NSColor.colorWithCalibratedRed_green_blue_alpha_(*color).set()
            path = appkit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                appkit.NSMakeRect(x, y, width, height), radius, radius
            )
            path.fill()
        return True

    return appkit.NSImage.imageWithSize_flipped_drawingHandler_(size, False, draw)
