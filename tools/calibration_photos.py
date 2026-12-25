"""tools/calibration_photos.py: judge flow calibration prints from a photo, whatever camera took it."""

from __future__ import annotations

import json
import logging
import math
from contextlib import closing

import public_url
from camera import plate_view
from camera.rtsps_stream import _redact_url
from photo import fade, light, report, source, standard as std, texture, tiles as tile_scores, tower
from session_manager import session_manager
from tools import camera
from tools.climate import _light_node_command

log = logging.getLogger("bambu_mcp." + __name__)

SPEED_UNIT = "mm3/s"
MAX_RANKED = 16  # photos in one ranking
MAX_BED_Z = 400.0
MAX_LINE_MM = 5.0       # no nozzle prints a wider line

FILE_OFF = 0.15  # a flow ratio over 1 moves a tower a few percent off the typed range, never this much


def capture_photo(name: str, frames: int = 8, bursts: int = 3, ambient_check: bool = False,
                  user_permission: bool = False, clear_glare: dict | str = "") -> dict:
    """
    Average bursts from the printer's camera into still pictures, kept on the server for scoring.

    WHEN to use: you want ``judge_flow_tiles`` to score what is on the printer's plate now. The bed must
    be still. It takes 10 to 60 seconds. Only ``ambient_check`` and ``clear_glare`` touch the printer: its light.

    Sibling disambiguation: ``get_snapshot`` returns one frame at once, for looking. A photo from another
    camera needs no capture: POST it to ``/api/upload_file_to_host`` and use its file name.

    Args:
        name: Configured printer name (see ``get_configured_printers``).
        frames: Frames to average in each burst, 1 to 16. Default 8.
        bursts: Repeat pictures to take, 1 to 3. Default 3. ``judge_flow_tiles`` compares them.
        ambient_check: Also take one picture with the light off first, to measure the other light on the plate.
            It switches every light node, then leaves them all as ``chamber_light`` was.
        user_permission: Needed for both light options: get the user's go-ahead first.
        clear_glare: For tiles the lamp blows out: their tile plan's file name, or ``{label: box}`` as in
            ``judge_flow_tiles``. Blinks the light, keeps frames caught as it fades, and measures other light too.

    Returns:
        ``photo`` (name to pass on), ``url``, ``width``, ``height``, ``frames_averaged``, ``frames_taken``,
        ``"repeats"`` (names), ``"still"`` (false when a frame was dropped for motion or a light change), ``blown_out``
        (share that is pure white), ``"chamber_light_on"`` (null when unreadable). With either light option also
        ``"dark_photo"`` and ``"ambient_share"`` (share of the light that is not the lamp's). With ``clear_glare``
        also ``"glare_before"`` and ``"glare_after"`` (blown out share of the tiles), and no ``still``.
        ``warning`` says what is weak. ``{"error": ...}`` for no session, camera or permission, a bad count or
        box, or too few frames caught.
    """
    if isinstance(frames, bool) or not isinstance(frames, int) or not 1 <= frames <= source.MAX_FRAMES:
        return {"error": f"frames is a whole number from 1 to {source.MAX_FRAMES}"}
    if isinstance(bursts, bool) or not isinstance(bursts, int) or not 1 <= bursts <= source.MAX_BURSTS:
        return {"error": f"bursts is a whole number from 1 to {source.MAX_BURSTS}"}
    if frames * bursts > source.MAX_TOTAL:
        return {"error": f"frames times bursts is at most {source.MAX_TOTAL}"}
    if clear_glare and frames * bursts < fade.MIN_FRAMES:
        return {"error": f"with clear_glare, frames times bursts is at least {fade.MIN_FRAMES}"}
    light = _light_on(name)
    if not ambient_check and not clear_glare:
        result = source.capture(name, frames, bursts, {"light_on": light})
        if "error" in result:
            return result
        result["chamber_light_on"] = light
        if light is False:
            result["warning"] = LIGHT_OFF
        return result
    if not user_permission:
        return {"error": GLARE_GO if clear_glare else AMBIENT_GO}
    printer = session_manager.get_printer(name)
    if printer is None:
        return {"error": f"Printer '{name}' not connected"}

    def switch(on, node=""):
        if node:
            printer.send_anything(_light_node_command(node, on))
        else:
            printer.light_state = on

    if clear_glare:
        try:
            outlines, size = _outlines(clear_glare)
            frames_live = camera._video(printer)
        except ValueError as exc:
            return {"error": str(exc)}
    try:
        if clear_glare:
            with closing(frames_live) as video:
                result = source.without_glare(name, video, switch, FADE_NODES, light, frames, bursts, outlines, size)
        else:
            result = source.lit_and_dark(name, frames, bursts, switch, light)
    except fade.NotCaught as exc:  # the light is as it was
        return {"error": str(exc)}
    except Exception as exc:
        log.error("capture_photo: light capture failed: %s", type(exc).__name__)
        return {"error": f"the capture failed and the chamber light may not be as it was: {_redact_url(str(exc))}. "
                         "Look with get_chamber_light and set it with set_chamber_light"}
    if "error" in result:
        return result
    result["chamber_light_on"] = True
    try:
        share = std.ambient_share(source.load(result["dark_photo"]), source.load(result["photo"]),
                                  outlines if clear_glare else None)
    except ValueError as exc:
        log.warning("capture_photo: other light not measured: %s", exc)
        return result | {"ambient_share": None, "warning": f"The other light was not measured: {exc}. The photo is good, "
                         "but judge_flow_tiles reads it strictly. Capture again to measure it."}
    result["ambient_share"] = round(share, 2)
    if share > std.AMBIENT_MAX:
        result["warning"] = (f"Other light may give up to {share:.0%} of this picture's light, over the {std.AMBIENT_MAX:.0%} "
                             "limit, so judge_flow_tiles will call a tile open only when it stands far out. Shade "
                             "the printer or wait for dark, then capture again.")
    return result


