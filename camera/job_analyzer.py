"""
camera/job_analyzer.py — Active job state report engine.

Produces a JobStateReport: a cohesive suite of digital assets representing
every meaningful dimension of the active print job.

Asset categories:
  P — Project Identity  : project_thumbnail_png, project_layout_png
  C — Live Camera       : raw_png, diff_png
  D — Anomaly Detection : air_zone_png, mask_png, annotated_png, heat_png, edge_png
  H — Print Health      : health_panel_png
  X — Composite         : job_state_composite_png

Spaghetti detection (Category D) is one module within the larger report.
All image processing uses numpy + pillow only — no scipy, skimage, or cv2.

Spaghetti score thresholds derived from Obico open-source project (threshold=0.08)
and first-principles analysis of Bambu xcam sensitivity tiers (warning=0.08,
critical=0.20).
"""

from __future__ import annotations

import base64
import io
import logging
import math
import time
from dataclasses import dataclass, field
from typing import Optional

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

log = logging.getLogger("bambu_mcp." + __name__)

# ---------------------------------------------------------------------------
# Design system — colours sourced exactly from camera/mjpeg_server.py HUD CSS
# ---------------------------------------------------------------------------
C_BG_PAGE  = (0,   0,   0)
C_BG_PANEL = (0,   0,   0,   192)   # rgba(0,0,0,.75)
C_BORDER   = (255, 255, 255,  20)   # rgba(255,255,255,.08)
C_SEP      = (255, 255, 255,  20)
C_VAL      = (221, 221, 221)        # #ddd
C_LBL      = (136, 136, 136)        # #888
C_DIM      = (85,  85,  85)         # #555
C_GOLD     = (224, 184,  78)        # #e0b84e
C_OK       = (96,  208, 128)        # #60d080
C_HOT      = (255, 144,  64)        # #ff9040
C_WARN     = (255, 204,  64)        # #ffcc40
C_CRIT     = (255,  80,  80)        # #ff5050
C_INFO     = (128, 160, 255)        # #80a0ff

# Verdict badge bg/fg — matches HUD .bRUNNING / .bPAUSE / .bFAILED
_VERDICT_BADGE = {
    "clean":    {"bg": (26,  92, 42), "fg": C_OK},
    "warning":  {"bg": (92,  74, 26), "fg": C_WARN},
    "critical": {"bg": (92,  26, 26), "fg": C_CRIT},
}

# Overlay alphas — match tools/files.py plate renderer
_ALPHA_FILL    = 40
_ALPHA_OUTLINE = 230
_ALPHA_HEATMAP = 160

# Zone definitions (fraction of frame dimensions)
# [VERIFIED: empirical] Camera at (X=0, Y=5, Z=+75) front-left. At 720p the back row
# of the bed (Y=315) projects to pixel rows 273–304 ≈ 38–42% from top (confirmed via
# heatmap PNGs: hot 90°C bed surface occupies upper frame, gantry diagonal runs
# upper-left to center-right). _AIR_BOTTOM=0.40 aligns precisely with the back-bed
# edge — the air zone (rows 0–40%) captures space above the bed where spaghetti
# strands float. Front edge (Y=40) foreshortens to rows 678–703 (94–98%), well
# below the plate bottom — correctly excluded. Left/right insets (0.10/0.90) exclude
# machine frame hardware visible at the frame edges.
# _PLATE_* constants are used only for annotated-PNG visualization (green overlay),
# NOT for any detection math. Plate zone (35–80%) bounds the visible bed surface.
_AIR_TOP    = 0.00
_AIR_BOTTOM = 0.40   # back bed row ≈ 38–42% from top; aligns with back-bed boundary
_AIR_LEFT   = 0.10   # inset to exclude left machine frame hardware
_AIR_RIGHT  = 0.90   # inset to exclude right machine frame hardware
_PLATE_TOP    = 0.35  # visualization only (annotated PNG green overlay) — not detection
_PLATE_BOTTOM = 0.80
_PLATE_LEFT   = 0.20
_PLATE_RIGHT  = 0.80

# Spaghetti score thresholds (Obico-derived + xcam tier mapping)
_THRESH_BRIGHT  = 120   # brightness threshold for hot-pixel detection
_THRESH_WARN    = 0.08  # score → warning
_THRESH_CRIT    = 0.20  # score → critical

# ---------------------------------------------------------------------------
# Module-level per-printer reference store
# ---------------------------------------------------------------------------
_REFERENCE_TTL = 600  # seconds — evict stale reference frames after 10 minutes
_references: dict[str, tuple[bytes, float]] = {}   # name → (jpeg_bytes, timestamp)


def store_reference(name: str, jpeg: bytes) -> None:
    now = time.monotonic()
    stale = [k for k, (_, ts) in _references.items() if now - ts > _REFERENCE_TTL]
    for k in stale:
        del _references[k]
    if stale:
        log.debug("store_reference: evicted %d stale entries", len(stale))
    _references[name] = (jpeg, now)
    log.debug("store_reference: stored %d bytes for %s (total=%d)", len(jpeg), name, len(_references))


def get_reference(name: str) -> tuple[Optional[bytes], Optional[float]]:
    """Return (jpeg_bytes, age_seconds) or (None, None) if no reference stored or expired."""
    entry = _references.get(name)
    if entry is None:
        log.debug("get_reference: miss (not stored) for %s", name)
        return None, None
    jpeg, ts = entry
    age = time.monotonic() - ts
    if age > _REFERENCE_TTL:
        del _references[name]
        log.debug("get_reference: TTL expired (age=%.1fs) for %s", age, name)
        return None, None
    log.debug("get_reference: hit for %s age=%.1fs size=%d", name, age, len(jpeg))
    return jpeg, age


def clear_reference(name: str) -> None:
    """Drop the printer's reference frame; the job monitor calls this when a new job starts."""
    _references.pop(name, None)


# ---------------------------------------------------------------------------
# Font helper — matches HUD CSS font stack
# ---------------------------------------------------------------------------
def _font(size: int) -> ImageFont.FreeTypeFont:
    for path in (
        "/System/Library/Fonts/Courier New.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "DejaVuSansMono.ttf",
    ):
        try:
            return ImageFont.truetype(path, size)
        except Exception as exc:
            log.debug("font not loaded; trying the next one: %s", type(exc).__name__)
    return ImageFont.load_default()


# ---------------------------------------------------------------------------
# Colour ramp helpers
# ---------------------------------------------------------------------------
# These take a whole picture at once. One Python call per pixel held a CPU for 10 s per analysis.
def _lerp_colour(a: tuple, b: tuple, t: np.ndarray) -> np.ndarray:
    """The colour between a and b at each t, as whole numbers on a new last axis."""
    a, b = np.array(a, dtype=np.float64), np.array(b, dtype=np.float64)
    return np.trunc(a + (b - a) * np.asarray(t, dtype=np.float64)[..., None])


def _brightness_ramp(v: np.ndarray) -> np.ndarray:
    """Map 0→1 brightness to C_DIM→C_HOT→C_CRIT."""
    v = np.asarray(v, dtype=np.float64)
    return np.where((v < 0.5)[..., None], _lerp_colour(C_DIM, C_HOT, v * 2), _lerp_colour(C_HOT, C_CRIT, (v - 0.5) * 2))


def _diff_ramp(v: np.ndarray) -> np.ndarray:
    """Map -1→0→1 (cooling→none→warming) to C_INFO→C_DIM→C_CRIT."""
    v = np.asarray(v, dtype=np.float64)
    t = np.minimum(1.0, np.abs(v))
    return np.where((v < 0)[..., None], _lerp_colour(C_DIM, C_INFO, t), _lerp_colour(C_DIM, C_CRIT, t))


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------
@dataclass
class JobStateReport:
    # Spaghetti detection metrics
    verdict: str = "clean"
    stage_gated: bool = False
    confidence_window: list = field(default_factory=list)
    score: float = 0.0
    hot_pct: float = 0.0
    strand_score: float = 0.0
    edge_density: float = 0.0
    diff_score: Optional[float] = None
    reference_age_s: Optional[float] = None
    thresh_warn: float = 0.08
    thresh_crit: float = 0.20

    # Quality tier used for all assets
    quality: str = "preview"

    # P — Project Identity
    project_thumbnail_png: Optional[bytes] = None
    project_layout_png: Optional[bytes] = None

    # C — Live Camera
    raw_png: bytes = field(default_factory=bytes)
    diff_png: Optional[bytes] = None

    # D — Anomaly Detection
    air_zone_png: bytes = field(default_factory=bytes)
    mask_png: bytes = field(default_factory=bytes)
    annotated_png: bytes = field(default_factory=bytes)
    heat_png: bytes = field(default_factory=bytes)
    edge_png: bytes = field(default_factory=bytes)
    factors_radar_png: Optional[bytes] = None

    # H — Print Health
    health_panel_png: bytes = field(default_factory=bytes)

    # X — Composite
    job_state_composite_png: bytes = field(default_factory=bytes)


# ---------------------------------------------------------------------------
# Quality tier → pixel dimensions
# ---------------------------------------------------------------------------
_QUALITY_DIMS = {
    "preview":  (320, 180),
    "standard": (640, 360),
    "full":     (0,   0),    # 0 = original
}


def _resolve_quality(verdict: str, quality: str) -> str:
    if quality != "auto":
        return quality
    return {"clean": "preview", "warning": "standard", "critical": "full"}.get(verdict, "standard")


def _tier_dims(quality: str, orig_w: int, orig_h: int) -> tuple[int, int]:
    tw, th = _QUALITY_DIMS.get(quality, (320, 180))
    if tw == 0:
        return orig_w, orig_h
    # Maintain aspect ratio within tier bounds
    scale = min(tw / orig_w, th / orig_h)
    return int(orig_w * scale), int(orig_h * scale)


def _encode_png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG", optimize=False)
    return buf.getvalue()


def _encode_jpeg(img: Image.Image, quality: str) -> bytes:
    q_map = {"preview": 65, "standard": 75, "full": 85}
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=q_map.get(quality, 75), optimize=True)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Directional line-detection kernels (5×5, verified with PIL.ImageFilter.Kernel)
# ---------------------------------------------------------------------------
def _make_kernel(weights: list[float]) -> ImageFilter.Kernel:
    # size must be a tuple per verified API
    return ImageFilter.Kernel(size=(5, 5), kernel=weights, scale=1, offset=128)


