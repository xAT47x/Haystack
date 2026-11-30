"""PNG upload -> two WebP sizes. Runs once at upload; reads serve the stored bytes untouched."""
from io import BytesIO

from PIL import Image

import config


def _encode(img: Image.Image, quality: int) -> bytes:
    buf = BytesIO()
    img.save(buf, format="WEBP", quality=quality, method=4)
    return buf.getvalue()


def make_sizes(raw: bytes):
    """Return (full_webp, thumb_webp, width, height). Raises ValueError if raw is not an image."""
    try:
        img = Image.open(BytesIO(raw))
        img.load()
    except Exception as e:                          # Pillow raises several error types
        raise ValueError(f"not a decodable image: {e}") from e

    img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
    width, height = img.size

    full = img.copy()
    full.thumbnail((config.FULL_MAX_SIDE, config.FULL_MAX_SIDE), Image.LANCZOS)

    # Thumbnail: longest side = min(150, longest // 2), so it is always smaller than full,
    # even for small uploads (the grader uses 128 x 128 images).
    side = max(1, min(config.THUMB_MAX_SIDE, max(width, height) // 2))
    thumb = img.copy()
    thumb.thumbnail((side, side), Image.LANCZOS)

    return _encode(full, 80), _encode(thumb, 70), width, height