# The lamps clear_glare blinks, in order; "" is all of them. On the H2D the second lamp alone gives far more good frames
# than all lamps do. A printer without that lamp ignores the command, its plate stays dark, and all lamps are tried next.
FADE_NODES = ("chamber_light2", "")
GLARE_GO = ("clear_glare blinks the chamber light for up to a minute and leaves it as it was. Get the user's "
            "go-ahead, then call again with user_permission=True.")
AMBIENT_GO = ("ambient_check turns the chamber light off for a few seconds and on again. Get the user's "
              "go-ahead, then call again with user_permission=True.")
LIGHT_OFF = ("The chamber light reads off, so this photo was taken in the dark, or with only another light node on, "
             "which the printer does not report. It will not score. Ask the user for the go-ahead, turn "
             "the light on with set_chamber_light, wait 6 seconds and capture again.")


def _light_on(name: str) -> bool | None:
    """Whether the printer's chamber light reads on; None when there is no session or the read fails."""
    try:
        printer = session_manager.get_printer(name)
        if printer is None:
            return None
        # The library holds "" until the printer's first light report: unknown, not off.
        if getattr(printer, "_light_state", None) == "":
            return None
        return bool(printer.light_state)
    except Exception as e:
        log.warning("capture_photo: light state unreadable for %s: %s", name, e)
        return None