# 0° horizontal lines
_K_HORIZ = _make_kernel([
     0,  0,  0,  0,  0,
    -1, -1, -1, -1, -1,
     2,  2,  2,  2,  2,
    -1, -1, -1, -1, -1,
     0,  0,  0,  0,  0,
])
# 90° vertical lines (drooping strands)
_K_VERT = _make_kernel([
     0, -1,  2, -1,  0,
     0, -1,  2, -1,  0,
     0, -1,  2, -1,  0,
     0, -1,  2, -1,  0,
     0, -1,  2, -1,  0,
])
# 45° diagonal
_K_DIAG45 = _make_kernel([
     2, -1,  0, -1,  0,
    -1,  2, -1,  0, -1,
     0, -1,  2, -1,  0,
    -1,  0, -1,  2, -1,
     0, -1,  0, -1,  2,
])
# 135° diagonal
_K_DIAG135 = _make_kernel([
     0, -1,  0, -1,  2,
    -1,  0, -1,  2, -1,
     0, -1,  2, -1,  0,
    -1,  2, -1,  0, -1,
     2, -1,  0, -1,  0,
])


def _apply_kernel(gray_img: Image.Image, kernel: ImageFilter.Kernel) -> np.ndarray:
    """Apply kernel to greyscale image; return normalised float array 0→1."""
    result = gray_img.filter(kernel)
    arr = np.array(result, dtype=np.float32) / 255.0
    # Kernel offset=128 means mid-grey is zero response; clip below 0.5 → 0
    arr = np.clip(arr - 0.5, 0, None) * 2.0
    return arr


# ---------------------------------------------------------------------------
# Job stages (ActiveJobInfo.stage_id, the printer's stg_cur; bpm names them with parseStage)
# ---------------------------------------------------------------------------
# A stage is an activity the printer is performing instead of laying filament: bed leveling,
# preheating, filament changes, calibration, checks and pauses. These are the codes bpm's
# parseStage names. Codes that name no activity (-1 and 0 = no stage, 100 = "Printing",
# 255 = "Completed") and codes bpm does not know all read as a normal print, so a code that
# is new to bpm fails toward analysing the frame, never toward silence. 245-247 are the
# enhanced-fan markers the operator's H2D start and end gcode claim for about 5 s each
# (full speed, half speed, off); they fall outside printing, so they are gated too.
_ACTIVITY_STAGES = frozenset(range(1, 59)) | frozenset(range(70, 78)) | frozenset(range(245, 248))


def is_stage_gated(stage_id) -> bool:
    """True when the job is in a named activity stage, where camera analysis is held back."""
    try:
        return int(stage_id) in _ACTIVITY_STAGES
    except (TypeError, ValueError) as exc:
        log.debug("stage id is not a number; not gating: %s", type(exc).__name__)
        return False


# ---------------------------------------------------------------------------
# Stages during which diff_score is suppressed (toolhead/environment in motion)
# ---------------------------------------------------------------------------
_DIFF_SUPPRESS_STAGES = frozenset({
    1,   # auto bed leveling
    4,   # changing filament (AMS purge)
    7,   # heating hotend
    13,  # homing toolhead
    14,  # cleaning nozzle tip
    19,  # calibrating extrusion flow
    22,  # filament unloading
    24,  # filament loading
    36,  # absolute accuracy pre-check
})
# Stage 17 (front cover falling) also suppresses hot_pct
_HOT_SUPPRESS_STAGES = frozenset({17})


# ---------------------------------------------------------------------------
# Failure probability model
# ---------------------------------------------------------------------------

# Material profiles: (base_rate_enclosed, base_rate_open, hygro_tier 0-4, survival_curve)
# base rates derived from community success-rate data (FilamentCompare, Makers101,
# 3DPrintingStreet); hygro_tier from material science properties.
# survival_curve: "front_loaded" = warping/adhesion failures dominate early;
#                 "distributed"  = extrusion failures spread evenly (TPU/flexible);
#                 "mixed"        = both early warping AND ongoing moisture failures.
_MATERIAL_PROFILES: dict = {
    # Standard
    "PLA":       (0.02, 0.05, 1, "front_loaded"),
    "PLA+":      (0.02, 0.05, 1, "front_loaded"),
    "PETG":      (0.05, 0.08, 2, "front_loaded"),
    "PETG-HF":   (0.05, 0.08, 2, "front_loaded"),
    # Engineering - enclosure-dependent
    "ABS":       (0.10, 0.35, 3, "front_loaded"),
    "ASA":       (0.10, 0.30, 3, "front_loaded"),
    "HIPS":      (0.08, 0.20, 2, "front_loaded"),
    # Flexible - extrusion/jam failures dominate, not warping
    "TPU":       (0.15, 0.20, 1, "distributed"),
    "TPE":       (0.18, 0.22, 1, "distributed"),
    "TPU95A":    (0.15, 0.20, 1, "distributed"),
    # High-performance / strongly hygroscopic
    "PA":        (0.15, 0.38, 4, "mixed"),
    "PA12":      (0.15, 0.38, 4, "mixed"),
    "PAHT":      (0.18, 0.40, 4, "mixed"),
    "PC":        (0.20, 0.50, 3, "front_loaded"),
    "PC+ABS":    (0.15, 0.40, 3, "front_loaded"),
    "PVA":       (0.15, 0.20, 4, "distributed"),   # support material
    # Composites
    "PLA-CF":    (0.03, 0.07, 1, "front_loaded"),
    "PETG-CF":   (0.05, 0.10, 2, "front_loaded"),
    "ABS-GF":    (0.10, 0.35, 3, "front_loaded"),
    "PA-CF":     (0.12, 0.35, 3, "mixed"),
    "PA6-CF":    (0.12, 0.35, 3, "mixed"),
}
_MATERIAL_DEFAULT = (0.08, 0.15, 2, "front_loaded")   # unknown / uncatalogued

# Hygroscopic moisture penalty: [hum_idx=0(unknown), 1(wet)…5(dry)]
# Penalty multiplies p_fail; >1 = elevated risk from wet filament.
_HYGRO_PENALTY: dict = {
    0: [1.00, 1.00, 1.00, 1.00, 1.00, 1.00],  # non-hygro
    1: [1.00, 1.30, 1.15, 1.05, 1.00, 0.92],  # low
    2: [1.00, 1.60, 1.35, 1.15, 1.00, 0.88],  # moderate (PETG)
    3: [1.00, 2.00, 1.65, 1.30, 1.05, 0.85],  # high (ABS/ASA/PC)
    4: [1.00, 2.80, 2.20, 1.60, 1.15, 0.80],  # very high (PA/Nylon/PVA)
}


def _hazard_remaining(progress_pct: float, curve: str) -> float:
    """Fraction of total failure hazard remaining at progress_pct%.

    front_loaded piecewise from research distribution:
      0-15%: 60% of failures | 15-50%: 25% | 50-85%: 10% | 85-100%: 5%
    distributed: linear decay (TPU/flexible extrusion failures).
    mixed: 60% front_loaded (warping) + 40% distributed (moisture).
    """
    p = min(max(float(progress_pct), 0.0), 100.0)
    if curve == "distributed":
        return (100.0 - p) / 100.0
    if p >= 85.0:
        fl = 0.05
    elif p >= 50.0:
        fl = 0.05 + (85.0 - p) / 35.0 * 0.10
    elif p >= 15.0:
        fl = 0.15 + (50.0 - p) / 35.0 * 0.25
    else:
        fl = 0.40 + (15.0 - p) / 15.0 * 0.60
    if curve == "mixed":
        return 0.60 * fl + 0.40 * ((100.0 - p) / 100.0)
    return fl


def _setting_number(settings: dict, key: str, default: float) -> float:
    """A slicer setting as a number. The library hands them over as text: "3", "0.3", "10%"."""
    try:
        return float(str(settings.get(key, "")).strip().rstrip("%"))
    except ValueError as exc:
        log.debug("slicer setting is not a number; using the default: %s", type(exc).__name__)
        return default


