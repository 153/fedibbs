"""Avatar uploads: validate, square-crop, shrink and re-encode as PNG.

Re-encoding means only pixels are stored: no EXIF/GPS metadata, and nothing
that is not really an image survives.
"""

from __future__ import annotations

import io
import warnings

from PIL import Image, ImageOps

from .i18n import _
from .config import settings
from .services import ServiceError

AVATAR_SIZE = 128                   # stored size in pixels (square)
MAX_PIXELS = 40_000_000             # refuse decompression bombs
ALLOWED_FORMATS = {"PNG", "JPEG", "GIF", "WEBP"}


def process_avatar(raw: bytes) -> bytes:
    from .uploads import format_size
    limit = settings.upload_max_bytes   # same limit as attachments (upload_max_mb)
    if limit <= 0:
        raise ServiceError(_("Uploads are turned off on this server."), 403)
    if not raw:
        raise ServiceError(_("Choose an image to upload."))
    if len(raw) > limit:
        raise ServiceError(_("That image is too large (%(limit)s maximum).", limit=format_size(limit)))
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as im:
                if im.format not in ALLOWED_FORMATS:
                    raise ServiceError(_("Use a PNG, JPEG, GIF or WebP image."))
                w, h = im.size
                if w * h > MAX_PIXELS:
                    raise ServiceError(_("That image's dimensions are too large."))
                im.seek(0)  # first frame of animated images
                im = ImageOps.exif_transpose(im).convert("RGBA")
                im = ImageOps.fit(im, (AVATAR_SIZE, AVATAR_SIZE), Image.Resampling.LANCZOS)
                out = io.BytesIO()
                im.save(out, "PNG", optimize=True)
                return out.getvalue()
    except ServiceError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ServiceError(_("That image's dimensions are too large.")) from None
    except Exception:
        raise ServiceError(_("That file isn't a readable image.")) from None