def judge_flow_tiles(photo: str, tiles: dict | str, nozzle_mm: float = 0.4, touch_pick: str = "",
                     old_ratio: float = 0.0, filament: str = "", line_mm: float = 0.0) -> dict:
    """
    Grade a photo of flow calibration tiles, score the tiles it can score, and build a report page.

    WHEN to use: a flow rate calibration print is done and you have a photo of it. Load the
    ``flow-tile-judge`` skill first: it says how to take the photo and read the answer.

    The photo is graded before it is scored: ``full``, ``narrow`` or ``refused``. A ``capture_photo``
    picture is judged from its repeat pictures: a tile is in ``more_open`` only when every repeat agrees.

    Args:
        photo: File name of a ``capture_photo`` picture or of an upload to ``/api/upload_file_to_host``.
        tiles: ``{label: box}`` for every tile. The label is the signed digit on its tab, such as "-5".
            The box is the whole raised face without the tab, in full-size pixels of the upright photo:
            ``[left, top, right, bottom]`` or four ``[x, y]`` corners. Or the file name of the tile plan
            from ``build_flow_rate_tiles``, which fits only a ``capture_photo`` picture: nozzle, line
            width and boxes then come from the plan.
        nozzle_mm: Nozzle the tiles were printed with. Default 0.4.
        touch_pick: Label the user's fingertip found smoothest. It outranks the photo.
        old_ratio: Flow ratio the tiles were printed with. 0 when not known.
        filament: Text for the report page.
        line_mm: Printed top line width in mm, 0.1 to 2, divided by the build's ``xy_scale``. Default 0, the
            nozzle's usual one.

    Returns:
        ``grade``, ``checks``, ``left_out``, ``measure`` ("dark share" or "roughness"), ``tiles`` (lower
        score is more closed), ``leads``, ``none_closed``, ``test_next``, ``trend`` (its rank correlation),
        ``cannot_separate``, ``more_open``, ``repeats``, ``ambient_share``, ``strict``, ``warnings``,
        ``pick``, ``new_ratio``, ``provisional`` and ``report_url``. ``{"error": ...}`` for a bad, missing
        or unlit photo, a tile plan that does not fit it, or a bad label, box, nozzle, line width or ratio.
    """
    try:
        img = source.load(photo)
        taken = source.facts(photo)
        by_printer = taken.get("camera") == "printer"
        if taken.get("light_on") is False:
            raise ValueError("this photo was taken with the chamber light off, so it cannot be judged: pass the lit photo")
        from_plan = isinstance(tiles, str)
        out = []
        if from_plan:
            plan = _plan(tiles)
            if plan.get("unit") == SPEED_UNIT:
                raise ValueError("that tile plan is a speed plate: one photo cannot rank it, use rank_flow_tiles")
            if not by_printer:
                raise ValueError("a tile plan's boxes fit only a capture_photo picture: "
                                 "give the boxes yourself for another camera")
            size = plan["camera"]["picture"]
            if list(img.size) != list(size):
                raise ValueError(f"that tile plan's boxes are for a {size[0]} x {size[1]} camera picture and this one is "
                                 f"{img.width} x {img.height}: give the boxes yourself")
            out = plan["camera"].get("out_of_view") or []
            tiles = {label: box for label, box in plan["camera"]["boxes"].items() if label not in out}
            nozzle_mm = plan["nozzle_mm"]
            line_mm = line_mm or plan["line_mm"] / plan["xy_scale"]
        _, _, quads = tile_scores.analyse(img, tiles, nozzle_mm, line_mm)
        share = None
        if by_printer and isinstance(taken.get("dark_photo"), str):
            try:
                share = std.ambient_share(source.load(taken["dark_photo"]), img, quads)
            except ValueError as exc:
                log.warning("judge_flow_tiles: dark picture not usable: %s", type(exc).__name__)
        pics, gone = [], 0
        if by_printer:
            for name in taken.get("repeats") or []:
                if not isinstance(name, str):
                    continue
                try:
                    pics.append(source.load(name))
                except ValueError as exc:
                    log.warning("judge_flow_tiles: repeat picture not usable: %s", type(exc).__name__)
                    gone += 1
            if len(pics) < 2:
                pics = []
        reasons = []
        if by_printer:
            if share is None:
                reasons.append("other light was not measured")
            elif share > std.AMBIENT_MAX:
                reasons.append("other light is over the limit")
            if len(pics) < 2:
                reasons.append("only one burst was taken")
        strict = std.AMBIENT_INFLATES if reasons else 1.0
        main, seen, quads = tile_scores.analyse(img, tiles, nozzle_mm, line_mm, strict)
        if pics:
            result = tile_scores.consensus([tile_scores.analyse(p, tiles, nozzle_mm, line_mm, strict)[0] for p in pics])
        else:
            result = tile_scores.consensus([main])
        if by_printer:
            result["checks"].append({"check": "other light", "ok": share is not None and share <= std.AMBIENT_MAX,
                                     "detail": f"{share:.0%} of the light on the tiles stays with the chamber light off, "
                                               f"limit {std.AMBIENT_MAX:.0%}" if share is not None
                                     else "not measured: capture with ambient_check=True"})
            if len(pics) < 2:
                result["checks"].append({"check": "repeats", "ok": False,
                                         "detail": "1 burst: a tile near the limit is not proven, capture with bursts=3"})
            if reasons:
                result["warnings"].append(f"this read is strict, a tile is called open only when it stands "
                                          f"{std.AMBIENT_INFLATES:g} times further out: {', '.join(reasons)}")
            if gone:
                result["warnings"].append(f"{gone} of this photo's repeat pictures are gone from the server")
        if from_plan:
            result["warnings"].append(f"the boxes come from the tile plan for a {plan.get('printer_model')}: they fit "
                                      "only that printer, while its bed stands where the print's end left it")
            result["warnings"].extend(f"tile {label} is not in the camera's view, so the photo did not test it"
                                      for label in out)
        result["ambient_share"] = round(share, 2) if share is not None else None
        result["strict"] = strict
        touch = None
        if str(touch_pick).strip():
            known = [*quads, *out]  # a fingertip can pick a tile the camera does not see
            touch = next((k for k in known if _same(k, touch_pick)), None)
            if touch is None:
                return {"error": f"touch_pick '{touch_pick}' is not one of the tiles: {', '.join(known)}"}
        pick = touch if touch is not None else result["leads"]
        ratio = tile_scores.new_ratio(old_ratio, pick) if old_ratio and pick is not None else None
    except ValueError as exc:
        return {"error": str(exc)}
    facts = []
    if pick is not None:
        facts.append(("New flow ratio", f"{ratio:.3f}" if ratio else f"old \u00d7 {(100 + float(pick)) / 100:g}"))
    if filament:
        facts.append(("Filament", filament))
    path = report.save("tiles", report.tiles_page(img, result, seen, quads, touch, facts))
    log.info("judge_flow_tiles: grade=%s tiles=%d", result["grade"], len(quads))
    return result | {"pick": pick, "provisional": touch is None, "new_ratio": ratio, "report_url": public_url.generated_url(path),
                     "report_path": str(path)}


