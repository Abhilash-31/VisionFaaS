"""Thumbnail function for VisionFaaS (the course project's original use case).

Register it from the dashboard ("Load thumbnail example") with a storage trigger, e.g.
bucket "uploads", prefix "photos/". Every image uploaded there gets a thumbnail of at
most 256 x 256 pixels in outputs/<function name>/<same key>.
"""
import io

from PIL import Image, ImageOps

MAX_SIZE = (256, 256)


def handle(data: bytes, event: dict) -> bytes:
    img = Image.open(io.BytesIO(data))
    fmt = img.format or "JPEG"
    img = ImageOps.exif_transpose(img)  # respect the camera's rotation flag
    img.thumbnail(MAX_SIZE)
    if fmt == "JPEG" and img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    out = io.BytesIO()
    if fmt == "JPEG":
        img.save(out, format=fmt, quality=85)
    else:
        img.save(out, format=fmt)
    return out.getvalue()
