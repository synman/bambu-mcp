"""The camera view of the plate (tools/charts.py _draw_calibration and _row_calibration), the model it is given,
and the files it replaced.

Run directly (no pytest needed):  .venv/bin/python3 test_plate_chart.py
"""

import dataclasses
import importlib.util
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
from matplotlib.colors import to_hex  # noqa: E402
from matplotlib.lines import Line2D  # noqa: E402
from matplotlib.patches import Rectangle  # noqa: E402

from camera import bed_area, plate_view  # noqa: E402
from data_collector import data_collector  # noqa: E402
from session_manager import session_manager  # noqa: E402
from tools import charts  # noqa: E402

ROOT = Path(__file__).resolve().parent
H2D = "Bambu Lab H2D"
LEGEND = ["Plate, bed 99 mm down", "Plate, bed 325 mm down", "Where a detector box counts", "Edge of the picture",
          "Plate corner in view", "Plate corner hidden"]
DOT_HALF_PT = 3.0   # a dot's marker is 5 points across with a 1 point edge: its centre to its outside is 3 points
BLOCK = ["Front-left (944, 1525) px, outside the picture", "Front-right (1453, 685) px, in view",
         "Back-right (821, 510) px, in view", "Back-left (92, 707) px, hidden behind a part of the printer",
         "Lens fit of 2026-12-24. Median error 0.5 to 1.9 px."]


def _flat(svg: str) -> str:
    return re.sub(r"\s+", " ", svg)


def _drawn(model):
    fig = charts._draw_calibration(model)
    fig.canvas.draw()
    return fig, fig.axes[0]


def _colour(handle) -> str:
    return to_hex(handle.get_color() if isinstance(handle, Line2D) else handle.get_edgecolor())


def _block(ax) -> list[str]:
    """The text block under the legend, in drawing order."""
    return [t.get_text() for t in ax.texts if t.get_transform() is ax.transAxes]


def _dot_at(ax, u: float, v: float):
    for line in ax.get_lines():
        xy = np.asarray(line.get_xydata(), float)
        if len(xy) == 1 and np.allclose(xy[0], (u, v), atol=1e-6):
            return line
    raise AssertionError(f"no dot at {(u, v)}")


def test_the_six_legend_entries_are_the_named_lines_in_order_with_their_colour_and_style():
    fig, ax = _drawn(H2D)
    try:
        legend = ax.get_legend()
        handles = getattr(legend, "legend_handles", None) or legend.legendHandles
        pairs = list(zip([t.get_text() for t in legend.get_texts()], handles))
        assert [text for text, _ in pairs] == LEGEND, [text for text, _ in pairs]
        colours = [charts._BLUE, charts._AMBER, charts._MUTED, charts._MUTED, charts._GREEN, charts._GREEN]
        for (text, handle), colour in zip(pairs, colours):
            assert _colour(handle) == to_hex(colour), (text, _colour(handle))
        assert handles[0].get_linestyle() == "-" and handles[1].get_linestyle() == "-", "plate lines are solid"
        assert handles[2].get_linestyle() == "--", "the detector line is dashed"
        assert handles[3].get_linestyle() in ("-", "solid"), "the picture edge is solid"
        assert handles[4].get_marker() == "o" and to_hex(handles[4].get_markerfacecolor()) == to_hex(charts._GREEN), \
            "the in-view entry is a filled dot"
        assert handles[5].get_marker() == "o" and handles[5].get_markerfacecolor() == "none", \
            "the hidden entry is a hollow dot"
    finally:
        plt.close(fig)


def test_each_plate_line_is_the_plate_at_its_bed_height_and_the_dashed_line_is_the_detector_area():
    view = plate_view.view(H2D)
    width, depth, travel = bed_area.PLATES[H2D]
    fig, ax = _drawn(H2D)
    try:
        def only(colour, style):
            found = [ln for ln in ax.get_lines() if len(ln.get_xydata()) > 2
                     and to_hex(ln.get_color()) == to_hex(colour) and ln.get_linestyle() == style]
            assert len(found) == 1, (colour, style, len(found))
            return np.asarray(found[0].get_xydata(), float)

        near = [view.project(x, y, 0.0, view.gap0) for x, y in charts._plate_outline(width, depth)]
        far = [view.project(x, y, 0.0, travel) for x, y in charts._plate_outline(width, depth)]
        area = [tuple(p) for p in bed_area.area(H2D)]
        assert np.allclose(only(charts._BLUE, "-"), near), "the 99 mm line is not the plate at gap0"
        assert np.allclose(only(charts._AMBER, "-"), far), "the 325 mm line is not the plate at the travel height"
        assert np.allclose(only(charts._MUTED, "--"), area + area[:1]), "the dashed line is not the detector area"
    finally:
        plt.close(fig)