def compare_flow_tile_photos(photos: list[dict], filament: str = "") -> dict:
    """
    Measure the print lines on flow tiles in two or more photos, and call each tile flat, over or under.

    WHEN to use: ``judge_flow_tiles`` graded the photo ``narrow`` or tied its tiles, which is normal on light
    filament. Load the ``flow-tile-judge`` skill first: these photos are taken in a different way.

    A tile gets a call only when it is usable in two photos and both agree. Never turn ``no call`` into a pick.

    Args:
        photos: 2 to 6 photos of the same tiles: ``[{"photo": <file name>, "tiles": {label: corners}}, ...]``. Names,
            labels and boxes are as in ``judge_flow_tiles``. Give four corners, since the photos are tilted.
        filament: Text shown on the report page.

    Returns:
        ``calls`` (per label: ``call`` is "flat", "ridges, over", "grooves, under", "rough, way unclear" or "no
        call", with ``why``, ``times_flattest`` per photo and mean ``skew``), ``flat`` (labels), ``warnings``,
        ``photos`` (per photo and tile: ``lines``, ``rest``, ``total``, ``skew``, ``pitch_mm``, ``px_mm``, ``clipped`` and
        ``fault``, empty when usable), ``report_url``, and ``sheet_url``, one picture to send.
        ``{"error": ...}`` for a missing or unreadable photo, or a bad label or box.
    """
    try:
        if not isinstance(photos, list) or not 2 <= len(photos) <= 6:
            raise ValueError("give 2 to 6 photos of the same tiles")
        if not all(isinstance(p, dict) and p.get("photo") and "tiles" in p for p in photos):
            raise ValueError('each photo is {"photo": file name, "tiles": {label: corners}}')
        names = [str(p["photo"]) for p in photos]
        if len(set(names)) != len(names):
            raise ValueError("the same photo is listed twice: a second photo is what makes the call")
        imgs = [source.load(n) for n in names]
        result, shots, quads = texture.analyse([(img, p["tiles"]) for img, p in zip(imgs, photos)])
    except ValueError as exc:
        return {"error": str(exc)}
    facts = [("Filament", filament)] if filament else []
    path = report.save("texture", report.texture_page(names, imgs, result, shots, quads, facts))
    sheet = report.texture_sheet(names, result, shots)
    log.info("compare_flow_tile_photos: photos=%d flat=%d", len(photos), len(result["flat"]))
    numbers = [{"photo": n, "tiles": {k: {a: v if isinstance(v, str) else round(v, 3) for a, v in m.items() if a not in ("flat", "share", "median")}
                                      for k, m in s.items()}} for n, s in zip(names, shots)]
    return result | {"photos": numbers, "report_url": public_url.generated_url(path), "report_path": str(path),
                     "sheet_url": public_url.generated_url(sheet), "sheet_path": str(sheet)}


