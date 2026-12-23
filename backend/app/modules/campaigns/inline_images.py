"""Inline image weight (I-99, ADR-0028).

Photos pasted into emails are often camera-sized (3000 px, 1 MB+) but shown at
600 px; three of them filled a step's 2.5 MB budget, and heavy emails land in
spam more often. Inline images are therefore resized to at most 1200 px wide
(sharp on 2x screens at 600 px) and re-encoded: JPEG quality 80 for anything
opaque, optimised PNG when there is real transparency. Metadata (EXIF, GPS,
ICC) is dropped after the EXIF orientation is applied. The original is kept
when the result would not be smaller. Animated images (GIF, WebP, APNG) are
kept exactly as uploaded: re-encoding would lose the animation or cost more
than it saves.

Decoding runs on untrusted bytes, in the API process, so it is bounded:
- only JPEG/PNG/GIF/WebP, recognised by their bytes (never the filename), and
  Pillow is told to parse only that format;
- at most 10 MiB of input (validate_upload);
- pixels are counted from the header before anything is decoded. JPEG is
  decoded at 1/2-1/8 scale when that still covers 1200 px (libjpeg "draft"),
  so up to MAX_JPEG_PIXELS is cheap; other formats decode in full, so they are
  capped lower (MAX_PIXELS, MAX_WEBP_PIXELS: about 230 MB peak each);
- the image is resized before it is rotated or converted, so no second
  full-size copy is made;
- at most IMAGE_DECODE_SLOTS images (setting, default 1) are decoded at once
  per API process, which caps memory under concurrent uploads; a caller that
  cannot get a slot within DECODE_WAIT_SECONDS gets ImageBusyError.
Pillow cannot be interrupted mid-decode, so time is bounded by these pixel
caps rather than a timer: the measured worst case is about 0.65 s (ADR-0028).
Request handlers are sync, so this runs on the server's worker threads, never
on the event loop. Any decoder error means "keep the original".
"""

from __future__ import annotations

import io
import threading
from dataclasses import dataclass

from PIL import Image, ImageOps

from app.core.config import get_settings
from app.modules.campaigns.attachments import sniff_image

MAX_IMAGE_WIDTH = 1200
JPEG_QUALITY = 80
# Largest image decoded, by format (measured peaks in ADR-0028). PNG/GIF decode
# in full: 25 MP peaks at about 230 MB. WebP decodes through an RGBA frame
# buffer and costs more per pixel: 12 MP peaks at about 200 MB. JPEG decodes
# at reduced scale; 80 MP stays under Pillow's own 89 MP bomb warning.
MAX_PIXELS = 25_000_000
MAX_WEBP_PIXELS = 12_000_000
MAX_JPEG_PIXELS = 80_000_000
DECODE_WAIT_SECONDS = 20.0
# Existing inline images below this are not re-processed on save: they are
# already light, and every save would otherwise download them again.
RESIZE_MIN_BYTES = 150_000

_decode_slots: threading.BoundedSemaphore | None = None
_decode_slots_lock = threading.Lock()
_PIL_FORMAT = {"jpeg": "JPEG", "png": "PNG", "gif": "GIF", "webp": "WEBP"}
_ORIENTATION = 0x0112
_TRANSPOSE = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}
_DECODE_ERRORS = (OSError, ValueError, SyntaxError, Image.DecompressionBombError)


class ImageBusyError(Exception):
    """Every decode slot stayed busy for DECODE_WAIT_SECONDS."""


@dataclass(frozen=True)
class OptimisedImage:
    data: bytes
    # Same name with the extension of the new format (validate_upload checks
    # that the bytes match the extension).
    filename: str


def _slots() -> threading.BoundedSemaphore:
    """The process's decode gate, sized by IMAGE_DECODE_SLOTS on first use."""
    global _decode_slots
    with _decode_slots_lock:
        if _decode_slots is None:
            _decode_slots = threading.BoundedSemaphore(
                get_settings().image_decode_slots
            )
        return _decode_slots


def _open(data: bytes, kind: str) -> Image.Image:
    return Image.open(io.BytesIO(data), formats=[_PIL_FORMAT[kind]])


def _pixel_limit(kind: str) -> int:
    return {"jpeg": MAX_JPEG_PIXELS, "webp": MAX_WEBP_PIXELS}.get(kind, MAX_PIXELS)


def is_animated(data: bytes) -> bool:
    """Whether the image has more than one frame (read from headers only)."""
    kind = sniff_image(data)
    if kind is None:
        return False
    try:
        with _open(data, kind) as img:
            if img.width * img.height > _pixel_limit(kind):
                return False
            return bool(getattr(img, "is_animated", False))
    except _DECODE_ERRORS:
        return False


def _encode(data: bytes, kind: str) -> tuple[bytes, str] | None:
    with _open(data, kind) as source:
        if source.width * source.height > _pixel_limit(kind):
            return None
        if getattr(source, "is_animated", False):
            return None
        orientation = source.getexif().get(_ORIENTATION)
        shown_width = source.height if orientation in (5, 6, 7, 8) else source.width
        scale = min(1.0, MAX_IMAGE_WIDTH / shown_width)
        size = (
            max(1, round(source.width * scale)),
            max(1, round(source.height * scale)),
        )
        transparent = source.has_transparency_data
        if kind == "jpeg":
            source.draft("RGB", size)  # decode at 1/2..1/8 scale, still >= size
        mode = "RGBA" if transparent else "RGB"
        img = source if source.mode == mode else source.convert(mode)
        if img.size != size:
            img = img.resize(size, Image.Resampling.LANCZOS, reducing_gap=3.0)
        if orientation in _TRANSPOSE:
            img = img.transpose(_TRANSPOSE[orientation])
        # Alpha that is opaque everywhere is not transparency: send a JPEG.
        if transparent and ImageOps.invert(img.getchannel("A")).getbbox() is None:
            img, transparent = img.convert("RGB"), False
        out = io.BytesIO()
        if transparent:
            img.save(out, "PNG", optimize=True)
            return out.getvalue(), "png"
        img.save(out, "JPEG", quality=JPEG_QUALITY, optimize=True)
        return out.getvalue(), "jpg"


def optimise_image(data: bytes, filename: str) -> OptimisedImage | None:
    """A smaller encoding of an inline image, or None to keep the original.
    Raises ImageBusyError when no decode slot frees up in time."""
    kind = sniff_image(data)
    if kind is None:
        return None
    slots = _slots()
    if not slots.acquire(timeout=DECODE_WAIT_SECONDS):
        raise ImageBusyError
    try:
        encoded = _encode(data, kind)
    except _DECODE_ERRORS:
        return None
    finally:
        slots.release()
    if encoded is None or len(encoded[0]) >= len(data):
        return None
    result, new_ext = encoded
    stem, dot, ext = filename.rpartition(".")
    if not dot:
        stem = filename
    if new_ext == "jpg" and ext.lower() == "jpeg":
        new_ext = ext  # keep "photo.jpeg" as it was named
    return OptimisedImage(data=result, filename=f"{stem}.{new_ext}")