def test_the_picture_is_framed_drawn_to_scale_with_y_running_down():
    view = plate_view.view(H2D)
    fig, ax = _drawn(H2D)
    try:
        frames = [p for p in ax.patches if isinstance(p, Rectangle)]
        assert len(frames) == 1, len(frames)
        assert frames[0].get_width() == view.picture[0] and frames[0].get_height() == view.picture[1]
        assert frames[0].get_zorder() > max(s.get_zorder() for s in ax.spines.values()), "the plot's border hides it"
        assert not frames[0].get_clip_on(), "half the edge is cut off"
        assert ax.get_xlim() == (0, view.picture[0]), ax.get_xlim()
        assert ax.get_ylim() == (view.picture[1], 0), ax.get_ylim()
        assert ax.get_aspect() == 1.0, ax.get_aspect()
    finally:
        plt.close(fig)


def test_the_h2d_corner_lines_and_the_text_block_say_what_the_fit_says_word_for_word():
    fig, ax = _drawn(H2D)
    try:
        assert _block(ax) == BLOCK, _block(ax)
        view = plate_view.view(H2D)
        front_right = _dot_at(ax, *view.project(bed_area.PLATES[H2D][0], 0.0, 0.0, view.gap0))
        assert front_right.get_markerfacecolor() != "none", "a corner in view must be filled"
    finally:
        plt.close(fig)


def test_a_corner_behind_a_part_of_the_printer_reads_hidden_and_its_dot_is_hollow():
    view = plate_view.view(H2D)
    width, _, _ = bed_area.PLATES[H2D]
    u, v = view.project(width, 0.0, 0.0, view.gap0)
    square = ((u - 60, v - 60), (u + 60, v - 60), (u + 60, v + 60), (u - 60, v + 60))
    hidden = dataclasses.replace(view, hides=view.hides + (square,))
    with mock.patch.dict(plate_view.VIEWS, {H2D: hidden}):
        fig, ax = _drawn(H2D)
    try:
        expected = f"Front-right ({round(u)}, {round(v)}) px, hidden behind a part of the printer"
        assert _block(ax)[1] == expected, _block(ax)
        dot = _dot_at(ax, u, v)
        assert dot.get_markerfacecolor() == "none", "a hidden corner's dot must be hollow"
        assert to_hex(dot.get_markeredgecolor()) == to_hex(charts._GREEN), "a hidden corner's edge must be green"
    finally:
        plt.close(fig)


def test_the_text_block_and_the_legend_share_no_area_and_all_lie_inside_the_figure():
    fig, ax = _drawn(H2D)
    try:
        renderer = fig.canvas.get_renderer()
        legend = ax.get_legend().get_window_extent(renderer)
        block = [t for t in ax.texts if t.get_transform() is ax.transAxes]
        assert [t.get_text() for t in block] == BLOCK, [t.get_text() for t in block]
        for t in block + [None]:
            box = legend if t is None else t.get_window_extent(renderer)
            assert 0 <= box.x0 and box.x1 <= fig.bbox.x1 and 0 <= box.y0 and box.y1 <= fig.bbox.y1, box
            if t is not None:
                area = max(0.0, min(legend.x1, box.x1) - max(legend.x0, box.x0)) * \
                    max(0.0, min(legend.y1, box.y1) - max(legend.y0, box.y0))
                assert area == 0, f"{t.get_text()!r} shares area with the legend"
    finally:
        plt.close(fig)


def _corner_dots(ax) -> list:
    """The drawn corner dots: the green single-point lines."""
    return [ln for ln in ax.get_lines()
            if len(ln.get_xydata()) == 1 and to_hex(ln.get_color()) == to_hex(charts._GREEN)]