def rank_flow_tiles(photos: list[dict], touch_pick: str = "", filament: str = "", history: list[dict] | None = None) -> dict:
    """
    Rank flow or speed tiles from several printer camera photos with the lamp light taken out, and build the final report.

    WHEN to use: a speed plate from ``build_flow_speed_tiles`` is printed, or ``judge_flow_tiles`` could not
    separate a planned plate. One photo's raw score follows where a tile sits under the lamps. Load the
    ``flow-tile-judge`` skill first: it says how to take the photos. This tool moves nothing.

    Args:
        photos: 2 to 16 ``capture_photo`` pictures of one print, or of two plates with the same labels:
            ``[{"photo": <file name>, "tiles": <tile plan file name>, "bed_z": 50}, ...]``. ``bed_z`` is the bed
            height the picture was taken at. Leave it out for a bed that stands where the print left it.
        touch_pick: Label the user's fingertip found best. It outranks the photos.
        filament: Text for the report page.
        history: Earlier tests to list on the page: ``[{"test": ..., "result": ..., "decided_by": ...}, ...]``.

    Returns:
        ``scores`` per label: ``score`` (1 is the average tile, lower is smoother), ``low`` and ``high`` over all
        checks, and ``photos`` that read it. ``gap``: scores under this many times apart are a tie. ``halves``: the
        method's own error. ``smoothest`` and ``tied`` with it. For a speed plate ``clean_to``, the fastest speed
        before the first jump, and ``rough_from``, null when there is none. ``left_out`` with reasons, ``unit``,
        ``warnings``, ``pick``, ``provisional`` and ``report_url``: open that page for the user.
        ``{"error": ...}`` for a missing photo, a plan or bed height that does not fit, or too few readable tiles.
    """
    try:
        shots, plans, history = _ranked_shots(photos), {}, _history(history)
        for shot in shots:
            plan = plans.get(shot["tiles"]) or _ranked_plan(shot["tiles"])
            plans[shot["tiles"]] = plan
            _read_shot(shot, plan)
        first = plans[shots[0]["tiles"]]
        if any(plan.get("unit") != first.get("unit") or {t["label"] for t in plan["tiles"]} != {t["label"] for t in first["tiles"]}
               for plan in plans.values()):
            raise ValueError("those tile plans do not hold the same labels: rank one kind of plate at a time")
        solved = light.solve([shot["patches"] for shot in shots])
        scores, speed = solved["scores"], first.get("unit") == SPEED_UNIT
        smoothest = min(scores, key=lambda k: scores[k]["score"])
        tied = [k for k in scores if scores[k]["score"] < solved["gap"] * scores[smoothest]["score"]]
        clean_to, rough_from, steady = light.first_break(scores, solved["gap"]) if speed else (None, None, None)
        labels = [t["label"] for t in first["tiles"]]
        touch = None
        if str(touch_pick).strip():
            touch = next((k for k in labels if _same(k, touch_pick)), None)
            if touch is None:
                raise ValueError(f"touch_pick '{touch_pick}' is not one of the tiles: {', '.join(labels)}")
    except ValueError as exc:
        return {"error": str(exc)}
    warnings = []
    if len({(shot["tiles"], shot["bed_z"]) for shot in shots}) == 1:
        warnings.append("every photo is from one bed height, so the light is hard to tell from the tiles: add photos at other heights")
    if len(plans) == 1:
        warnings.append("each tile was printed in one place, so tile and place are partly mixed: a second plate in another order settles it")
    if speed and clean_to is None:
        warnings.append(f"no speed from {min(scores, key=float)} to {max(scores, key=float)} is the first rough one, so the limit may lie outside this range")
    if steady is False:
        warnings.append(f"a speed above {rough_from} reads as smooth as the slow ones, so {rough_from} may only sit in a bad place")
    if touch is not None and clean_to is not None and float(touch) > float(clean_to):
        warnings.append(f"the fingertip and the photos disagree: the photos have the first rough speed at {rough_from}")
    pick = touch if touch is not None else clean_to if speed else smoothest if len(tied) == 1 else None
    result = {"unit": SPEED_UNIT if speed else "percent",
              "scores": {k: {a: round(v, 3) for a, v in s.items()} for k, s in scores.items()}, "gap": round(solved["gap"], 2),
              "halves": round(solved["halves"], 2), "smoothest": smoothest, "tied": tied, "clean_to": clean_to, "rough_from": rough_from,
              "left_out": {k: f"read in {n} of {len(shots)} photos, needs {light.MIN_PHOTOS} that read another tile too"
                           for k, n in solved["left_out"].items()},
              "warnings": warnings, "pick": pick, "provisional": touch is None}
    lead = shots[0]
    raw = {k: std.measure(lead["img"], q, first["line_mm"] / first["xy_scale"]) for k, q in lead["quads"].items() if k in scores}
    facts = [(a, b) for a, b in (("Filament", filament), ("Nozzle", f"{first['nozzle_mm']:g} mm"),
                                 ("Flow ratio", f"{first['flow_ratio']:g}" if first.get("flow_ratio") else "")) if b]
    page = report.ranked_page(result, [(f"Bed at {s['bed_z']:g} mm", s["img"], s["quads"]) for s in shots], raw, history, facts)
    path = report.save("ranked", page)
    log.info("rank_flow_tiles: photos=%d tiles=%d gap=%.2f clean_to=%s", len(shots), len(scores), solved["gap"], clean_to)
    return result | {"report_url": public_url.generated_url(path), "report_path": str(path)}


