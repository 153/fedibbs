"""Checking and cleaning files attached to posts.

Which extensions are allowed and how big a file may be come from the config
(`upload_types`, `upload_max_mb`). Images are opened with Pillow to make sure they
really are images; still JPEG/PNG/WebP images are re-saved without their metadata
(camera details, GPS location). Other allowed types are stored as they are and only
ever served as downloads.
"""

from __future__ import annotations

import io
import mimetypes
import re
import warnings
from dataclasses import dataclass

from .i18n import _
from .config import settings

# Extension -> Pillow format name, for the image types we know how to check.
IMAGE_EXTENSIONS = {"jpg": "JPEG", "jpeg": "JPEG", "png": "PNG", "gif": "GIF", "webp": "WEBP"}
FORMAT_TYPES = {"JPEG": "image/jpeg", "PNG": "image/png", "GIF": "image/gif", "WEBP": "image/webp"}
FORMAT_EXTENSIONS = {"JPEG": ("jpg", "jpeg"), "PNG": ("png",), "GIF": ("gif",), "WEBP": ("webp",)}
# Only these are shown inline; everything else is served as a download.
INLINE_TYPES = frozenset(FORMAT_TYPES.values())
MAX_PIXELS = 40_000_000  # refuse "decompression bombs"


class UploadError(ValueError):
    pass


@dataclass
class CleanFile:
    filename: str
    media_type: str
    data: bytes


def allowed_description() -> str:
    """e.g. "JPG, JPEG, PNG, GIF or WEBP, up to 2 MB"."""
    exts = [e.upper() for e in settings.upload_types]
    kinds = exts[0] if len(exts) == 1 else _("%(kinds)s or %(last)s", kinds=", ".join(exts[:-1]), last=exts[-1])
    return _("%(kinds)s, up to %(size)s", kinds=kinds, size=format_size(settings.upload_max_bytes))


def format_size(n: int) -> str:
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.3g} MB"
    if n >= 1024:
        return f"{n / 1024:.3g} KB"
    return _("%(num)s bytes", num=n)


def safe_filename(name: str, ext: str) -> str:
    base = re.split(r"[\\/]", name or "")[-1]
    stem = base.rsplit(".", 1)[0] if "." in base else base
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_.-")[:80] or "file"
    return f"{stem}.{ext}"


def _extension(name: str) -> str:
    base = re.split(r"[\\/]", name or "")[-1]
    return base.rsplit(".", 1)[1].lower() if "." in base else ""


def process_upload(filename: str, raw: bytes) -> CleanFile:
    if not settings.uploads_enabled:
        raise UploadError(_("Attachments are turned off on this server."))
    ext = _extension(filename)
    if ext not in settings.upload_types:
        raise UploadError(_("That kind of file isn't allowed. Attach %(kinds)s.", kinds=allowed_description()))
    if not raw:
        raise UploadError(_("The attached file is empty."))
    if len(raw) > settings.upload_max_bytes:
        raise UploadError(_("The attached file is too big (%(size)s). The limit is %(limit)s.",
                            size=format_size(len(raw)), limit=format_size(settings.upload_max_bytes)))
    if ext in IMAGE_EXTENSIONS:
        return _process_image(filename, ext, raw)
    media_type = mimetypes.guess_type(f"x.{ext}")[0] or "application/octet-stream"
    if media_type in INLINE_TYPES:   # never let a non-image claim an image type
        media_type = "application/octet-stream"
    return CleanFile(safe_filename(filename, ext), media_type, raw)


def _process_image(filename: str, ext: str, raw: bytes) -> CleanFile:
    from PIL import Image, UnidentifiedImageError

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            img = Image.open(io.BytesIO(raw))
            img.load()
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError,
            Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise UploadError(_("The attached file isn't a valid image.")) from None
    fmt = img.format
    if fmt not in FORMAT_TYPES:
        raise UploadError(_("The attached file isn't a JPEG, PNG, GIF or WebP image."))
    if img.width * img.height > MAX_PIXELS:
        raise UploadError(_("The attached image has too many pixels."))
    # A PNG named .jpg is fine, as long as its real type is allowed too; it gets the right extension.
    if ext not in FORMAT_EXTENSIONS[fmt]:
        ext = next((e for e in FORMAT_EXTENSIONS[fmt] if e in settings.upload_types), "")
        if not ext:
            raise UploadError(_("That kind of file isn't allowed. Attach %(kinds)s.", kinds=allowed_description()))
    data = raw
    animated = getattr(img, "n_frames", 1) > 1
    if fmt in ("JPEG", "PNG", "WEBP") and not animated:
        data = _strip_metadata(img, fmt) or raw
    return CleanFile(safe_filename(filename, ext), FORMAT_TYPES[fmt], data)


def _strip_metadata(img, fmt: str) -> bytes | None:
    """Re-save without EXIF/XMP/text chunks (keeps the colour profile and orientation)."""
    from PIL import ImageOps

    try:
        icc = img.info.get("icc_profile")
        out_img = ImageOps.exif_transpose(img)
        buf = io.BytesIO()
        opts: dict = {"icc_profile": icc} if icc else {}
        if fmt == "JPEG":
            if out_img.mode not in ("RGB", "L", "CMYK"):
                out_img = out_img.convert("RGB")
            out_img.save(buf, "JPEG", quality=90, **opts)
        elif fmt == "PNG":
            if "transparency" in img.info and out_img.mode in ("P", "L", "RGB"):
                opts["transparency"] = img.info["transparency"]
            out_img.save(buf, "PNG", optimize=True, **opts)
        else:
            out_img.save(buf, "WEBP", quality=90, lossless=img.info.get("lossless", False), **opts)
        return buf.getvalue()
    except (OSError, ValueError):
        return None