def compute_failure_probability(
    score: float,
    thresh_warn: float,
    thresh_crit: float,
    context: dict,
    stable_verdict: Optional[str] = None,
) -> tuple[float, dict]:
    """Estimate probability this print will fail before completion.

    Combines camera anomaly score with printer/filament/environment context via
    a research-backed Bayesian model covering 20+ material types.

    Factors applied (in order):
      1. Material base failure rate  — PLA 2% through PC 20% (enclosed) from
         community statistics (FilamentCompare, Makers101, 3DPrintingStreet)
      2. Printer series modifier     — H2D direct-drive enclosed best; A1 open-frame worst
      3. Progress survival curve     — >60% of FDM failures happen before 15%;
                                       flexible materials have a flat (distributed) hazard
      4. Anomaly signal LR           — clean→0.3-1.0×; warning→1.5-3.0×; critical→3-8×
      5. Environmental modifiers     — enclosure, door/lid state, nozzle temp stability,
                                       bed temp delta from target, chamber temp vs material
      6. Hygroscopic penalty         — hygro_tier × AMS humidity index (1=wet…5=dry)
      7. Stability modifier          — a steady clean or a non-escalating warning is less
                                       alarming; None (not known yet) changes nothing
      8. Slicer/print settings       — raft, brim, support, infill, wall loops

    Returns (failure_probability: float 0.0–1.0, factor_contributions: dict).
    factor_contributions keys: material, platform, progress, anomaly, thermal,
    humidity, stability, settings — each 0.0–1.0 (1.0 = maximum risk from that
    factor). Used to drive the Failure Drivers radar chart.
    """
    progress_pct   = float(context.get("progress_pct", 0) or 0)
    printer_series = (context.get("printer_series") or "UNKNOWN").upper()
    flow_type      = (context.get("nozzle_flow_type") or "STANDARD").upper()
    has_chamber    = bool(context.get("has_chamber", False))
    door_open      = bool(context.get("is_chamber_door_open", False))
    lid_open       = bool(context.get("is_chamber_lid_open", False))
    nozzle_temp    = float(context.get("nozzle_temp", 0) or 0)
    nozzle_target  = float(context.get("nozzle_target", 0) or 0)
    bed_temp       = float(context.get("bed_temp", 0) or 0)
    bed_target     = float(context.get("bed_target", 0) or 0)
    chamber_temp   = float(context.get("chamber_temp", 0) or 0)
    ams_humidity   = int(context.get("ams_humidity", 0) or 0)
    fil            = context.get("active_filament") or {}
    fil_type       = (fil.get("type") or "").upper().replace(" ", "")
    is_enclosed    = has_chamber and not door_open and not lid_open

    # Factor contributions for radar chart: 0.0 = no risk, 1.0 = maximum risk.
    factors: dict = {}

    # --- 1. Material base failure rate ---
    # Normalise Bambu-specific suffixes: "PLAMATTE" → "PLA", "ABSBASIC" → "ABS" etc.
    mat_key = fil_type
    if mat_key not in _MATERIAL_PROFILES:
        for k in sorted(_MATERIAL_PROFILES, key=len, reverse=True):  # longest prefix first
            if fil_type.startswith(k):
                mat_key = k
                break
        else:
            mat_key = None
    base_enc, base_open, hygro_tier, curve = (
        _MATERIAL_PROFILES[mat_key] if mat_key else _MATERIAL_DEFAULT
    )
    if is_enclosed:
        base = base_enc
    elif has_chamber:
        base = base_enc + (base_open - base_enc) * 0.5  # door/lid open: mid-point
    else:
        base = base_open
    # Max base_open across all profiles is 0.50 (PC). Normalize to that ceiling.
    factors["material"] = round(min(base / 0.50, 1.0), 4)

    # --- 2. Printer series modifier ---
    # Rates already calibrated for a generic setup; adjust for Bambu-specific hardware
    if printer_series == "H2":
        series_mod = 0.85   # flagship enclosed + direct drive
    elif printer_series == "X1":
        series_mod = 0.90   # flagship enclosed, Bowden
    elif printer_series in ("P1", "P2"):
        series_mod = 1.00   # reference
    elif printer_series == "A1":
        series_mod = 1.20   # open-frame penalty on top of open-rate base
    else:
        series_mod = 1.00
    # TPU_HIGH_FLOW nozzle or direct-drive series: further reduces flexible failure risk
    if curve == "distributed" and (printer_series == "H2" or flow_type == "TPU_HIGH_FLOW"):
        series_mod *= 0.75
    base = min(base * series_mod, 1.0)
    # Normalize modifier range 0.85–1.20 → 0.0–1.0.
    factors["platform"] = round(min(max((series_mod - 0.85) / 0.35, 0.0), 1.0), 4)

    # --- 3. Progress survival ---
    hazard = _hazard_remaining(progress_pct, curve)
    p = base * hazard
    factors["progress"] = round(hazard, 4)  # fraction of failure hazard remaining

    # --- 4. Anomaly signal likelihood ratio ---
    warn_band = max(thresh_crit - thresh_warn, 0.01)
    if score >= thresh_crit:
        lr = 3.0 + min((score - thresh_crit) / max(1.0 - thresh_crit, 0.01) * 5.0, 5.0)
    elif score >= thresh_warn:
        lr = 1.5 + (score - thresh_warn) / warn_band * 1.5
    else:
        lr = max(0.30, score / max(thresh_warn, 0.01))
    p = min(p * lr, 1.0)
    # Normalize LR range 0.30–8.0 → 0.0–1.0.
    factors["anomaly"] = round(min(max((lr - 0.30) / 7.70, 0.0), 1.0), 4)

    # --- 5. Environmental quality ---
    env = 1.0
    if is_enclosed:
        env *= 0.90   # confirmed fully enclosed: extra confidence
    elif door_open or lid_open:
        env *= 1.20   # actively open mid-print
    if nozzle_target > 0:
        nozzle_delta = abs(nozzle_temp - nozzle_target)
        if nozzle_delta <= 3:
            env *= 0.90   # temps locked on target
        elif nozzle_delta > 10:
            env *= 1.30   # thermal drift — real risk
    # Bed temp delta: warping/adhesion risk when target is active (Klipper/OctoPrint
    # Prometheus monitoring, Obico PID tuning guidance).
    if bed_target > 0:
        bed_delta = abs(bed_temp - bed_target)
        if bed_delta > 10:
            env *= 1.30   # significant deviation → adhesion/warping risk
        elif bed_delta > 5:
            env *= 1.15   # moderate deviation → elevated risk
    # Chamber temp vs material expectation: engineering mats need warm chamber;
    # heat-sensitive mats suffer in hot chamber (thresholds from community data:
    # ABS/ASA/PA/PC warp below 30°C; PLA/PETG heat-creep above 50°C).
    if chamber_temp > 0:
        _warm_mats = {"ABS", "ASA", "PA", "PA12", "PAHT", "PC", "PC+ABS", "PA-CF", "PA6-CF", "ABS-GF"}
        _cool_mats = {"PLA", "PLA+", "PLA-CF"}
        if mat_key in _warm_mats and chamber_temp < 30:
            env *= 1.20   # engineering material, cold chamber → delamination risk
        elif mat_key in _cool_mats and chamber_temp > 50:
            env *= 1.15   # heat-sensitive material, hot chamber → creep/stringing
    p = min(p * env, 1.0)
    # For the radar chart, capture risk-contributing penalties only (not benefits).
    _env_risk = 1.0
    if door_open or lid_open:
        _env_risk *= 1.20
    if nozzle_target > 0 and abs(nozzle_temp - nozzle_target) > 10:
        _env_risk *= 1.30
    if bed_target > 0:
        _bd = abs(bed_temp - bed_target)
        if _bd > 10:
            _env_risk *= 1.30
        elif _bd > 5:
            _env_risk *= 1.15
    if chamber_temp > 0:
        if mat_key in _warm_mats and chamber_temp < 30:
            _env_risk *= 1.20
        elif mat_key in _cool_mats and chamber_temp > 50:
            _env_risk *= 1.15
    factors["thermal"] = round(min(max((_env_risk - 1.0) / 0.50, 0.0), 1.0), 4)

    # --- 6. Hygroscopic sensitivity × AMS humidity ---
    hum_idx = min(max(ams_humidity, 0), 5)
    hum_pen = _HYGRO_PENALTY[hygro_tier][hum_idx]
    p = min(p * hum_pen, 1.0)
    # Max penalty across all tiers/indices is 2.80; normalize above-baseline risk.
    factors["humidity"] = round(min(max((hum_pen - 1.0) / 1.80, 0.0), 1.0), 4)

    # --- 7. Signal stability ---
    if stable_verdict == "clean":
        p *= 0.65
        factors["stability"] = 0.0   # sustained clean signal → low risk
    elif stable_verdict == "warning":
        mid = (thresh_warn + thresh_crit) / 2.0
        if score < mid:
            p *= 0.85
            factors["stability"] = 0.5
        else:
            p *= 1.05
            factors["stability"] = 0.7
    else:
        # critical or unknown — anomaly factor already carries the primary risk
        factors["stability"] = round(min(max(p, 0.0), 1.0), 4)

    # --- 8. Slicer/print settings ---
    # These are independent of material and environment — they describe how the
    # print was set up, which strongly predicts whether the first layer and
    # overhangs will survive.
    ps = context.get("print_settings") or {}
    settings_mod = 1.0
    if ps:
        brim_type   = (ps.get("brim_type") or "no_brim").lower()
        has_raft    = _setting_number(ps, "raft_layers", 0) > 0
        has_support = _setting_number(ps, "enable_support", 0) > 0
        support_type = (ps.get("support_type") or "normal").lower()
        infill_pct  = _setting_number(ps, "sparse_infill_density", 15)
        wall_loops  = int(_setting_number(ps, "wall_loops", 2))
        init_lh     = _setting_number(ps, "initial_layer_height", 0.2)

        # Raft > brim: strongest adhesion; overrides brim modifier.
        if has_raft:
            settings_mod *= 0.72
        elif "mouse_ear" in brim_type:
            settings_mod *= 0.92
        elif brim_type == "no_brim":
            # No adhesion aid — risk elevated especially for engineering filaments.
            # Penalty is amplified by hygro_tier (ABS/Nylon print without brim = high risk).
            settings_mod *= 1.10 + hygro_tier * 0.05
        # else outer_brim / inner_brim: baseline

        # Support complexity adds mass and potential detachment points.
        if has_support:
            if "tree" in support_type:
                settings_mod *= 1.12   # tree supports: less stable, more failure points
            else:
                settings_mod *= 1.05   # normal supports: minor added complexity

        # Very low infill = structurally weak; risk of layer collapse at high progress.
        if infill_pct < 10:
            settings_mod *= 1.15
        elif infill_pct < 20:
            settings_mod *= 1.05
        elif infill_pct >= 40:
            settings_mod *= 0.95

        # Thin single-wall prints are fragile.
        if wall_loops == 1:
            settings_mod *= 1.15
        elif wall_loops == 2:
            settings_mod *= 1.05

        # Thicker initial layer = better squish = better adhesion.
        if init_lh >= 0.25:
            settings_mod *= 0.92

        p = min(p * settings_mod, 1.0)
    # Normalize: settings penalty above 1.0; max realistic penalty ~0.50 above baseline.
    factors["settings"] = round(min(max((settings_mod - 1.0) / 0.50, 0.0), 1.0), 4)

    return round(min(max(p, 0.0), 1.0), 4), factors


def compute_decision_confidence(
    window_size: int,
    stage_gated: bool,
    context: dict,
) -> float:
    """Estimate how much to trust the current success_probability assessment.

    Returns 0.0–1.0.  Low values (<0.4) indicate insufficient data — the
    success_probability figure is an early estimate, not a reliable verdict.
    High values (>0.7) indicate the system has enough context to act on it.

    Factors (weighted additive, sum = 1.0):
      0.30  Confidence window fill   — rises as repeated analysis cycles accumulate
      0.25  Camera data available    — 0 when stage-gated (bed-leveling etc.)
      0.15  Print settings loaded    — slicer context from the .3mf file
      0.10  AMS humidity known       — moisture sensor reading available
      0.10  Past early noise zone    — first 5% of a print is adhesion-uncertain
      0.10  Filament type known      — material profile available for risk model
    """
    progress_pct = float(context.get("progress_pct", 0) or 0)
    ams_humidity = int(context.get("ams_humidity", 0) or 0)
    print_settings = context.get("print_settings") or {}
    fil_type = (context.get("active_filament") or {}).get("type") or ""

    confidence = (
        0.30 * min(window_size / 5.0, 1.0)
        + 0.25 * (0.0 if stage_gated else 1.0)
        + 0.15 * (1.0 if print_settings else 0.5)
        + 0.10 * (1.0 if 0 < ams_humidity <= 5 else 0.7)
        + 0.10 * min(progress_pct / 5.0, 1.0)
        + 0.10 * (1.0 if fil_type else 0.5)
    )
    return round(min(max(confidence, 0.0), 1.0), 4)


