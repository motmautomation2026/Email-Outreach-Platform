"""Inline image weight (I-99, ADR-0028).

Photos pasted into emails are often camera-sized (3000 px, 1 MB+) but shown at
600 px; three of them filled a step's 2.5 MB budget, and heavy emails land in
spam more often. Inline images are therefore resized to at most 1200 px wide
(sharp on 2x screens at 600 px) and re-encoded: JPEG quality 80 for anything
opaque, optimised PNG when there is real transparency. Metadata (EXIF, GPS,
ICC) is dropped after the EXIF orientation is applied. The original is kept
when the result would not be smaller.

Decoding runs on untrusted bytes: only PNG/JPEG/WebP that already passed
validate_upload (<= 2.5 MiB, signature checked), at most MAX_PIXELS pixels
(checked from the header before decoding), and any decoder error means "keep
the original". GIFs are left alone (they may be animated).
"""

from __future__ import annotations

import io
from dataclasses import dataclass

from PIL import Image, ImageOps

MAX_IMAGE_WIDTH = 1200
JPEG_QUALITY = 80
# 40 MP: more than any camera photo; a bigger header is a decompression bomb.
MAX_PIXELS = 40_000_000
# Existing inline images below this are not re-processed on save: they are
# already light, and every save would otherwise download them again.
RESIZE_MIN_BYTES = 150_000

_OPTIMISABLE = {"png", "jpg", "jpeg", "webp"}


@dataclass(frozen=True)
class OptimisedImage:
    data: bytes
    # Same name with the extension of the new format (validate_upload checks
    # that the bytes match the extension).
    filename: str


def _has_transparency(img: Image.Image) -> bool:
    if img.mode in ("RGBA", "LA", "PA") or (
        img.mode == "P" and "transparency" in img.info
    ):
        # Any pixel less than fully opaque: the inverted alpha is non-zero there.
        alpha = img.convert("RGBA").getchannel("A")
        return ImageOps.invert(alpha).getbbox() is not None
    return False


def optimise_image(data: bytes, filename: str) -> OptimisedImage | None:
    """A smaller encoding of an inline image, or None to keep the original."""
    stem, dot, ext = filename.rpartition(".")
    if not dot or ext.lower() not in _OPTIMISABLE:
        return None
    try:
        with Image.open(io.BytesIO(data)) as source:
            if source.width * source.height > MAX_PIXELS:
                return None
            img = ImageOps.exif_transpose(source)
            transparent = _has_transparency(img)
            img = img.convert("RGBA" if transparent else "RGB")
            if img.width > MAX_IMAGE_WIDTH:
                height = max(1, round(img.height * MAX_IMAGE_WIDTH / img.width))
                img = img.resize((MAX_IMAGE_WIDTH, height), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            if transparent:
                img.save(out, "PNG", optimize=True)
                new_ext = "png"
            else:
                img.save(out, "JPEG", quality=JPEG_QUALITY, optimize=True)
                new_ext = "jpg"
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None
    result = out.getvalue()
    if len(result) >= len(data):
        return None
    if new_ext == "jpg" and ext.lower() in ("jpg", "jpeg"):
        new_ext = ext  # keep "photo.jpeg" as it was named
    return OptimisedImage(data=result, filename=f"{stem}.{new_ext}")
