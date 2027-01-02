"""
camera/failure_view.py — The detector's boxes as the failure watch and the job report show them.

marked() turns each detector box into a dict and adds the frame score. boxed_jpeg() draws the boxes on a
picture and shrinks it until it fits a byte limit. Neither reads a clock, a file or the network.
"""

from __future__ import annotations

import io

from PIL import Image, ImageDraw

from camera import bed_area

_WIDTHS = (1280, 960, 640)
_QUALITIES = (85, 70, 55, 40)
_ON_BED = (220, 30, 30)
_OFF_BED = (150, 150, 150)


def marked(boxes, model, size) -> tuple[float, list[dict]]:
    """Each detector box as a dict with whether it is on the bed, and the frame score: the sum of the
    confidences of the boxes on the bed, 0.0 for none."""
    out: list[dict] = []
    score = 0.0
    for box in boxes:
        on_bed = bed_area.on_bed(box.cx, box.cy, model, size)
        out.append({"confidence": box.confidence, "cx": box.cx, "cy": box.cy, "w": box.w, "h": box.h,
                    "on_bed": on_bed})
        if on_bed:
            score += box.confidence
    return score, out


def boxed_jpeg(jpeg: bytes, boxes: list[dict], limit: int = 300 * 1024) -> bytes:
    """The picture with its boxes drawn, as a JPEG of at most ``limit`` bytes. Raises ValueError when no
    size and quality in the ladder fits."""
    picture = Image.open(io.BytesIO(jpeg)).convert("RGB")
    draw = ImageDraw.Draw(picture)
    for box in boxes:
        x0 = box["cx"] - box["w"] / 2
        y0 = box["cy"] - box["h"] / 2
        x1 = box["cx"] + box["w"] / 2
        y1 = box["cy"] + box["h"] / 2
        label_at = (x0, max(0.0, y0 - 14))
        if box["on_bed"]:
            draw.rectangle([x0, y0, x1, y1], outline=_ON_BED, width=4)
            draw.text(label_at, f"{box['confidence']:.2f}", fill=_ON_BED)
        else:
            draw.rectangle([x0, y0, x1, y1], outline=_OFF_BED, width=1)
            draw.text(label_at, "off the bed", fill=_OFF_BED)
    full = picture.width
    for width in [full] + [w for w in _WIDTHS if w < full]:
        if width == full:
            shrunk = picture
        else:
            shrunk = picture.resize((width, round(picture.height * width / full)), Image.Resampling.LANCZOS)
        for quality in _QUALITIES:
            buffer = io.BytesIO()
            shrunk.save(buffer, format="JPEG", quality=quality)
            data = buffer.getvalue()
            if len(data) <= limit:
                return data
    raise ValueError(f"the picture does not fit in {limit} bytes")