def _spaghetti_weights(context: dict) -> tuple[dict, float, float, float]:
    """
    Compute dynamic per-signal weights and calibrated thresholds from printer context.

    Returns:
        weights dict  — keys: diff, strand, local_var, edge, hot_pct (sum to 1.0)
        strand_cap    — normalization divisor for strand_score
        thresh_warn   — calibrated warning threshold
        thresh_crit   — calibrated critical threshold
    """
    # --- Base weights (reliability-ranked, Obico + empirical) ---
    w = {"diff": 0.35, "strand": 0.25, "local_var": 0.20, "edge": 0.12, "hot_pct": 0.08}

    # --- Strand normalization cap (base) ---
    diam = float(context.get("nozzle_diameter_mm") or 0.4)
    if   diam <= 0.2:  strand_cap = 0.30
    elif diam <= 0.4:  strand_cap = 0.50
    elif diam <= 0.6:  strand_cap = 0.65
    else:              strand_cap = 0.80

    # Camera resolution proxy (PrinterSeries → strand_cap multiplier)
    series = (context.get("printer_series") or "UNKNOWN").upper()
    if   series in ("H2", "X1"):  strand_cap *= 1.15
    elif series in ("A1",):       strand_cap *= 0.85
    # P1, P2, UNKNOWN: ×1.0

    # --- Adjustment 1: filament luminance → hot_pct weight ---
    filament = context.get("active_filament") or {}
    lum_mod = 1.0
    color_hex = filament.get("color", "") or ""
    if color_hex.startswith("#") and len(color_hex) >= 7:
        try:
            r = int(color_hex[1:3], 16)
            g = int(color_hex[3:5], 16)
            b = int(color_hex[5:7], 16)
            lum = 0.299 * r + 0.587 * g + 0.114 * b  # ITU-R BT.601
            if   lum < 64:   lum_mod = 0.25   # very dark → hot_pct unreliable
            elif lum < 128:  lum_mod = 0.65
            elif lum < 192:  lum_mod = 1.00
            else:             lum_mod = 1.50   # bright filament → hot_pct meaningful
        except (ValueError, IndexError) as exc:
            log.debug("filament color not parsed; luminance adjustment skipped: %s", type(exc).__name__)

    # --- Adjustment 2: filament type ---
    fil_type = (filament.get("type") or "").upper()
    is_tpu = "TPU" in fil_type

    # --- Adjustment 3: diff availability + early-print suppression ---
    stage_id    = int(context.get("stage_id") or 255)
    progress_pct = float(context.get("progress_pct") or 0)
    if stage_id in _DIFF_SUPPRESS_STAGES:
        w["diff"] = 0.0        # suppress entirely; redistribute below
    elif progress_pct < 5:
        w["diff"] *= 0.5       # reference may not be meaningful yet

    # Stage 17: front cover falling → suppress hot_pct too
    if stage_id in _HOT_SUPPRESS_STAGES:
        lum_mod *= 0.75

    # --- Adjustment 4: xcam spaghetti_detector sensitivity → thresholds ---
    detector = (context.get("detectors") or {}).get("spaghetti_detector") or {}
    sensitivity = (detector.get("sensitivity") or "medium").lower()
    if detector.get("enabled"):
        if   sensitivity == "high": thresh_warn, thresh_crit = 0.06, 0.15
        elif sensitivity == "low":  thresh_warn, thresh_crit = 0.12, 0.30
        else:                       thresh_warn, thresh_crit = 0.08, 0.20
    else:
        thresh_warn, thresh_crit = 0.08, 0.20   # sole protection; keep defaults

    # --- Adjustment 5: environmental / lighting → hot_pct modifier ---
    env_mod = 1.0
    light_on    = bool(context.get("is_chamber_light_on"))
    door_open   = bool(context.get("is_chamber_door_open"))
    lid_open    = bool(context.get("is_chamber_lid_open"))
    has_chamber = bool(context.get("has_chamber"))

    if   series in ("H2", "X1", "P1", "P2") and not door_open and not lid_open:
        env_mod *= 1.10   # enclosed + closed
    if   series in ("A1",):
        env_mod *= 0.20   # open-frame: hot_pct fundamentally unreliable
    elif series in ("P1",) and not has_chamber:
        env_mod *= 0.90   # P1P semi-open

    if light_on:               env_mod *= 1.15
    if door_open or lid_open:  env_mod *= 0.75

    # Apply combined hot_pct modifier
    w["hot_pct"] *= lum_mod * env_mod

    # --- Adjustment 6: speed level → diff weight ---
    speed = (context.get("speed_level") or "STANDARD").upper()
    if   speed == "LUDICROUS":  w["diff"] *= 0.82
    elif speed == "SPORT":      w["diff"] *= 0.92

    # --- Redistribute zeroed diff weight to strand + local_var (1:1 split) ---
    # Already applied; just ensure positive before normalization

    # --- Normalize weights to sum 1.0 ---
    total = sum(w.values())
    if total > 0:
        w = {k: v / total for k, v in w.items()}

    return w, strand_cap, thresh_warn, thresh_crit


# ---------------------------------------------------------------------------
# Core spaghetti analysis
# ---------------------------------------------------------------------------
# Mean 8x8 standard deviation of the air zone, in grey levels. An H2D frame of a normal print reads
# 13 to 18 from the gantry and the frame alone, so texture counts only above the floor. Loops of
# strand drawn over such a frame read 25 to 41.
_TEXTURE_FLOOR = 20.0
_TEXTURE_FULL = 60.0

# Where each signal starts to count and where it counts in full, for a camera whose normal frames have
# been measured. An H2D's frame, lamp glare and moving gantry alone read up to diff 0.256, strand 0.197,
# edge 0.055, texture 18.0 and hot 0.467 (73 frames and 60 monitor records of one good print,
# 2026-12-22), enough to hold every frame over the warning line when counted from zero.
_SCENE_RANGES: dict[str, dict[str, tuple[float, float]]] = {
    "H2": {
        "diff": (0.26, 0.60),
        "strand": (0.18, 0.30),
        "local_var": (18.0, 38.0),
        "edge": (0.055, 0.115),
        "hot_pct": (0.47, 1.0),
    },
}


def _signal_ranges(series: str, strand_cap: float) -> dict[str, tuple[float, float]]:
    """(start, full) per signal: the measured range for the series, else counted from zero."""
    return _SCENE_RANGES.get(series) or {
        "diff": (0.0, 1.0),
        "strand": (0.0, max(strand_cap, 1e-6)),
        "local_var": (_TEXTURE_FLOOR, _TEXTURE_FULL),
        "edge": (0.0, 0.3),
        "hot_pct": (0.0, 1.0),
    }


def _analyse_spaghetti(
    frame_rgb: np.ndarray,
    ref_rgb: Optional[np.ndarray],
    W: int,
    H: int,
    context: Optional[dict] = None,
) -> tuple[float, float, float, float, Optional[float], float, float]:
    """
    Returns (score, hot_pct, strand_score, edge_density, diff_score, thresh_warn, thresh_crit).

    Weights and thresholds are dynamically calibrated from printer context:
    filament color/type, nozzle diameter, printer series, stage, xcam sensitivity,
    chamber/lighting state, and speed level.
    """
    ctx = context or {}

    # Compute weights + calibrated thresholds from context
    weights, strand_cap, thresh_warn, thresh_crit = _spaghetti_weights(ctx)

    # Zone pixel coordinates
    az_y0 = int(_AIR_TOP    * H)
    az_y1 = int(_AIR_BOTTOM * H)
    az_x0 = int(_AIR_LEFT   * W)
    az_x1 = int(_AIR_RIGHT  * W)

    air_zone = frame_rgb[az_y0:az_y1, az_x0:az_x1]   # shape (zone_h, zone_w, 3)

    # 1. Hot-pixel scan — brightness > threshold
    brightness = air_zone.mean(axis=2)                  # (zone_h, zone_w)
    hot_mask   = brightness > _THRESH_BRIGHT
    hot_pct    = float(hot_mask.sum()) / hot_mask.size if hot_mask.size > 0 else 0.0

    # 2. Local variance texture — 8×8 sliding window std-dev
    az_float = air_zone.mean(axis=2).astype(np.float32)
    wh, ww = 8, 8
    try:
        from numpy.lib.stride_tricks import sliding_window_view
        windows = sliding_window_view(az_float, (wh, ww))  # (..., 8, 8)
        local_std = windows.std(axis=(-2, -1))
        local_var = float(local_std.mean())
    except Exception as exc:
        log.debug("sliding window variance failed; using the plain deviation: %s", type(exc).__name__)
        local_var = float(np.std(az_float))

    # 3. Directional kernel response (strand score)
    gray_pil   = Image.fromarray(air_zone.mean(axis=2).astype(np.uint8))
    r_horiz    = _apply_kernel(gray_pil, _K_HORIZ)
    r_vert     = _apply_kernel(gray_pil, _K_VERT)
    r_d45      = _apply_kernel(gray_pil, _K_DIAG45)
    r_d135     = _apply_kernel(gray_pil, _K_DIAG135)
    strand_map   = np.maximum(np.maximum(r_horiz, r_vert), np.maximum(r_d45, r_d135))
    strand_score = float(strand_map.mean())
    edge_density = float((r_horiz + r_vert + r_d45 + r_d135).mean() / 4)

    # 4. Frame diff score
    diff_score: Optional[float] = None
    if ref_rgb is not None and ref_rgb.shape == frame_rgb.shape and weights["diff"] > 0:
        diff = np.abs(frame_rgb.astype(np.float32) - ref_rgb.astype(np.float32))
        diff_air = diff[az_y0:az_y1, az_x0:az_x1]
        diff_score = float(diff_air.mean() / 255.0)

    # 5. Composite weighted score (scale each signal to [0,1] over its range before weighting)
    ranges = _signal_ranges((ctx.get("printer_series") or "UNKNOWN").upper(), strand_cap)
    signals = {
        "diff": diff_score if diff_score is not None else 0.0,
        "strand": strand_score,
        "local_var": local_var,
        "edge": edge_density,
        "hot_pct": hot_pct,
    }
    score = 0.0
    for key, value in signals.items():
        start, full = ranges[key]
        score += weights[key] * min(max(value - start, 0.0) / (full - start), 1.0)
    score = min(score, 1.0)

    # TPU floor — flexible material can produce benign air extrusions
    filament = ctx.get("active_filament") or {}
    if "TPU" in (filament.get("type") or "").upper():
        score = max(score, 0.05)

    return score, hot_pct, strand_score, edge_density, diff_score, thresh_warn, thresh_crit


