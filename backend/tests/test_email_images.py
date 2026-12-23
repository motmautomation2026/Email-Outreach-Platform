"""I-99: inline images in visual emails render as blocks and stay light.

- Wide images (>= 200 px or no width) get display:block / max-width:100% /
  height:auto / border:0 at render (preview, test send and send) for VISUAL
  steps only; icons and HTML-mode bodies are untouched (ADR-0025).
- Uploaded inline images, and existing ones when the step is next saved, are
  resized to <= 1200 px and re-encoded when that makes them smaller.
"""

# Payloads and expected HTML read best one per line.
# ruff: noqa: E501
from __future__ import annotations

import hashlib
import io
import random
import uuid
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock

import pytest
from PIL import Image, JpegImagePlugin
from pydantic import ValidationError

from app.api.deps import WorkspaceContext
from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.modules.campaigns import inline_images
from app.modules.campaigns.attachment_service import StepAttachmentService
from app.modules.campaigns.attachments import MAX_FILE_BYTES, MAX_RAW_IMAGE_BYTES
from app.modules.campaigns.inline_images import (
    MAX_IMAGE_WIDTH,
    MAX_PIXELS,
    MAX_WEBP_PIXELS,
    ImageBusyError,
    is_animated,
    optimise_image,
)
from app.modules.campaigns.message_rendering import render_step_content
from app.modules.templates.rendering import style_block_images

BLOCK = "display:block;max-width:100%;height:auto;border:0"


# --- render: images as blocks ------------------------------------------------


class TestStyleBlockImages:
    def test_two_wide_images_in_one_paragraph_become_blocks(self) -> None:
        # The Alan Scott step: side by side in Gmail on a wide screen.
        html = '<p><img src="cid:a" width="600"><img src="cid:b" width="600"></p>'
        assert style_block_images(html) == (
            f'<p><img src="cid:a" width="600" style="{BLOCK}">'
            f'<img src="cid:b" width="600" style="{BLOCK}"></p>'
        )

    @pytest.mark.parametrize("width", ["24", "100", "150", "199"])
    def test_icons_stay_inline(self, width: str) -> None:
        html = f'<p>Call <img src="cid:i" width="{width}"> us</p>'
        assert style_block_images(html) == html

    def test_small_css_width_stays_inline(self) -> None:
        html = '<img src="cid:i" style="width:32px">'
        assert style_block_images(html) == html

    @pytest.mark.parametrize(
        "tag",
        [
            '<img src="cid:a">',
            '<img src="cid:a" width="100%">',
            '<img src="cid:a" width="200">',
        ],
    )
    def test_no_width_percent_or_200_is_styled(self, tag: str) -> None:
        assert BLOCK in style_block_images(tag)

    def test_existing_styles_are_kept_and_not_overridden(self) -> None:
        html = '<img src="cid:a" width="480" style="border-radius:8px; display:inline-block">'
        assert style_block_images(html) == (
            '<img src="cid:a" width="480" style="border-radius:8px; display:inline-block;'
            'max-width:100%;height:auto;border:0">'
        )

    def test_is_idempotent(self) -> None:
        once = style_block_images('<p><img src="cid:a" width="600"></p>')
        assert style_block_images(once) == once

    def test_self_closed_tag(self) -> None:
        assert (
            style_block_images('<img src="cid:a" />')
            == f'<img src="cid:a" style="{BLOCK}" />'
        )


class TestRenderModes:
    BODY = '<p><img src="cid:a" width="600"><img src="cid:b" width="600"></p>'

    def _render(self, mode: str | None) -> str:
        return render_step_content(
            subject="S",
            body_html=self.BODY,
            frozen_variables={},
            renderer_version=1,
            editor_mode=mode,
        ).body_html

    def test_visual_steps_render_images_as_blocks(self) -> None:
        assert self._render("VISUAL").count(BLOCK) == 2

    @pytest.mark.parametrize("mode", ["HTML", None])
    def test_html_mode_and_unknown_mode_are_untouched(self, mode: str | None) -> None:
        # ADR-0025: an HTML-mode body is sent as written. No mode (templates,
        # generated emails) keeps today's output too.
        assert self._render(mode) == self.BODY

    def test_blank_lines_still_rendered_for_visual_steps(self) -> None:
        # I-83 regression: empty paragraphs still get their <br>.
        out = render_step_content(
            subject="S",
            body_html="<p>A</p><p></p><p>B</p>",
            frozen_variables={},
            renderer_version=1,
            editor_mode="VISUAL",
        ).body_html
        assert out == "<p>A</p><p><br></p><p>B</p>"


