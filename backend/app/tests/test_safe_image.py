"""Pictures from outside are opened in one place, with named formats and a pixel limit."""
from __future__ import annotations

import io
import re
from pathlib import Path

import pytest
from PIL import Image, UnidentifiedImageError

from app.services.safe_image import COVER_FORMATS, ImageRefused, open_image

APP = Path(__file__).resolve().parents[1]


def _picture(kind: str, size: tuple[int, int] = (20, 10)) -> io.BytesIO:
    data = io.BytesIO()
    Image.new("RGB", size, "red").save(data, format=kind)
    data.seek(0)
    return data


@pytest.mark.parametrize("kind", COVER_FORMATS)
def test_expected_formats_open(kind: str) -> None:
    with open_image(_picture(kind), formats=COVER_FORMATS) as image:
        assert image.size == (20, 10) and image.format == kind


@pytest.mark.parametrize("kind", ["TIFF", "GIF", "BMP", "PPM"])
def test_other_formats_are_not_even_tried(kind: str) -> None:
    with pytest.raises(UnidentifiedImageError):
        open_image(_picture(kind), formats=COVER_FORMATS)


def test_no_format_list_is_an_error() -> None:
    with pytest.raises(ValueError):
        open_image(_picture("PNG"), formats=())


def test_a_picture_over_the_limit_is_refused_before_it_is_decoded(monkeypatch) -> None:
    monkeypatch.setenv("LYNEWRIGHT_IMAGE_MAX_PIXELS", "1000000")
    at_limit, over_limit = _picture("PNG", (1000, 1000)), _picture("PNG", (1001, 1000))
    with open_image(at_limit, formats=COVER_FORMATS) as image:
        image.load()
    monkeypatch.setattr("PIL.ImageFile.ImageFile.load", lambda _self: pytest.fail("the picture was decoded"))
    with pytest.raises(ImageRefused, match="The limit is 1 megapixels"):
        open_image(over_limit, formats=COVER_FORMATS)


def test_nothing_else_opens_pictures_directly() -> None:
    direct = [
        path.relative_to(APP).as_posix() for path in APP.rglob("*.py")
        if "tests" not in path.parts and re.search(r"\bImage\.open\(", path.read_text(encoding="utf-8"))
    ]
    assert direct == ["services/safe_image.py"]