# ---------------------------------------------------------------------------
# Asset builders — all return PNG bytes at (tw, th)
# ---------------------------------------------------------------------------

def _build_raw_png(frame_rgb: np.ndarray, tw: int, th: int) -> bytes:
    """F1 — unprocessed frame resized to tier dimensions."""
    img = Image.fromarray(frame_rgb).resize((tw, th), Image.LANCZOS)
    return _encode_png(img)


def _build_air_zone_png(frame_rgb: np.ndarray, W: int, H: int, tw: int, th: int) -> bytes:
    """F2 — air zone crop enlarged to fill tier resolution."""
    y0, y1 = int(_AIR_TOP * H), int(_AIR_BOTTOM * H)
    x0, x1 = int(_AIR_LEFT * W), int(_AIR_RIGHT * W)
    crop = Image.fromarray(frame_rgb[y0:y1, x0:x1])
    img  = crop.resize((tw, th), Image.LANCZOS)
    return _encode_png(img)


def _build_mask_png(frame_rgb: np.ndarray, W: int, H: int, tw: int, th: int) -> bytes:
    """
    F3 — binary threshold mask. Strictly monochrome.
    White pixels = those that crossed the brightness threshold in the air zone.
    Same array + same threshold used to compute hot_pct — algorithm transparency.
    """
    y0, y1 = int(_AIR_TOP * H), int(_AIR_BOTTOM * H)
    x0, x1 = int(_AIR_LEFT * W), int(_AIR_RIGHT * W)
    air = frame_rgb[y0:y1, x0:x1]
    brightness = air.mean(axis=2)
    mask = (brightness > _THRESH_BRIGHT).astype(np.uint8) * 255

    # Place mask on black full-frame canvas
    canvas = np.zeros((H, W), dtype=np.uint8)
    canvas[y0:y1, x0:x1] = mask
    img = Image.fromarray(canvas, mode="L").resize((tw, th), Image.NEAREST)
    return _encode_png(img.convert("RGB"))


def _build_annotated_png(
    frame_rgb: np.ndarray,
    W: int,
    H: int,
    tw: int,
    th: int,
    verdict: str,
    score: float,
    hot_pct: float,
    strand_score: float,
    edge_density: float,
    diff_score: Optional[float],
    reference_age_s: Optional[float],
    layer: int,
    total_layers: int,
) -> bytes:
    """A1 — full frame with zone overlays, hot-pixel heatmap, score inset."""
    img  = Image.fromarray(frame_rgb).resize((tw, th), Image.LANCZOS).convert("RGBA")
    draw = ImageDraw.Draw(img, "RGBA")

    sx = tw / W
    sy = th / H

    # Zone coordinates in tier space
    az_x0 = int(_AIR_LEFT   * W * sx);  az_y0 = int(_AIR_TOP    * H * sy)
    az_x1 = int(_AIR_RIGHT  * W * sx);  az_y1 = int(_AIR_BOTTOM * H * sy)
    pz_x0 = int(_PLATE_LEFT * W * sx);  pz_y0 = int(_PLATE_TOP  * H * sy)
    pz_x1 = int(_PLATE_RIGHT* W * sx);  pz_y1 = int(_PLATE_BOTTOM*H * sy)

    # Zone fills (subtle)
    draw.rectangle([az_x0, az_y0, az_x1, az_y1],
                   fill=(*C_WARN, _ALPHA_FILL), outline=(*C_WARN, _ALPHA_OUTLINE), width=1)
    draw.rectangle([pz_x0, pz_y0, pz_x1, pz_y1],
                   fill=(*C_OK, _ALPHA_FILL), outline=(*C_OK, _ALPHA_OUTLINE), width=1)

    # Hot-pixel heatmap overlay on air zone
    air_full = frame_rgb[int(_AIR_TOP*H):int(_AIR_BOTTOM*H), int(_AIR_LEFT*W):int(_AIR_RIGHT*W)]
    az_tw = az_x1 - az_x0
    az_th = az_y1 - az_y0
    if az_tw > 0 and az_th > 0:
        air_sm = np.array(Image.fromarray(air_full).resize((az_tw, az_th), Image.LANCZOS))
        brightness = air_sm.mean(axis=2)  # (az_th, az_tw)
        norm = np.clip(brightness / 255.0, 0, 1)

        heat = np.zeros((az_th, az_tw, 4), dtype=np.uint8)
        hot = norm > 0.47   # only overlay bright pixels
        heat[hot, :3] = _brightness_ramp(norm[hot])
        heat[hot, 3] = _ALPHA_HEATMAP

        heat_img = Image.fromarray(heat, "RGBA")
        img.paste(heat_img, (az_x0, az_y0), heat_img)

    # Score inset panel — top-right corner
    _draw_score_inset(draw, img, tw, th, verdict, score, hot_pct, strand_score,
                      edge_density, diff_score, reference_age_s, layer, total_layers)

    return _encode_png(img.convert("RGB"))


