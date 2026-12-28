"""The one way to open a picture that came from outside Lynewright.

Pillow tries every format it knows, including rarely used ones with a history
of security problems, and decodes pictures of almost any size. Callers name the
few formats they expect, and a picture over the pixel limit is refused from its
header, before any memory is spent on it.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, BinaryIO, Sequence

from app.config import get_settings

if TYPE_CHECKING:
    from PIL.Image import Image

COVER_FORMATS = ("JPEG", "PNG")


class ImageRefused(ValueError):
    pass


def open_image(source: BinaryIO, *, formats: Sequence[str]) -> "Image":
    from PIL import Image

    if not formats:
        raise ValueError("Name the image formats that are expected here.")
    image = Image.open(source, formats=tuple(formats))
    limit = get_settings().image_max_pixels
    if image.width * image.height > limit:
        image.close()
        raise ImageRefused(f"The image is too large. The limit is {limit // 1_000_000} megapixels.")
    return image