def _ranked_shots(photos) -> list[dict]:
    if not isinstance(photos, list) or not 2 <= len(photos) <= MAX_RANKED:
        raise ValueError(f"give 2 to {MAX_RANKED} photos of the same tiles")
    if not all(isinstance(p, dict) and p.get("photo") and isinstance(p.get("tiles"), str) for p in photos):
        raise ValueError('each photo is {"photo": file name, "tiles": tile plan file name, "bed_z": bed height in mm}')
    if len({str(p["photo"]) for p in photos}) != len(photos):
        raise ValueError("the same photo is listed twice")
    return [{"photo": str(p["photo"]), "tiles": p["tiles"], "bed_z": p.get("bed_z")} for p in photos]


def _history(history) -> list[dict]:
    keys = ("test", "result", "decided_by")
    if not isinstance(history or [], list) or not all(isinstance(h, dict) and all(str(h.get(k, "")).strip() for k in keys) for h in history or []):
        raise ValueError('each history row is {"test": ..., "result": ..., "decided_by": ...}')
    return [{k: str(h[k]) for k in keys} for h in history or []]


def _ranked_plan(name: str) -> dict:
    """The tile plan with the parts that place each tile at any bed height, checked: the file may have been edited by hand."""
    plan = _plan(name)
    try:
        tiles = [{"label": t["label"], "face": [(float(x), float(y)) for x, y in t["face"]]} for t in plan["tiles"]]
        numbers = [plan["height"], plan["camera"]["bed_z"], plan["nozzle_mm"], *(float(t["label"]) for t in tiles)]
        whole = (all(math.isfinite(n) for n in numbers) and plan["height"] > 0 and len(tiles) > 1 and all(len(t["face"]) == 4 for t in tiles)
                 and all(isinstance(t["label"], str) for t in tiles) and isinstance(plan["printer_model"], str)
                 and plan["line_mm"] < MAX_LINE_MM and isinstance(plan.get("flow_ratio", 1), (int, float)))
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        log.debug("_ranked_plan: %s: %s", name, type(exc).__name__)
        whole = False
    if not whole:
        raise ValueError(f"'{name}' is not a whole tile plan: build the plate again, or use the plan file as it was written")
    return plan | {"tiles": tiles}


