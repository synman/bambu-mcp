"""
camera/failure_view.py — The detector's boxes as the failure watch and the job report show them.

marked() turns each detector box into a dict and adds the frame score. boxed_jpeg() draws the boxes on a
picture and shrinks it until it fits a byte limit. is_stage_gated() says whether a job stage holds the
failure watch back. None of them reads a clock, a file or the network.
"""

from __future__ import annotations

import io
import logging

from PIL import Image, ImageDraw

from camera import bed_area

log = logging.getLogger("bambu_mcp." + __name__)

_WIDTHS = (1280, 960, 640)
_QUALITIES = (85, 70, 55, 40)
_ON_BED = (220, 30, 30)
_OFF_BED = (150, 150, 150)

# ---------------------------------------------------------------------------
# Job stages (ActiveJobInfo.stage_id, the printer's stg_cur; bpm names them with parseStage)
# ---------------------------------------------------------------------------
# A stage is an activity the printer is performing instead of laying filament: bed leveling,
# preheating, filament changes, calibration, checks and pauses. These are the codes bpm's
# parseStage names. Codes that name no activity (-1 and 0 = no stage, 100 = "Printing",
# 255 = "Completed") and codes bpm does not know all read as a normal print, so a code that
# is new to bpm fails toward judging the picture, never toward silence. 245-247 are the
# enhanced-fan markers that a customised H2D start and end gcode claims for about 5 s each
# (full speed, half speed, off); they fall outside printing, so they are gated too.
_ACTIVITY_STAGES = frozenset(range(1, 59)) | frozenset(range(70, 78)) | frozenset(range(245, 248))


def is_stage_gated(stage_id) -> bool:
    """True when the job is in a named activity stage, where camera analysis is held back."""
    try:
        return int(stage_id) in _ACTIVITY_STAGES
    except (TypeError, ValueError) as exc:
        log.debug("stage id is not a number; not gating: %s", type(exc).__name__)
        return False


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
