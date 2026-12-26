"""Picture shown in the live view until the camera's video starts."""

from __future__ import annotations

import io
from functools import lru_cache

_TEXT = "Waking camera..."
_SIZE = (1280, 720)  # same shape as the video


@lru_cache(maxsize=1)
def waking_jpeg() -> bytes:
    """Return the "Waking camera" picture (blocking, run in executor)."""
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", _SIZE, (24, 24, 24))
    ImageDraw.Draw(image).text(
        (_SIZE[0] / 2, _SIZE[1] / 2),
        _TEXT,
        fill=(220, 220, 220),
        font=ImageFont.load_default(72),
        anchor="mm",
    )
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=85)
    return buf.getvalue()