def _read_shot(shot: dict, plan: dict) -> None:
    """Add the picture, the bed height, each seen tile's outline and its patches, averaged over the repeat pictures."""
    view = plate_view.view(plan.get("printer_model"))
    if view is None:
        raise ValueError("this server has no lens fit for that plan's printer, so it cannot place the tiles at another bed height")
    taken = source.facts(shot["photo"])
    if taken.get("camera") != "printer":
        raise ValueError(f"'{shot['photo']}' is not a capture_photo picture: a tile plan fits only those")
    img = source.load(shot["photo"])
    if list(img.size) != list(view.picture):
        raise ValueError(f"'{shot['photo']}' is {img.width} x {img.height} and that printer's camera gives {view.picture[0]} x {view.picture[1]}")
    try:
        bed_z = float(plan["camera"]["bed_z"] if shot["bed_z"] is None else shot["bed_z"])
    except (TypeError, ValueError):
        raise ValueError("bed_z is the bed height in mm") from None
    if not 0 < bed_z <= MAX_BED_Z:
        raise ValueError(f"bed_z is the bed height in mm, above 0 and up to {MAX_BED_Z:g}")
    boxes = {t["label"]: (view.box(t["face"], plan["height"], bed_z), t["face"]) for t in plan["tiles"]}
    seen = {k: face for k, (box, face) in boxes.items() if all(0 <= u <= img.width and 0 <= v <= img.height for u, v in box)}
    quads = {k: boxes[k][0] for k in seen}
    repeats, pics = taken.get("repeats"), []
    for name in repeats if isinstance(repeats, list) else []:
        try:
            pics.append(source.load(name))
        except ValueError as exc:
            log.warning("rank_flow_tiles: repeat picture not usable: %s", type(exc).__name__)
    found = {}
    for k, face in seen.items():
        same = {}
        for pic in pics or [img]:
            for *where, rough in light.patches(pic, quads[k], face):
                same.setdefault(tuple(where), []).append(math.exp(rough))
        found[k] = [(*where, math.log(sum(v) / len(v))) for where, v in same.items()]
    shot.update(img=img, bed_z=bed_z, quads=quads, patches={t["label"]: found.get(t["label"], []) for t in plan["tiles"]})


