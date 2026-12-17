import io
from functools import lru_cache
from pathlib import Path

from anyio import CapacityLimiter, to_thread
from PIL import Image, ImageOps

from app.services.upload_service import UPLOAD_ROOT


_THUMBNAIL_SIZE = (256, 256)
_MAX_DECODED_PIXELS = 50_000_000
_MAX_SOURCE_BYTES = 64 * 1024 * 1024
_thumbnail_workers = CapacityLimiter(2)


async def photo_thumbnail(url: str) -> bytes | None:
    return await to_thread.run_sync(_load_thumbnail, url, limiter=_thumbnail_workers)


def _load_thumbnail(url: str) -> bytes | None:
    if not url.startswith("/static/"):
        return None
    try:
        root = UPLOAD_ROOT.resolve()
        source = (root / url.removeprefix("/static/")).resolve()
        if not source.is_relative_to(root) or not source.is_file():
            return None
        info = source.stat()
        if info.st_size > _MAX_SOURCE_BYTES:
            return None
        return _render_thumbnail(source, info.st_mtime_ns, info.st_size)
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


@lru_cache(maxsize=128)
def _render_thumbnail(source: Path, _mtime_ns: int, _file_size: int) -> bytes | None:
    with Image.open(source, formats=("JPEG", "PNG", "WEBP", "GIF", "BMP", "AVIF")) as original:
        # JPEG can decode at a smaller resolution without allocating the full raster.
        original.draft("RGB", _THUMBNAIL_SIZE)
        if original.width * original.height > _MAX_DECODED_PIXELS:
            return None
        original.thumbnail(_THUMBNAIL_SIZE, Image.Resampling.LANCZOS)
        image = ImageOps.exif_transpose(original)
        mode = "RGBA" if "A" in image.getbands() or "transparency" in image.info else "RGB"
        with io.BytesIO() as output:
            image.convert(mode).save(output, "WEBP", quality=76)
            return output.getvalue()
