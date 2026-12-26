"""Pictures the agent wants to send, as something every Signal app shows."""

import io
import logging

from PIL import Image

log = logging.getLogger(__name__)

# What every app shows as it is, by how the file starts.
_SHOWN = {b"\xff\xd8\xff": "image/jpeg", b"\x89PNG\r\n\x1a\n": "image/png", b"GIF8": "image/gif"}


def sendable_picture(data: bytes) -> tuple[str, bytes] | None:
    """The picture as (content type, data), converted if it's in another format like WebP. None if it can't be read."""
    for start, content_type in _SHOWN.items():
        if data.startswith(start):
            return content_type, data
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            transparent = "A" in image.getbands() or "transparency" in image.info
            out = io.BytesIO()
            if transparent:
                image.convert("RGBA").save(out, "PNG")
                return "image/png", out.getvalue()
            image.convert("RGB").save(out, "JPEG", quality=92)
            return "image/jpeg", out.getvalue()
    except (OSError, ValueError, Image.DecompressionBombError) as e:
        log.warning("Dropping a picture that can't be read: %s", e)
        return None


def sendable_pictures(images: tuple[bytes, ...]) -> list[tuple[str, bytes]]:
    return [picture for data in images if (picture := sendable_picture(data)) is not None]