def _name_geometry(fig, ax):
    """Each corner's name with its background box, and its dot and the plate's middle in display pixels."""
    view = plate_view.view(H2D)
    width, depth, _ = bed_area.PLATES[H2D]
    renderer = fig.canvas.get_renderer()
    names = {t.get_text(): t.get_bbox_patch().get_window_extent(renderer)
             for t in ax.texts if t.get_transform() is not ax.transAxes}
    dots = {name: ax.transData.transform(view.project(fx * width, fy * depth, 0.0, view.gap0))
            for name, fx, fy in charts._PLATE_CORNERS}
    mid = ax.transData.transform(view.project(width / 2, depth / 2, 0.0, view.gap0))
    return names, dots, mid


def test_three_dots_are_drawn_and_none_is_at_the_front_left_corner_which_lies_outside_the_picture():
    view = plate_view.view(H2D)
    fig, ax = _drawn(H2D)
    try:
        pts = [np.asarray(ln.get_xydata()[0], float) for ln in _corner_dots(ax)]
        assert len(pts) == 3, len(pts)
        width, height = view.picture
        assert all(0 <= u <= width and 0 <= v <= height for u, v in pts), pts
        front_left = view.project(0.0, 0.0, 0.0, view.gap0)
        assert not any(np.allclose(p, front_left, atol=1e-6) for p in pts), "a dot at the corner outside the picture"
    finally:
        plt.close(fig)


def test_no_name_covers_any_corner_dot():
    fig, ax = _drawn(H2D)
    try:
        names, dots, _ = _name_geometry(fig, ax)
        assert set(names) == {"Front-right", "Back-right", "Back-left"}, set(names)
        r = DOT_HALF_PT * fig.dpi / 72
        for name, box in names.items():
            for corner, (cx, cy) in dots.items():
                if corner not in names:
                    continue
                overlap = box.x0 < cx + r and box.x1 > cx - r and box.y0 < cy + r and box.y1 > cy - r
                assert not overlap, f"the name {name!r} covers the dot of {corner!r}"
    finally:
        plt.close(fig)


def test_each_name_is_beside_its_dot_7_points_out_less_the_pad_and_on_the_side_of_the_middle():
    fig, ax = _drawn(H2D)
    try:
        names, dots, mid = _name_geometry(fig, ax)
        px = fig.dpi / 72
        for name, box in names.items():
            dot = dots[name]
            left = box.x1 <= dot[0]
            near = dot[0] - box.x1 if left else box.x0 - dot[0]
            assert abs(near / px - (7 - 1.5)) < 0.3, (name, near / px)
            centre_x = (box.x0 + box.x1) / 2
            assert (centre_x - dot[0]) * (mid[0] - dot[0]) > 0, f"{name!r} is not on the side of the middle"
    finally:
        plt.close(fig)


def test_each_name_stays_inside_the_plot():
    fig, ax = _drawn(H2D)
    try:
        names, _, _ = _name_geometry(fig, ax)
        for name, box in names.items():
            assert ax.bbox.x0 <= box.x0 and box.x1 <= ax.bbox.x1 and ax.bbox.y0 <= box.y0 and box.y1 <= ax.bbox.y1, name
    finally:
        plt.close(fig)


def test_each_name_is_on_the_panel_colour_above_every_line_and_inside_the_plot():
    fig, ax = _drawn(H2D)
    try:
        renderer = fig.canvas.get_renderer()
        names = [t for t in ax.texts if t.get_transform() is not ax.transAxes]
        assert names, "no names drawn"
        top_line = max(line.get_zorder() for line in ax.get_lines() + ax.patches)
        for t in names:
            patch = t.get_bbox_patch()
            assert patch is not None and to_hex(patch.get_facecolor()) == to_hex(charts._PANEL), t.get_text()
            assert patch.get_edgecolor()[3] == 0, "the background has an edge"
            assert t.get_zorder() > top_line, (t.get_text(), t.get_zorder(), top_line)
            box = t.get_window_extent(renderer)
            assert ax.bbox.x0 <= box.x0 and box.x1 <= ax.bbox.x1 and ax.bbox.y0 <= box.y0 and box.y1 <= ax.bbox.y1, \
                t.get_text()
    finally:
        plt.close(fig)


def test_a_model_with_no_fit_and_no_model_say_so_and_draw_no_plate():
    for model in ("Bambu Lab A1", "Bambu Lab ", None):
        svg = _flat(charts._row_calibration(model))
        assert "No camera fit for this printer" in svg, model
        assert "Lens fit of" not in svg and "Plate, bed" not in svg, model


