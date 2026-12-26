import io

import pytest
from PIL import Image

from tldr_bot.pictures import sendable_picture, sendable_pictures


def encode(image_format, mode="RGB"):
    out = io.BytesIO()
    Image.new(mode, (4, 3), (255, 0, 0, 0) if mode == "RGBA" else (255, 0, 0)).save(out, image_format)
    return out.getvalue()


@pytest.mark.parametrize("image_format, content_type", [("PNG", "image/png"), ("JPEG", "image/jpeg"), ("GIF", "image/gif")])
def test_common_formats_are_sent_as_they_are(image_format, content_type):
    data = encode(image_format)
    assert sendable_picture(data) == (content_type, data)


@pytest.mark.parametrize("mode, content_type", [("RGB", "image/jpeg"), ("RGBA", "image/png")])
def test_other_formats_are_converted_and_keep_their_transparency(mode, content_type):
    converted, data = sendable_picture(encode("WEBP", mode))
    assert converted == content_type
    with Image.open(io.BytesIO(data)) as image:
        assert image.size == (4, 3)


def test_whatever_isnt_a_picture_is_left_out():
    png = encode("PNG")
    assert sendable_pictures((b"nonsense", png)) == [("image/png", png)]