def judge_flow_tower(breaks: list[dict], start: float = 0.0, end: float = 0.0, step: float = 0.0, nozzle_mm: float = 0.4,
                     gcode_file: str = "", photo: str = "", photo_rows: dict | None = None,
                     margin: float = tower.MARGIN, filament: str = "") -> dict:
    """
    Turn the layers where a max volumetric speed tower breaks into a speed limit, with a report page.

    WHEN to use: a max volumetric speed (max flow) test tower is printed and someone counted the layer
    where the wall first breaks. Load the ``flow-tile-judge`` skill first: it says how to read the break.
    This tool does the sums. It does not look for the break in the photo.

    Args:
        breaks: One entry per wall face: ``{"layer": 49, "face": "middle", "confidence": "high"}``. Layer 1
            is the base. Confidence is high, medium or low, and a low one never sets the limit when a
            better one exists. An empty list means the tower is clean.
        start: Start value typed in the slicer's dialog. With ``gcode_file``, start, end and step only
            check that the file is the right one.
        end: End value typed there.
        step: Step typed there.
        nozzle_mm: Nozzle diameter. Default 0.4.
        gcode_file: File name of the tower's sliced G-code, uploaded to ``/api/upload_file_to_host``. Better
            than the typed values: the real flow can run some percent above them.
        photo: File name of a tower photo to show on the page. Optional.
        photo_rows: Pixel rows in that photo, to draw and check the layer count: ``{"base_y": 1785,
            "rim_y": 1030, "marks_y": [1732, 1680]}``. ``marks_y`` holds rows of the model's own 2 mm marks.
        margin: Percent taken off the lowest break. Default 10.
        filament: Text shown on the report page.

    Returns:
        ``limit`` in whole mm3/s, null for a clean tower: its limit is above the range, so test higher.
        ``range_tested``, ``layers``, ``breaks`` with height and flow, ``provisional`` (every read was
        low confidence), ``mark_check`` (null without marks; ``ok`` false means fix the rows first),
        ``flow_source``, ``warnings``, ``report_url``. ``{"error": ...}`` for a bad layer, range, file or margin.
    """
    try:
        if not 0 <= margin < 100:
            raise ValueError("margin is a percent from 0 to under 100")
        if gcode_file:
            table = tower.gcode_flow(source.find(gcode_file).read_text(encoding="utf-8", errors="replace"))
            how = "measured from the sliced file's own moves"
        else:
            table = tower.nominal_flow(start, end, step, nozzle_mm)
            how = "from the typed start and step; the real flow can run some percent higher"
        result = tower.decide(table, breaks, margin) | {"warnings": []}
        if gcode_file and start and end and step:
            real, typed = tower.tested(table), tower.tested(tower.nominal_flow(start, end, step, nozzle_mm))
            if any(abs(a / b - 1) > FILE_OFF for a, b in zip(real, typed)):
                result["warnings"].append(f"The file runs {real[0]:.0f} to {real[1]:.0f} mm\u00b3/s, and the typed values give {typed[0]:.0f} to {typed[1]:.0f}. "
                                          "Check that this is the file that was printed.")
        rows = photo_rows or {}
        if ("base_y" in rows) != ("rim_y" in rows) or ("base_y" in rows and rows["base_y"] == rows["rim_y"]):
            raise ValueError("photo_rows needs base_y and rim_y, two different rows")
        check = tower.mark_check(rows, table)
        img = source.load(photo) if photo else None
        facts = [("Filament", filament)] if filament else []
        path = report.save("tower", report.tower_page(result, table, margin, how, img, rows, check, facts))
    except (ValueError, TypeError) as exc:
        return {"error": str(exc)}
    return result | {"mark_check": check, "flow_source": how, "report_url": public_url.generated_url(path), "report_path": str(path)}


def _outlines(tiles: dict | str) -> tuple:
    """The corners of each tile and the picture size they are for (None when not known), from a plan's name or boxes."""
    if isinstance(tiles, str):
        view = _plan(tiles)["camera"]
        out = view.get("out_of_view") or []
        return [std.corners(k, box, view["picture"]) for k, box in view["boxes"].items() if k not in out], view["picture"]
    if not isinstance(tiles, dict):
        raise ValueError("clear_glare is a tile plan's file name or {label: box}")
    return [std.corners(k, box, (math.inf, math.inf)) for k, box in tiles.items()], None


def _same(label, pick) -> bool:
    try:
        return float(label) == float(str(pick).strip())
    except ValueError as exc:
        log.debug("label or pick is not a number: %s", type(exc).__name__)
        return False


def _plan(name: str) -> dict:
    """The tile plan that a tile builder wrote under this name. ValueError when it is not one."""
    path = source.find(name)
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.debug("_plan: %s is not JSON: %s", name, type(exc).__name__)
        plan = None
    if not isinstance(plan, dict) or not all(isinstance(plan.get(k), (int, float)) and plan[k] > 0
                                             for k in ("nozzle_mm", "line_mm", "xy_scale")):
        raise ValueError(f"'{name}' is not a tile plan from build_flow_rate_tiles or build_flow_speed_tiles")
    if not isinstance(plan.get("camera"), dict) or not {"boxes", "picture"} <= set(plan["camera"]):
        raise ValueError("that tile plan has no camera view for its printer: give the boxes yourself")
    return plan