def _draw_score_inset(
    draw: ImageDraw.ImageDraw,
    img: Image.Image,
    tw: int,
    th: int,
    verdict: str,
    score: float,
    hot_pct: float,
    strand_score: float,
    edge_density: float,
    diff_score: Optional[float],
    reference_age_s: Optional[float],
    layer: int,
    total_layers: int,
) -> None:
    """Draw score inset panel (top-right) directly onto img."""
    pad = 8
    panel_w = 130
    panel_h = 90
    x0 = tw - panel_w - 8
    y0 = 8

    badge = _VERDICT_BADGE.get(verdict, _VERDICT_BADGE["clean"])
    fn10 = _font(10)
    fn11 = _font(11)
    fn12 = _font(12)
    fn14 = _font(14)

    # Panel background
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay, "RGBA")
    od.rounded_rectangle([x0, y0, x0+panel_w, y0+panel_h],
                          radius=6, fill=C_BG_PANEL, outline=(*C_BORDER[:3], C_BORDER[3]), width=1)
    img.paste(overlay, (0, 0), overlay)
    draw = ImageDraw.Draw(img, "RGBA")

    # Verdict badge row
    bx = x0 + pad; by = y0 + 6
    bw = panel_w - pad * 2; bh = 18
    draw.rounded_rectangle([bx, by, bx+bw, by+bh], radius=3,
                            fill=badge["bg"], outline=badge["bg"], width=1)
    label = verdict.upper()
    draw.text((bx + bw//2, by + bh//2), label, fill=badge["fg"],
              font=fn12, anchor="mm")

    # Score
    sy = by + bh + 4
    draw.text((x0+pad, sy), "SCORE", fill=C_LBL, font=fn10)
    draw.text((x0+panel_w-pad, sy), f"{score:.3f}", fill=C_VAL, font=fn12, anchor="ra")

    # Separator
    sep_y = sy + 16
    draw.line([(x0+4, sep_y), (x0+panel_w-4, sep_y)], fill=(*C_SEP[:3], 40), width=1)

    # Metric bars
    metrics = [
        ("HOT",    hot_pct,     0.15, C_HOT),
        ("STRAND", strand_score, 0.20, C_INFO),
        ("EDGE",   edge_density, 0.15, C_OK),
    ]
    my = sep_y + 4
    bar_w = panel_w - pad*2 - 28
    for lbl, val, mx, col in metrics:
        draw.text((x0+pad, my+1), lbl, fill=C_LBL, font=fn10)
        track_x = x0 + pad + 28
        draw.rectangle([track_x, my+3, track_x+bar_w, my+7], fill=C_DIM)
        fill_w = int(bar_w * min(1.0, val / max(mx, 0.001)))
        if fill_w > 0:
            draw.rectangle([track_x, my+3, track_x+fill_w, my+7], fill=col)
        my += 12

    # Footer
    sep_y2 = my + 2
    draw.line([(x0+4, sep_y2), (x0+panel_w-4, sep_y2)], fill=(*C_SEP[:3], 40), width=1)
    if layer and total_layers:
        footer = f"L{layer}/{total_layers}"
    else:
        footer = ""
    if reference_age_s is not None:
        mins = int(reference_age_s // 60); secs = int(reference_age_s % 60)
        footer += f"  ref {mins}m{secs:02d}s"
    draw.text((x0+pad, sep_y2+4), footer.strip(), fill=C_LBL, font=fn10)


def _build_heat_png(
    frame_rgb: np.ndarray,
    W: int,
    H: int,
    tw: int,
    th: int,
    strand_score: float,
    verdict: str,
    score: float,
) -> bytes:
    """
    A2 — 2D risk heatmap. Air zone only, enlarged to tier.
    Hue = raw brightness; Saturation = strand-likelihood from directional kernels.
    """
    y0, y1 = int(_AIR_TOP * H), int(_AIR_BOTTOM * H)
    x0, x1 = int(_AIR_LEFT * W), int(_AIR_RIGHT * W)
    air = frame_rgb[y0:y1, x0:x1]

    air_img  = Image.fromarray(air)
    gray_pil = air_img.convert("L")

    r_h = _apply_kernel(gray_pil, _K_HORIZ)
    r_v = _apply_kernel(gray_pil, _K_VERT)
    r_d = _apply_kernel(gray_pil, _K_DIAG45)
    r_e = _apply_kernel(gray_pil, _K_DIAG135)
    strand_map = np.maximum(np.maximum(r_h, r_v), np.maximum(r_d, r_e))

    brightness = np.array(gray_pil, dtype=np.float32) / 255.0

    # Desaturate toward grey based on (1 - strand_score)
    desaturate = (1.0 - np.minimum(1.0, strand_map.astype(np.float64) * 5.0))[..., None]
    grey = np.trunc(brightness.astype(np.float64) * 200)[..., None]
    result = (_brightness_ramp(brightness) * (1 - desaturate) + grey * desaturate).astype(np.uint8)

    img = Image.fromarray(result).resize((tw, th), Image.LANCZOS)
    draw = ImageDraw.Draw(img)

    # Air zone border
    draw.rectangle([0, 0, tw-1, th-1], outline=C_WARN, width=2)

    # Score annotation
    fn10 = _font(10)
    badge = _VERDICT_BADGE.get(verdict, _VERDICT_BADGE["clean"])
    draw.text((4, 4), verdict.upper(), fill=badge["fg"], font=fn10)
    draw.text((4, 16), f"score {score:.3f}", fill=C_LBL, font=fn10)

    return _encode_png(img)


def _build_edge_png(
    frame_rgb: np.ndarray,
    W: int,
    H: int,
    tw: int,
    th: int,
) -> bytes:
    """
    A3 — 4-direction edge map. Air zone only, enlarged to tier.
    Red=horizontal, Green=vertical(droop), Blue=45°diag.
    Brightness of each channel = kernel response magnitude.
    """
    y0, y1 = int(_AIR_TOP * H), int(_AIR_BOTTOM * H)
    x0, x1 = int(_AIR_LEFT * W), int(_AIR_RIGHT * W)
    air  = frame_rgb[y0:y1, x0:x1]
    gray = Image.fromarray(air).convert("L")

    r_h = (_apply_kernel(gray, _K_HORIZ)   * 255).astype(np.uint8)
    r_v = (_apply_kernel(gray, _K_VERT)    * 255).astype(np.uint8)
    r_d = (_apply_kernel(gray, _K_DIAG45)  * 255).astype(np.uint8)
    r_e = (_apply_kernel(gray, _K_DIAG135) * 255).astype(np.uint8)

    # Combine: R=horiz, G=vert+droop, B=diag (135 blended into luminance)
    combined = np.stack([r_h, r_v, np.maximum(r_d, r_e)], axis=2)
    img = Image.fromarray(combined, "RGB").resize((tw, th), Image.LANCZOS)

    draw = ImageDraw.Draw(img)
    fn10 = _font(10)
    draw.text((4, 4),  "H=horiz", fill=C_CRIT,  font=fn10)
    draw.text((4, 16), "G=vert",  fill=C_OK,    font=fn10)
    draw.text((4, 28), "B=diag",  fill=C_INFO,  font=fn10)

    return _encode_png(img)


def _build_diff_png(
    frame_rgb: np.ndarray,
    ref_rgb: np.ndarray,
    W: int,
    H: int,
    tw: int,
    th: int,
    reference_age_s: Optional[float],
) -> bytes:
    """
    C2/A4 — Temporal diff map.
    Brightness = change magnitude; Hue = direction (warming→C_CRIT red, cooling→C_INFO blue).
    """
    delta = frame_rgb.astype(np.int16) - ref_rgb.astype(np.int16)  # signed
    mag   = np.abs(delta).mean(axis=2).astype(np.float32) / 255.0  # 0→1
    sign  = delta.mean(axis=2)                                       # signed mean

    # signed: positive=warming, negative=cooling
    m = mag.astype(np.float64)
    col = _diff_ramp(sign / 255.0 * m * 3.0)
    m3 = (m * 3.0)[..., None]
    result = np.clip(np.trunc(col * m3 + (1 - m3) * np.array(C_DIM, dtype=np.float64)), 0, 255).astype(np.uint8)

    img = Image.fromarray(result).resize((tw, th), Image.LANCZOS)
    draw = ImageDraw.Draw(img)
    fn10 = _font(10)
    draw.text((4, 4), "DELTA", fill=C_VAL, font=fn10)
    if reference_age_s is not None:
        mins = int(reference_age_s // 60); secs = int(reference_age_s % 60)
        draw.text((4, 16), f"ref {mins}m{secs:02d}s", fill=C_LBL, font=fn10)

    return _encode_png(img)


_RADAR_LABELS = [
    ("MATERIAL",  "material"),
    ("PLATFORM",  "platform"),
    ("PROGRESS",  "progress"),
    ("ANOMALY",   "anomaly"),
    ("THERMAL",   "thermal"),
    ("HUMIDITY",  "humidity"),
    ("STABILITY", "stability"),
    ("SETTINGS",  "settings"),
]
_RADAR_N = len(_RADAR_LABELS)


def _build_radar_png(factor_contributions: dict, size: int = 220) -> bytes:
    """
    D5 — Failure Drivers radar/spider chart.

    Renders an 8-axis spider chart where each axis represents one Bayesian
    failure factor (0 = no risk, 1 = maximum risk). The filled polygon area
    indicates overall failure pressure.  Green = low risk, amber = moderate,
    red = high.

    Args:
        factor_contributions: dict with keys material, platform, progress,
            anomaly, thermal, humidity, stability, settings (each 0.0–1.0).
        size: canvas side length in pixels.
    """
    img = Image.new("RGBA", (size, size), C_BG_PANEL)
    draw = ImageDraw.Draw(img, "RGBA")

    cx, cy = size // 2, size // 2
    # Reserve space for labels around the perimeter.
    r_outer = int(size * 0.36)      # data radius at value 1.0
    r_inner = int(size * 0.04)      # centre dot radius
    label_pad = int(size * 0.13)    # extra distance for labels beyond r_outer

    fn8  = _font(8)
    fn9  = _font(9)
    fn11 = _font(11)

    # ── Grid rings ─────────────────────────────────────────────────────────
    ring_alphas = [30, 50, 70]
    ring_fracs  = [0.33, 0.67, 1.0]
    for frac, alpha in zip(ring_fracs, ring_alphas):
        r = int(r_outer * frac)
        pts_ring = []
        for i in range(_RADAR_N):
            angle = math.pi / 2 - 2 * math.pi * i / _RADAR_N
            pts_ring.append((cx + r * math.cos(angle), cy - r * math.sin(angle)))
        draw.polygon(pts_ring, outline=(255, 255, 255, alpha))

    # ── Axis spokes ────────────────────────────────────────────────────────
    for i in range(_RADAR_N):
        angle = math.pi / 2 - 2 * math.pi * i / _RADAR_N
        x_tip = cx + r_outer * math.cos(angle)
        y_tip = cy - r_outer * math.sin(angle)
        draw.line([(cx, cy), (x_tip, y_tip)], fill=(255, 255, 255, 35), width=1)

    # ── Data polygon ────────────────────────────────────────────────────────
    values = [max(0.0, min(1.0, factor_contributions.get(key, 0.0)))
              for _, key in _RADAR_LABELS]
    max_val = max(values) if values else 0.0

    # Amber/yellow polygon — consistent color regardless of risk level (matches UI theme)
    _AMBER = (240, 192, 64)
    poly_color = (*_AMBER, 64)
    ring_color = (*_AMBER, 200)

    pts_data = []
    for i, v in enumerate(values):
        angle = math.pi / 2 - 2 * math.pi * i / _RADAR_N
        r = max(r_inner, int(r_outer * v))
        pts_data.append((cx + r * math.cos(angle), cy - r * math.sin(angle)))

    draw.polygon(pts_data, fill=poly_color, outline=ring_color)

    # ── Axis labels ────────────────────────────────────────────────────────
    for i, (label, key) in enumerate(_RADAR_LABELS):
        angle = math.pi / 2 - 2 * math.pi * i / _RADAR_N
        r_lbl = r_outer + label_pad
        lx = cx + r_lbl * math.cos(angle)
        ly = cy - r_lbl * math.sin(angle)
        val = factor_contributions.get(key, 0.0)
        # Dim labels for zero-risk factors.
        txt_col = C_DIM if val < 0.05 else (C_WARN if val >= 0.30 else C_LBL)
        draw.text((lx, ly), label, fill=txt_col, font=fn8, anchor="mm")

    # ── Title ───────────────────────────────────────────────────────────────
    draw.text((cx, 6), "FAILURE DRIVERS", fill=C_LBL, font=fn9, anchor="mt")

    # ── Centre dot ─────────────────────────────────────────────────────────
    draw.ellipse(
        [cx - r_inner, cy - r_inner, cx + r_inner, cy + r_inner],
        fill=(255, 255, 255, 60),
    )

    # ── Outer border ────────────────────────────────────────────────────────
    draw.rectangle([0, 0, size - 1, size - 1],
                   outline=(*C_BORDER[:3], C_BORDER[3]), width=1)

    return _encode_png(img)


def _build_health_panel_png(
    tw: int,
    verdict: str,
    score: float,
    printer_context: dict,
    success_probability: Optional[float] = None,
    decision_confidence: Optional[float] = None,
    stage_gated: bool = False,
) -> bytes:
    """
    H1 — Print health panel. Full-width, 120px tall.

    Left section: Arc gauge showing success_probability with a narrow semi-transparent
    confidence band.  The arc sweeps 270° (ARC_SPAN) starting at 135° (ARC_START).
    Band width = max(3, int(270 × (1 - confidence) × 0.12)) degrees — tight at high
    confidence, wide when data is sparse.  Displayed composite = success_probability
    × decision_confidence so low-confidence readings show proportionally lower.
    Right section: HMS status, detector states, AMS humidity.
    """
    PH = 120       # panel height
    GAUGE_W = 130  # width reserved for the gauge on the left
    img = Image.new("RGBA", (tw, PH), C_BG_PANEL)
    draw = ImageDraw.Draw(img, "RGBA")
    draw.rectangle([0, 0, tw - 1, PH - 1], outline=(*C_BORDER[:3], C_BORDER[3]), width=1)

    fn8  = _font(8)
    fn10 = _font(10)
    fn11 = _font(11)
    fn13 = _font(13)
    fn16 = _font(16)

    # ── Composite score ────────────────────────────────────────────────────
    conf  = decision_confidence if decision_confidence is not None else None
    ph    = success_probability if success_probability is not None else None
    comp  = (ph * conf) if (ph is not None and conf is not None) else ph

    if stage_gated or comp is None:
        h_color = (140, 140, 175)
        badge_lbl = "STANDBY"
        comp_txt  = "—"
    elif comp >= 0.70:
        h_color   = C_OK
        badge_lbl = "CLEAN"
        comp_txt  = f"{comp * 100:.0f}%"
    elif comp >= 0.50:
        h_color   = C_WARN
        badge_lbl = "WARN"
        comp_txt  = f"{comp * 100:.0f}%"
    else:
        h_color   = C_CRIT
        badge_lbl = "CRIT"
        comp_txt  = f"{comp * 100:.0f}%"

    # ── Arc gauge (left section) ───────────────────────────────────────────
    # Arc sweeps 225° starting at 202.5° (7 o'clock CCW) to -22.5° (5 o'clock).
    # PIL arc: 0° = 3 o'clock, clockwise positive.
    cx, cy = GAUGE_W // 2, PH // 2 + 6
    R_OUTER = 46
    R_INNER = 34
    ARC_START = 135    # PIL degrees (7 o'clock = 225° geometric = 135° PIL)
    ARC_SPAN  = 270    # degrees swept for full range

    # Track (background arc)
    bbox = [cx - R_OUTER, cy - R_OUTER, cx + R_OUTER, cy + R_OUTER]
    draw.arc(bbox, start=ARC_START, end=ARC_START + ARC_SPAN,
             fill=(60, 60, 60, 180), width=R_OUTER - R_INNER)

    # Value arc
    val = max(0.0, min(1.0, comp if comp is not None else 0.0))
    val_span = int(ARC_SPAN * val)
    if val_span > 0:
        draw.arc(bbox, start=ARC_START, end=ARC_START + val_span,
                 fill=(*h_color, 220), width=R_OUTER - R_INNER)

    # Confidence band — semi-transparent ring ±band_half around value arc end.
    if conf is not None and val_span > 0:
        band_half = max(3, int(ARC_SPAN * (1.0 - conf) * 0.12))
        arc_end = ARC_START + val_span
        R_MID   = (R_OUTER + R_INNER) // 2
        R_B     = max(1, (R_OUTER - R_INNER) // 2 - 1)
        draw.arc(
            [cx - R_MID - R_B, cy - R_MID - R_B, cx + R_MID + R_B, cy + R_MID + R_B],
            start=arc_end - band_half,
            end=arc_end + band_half,
            fill=(*h_color, 55),
            width=R_B * 2,
        )

    # Centre text: composite %
    draw.text((cx, cy - 6), comp_txt, fill=h_color, font=fn16, anchor="mm")
    draw.text((cx, cy + 10), badge_lbl, fill=C_LBL, font=fn8, anchor="mm")

    # Confidence below arc
    if conf is not None:
        conf_str = f"conf {conf * 100:.0f}%"
    else:
        conf_str = "conf —"
    draw.text((cx, cy + 22), conf_str, fill=C_DIM, font=fn8, anchor="mm")

    # "HEALTH" label above gauge
    draw.text((cx, 6), "HEALTH", fill=C_LBL, font=fn8, anchor="mt")

    # ── Right section separator ────────────────────────────────────────────
    sep_x = GAUGE_W
    draw.line([(sep_x, 8), (sep_x, PH - 8)], fill=(*C_SEP[:3], 60), width=1)
    x = sep_x + 8

    # ── HMS ───────────────────────────────────────────────────────────────
    hms    = printer_context.get("hms_errors", [])
    active = [e for e in hms if e.get("is_critical")]
    if active:
        draw.text((x, 6),  "HMS",          fill=C_LBL,  font=fn8)
        draw.text((x, 18), str(len(active)), fill=C_CRIT, font=fn11)
        draw.text((x, 32), "ERR",          fill=C_CRIT, font=fn8)
    else:
        draw.text((x, 6),  "HMS", fill=C_LBL, font=fn8)
        draw.text((x, 18), "●",   fill=C_OK,  font=fn11)
        draw.text((x, 32), "OK",  fill=C_OK,  font=fn8)
    x += 32

    draw.line([(x, 8), (x, PH - 8)], fill=(*C_SEP[:3], 60), width=1)
    x += 8

    # ── Detectors ─────────────────────────────────────────────────────────
    det    = printer_context.get("detectors", {})
    sp_det = det.get("spaghetti_detector", {})
    nb_det = det.get("nozzleclumping_detector", {})
    sp_on  = sp_det.get("enabled", False)
    nb_on  = nb_det.get("enabled", False)
    draw.text((x, 6),  "SPAG",               fill=C_LBL,             font=fn8)
    draw.text((x, 18), "ON" if sp_on else "OFF", fill=C_OK if sp_on else C_DIM, font=fn8)
    draw.text((x, 30), sp_det.get("sensitivity", "")[:3].upper(), fill=C_LBL, font=fn8)
    x += 28
    draw.text((x, 6),  "BLOB",               fill=C_LBL,             font=fn8)
    draw.text((x, 18), "ON" if nb_on else "OFF", fill=C_OK if nb_on else C_DIM, font=fn8)
    x += 28

    draw.line([(x, 8), (x, PH - 8)], fill=(*C_SEP[:3], 60), width=1)
    x += 8

    # ── Temperatures ──────────────────────────────────────────────────────
    nozzle   = printer_context.get("nozzle_temp", 0)
    nozzle_t = printer_context.get("nozzle_target", 0)
    bed      = printer_context.get("bed_temp", 0)
    bed_t    = printer_context.get("bed_target", 0)
    chamber  = printer_context.get("chamber_temp", 0)
    draw.text((x, 4),  "NOZZLE",        fill=C_LBL,  font=fn8)
    draw.text((x, 16), f"{nozzle:.0f}°",  fill=C_HOT,  font=fn11)
    draw.text((x, 30), f"/{nozzle_t:.0f}°", fill=C_LBL, font=fn8)
    x += 36
    draw.text((x, 4),  "BED",           fill=C_LBL,  font=fn8)
    draw.text((x, 16), f"{bed:.0f}°",    fill=C_INFO, font=fn11)
    draw.text((x, 30), f"/{bed_t:.0f}°", fill=C_LBL,  font=fn8)
    x += 30
    draw.text((x, 4),  "CHM",           fill=C_LBL,  font=fn8)
    draw.text((x, 16), f"{chamber:.0f}°", fill=C_VAL,  font=fn11)
    x += 28

    draw.line([(x, 8), (x, PH - 8)], fill=(*C_SEP[:3], 60), width=1)
    x += 8

    # ── Fans ──────────────────────────────────────────────────────────────
    pf = printer_context.get("part_fan_pct", 0)
    af = printer_context.get("aux_fan_pct", 0)
    ef = printer_context.get("exhaust_fan_pct", 0)
    draw.text((x, 4),  "PART",   fill=C_LBL, font=fn8)
    draw.text((x, 16), f"{pf:.0f}%", fill=C_VAL, font=fn10)
    draw.text((x, 30), "AUX",    fill=C_LBL, font=fn8)
    draw.text((x, 42), f"{af:.0f}%", fill=C_VAL, font=fn8)
    draw.text((x, 54), "EXH",    fill=C_LBL, font=fn8)
    draw.text((x, 66), f"{ef:.0f}%", fill=C_VAL, font=fn8)
    x += 30

    draw.line([(x, 8), (x, PH - 8)], fill=(*C_SEP[:3], 60), width=1)
    x += 8

    # ── AMS humidity ──────────────────────────────────────────────────────
    hum = printer_context.get("ams_humidity", 0)
    if hum == 0:
        hum_col, hum_lbl = C_DIM, "N/A"
    elif hum <= 2:
        hum_col, hum_lbl = C_CRIT, str(hum)
    elif hum <= 3:
        hum_col, hum_lbl = C_WARN, str(hum)
    else:
        hum_col, hum_lbl = C_OK, str(hum)
    draw.text((x, 4),  "AMS",  fill=C_LBL, font=fn8)
    draw.text((x, 16), "HUM",  fill=C_LBL, font=fn8)
    draw.text((x, 28), hum_lbl, fill=hum_col, font=fn11)

    return _encode_png(img.convert("RGB"))


def _panel_label(draw: ImageDraw.ImageDraw, x: int, y: int, text: str) -> None:
    """Draw a 10px C_DIM uppercase panel label in the bottom-left of a panel."""
    fn10 = _font(10)
    draw.text((x + 4, y - 14), text, fill=C_DIM, font=fn10)


def _build_composite_png(
    project_thumbnail_png: Optional[bytes],
    project_layout_png: Optional[bytes],
    raw_png: bytes,
    diff_png: Optional[bytes],
    annotated_png: bytes,
    heat_png: bytes,
    health_panel_png: bytes,
    tw: int,
    th: int,
    job_name: str,
    progress_pct: int,
    layer: int,
    total_layers: int,
    remaining_minutes: int,
    verdict: str,
) -> bytes:
    """
    X1 — Master 3×2 dashboard.
    Row 1: Project thumbnail | Plate layout
    Row 2: Raw camera       | Temporal diff (or placeholder)
    Row 3: Annotated detect | Risk heatmap
    Footer: health panel (full width)
    Header: job name, progress bar, layer, ETA
    """
    HEADER_H = 32
    FOOTER_H = 120
    SEP = 2
    cols = 2
    total_w = tw * cols + SEP
    total_h = HEADER_H + th * 3 + SEP * 2 + FOOTER_H

    canvas = Image.new("RGB", (total_w, total_h), C_BG_PAGE)
    draw   = ImageDraw.Draw(canvas)

    fn10 = _font(10)
    fn12 = _font(12)
    fn14 = _font(14)

    # --- Header ---
    badge = _VERDICT_BADGE.get(verdict, _VERDICT_BADGE["clean"])
    # Job name (C_GOLD, truncated)
    name_str = (job_name[:26] + "…") if len(job_name) > 27 else job_name
    draw.text((8, 8), name_str, fill=C_GOLD, font=fn12)
    # Progress bar
    bar_x = 8; bar_y = 24; bar_w = total_w - 16; bar_h = 4
    draw.rectangle([bar_x, bar_y, bar_x+bar_w, bar_y+bar_h], fill=C_DIM)
    fill_w = int(bar_w * progress_pct / 100) if progress_pct else 0
    if fill_w > 0:
        draw.rectangle([bar_x, bar_y, bar_x+fill_w, bar_y+bar_h], fill=badge["fg"])
    # Layer + ETA text overlaid right-side of header
    layer_str = f"L{layer}/{total_layers}" if total_layers else ""
    eta_str   = f"{remaining_minutes}m" if remaining_minutes else ""
    header_right = f"{layer_str}  {eta_str}".strip()
    draw.text((total_w - 8, 8), header_right, fill=C_LBL, font=fn10, anchor="ra")

    def _paste_panel(png_data: Optional[bytes], col: int, row: int, label: str) -> None:
        px = col * (tw + SEP)
        py = HEADER_H + row * (th + SEP)
        if png_data:
            try:
                pimg = Image.open(io.BytesIO(png_data)).convert("RGB").resize((tw, th), Image.LANCZOS)
                canvas.paste(pimg, (px, py))
            except Exception as exc:
                log.warning("composite image: a panel could not be pasted: %s", type(exc).__name__)
        else:
            # Placeholder
            pdraw = ImageDraw.Draw(canvas)
            pdraw.rectangle([px, py, px+tw-1, py+th-1], fill=(20, 20, 20))
            pdraw.text((px+tw//2, py+th//2), "N/A", fill=C_DIM, font=fn12, anchor="mm")
        # Panel label
        draw.text((px + 4, py + th - 14), label, fill=C_DIM, font=fn10)

    _paste_panel(project_thumbnail_png, 0, 0, "PROJECT")
    _paste_panel(project_layout_png,    1, 0, "LAYOUT")
    _paste_panel(raw_png,               0, 1, "CAMERA")
    _paste_panel(diff_png,              1, 1, "DELTA")
    _paste_panel(annotated_png,         0, 2, "DETECTION")
    _paste_panel(heat_png,              1, 2, "HEATMAP")

    # Panel separators
    for r in range(1, 3):
        sep_y = HEADER_H + r * (th + SEP) - SEP
        draw.rectangle([0, sep_y, total_w, sep_y+SEP], fill=C_DIM)
    sep_x = tw + SEP // 2
    draw.rectangle([sep_x, HEADER_H, sep_x+SEP, HEADER_H + 3*th + 2*SEP], fill=C_DIM)

    # Footer — health panel
    footer_y = HEADER_H + 3 * th + 2 * SEP
    draw.rectangle([0, footer_y, total_w, footer_y + SEP], fill=C_DIM)
    if health_panel_png:
        try:
            hp = Image.open(io.BytesIO(health_panel_png)).convert("RGB")
            hp = hp.resize((total_w, FOOTER_H), Image.LANCZOS)
            canvas.paste(hp, (0, footer_y + SEP))
        except Exception as exc:
            log.warning("composite image: the health panel could not be pasted: %s", type(exc).__name__)

    return _encode_png(canvas)


# ---------------------------------------------------------------------------
# Project asset helpers
# ---------------------------------------------------------------------------
def _decode_data_uri_png(data_uri: str) -> Optional[bytes]:
    """Convert a base64 data URI to raw PNG bytes."""
    try:
        _, encoded = data_uri.split(",", 1)
        return base64.b64decode(encoded)
    except Exception as exc:
        log.warning("image data URI could not be decoded: %s", type(exc).__name__)
        return None


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------
def analyze(
    frame_jpeg: bytes,
    printer_context: dict,
    reference_jpeg: Optional[bytes] = None,
    reference_age_s: Optional[float] = None,
    quality: str = "auto",
    project_thumbnail_uri: Optional[str] = None,
    project_layout_uri: Optional[str] = None,
    window_size: int = 0,
    stable_verdict: Optional[str] = None,
) -> JobStateReport:
    """
    Produce a JobStateReport from a raw JPEG frame.

    Args:
        frame_jpeg        : raw JPEG bytes from camera capture
        printer_context   : dict with keys:
                            nozzle_temp, nozzle_target, bed_temp, bed_target,
                            chamber_temp, part_fan_pct, aux_fan_pct, exhaust_fan_pct,
                            ams_humidity (int, 1–5), hms_errors (list[dict]),
                            detectors (dict with spaghetti_detector sub-key),
                            layer, total_layers, progress_pct, remaining_minutes,
                            job_name, gcode_state, stage_id (int, ActiveJobInfo.stage_id),
                            printer_series (str), has_chamber (bool),
                            is_chamber_door_open (bool), is_chamber_lid_open (bool),
                            is_chamber_light_on (bool), nozzle_diameter_mm (float),
                            nozzle_flow_type (str), speed_level (str),
                            active_filament (dict: type, color, tray_info_idx),
                            print_settings (dict: the library's slicer_settings, text values)
        reference_jpeg    : prior captured frame for diff computation (optional)
        reference_age_s   : seconds since reference was captured (optional)
        quality           : "auto" | "preview" | "standard" | "full"
        project_thumbnail_uri : base64 data URI for plate isometric thumbnail (optional)
        project_layout_uri    : base64 data URI for annotated plate layout (optional)
        stable_verdict    : the monitor's steady verdict so far, None when there is none
    """
    log.debug("analyze: frame=%d bytes quality=%s", len(frame_jpeg), quality)

    # Decode frame
    img_pil  = Image.open(io.BytesIO(frame_jpeg)).convert("RGB")
    W, H     = img_pil.size
    log.debug("analyze: input dims=%dx%d", W, H)
    frame_rgb = np.array(img_pil)

    # Decode reference
    ref_rgb: Optional[np.ndarray] = None
    if reference_jpeg:
        try:
            ref_pil = Image.open(io.BytesIO(reference_jpeg)).convert("RGB").resize((W, H), Image.LANCZOS)
            ref_rgb = np.array(ref_pil)
        except Exception as e:
            log.warning("analyze: failed to decode reference frame: %s", e)

    # Spaghetti sub-module
    score, hot_pct, strand_score, edge_density, diff_score, thresh_warn, thresh_crit = _analyse_spaghetti(
        frame_rgb, ref_rgb, W, H, context=printer_context
    )

    # Resolve verdict using calibrated thresholds from context
    if score < thresh_warn:
        verdict = "clean"
    elif score < thresh_crit:
        verdict = "warning"
    else:
        verdict = "critical"

    resolved_quality = _resolve_quality(verdict, quality)
    tw, th = _tier_dims(resolved_quality, W, H)

    log.debug("analyze: verdict=%s score=%.3f quality=%s dims=%dx%d", verdict, score, resolved_quality, tw, th)

    # Extract context fields
    layer           = printer_context.get("layer", 0) or 0
    total_layers    = printer_context.get("total_layers", 0) or 0
    progress_pct    = printer_context.get("progress_pct", 0) or 0
    remaining_min   = printer_context.get("remaining_minutes", 0) or 0
    job_name        = printer_context.get("job_name", "") or ""

    # Build all assets
    raw_png       = _build_raw_png(frame_rgb, tw, th)
    air_zone_png  = _build_air_zone_png(frame_rgb, W, H, tw, th)
    mask_png      = _build_mask_png(frame_rgb, W, H, tw, th)
    annotated_png = _build_annotated_png(
        frame_rgb, W, H, tw, th, verdict, score, hot_pct, strand_score,
        edge_density, diff_score, reference_age_s, layer, total_layers,
    )
    heat_png  = _build_heat_png(frame_rgb, W, H, tw, th, strand_score, verdict, score)
    edge_png  = _build_edge_png(frame_rgb, W, H, tw, th)

    diff_png: Optional[bytes] = None
    if ref_rgb is not None:
        diff_png = _build_diff_png(frame_rgb, ref_rgb, W, H, tw, th, reference_age_s)

    # Compute health + confidence for the panel
    # Stage-gated: gcode_state not RUNNING/PAUSE, OR the job is in a named activity stage
    # (bed leveling, preheating, filament change, calibration, a pause).
    _gcode_state = printer_context.get("gcode_state", "IDLE")
    _stage_gated = (_gcode_state not in ("RUNNING", "PAUSE", "PAUSED")
                    or is_stage_gated(printer_context.get("stage_id")))

    # Bayesian failure probability — same model used by background monitor.
    try:
        _fp, _factors = compute_failure_probability(
            score, thresh_warn, thresh_crit, printer_context, stable_verdict=stable_verdict,
        )
        _ph = round(1.0 - _fp, 4)
    except Exception as exc:
        log.warning("failure probability not computed; using the raw score: %s", type(exc).__name__)
        _fp, _factors = None, {}
        _ph = round(1.0 - score, 4)   # fallback: raw anomaly score inversion

    _dc = compute_decision_confidence(window_size, _stage_gated, printer_context)
    log.debug("analyze: verdict=%s score=%.3f confidence=%.3f stage_gated=%s", verdict, score, _dc or 0.0, _stage_gated)

    health_panel_png = _build_health_panel_png(
        tw * 2 + 2, verdict, score, printer_context,
        success_probability=_ph,
        decision_confidence=_dc,
        stage_gated=_stage_gated,
    )

    factors_radar_png = _build_radar_png(_factors) if _factors else None

    # Project identity
    project_thumbnail_png = _decode_data_uri_png(project_thumbnail_uri) if project_thumbnail_uri else None
    project_layout_png    = _decode_data_uri_png(project_layout_uri)    if project_layout_uri    else None

    composite_png = _build_composite_png(
        project_thumbnail_png, project_layout_png,
        raw_png, diff_png,
        annotated_png, heat_png,
        health_panel_png,
        tw, th,
        job_name, progress_pct, layer, total_layers, remaining_min, verdict,
    )

    return JobStateReport(
        verdict=verdict,
        stage_gated=_stage_gated,
        confidence_window=[verdict],
        score=score,
        hot_pct=hot_pct,
        strand_score=strand_score,
        edge_density=edge_density,
        diff_score=diff_score,
        reference_age_s=reference_age_s,
        thresh_warn=thresh_warn,
        thresh_crit=thresh_crit,
        quality=resolved_quality,
        project_thumbnail_png=project_thumbnail_png,
        project_layout_png=project_layout_png,
        raw_png=raw_png,
        diff_png=diff_png,
        air_zone_png=air_zone_png,
        mask_png=mask_png,
        annotated_png=annotated_png,
        heat_png=heat_png,
        edge_png=edge_png,
        factors_radar_png=factors_radar_png,
        health_panel_png=health_panel_png,
        job_state_composite_png=composite_png,
    )