# --- weight: resize and re-encode ---------------------------------------------


def _photo(width: int, height: int, *, quality: int = 95, exif: bool = True) -> bytes:
    """A synthetic camera-like photo: gradients plus sensor-like noise, saved at
    high quality with EXIF, so it weighs what a phone/marketing photo does."""
    rng = random.Random(7)
    small = Image.new("RGB", (width // 8, height // 8))
    small.putdata(
        [
            (
                (x * 255 // (width // 8) + rng.randint(-40, 40)) % 256,
                (y * 255 // (height // 8) + rng.randint(-40, 40)) % 256,
                rng.randint(60, 200),
            )
            for y in range(height // 8)
            for x in range(width // 8)
        ]
    )
    img = small.resize((width, height), Image.BICUBIC)
    noise = Image.effect_noise((width, height), 24).convert("RGB")
    img = Image.blend(img, noise, 0.18)
    out = io.BytesIO()
    kwargs: dict[str, Any] = {"quality": quality}
    if exif:
        data = Image.Exif()
        data[0x010F] = "SyntheticCam"  # Make
        data[0x0112] = 1  # Orientation
        kwargs["exif"] = data.tobytes()
    img.save(out, "JPEG", **kwargs)
    return out.getvalue()


def _logo_png(width: int = 160, height: int = 60) -> bytes:
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    for x in range(20, width - 20):
        for y in range(15, height - 15):
            img.putpixel((x, y), (232, 93, 4, 255))
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()


def _badge() -> bytes:
    """A ~26 KB photographic badge, as the third Alan Scott image."""
    img = Image.open(io.BytesIO(_photo(136, 88, exif=False))).convert("RGBA")
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()


def _open(data: bytes) -> Image.Image:
    return Image.open(io.BytesIO(data))


def _fast_jpeg(width: int, height: int, *, quality: int = 85, noise: int = 24) -> bytes:
    """A big photo-like JPEG, quickly: a gradient blended with noise."""
    base = Image.linear_gradient("L").resize((width, height)).convert("RGB")
    img = Image.blend(
        base, Image.effect_noise((width, height), noise).convert("RGB"), 0.5
    )
    out = io.BytesIO()
    img.save(out, "JPEG", quality=quality)
    return out.getvalue()


def _animated_gif(width: int, height: int, *, frames: int) -> bytes:
    images = [
        Image.effect_noise((width, height), 40 + i)
        .convert("RGB")
        .convert("P", palette=Image.Palette.ADAPTIVE)
        for i in range(frames)
    ]
    out = io.BytesIO()
    images[0].save(
        out, "GIF", save_all=True, append_images=images[1:], duration=100, loop=0
    )
    return out.getvalue()


class TestOptimiseImage:
    def test_a_large_photo_is_resized_and_recompressed(self) -> None:
        original = _photo(2400, 1600)
        result = optimise_image(original, "hero.jpg")
        assert result is not None
        img = _open(result.data)
        assert img.format == "JPEG"
        assert img.width == MAX_IMAGE_WIDTH and img.height == 800
        assert len(result.data) < len(original) // 3
        assert result.filename == "hero.jpg"
        assert not img.getexif()  # metadata stripped

    def test_a_png_photo_without_transparency_becomes_jpeg(self) -> None:
        buf = io.BytesIO()
        _open(_photo(1600, 900)).save(buf, "PNG")
        result = optimise_image(buf.getvalue(), "Screenshot 1.png")
        assert result is not None
        assert _open(result.data).format == "JPEG"
        assert result.filename == "Screenshot 1.jpg"

    def test_transparency_is_kept_as_png(self) -> None:
        img = Image.new("RGBA", (2000, 800), (255, 255, 255, 0))
        img.paste(_open(_photo(1000, 400)).convert("RGBA"), (500, 200))
        buf = io.BytesIO()
        img.save(buf, "PNG")
        result = optimise_image(buf.getvalue(), "cut-out.png")
        assert result is not None
        out = _open(result.data)
        assert out.format == "PNG" and out.mode == "RGBA" and out.width == 1200
        assert out.getchannel("A").getextrema()[0] == 0

    def test_exif_orientation_is_applied_before_metadata_is_dropped(self) -> None:
        img = _open(_photo(1600, 800, exif=False))
        exif = Image.Exif()
        exif[0x0112] = 6  # rotate 90 degrees clockwise to display
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=95, exif=exif.tobytes())
        result = optimise_image(buf.getvalue(), "phone.jpg")
        assert result is not None
        out = _open(result.data)
        assert (out.width, out.height) == (800, 1600)  # portrait, as displayed

    def test_a_small_image_is_kept_when_re_encoding_is_not_smaller(self) -> None:
        assert optimise_image(_logo_png(), "logo.png") is None

    @pytest.mark.parametrize(
        "data", [b"%PDF-1.7 rest", b"<svg></svg>", b"BM\x00\x00\x00\x00"]
    )
    def test_non_images_are_left_alone_whatever_their_name(self, data: bytes) -> None:
        assert optimise_image(data, "photo.jpg") is None

    def test_the_format_comes_from_the_bytes_not_the_name(self) -> None:
        buf = io.BytesIO()
        _open(_photo(1600, 900)).save(buf, "PNG")
        result = optimise_image(buf.getvalue(), "photo.gif")  # a PNG, misnamed
        assert result is not None
        assert _open(result.data).format == "JPEG"
        assert result.filename == "photo.jpg"

    def test_a_static_gif_is_resized_like_any_other_image(self) -> None:
        buf = io.BytesIO()
        _open(_photo(2400, 1600)).convert("P", palette=Image.Palette.ADAPTIVE).save(
            buf, "GIF"
        )
        result = optimise_image(buf.getvalue(), "banner.gif")
        assert result is not None
        assert _open(result.data).width == MAX_IMAGE_WIDTH

    def test_an_animated_gif_is_kept_exactly_as_uploaded(self) -> None:
        data = _animated_gif(1600, 900, frames=3)
        assert is_animated(data)
        assert optimise_image(data, "demo.gif") is None

    def test_a_48_megapixel_jpeg_is_decoded_at_a_reduced_scale(self) -> None:
        # Over the full-decode cap; JPEG is decoded at 1/2-1/8 scale instead.
        data = _fast_jpeg(8000, 6000)
        scales: list[tuple[int, int]] = []
        real_draft = JpegImagePlugin.JpegImageFile.draft

        def draft(self: Any, mode: Any, size: Any) -> Any:
            result = real_draft(self, mode, size)
            scales.append(self.size)
            return result

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(JpegImagePlugin.JpegImageFile, "draft", draft)
            result = optimise_image(data, "phone-48mp.jpg")
        assert result is not None
        assert _open(result.data).width == MAX_IMAGE_WIDTH
        assert scales == [(2000, 1500)]  # decoded at 1/4: 3 MP, not 48 MP

    def test_undecodable_bytes_are_left_alone(self) -> None:
        assert optimise_image(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64, "x.png") is None

    def test_huge_pixel_counts_are_not_decoded(self) -> None:
        # A small file can declare enormous dimensions (decompression bomb).
        buf = io.BytesIO()
        Image.new("1", (10_000, 10_000)).save(buf, "PNG")
        assert len(buf.getvalue()) < 100_000
        assert optimise_image(buf.getvalue(), "bomb.png") is None

    @pytest.mark.parametrize(
        ("fmt", "cap"), [("PNG", MAX_PIXELS), ("WEBP", MAX_WEBP_PIXELS)]
    )
    def test_a_fully_decoded_format_over_its_cap_is_not_decoded(
        self, fmt: str, cap: int
    ) -> None:
        side = int(cap**0.5) + 1
        buf = io.BytesIO()
        Image.new("RGB", (side, side), "white").save(buf, fmt)
        assert optimise_image(buf.getvalue(), "flat.img") is None
        smaller = io.BytesIO()
        Image.new("RGB", (side - 2, side - 2), "white").save(smaller, fmt)
        assert optimise_image(smaller.getvalue(), "flat.img") is not None

    def test_decoding_waits_for_a_free_slot_then_gives_up(self) -> None:
        # Bounds memory: at most IMAGE_DECODE_SLOTS images (default 1) at once.
        slots = inline_images._slots()
        held = 0
        try:
            while slots.acquire(blocking=False):
                held += 1
            assert held == get_settings().image_decode_slots == 1
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(inline_images, "DECODE_WAIT_SECONDS", 0.05)
                with pytest.raises(ImageBusyError):
                    optimise_image(_photo(1600, 900), "hero.jpg")
        finally:
            for _ in range(held):
                slots.release()
        assert optimise_image(_photo(1600, 900), "hero.jpg") is not None


class TestDecodeSlotsSetting:
    """IMAGE_DECODE_SLOTS: decode concurrency per API process (memory)."""

    @staticmethod
    def _settings(**overrides: object) -> Settings:
        return Settings(
            _env_file=None,  # type: ignore[call-arg]
            database_url="postgresql://x",
            redis_url="redis://x",
            **overrides,  # type: ignore[arg-type]
        )

    def test_default_is_one_image_at_a_time(self) -> None:
        assert self._settings().image_decode_slots == 1

    def test_the_environment_sets_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("IMAGE_DECODE_SLOTS", "3")
        assert self._settings().image_decode_slots == 3

    @pytest.mark.parametrize("value", [0, -1, 9])
    def test_invalid_values_are_rejected_at_startup(self, value: int) -> None:
        with pytest.raises(ValidationError):
            self._settings(image_decode_slots=value)

    def test_the_decode_gate_uses_the_setting(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(inline_images, "_decode_slots", None)
        monkeypatch.setattr(
            inline_images, "get_settings", lambda: self._settings(image_decode_slots=3)
        )
        slots = inline_images._slots()
        assert inline_images._slots() is slots  # one gate per process
        held = 0
        while slots.acquire(blocking=False):
            held += 1
        for _ in range(held):
            slots.release()
        assert held == 3


def test_alan_scott_like_step_before_after(capsys: pytest.CaptureFixture[str]) -> None:
    """Two ~1.1 MB photos and a ~26 KB graphic (the Alan Scott step weighed
    2.3 MB of the 2.5 MB limit). Prints the before/after report."""
    images = [
        ("photo-1.jpg", _photo(2400, 1600, quality=88)),
        ("photo-2.jpg", _photo(2400, 1600, quality=88)),
        ("badge.png", _badge()),
    ]
    before = after = 0
    lines = []
    for name, data in images:
        result = optimise_image(data, name)
        size = len(result.data) if result else len(data)
        before += len(data)
        after += size
        lines.append(f"{name}: {len(data):,} -> {size:,} bytes")
    with capsys.disabled():
        print(
            "\nI-99 before/after:",
            *lines,
            f"total: {before:,} -> {after:,}",
            sep="\n  ",
        )
    assert 2_000_000 < before < 2_621_440
    assert after < 600_000


# --- service: upload and next save --------------------------------------------

WS, USER, CAMPAIGN, STEP, SEQUENCE = (uuid.uuid4() for _ in range(5))


class FakeStorage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.deleted: list[str] = []

    def upload_object(self, key: str, *, content_type: str, data: bytes) -> None:
        self.objects[key] = data

    def download_object(self, key: str) -> bytes:
        return self.objects[key]

    def delete_object(self, key: str) -> None:
        self.deleted.append(key)


def _context() -> WorkspaceContext:
    ctx = MagicMock(spec=WorkspaceContext)
    ctx.workspace_id, ctx.user_id, ctx.role_code = WS, USER, "owner"
    return ctx


def _inline_row(data: bytes, name: str, content_id: str) -> dict[str, Any]:
    return {
        "id": uuid.uuid4(),
        "step_id": STEP,
        "campaign_id": CAMPAIGN,
        "sequence_id": SEQUENCE,
        "filename": name,
        "content_type": "image/png" if name.endswith(".png") else "image/jpeg",
        "size_bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "disposition": "INLINE",
        "content_id": content_id,
        "storage_key": f"{WS}/{CAMPAIGN}/{STEP}/old-{name}",
        "created_at": datetime.now(UTC),
    }


def _service(
    status: str = "DRAFT", existing: list[dict[str, Any]] | None = None
) -> tuple[StepAttachmentService, FakeStorage, MagicMock]:
    storage = FakeStorage()
    service = StepAttachmentService(MagicMock(), storage_factory=lambda: storage)
    repo = MagicMock()
    repo.get_campaign.return_value = {
        "id": CAMPAIGN,
        "status": status,
        "activation_id": None,
    }
    repo.get_step.return_value = {
        "id": STEP,
        "campaign_id": CAMPAIGN,
        "sequence_id": SEQUENCE,
        "kind": "EMAIL",
    }
    repo.list_step_attachments.return_value = existing or []
    repo.insert_attachment.side_effect = lambda **kw: {
        "id": uuid.uuid4(),
        "created_at": datetime.now(UTC),
        **{k: v for k, v in kw.items() if k != "created_by"},
    }
    service.repo = repo
    return service, storage, repo


class TestUploadShrinks:
    def test_an_inline_photo_is_stored_resized(self) -> None:
        service, storage, repo = _service()
        original = _photo(2400, 1600)
        attachment, created = service.upload(
            _context(),
            CAMPAIGN,
            STEP,
            filename="hero.jpg",
            data=original,
            disposition="INLINE",
        )
        assert created
        (stored,) = storage.objects.values()
        assert len(stored) < len(original) // 3
        assert _open(stored).width == MAX_IMAGE_WIDTH
        kwargs = repo.insert_attachment.call_args.kwargs
        assert kwargs["size_bytes"] == len(stored)
        assert kwargs["sha256"] == hashlib.sha256(stored).hexdigest()
        assert attachment.size_bytes == len(stored)

    def test_an_attached_photo_file_is_sent_as_uploaded(self) -> None:
        service, storage, _ = _service()
        original = _photo(2400, 1600)
        service.upload(
            _context(),
            CAMPAIGN,
            STEP,
            filename="hero.jpg",
            data=original,
            disposition="ATTACHMENT",
        )
        assert list(storage.objects.values()) == [original]

    def _upload(
        self,
        service: StepAttachmentService,
        data: bytes,
        name: str,
        disposition: str = "INLINE",
    ) -> Any:
        return service.upload(
            _context(),
            CAMPAIGN,
            STEP,
            filename=name,
            data=data,
            disposition=disposition,
        )

    def test_a_photo_up_to_10_mb_is_accepted_and_stored_shrunk(self) -> None:
        service, storage, _ = _service()
        original = _fast_jpeg(6000, 4000)
        assert MAX_FILE_BYTES < len(original) <= MAX_RAW_IMAGE_BYTES
        attachment, created = self._upload(service, original, "camera.jpg")
        assert created
        (stored,) = storage.objects.values()
        assert len(stored) <= MAX_FILE_BYTES and _open(stored).width == MAX_IMAGE_WIDTH
        assert attachment.size_bytes == len(stored)

    def test_an_image_over_10_mb_is_refused_before_it_is_decoded(self) -> None:
        service, storage, _ = _service()
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                "app.modules.campaigns.attachment_service.optimise_image",
                MagicMock(side_effect=AssertionError),
            )
            with pytest.raises(AppError) as exc:
                self._upload(
                    service, b"\xff\xd8\xff" + b"\x00" * MAX_RAW_IMAGE_BYTES, "huge.jpg"
                )
        assert exc.value.code == "attachment_too_large"
        assert "10 MB" in exc.value.message
        assert not storage.objects

    def test_an_animated_gif_over_the_limit_is_refused_clearly(self) -> None:
        service, storage, _ = _service()
        data = _animated_gif(800, 600, frames=12)
        assert MAX_FILE_BYTES < len(data) <= MAX_RAW_IMAGE_BYTES
        with pytest.raises(AppError) as exc:
            self._upload(service, data, "demo.gif")
        assert exc.value.code == "attachment_too_large"
        assert "Animated" in exc.value.message and "2.5 MB" in exc.value.message
        assert not storage.objects

    def test_an_image_still_too_big_after_shrinking_is_refused_clearly(self) -> None:
        # Already 1200 px wide and pure noise: re-encoding can't get it under 2.5 MB.
        service, storage, _ = _service()
        data = _fast_jpeg(1200, 4800, quality=95, noise=200)
        assert MAX_FILE_BYTES < len(data) <= MAX_RAW_IMAGE_BYTES
        with pytest.raises(AppError) as exc:
            self._upload(service, data, "noise.jpg")
        assert exc.value.code == "attachment_too_large"
        assert "after shrinking" in exc.value.message and "2.5 MB" in exc.value.message
        assert not storage.objects

    def test_an_attached_file_over_2_5_mb_is_still_refused(self) -> None:
        service, storage, _ = _service()
        with pytest.raises(AppError) as exc:
            self._upload(service, _fast_jpeg(6000, 4000), "camera.jpg", "ATTACHMENT")
        assert exc.value.code == "attachment_too_large"
        assert not storage.objects

    def test_a_busy_decoder_refuses_the_upload_with_a_retry_message(self) -> None:
        service, storage, _ = _service()
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                "app.modules.campaigns.attachment_service.optimise_image",
                MagicMock(side_effect=ImageBusyError),
            )
            with pytest.raises(AppError) as exc:
                self._upload(service, _photo(2400, 1600), "hero.jpg")
        assert (exc.value.code, exc.value.status_code) == ("image_busy", 503)
        assert not storage.objects


class TestNextSaveShrinksExisting:
    def test_large_existing_images_are_replaced_under_the_same_content_id(self) -> None:
        big = _photo(3000, 2000, quality=92)
        logo = _logo_png()
        rows = [
            _inline_row(big, "photo.jpg", "cidPhoto01"),
            _inline_row(logo, "logo.png", "cidLogo001"),
        ]
        service, storage, repo = _service(existing=rows)
        storage.objects[rows[0]["storage_key"]] = big
        storage.objects[rows[1]["storage_key"]] = logo

        assert service.optimise_inline_images(_context(), CAMPAIGN, STEP) == 1

        repo.delete_attachment.assert_called_once_with(
            workspace_id=WS, attachment_id=rows[0]["id"]
        )
        kwargs = repo.insert_attachment.call_args.kwargs
        assert kwargs["content_id"] == "cidPhoto01"  # the body keeps working unchanged
        assert kwargs["size_bytes"] < len(big) // 3
        assert kwargs["storage_key"] != rows[0]["storage_key"]
        # The old object is left (a rolled-back request must not lose it).
        assert storage.deleted == []

    def test_nothing_happens_without_large_images(self) -> None:
        logo = _logo_png()
        service, storage, repo = _service(
            existing=[_inline_row(logo, "logo.png", "cidLogo001")]
        )
        assert service.optimise_inline_images(_context(), CAMPAIGN, STEP) == 0
        repo.delete_attachment.assert_not_called()

    def test_a_busy_decoder_leaves_images_for_a_later_save(self) -> None:
        big = _photo(3000, 2000, quality=92)
        row = _inline_row(big, "photo.jpg", "cidPhoto01")
        service, storage, repo = _service(existing=[row])
        storage.objects[row["storage_key"]] = big
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                "app.modules.campaigns.attachment_service.optimise_image",
                MagicMock(side_effect=ImageBusyError),
            )
            assert service.optimise_inline_images(_context(), CAMPAIGN, STEP) == 0
        repo.insert_attachment.assert_not_called()

    def test_a_file_that_no_longer_matches_its_digest_is_left_alone(self) -> None:
        big = _photo(3000, 2000, quality=92)
        row = _inline_row(big, "photo.jpg", "cidPhoto01")
        service, storage, repo = _service(existing=[row])
        storage.objects[row["storage_key"]] = big + b"tampered"
        assert service.optimise_inline_images(_context(), CAMPAIGN, STEP) == 0
        repo.insert_attachment.assert_not_called()

    def test_a_campaign_that_cannot_be_edited_is_left_alone(self) -> None:
        big = _photo(3000, 2000, quality=92)
        service, storage, repo = _service(
            status="ACTIVE", existing=[_inline_row(big, "photo.jpg", "cidPhoto01")]
        )
        assert service.optimise_inline_images(_context(), CAMPAIGN, STEP) == 0
        repo.delete_attachment.assert_not_called()

    def test_a_lost_replace_keeps_the_original_row(self) -> None:
        big = _photo(3000, 2000, quality=92)
        row = _inline_row(big, "photo.jpg", "cidPhoto01")
        service, storage, repo = _service(existing=[row])
        storage.objects[row["storage_key"]] = big
        repo.insert_attachment.side_effect = None
        repo.insert_attachment.return_value = None  # e.g. a concurrent identical upload
        assert service.optimise_inline_images(_context(), CAMPAIGN, STEP) == 0
        service.session.begin_nested.return_value.rollback.assert_called_once()
