"""Image probing, thumbnails and format conversion (Pillow)."""

from __future__ import annotations

import io
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps, features

# Comic scans can be big (600dpi double-page spreads); keep a bomb guard but
# allow far more than Pillow's default.
Image.MAX_IMAGE_PIXELS = 400_000_000

# target format id -> (Pillow format, file extension)
FORMATS = {
    "jpeg": ("JPEG", ".jpg"),
    "png": ("PNG", ".png"),
    "webp": ("WEBP", ".webp"),
}
if features.check("avif"):
    FORMATS["avif"] = ("AVIF", ".avif")

# Pillow format -> extension when re-encoding in the original format
_KEEP_EXT = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "GIF": ".gif",
             "BMP": ".bmp", "TIFF": ".tif", "AVIF": ".avif"}

# Formats browsers can display natively
BROWSER_FORMATS = {"JPEG", "PNG", "GIF", "WEBP", "BMP", "AVIF"}

RESIZE_MODES = {"none", "percent", "width", "height", "fit"}


@dataclass
class ConvertOptions:
    format: str = "keep"       # keep | jpeg | png | webp | avif
    resize: str = "none"       # none | percent | width | height | fit
    percent: float = 100.0
    width: int = 0
    height: int = 0
    upscale: bool = False
    quality: int = 85
    grayscale: bool = False

    @classmethod
    def from_dict(cls, d: dict | None) -> "ConvertOptions":
        d = d or {}

        def num(key, default, kind=int):
            try:
                return kind(d.get(key, default) or default)
            except (TypeError, ValueError):
                raise ValueError(f"Invalid value for {key}")

        opts = cls(
            format=str(d.get("format", "keep")).lower(),
            resize=str(d.get("resize", "none")).lower(),
            percent=num("percent", 100.0, float),
            width=num("width", 0),
            height=num("height", 0),
            upscale=bool(d.get("upscale", False)),
            quality=num("quality", 85),
            grayscale=bool(d.get("grayscale", False)),
        )
        if opts.format != "keep" and opts.format not in FORMATS:
            raise ValueError(f"Unsupported output format {opts.format!r}")
        if opts.resize not in RESIZE_MODES:
            raise ValueError(f"Unknown resize mode {opts.resize!r}")
        if opts.resize == "percent" and not (1 <= opts.percent <= 400):
            raise ValueError("Scale percent must be between 1 and 400")
        if opts.resize in ("width", "fit") and opts.width <= 0:
            raise ValueError("Width must be a positive number")
        if opts.resize in ("height", "fit") and opts.height <= 0:
            raise ValueError("Height must be a positive number")
        opts.quality = max(1, min(100, opts.quality))
        return opts

    def is_noop(self) -> bool:
        return self.format == "keep" and self.resize == "none" and not self.grayscale


def probe_size(path: Path) -> tuple[int | None, int | None]:
    try:
        with Image.open(path) as im:
            return im.size
    except Exception:
        return None, None


def target_size(w: int, h: int, o: ConvertOptions) -> tuple[int, int]:
    if o.resize == "percent":
        scale = o.percent / 100.0
    elif o.resize == "width":
        scale = o.width / w
    elif o.resize == "height":
        scale = o.height / h
    elif o.resize == "fit":
        scale = min(o.width / w, o.height / h)
    else:
        return w, h
    if scale > 1 and not o.upscale:
        return w, h
    return max(1, round(w * scale)), max(1, round(h * scale))


def _has_alpha(im: Image.Image) -> bool:
    return im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info)


def _flatten(im: Image.Image) -> Image.Image:
    rgba = im.convert("RGBA")
    bg = Image.new("RGB", rgba.size, (255, 255, 255))
    bg.paste(rgba, mask=rgba.getchannel("A"))
    return bg


def _prepare_mode(im: Image.Image, fmt: str) -> Image.Image:
    alpha = _has_alpha(im)
    if fmt == "JPEG":
        if alpha:
            return _flatten(im)
        if im.mode not in ("RGB", "L", "CMYK"):
            return im.convert("RGB")
        return im
    if fmt == "PNG":
        if im.mode in ("RGB", "RGBA", "L", "LA", "P", "1", "I;16"):
            return im
        return im.convert("RGBA" if alpha else "RGB")
    if fmt == "GIF":
        return im if im.mode in ("P", "L", "1") else im.convert("P", palette=Image.Palette.ADAPTIVE)
    # WEBP / AVIF / others
    if im.mode in ("RGB", "RGBA"):
        return im
    if im.mode == "L" and fmt != "WEBP":
        return im
    return im.convert("RGBA" if alpha else "RGB")


def convert(src: Path, o: ConvertOptions) -> tuple[bytes, str]:
    """Convert one image file. Returns (encoded bytes, new extension)."""
    with Image.open(src) as im:
        src_format = im.format or "PNG"
        icc = im.info.get("icc_profile")
        im.seek(0)  # first frame of animated images
        im = ImageOps.exif_transpose(im)
        im.load()

    if o.format == "keep":
        fmt = src_format if src_format in _KEEP_EXT else "PNG"
        ext = _KEEP_EXT[fmt]
    else:
        fmt, ext = FORMATS[o.format]

    if o.grayscale and im.mode not in ("L", "LA", "1"):
        im = im.convert("LA" if _has_alpha(im) else "L")

    new_size = target_size(im.width, im.height, o)
    if new_size != im.size:
        if im.mode in ("P", "1"):
            im = im.convert("RGBA" if _has_alpha(im) else "RGB")
        im = im.resize(new_size, Image.Resampling.LANCZOS)

    im = _prepare_mode(im, fmt)
    kwargs: dict = {}
    if icc and im.mode not in ("L", "LA", "1", "P"):
        kwargs["icc_profile"] = icc
    if fmt == "JPEG":
        kwargs.update(quality=o.quality, optimize=True, progressive=True)
    elif fmt == "PNG":
        kwargs.update(optimize=True)
    elif fmt == "WEBP":
        kwargs.update(quality=o.quality, method=6)
    elif fmt == "AVIF":
        kwargs.update(quality=o.quality)

    buf = io.BytesIO()
    im.save(buf, format=fmt, **kwargs)
    return buf.getvalue(), ext


def make_thumbnail(src: Path, size: int) -> bytes:
    """JPEG thumbnail whose longest side is `size` px."""
    try:
        with Image.open(src) as im:
            im.draft("RGB", (size, size))  # fast JPEG downscale on decode
            im.seek(0)
            im = ImageOps.exif_transpose(im)
            im.thumbnail((size, size), Image.Resampling.LANCZOS)
            im = _flatten(im) if _has_alpha(im) else im.convert("RGB")
    except Exception:
        im = Image.new("RGB", (size * 2 // 3, size), (90, 30, 30))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def browser_image(src: Path) -> tuple[bytes | None, str]:
    """Return (None, mimetype) if the file can be served as-is, otherwise
    (png bytes, 'image/png') for formats browsers can't show (TIFF etc.)."""
    try:
        with Image.open(src) as im:
            fmt = im.format
            if fmt in BROWSER_FORMATS:
                return None, Image.MIME.get(fmt, "application/octet-stream")
            im.seek(0)
            im = im.convert("RGBA" if _has_alpha(im) else "RGB")
    except Exception:
        return None, "application/octet-stream"
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue(), "image/png"