def test_the_plate_outline_runs_along_each_edge_with_corners_at_width_and_depth():
    pts = charts._plate_outline(350.0, 320.0)
    assert len(pts) == 4 * 40 + 1 and pts[0] == pts[-1], len(pts)
    assert (350.0, 320.0) in pts and (0.0, 320.0) in pts and (350.0, 0.0) in pts
    assert any(0 < x < 350.0 and y == 0.0 for x, y in pts), "the bottom edge does not run along x"
    assert any(x == 350.0 and 0 < y < 320.0 for x, y in pts), "the right edge does not run along y"
    assert any(x == 0.0 and 0 < y < 320.0 for x, y in pts), "the left edge does not run along y"
    assert any(y == 320.0 and 0 < x < 350.0 for x, y in pts), "the back edge does not run along x"


def test_the_dashboard_panel_draws_the_model_it_was_given():
    assert "Plate, bed 99 mm down" in _flat(charts._draw_rows("x", {}, False, [], [], None, {}, H2D)[4])
    assert "No camera fit for this printer" in _flat(charts._draw_rows("x", {}, False, [], [], None, {}, None)[4])


def _printer(model_value: str):
    return SimpleNamespace(config=SimpleNamespace(printer_model=SimpleNamespace(value=model_value)))


def _models_given_to_the_panels(call) -> list:
    """The model each dashboard build passes to _draw_rows, for two printers and one unknown name."""
    printers = {"h2d": _printer("H2D"), "a1": _printer("A1")}
    seen = []

    def fake_draw_rows(*args):
        seen.append(args[-1])
        return ["<svg></svg>"] * 6

    with mock.patch.object(session_manager, "get_printer", side_effect=lambda n: printers.get(n)), \
            mock.patch.object(data_collector, "get_all_data", return_value={"collections": {}}), \
            mock.patch.object(charts, "_draw_rows", side_effect=fake_draw_rows):
        for name in ("h2d", "a1", "unknown"):
            call(name)
    return seen


def test_the_dashboard_page_gives_each_printers_own_model_to_the_plate():
    seen = _models_given_to_the_panels(charts.render_charts_html)
    assert seen == ["Bambu Lab H2D", "Bambu Lab A1", "Bambu Lab "], seen


def test_the_dashboard_panels_give_each_printers_own_model_to_the_plate():
    seen = _models_given_to_the_panels(charts.render_charts_panels)
    assert seen == ["Bambu Lab H2D", "Bambu Lab A1", "Bambu Lab "], seen


def test_the_replaced_files_are_gone_and_corner_calibration_keeps_its_constants():
    for gone in ("camera/coord_transform.py", "calibration/nozzle_compare.py", "docs/h2d_bold_viz.py",
                 "docs/h2d_3d_planes.py", "docs/h2d_converge.py"):
        assert not (ROOT / gone).exists(), gone
    path = ROOT / "calibration" / "corner_calibration.py"
    src = path.read_text()
    for name in ("T_IDLE", "IDLE_NOZZLE_HEAT_TIMEOUT_S", "HOME_TIMEOUT_SECONDS"):
        assert re.search(rf"^{name}\s*=", src, re.M), name
    assert "coord_transform" not in src and "update_coord_transform" not in src
    assert not re.search(r"^import re$|^from datetime import", src, re.M), "unused imports are back"
    for path in sorted((ROOT / "calibration").glob("*.py")):
        assert "H2D.json" not in path.read_text(), f"{path.name} still names the old fit file"


def test_the_calibration_script_expects_the_nozzle_where_the_lens_fit_puts_it():
    spec = importlib.util.spec_from_file_location("corner_calibration", ROOT / "calibration" / "corner_calibration.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    view = plate_view.view(H2D)
    points = [("a", 5, 260), ("b", 345, 175)]
    for width, height in (view.picture, (1280, 720)):
        want = {}
        for name, x, y in points:
            u, v = view.project(x, y, 0.0, script.Z_CAPTURE)
            want[name] = (int(u * width / view.picture[0]), int(v * height / view.picture[1]))
        assert script.expected_nozzle_pixels(points, width, height) == want, (width, height)


if __name__ == "__main__":
    import traceback

    failed = 0
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        try:
            fn()
            print(f"ok   {name}")
        except Exception:
            failed += 1
            print(f"FAIL {name}")
            traceback.print_exc()
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
