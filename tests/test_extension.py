"""End-to-end tests: run pen_fill.py the way Inkscape does (CLI on an SVG
document) and check the emitted document. Requires the `inkex` package
(pip install inkex — no Inkscape installation needed)."""

import io
import math
import os
import re
import subprocess
import sys

import pytest

inkex = pytest.importorskip("inkex")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

FIXTURE = """<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg"
     xmlns:inkscape="http://www.inkscape.org/namespaces/inkscape"
     width="210mm" height="148mm" viewBox="0 0 210 148">
  <g inkscape:groupmode="layer" inkscape:label="L1" id="layer1">
    <path id="donut" style="fill:#ff0000;fill-rule:evenodd"
          d="M 60,40 A 25,25 0 1 1 10,40 A 25,25 0 1 1 60,40 Z
             M 47,40 A 12,12 0 1 0 23,40 A 12,12 0 1 0 47,40 Z"/>
    <g id="xform" transform="translate(80,10) scale(1.4) rotate(12)">
      <path id="blob" style="fill:#3050c8"
            d="M 20,30 C 40,5 70,12 68,35 C 66,58 40,64 28,52
               C 16,40 8,45 20,30 Z"/>
    </g>
    <rect id="box" x="20" y="85" width="48" height="38" rx="8"
          style="fill:#222222"/>
    <g id="extras">
      <rect id="hidden" x="100" y="85" width="30" height="30"
            style="display:none;fill:#000000"/>
      <image id="photo" x="140" y="85" width="30" height="30"
             href="data:image/png;base64,iVBORw0KGgo="/>
      <rect id="shown" x="100" y="120" width="30" height="20"
            style="fill:#000000"/>
    </g>
  </g>
</svg>
"""


def run_extension(tmp_path, args, ids=("donut",), source=FIXTURE):
    src = tmp_path / "in.svg"
    src.write_text(source)
    out = tmp_path / "out.svg"
    cmd = [sys.executable, os.path.join(ROOT, "pen_fill.py")]
    for i in ids:
        cmd.append("--id={}".format(i))
    cmd += list(args) + ["--output={}".format(out), str(src)]
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                          timeout=300)
    assert proc.returncode == 0, proc.stderr
    return out.read_text(), proc.stderr


def path_points(d):
    nums = re.findall(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", d)
    vals = [float(v) for v in nums]
    return list(zip(vals[::2], vals[1::2]))


MODES = ["hatch", "crosshatch", "sine", "concentric", "spiral",
         "archimedean", "hilbert"]


@pytest.mark.parametrize("mode", MODES)
def test_mode_produces_fill_in_bbox(tmp_path, mode):
    svg, _ = run_extension(
        tmp_path, ["--fill_mode={}".format(mode), "--pen_size=1.0"])
    assert "penfill {} donut".format(mode) in svg
    m = re.search(r'label="penfill[^"]*"[^>]*>\s*<path[^>]*d="([^"]+)"', svg)
    assert m, "no fill path emitted"
    pts = path_points(m.group(1))
    assert len(pts) > 4
    for x, y in pts:
        # donut bbox is (10,15)-(60,65); allow curve-fit slack
        assert 8.0 <= x <= 62.0 and 13.0 <= y <= 67.0


def concentric_path(tmp_path, d, pen, spacing, connect=True):
    source = ('<svg xmlns="http://www.w3.org/2000/svg" '
              'width="210mm" height="297mm" viewBox="0 0 210 297">'
              f'<path id="shape" d="{d}"/></svg>')
    svg, stderr = run_extension(
        tmp_path, ["--fill_mode=concentric", f"--pen_size={pen}",
                   f"--spacing_factor={spacing}", "--outline=true",
                   f"--connect={str(connect).lower()}"], ids=("shape",),
        source=source)
    root = inkex.load_svg(io.BytesIO(svg.encode())).getroot()
    groups = root.xpath('//*[@data-penfill-source="shape"]')
    assert len(groups) == 1, stderr
    return groups[0][0]


def concentric_subpaths(tmp_path, d, pen, spacing, connect=True):
    path = concentric_path(tmp_path, d, pen, spacing, connect)
    subpaths = path.path.to_superpath()
    assert path.get("d").count("Z") == len(subpaths)
    inkex.bezier.cspsubdiv(subpaths, 0.001)
    return [[tuple(node[1]) for node in subpath] for subpath in subpaths]


BENT_STRIP = ("m 4.6213354,1.2543043 -2.634766,2.634766 V 8.840242 "
              "h 0.951172 V 4.2816483 l 2.355469,-2.355469 z")


def test_concentric_ellipse_has_smooth_nodes(tmp_path):
    d = "M 15,70 A 5,64 0 1 1 5,70 A 5,64 0 1 1 15,70 Z"
    path = concentric_path(tmp_path, d, 0.3, 10 / 3)
    rings = 0
    for command in path.path:
        if command.letter == "M":
            start = command.args
            curves = []
        elif command.letter == "C":
            curves.append(command.args)
        else:
            assert command.letter == "Z"
            assert curves[-1][4:] == start
            for current, following in zip(curves, curves[1:] + curves[:1]):
                x, y = current[4:]
                ix, iy = x - current[2], y - current[3]
                ox, oy = following[0] - x, following[1] - y
                assert math.hypot(ix, iy) > 0 and math.hypot(ox, oy) > 0
                assert ix * ox + iy * oy > 0
                assert abs(ix * oy - iy * ox) < 1e-4 * math.hypot(ix, iy) * math.hypot(ox, oy)
            rings += 1
    assert rings >= 5


@pytest.mark.parametrize("pen,spacing", [(0.05, 2.0), (0.1, 1.0)])
def test_concentric_curves_stay_inside_bent_strip(tmp_path, pen, spacing):
    from penfill_core import Region, _dist_to_loop

    outline = [tuple(node[1]) for node in
               inkex.Path(BENT_STRIP).to_superpath()[0][:-1]]
    region = Region([outline])
    rings = concentric_subpaths(tmp_path, BENT_STRIP, pen, spacing)
    assert len(rings) == 5
    for ring in rings:
        for point in ring:
            assert region.contains(*point)
            assert _dist_to_loop(point, outline) >= pen * 0.5 - 0.01


def test_close_concentric_rings_stay_separate(tmp_path):
    rings = concentric_subpaths(tmp_path, BENT_STRIP, 0.05, 0.5)
    assert len(rings) > 10


def test_concentric_rings_continue_in_both_lobes_after_split(tmp_path):
    d = ("m 10.720396,6.1871119 c -5.5207679,1.4481251 -7.5297055,3.8780491 "
         "0.935951,3.6796726 2.775928,-0.065049 -0.129694,6.8532025 "
         "-0.472948,5.8763505 -1.122318,-3.19396 -6.9615894,-4.37116 "
         "-6.9615894,-7.0688303 0,-2.6976702 2.9296233,-2.1704996 "
         "3.2217156,-3.9667557 1.1223283,-6.9018898 7.4263588,0.3911316 "
         "3.2768708,1.4795629 z")
    rings = concentric_subpaths(tmp_path, d, 0.05, 2.0, connect=False)
    assert any(min(y for _, y in ring) < 3 and max(y for _, y in ring) > 14
               for ring in rings)
    assert sum(max(y for _, y in ring) < 6.5 for ring in rings) >= 10
    assert sum(min(y for _, y in ring) > 10 for ring in rings) >= 10


def test_concentric_gap_checkbox_adds_open_svg_subpaths(tmp_path):
    source = FIXTURE.replace(
        '<g id="extras">',
        '<path id="arms" d="M 30,8 H 34.7 V 20.5 H 44.85 V 40 H 34.7 '
        'V 52.5 H 30 V 40 H 19.85 V 20.5 H 30 Z"/><g id="extras">')
    args = ["--fill_mode=concentric", "--pen_size=1.0"]
    before, _ = run_extension(tmp_path, args, ids=("arms",), source=source)
    after, _ = run_extension(tmp_path, args + ["--fill_ring_gaps=true"],
                             ids=("arms",), source=source)
    pattern = r'label="penfill concentric arms"[^>]*>\s*<path[^>]*d="([^"]+)"'
    rings = re.search(pattern, before)[1].split("M ")[1:]
    subpaths = re.search(pattern, after)[1].split("M ")[1:]
    assert all(path.strip().endswith("Z") for path in rings)
    closed = [path for path in subpaths if path.strip().endswith("Z")]
    lines = [path for path in subpaths if not path.strip().endswith("Z")]
    assert len(closed) == len(rings)
    assert len(lines) == 2
    assert all("L" in path and "C" not in path for path in lines)


def test_concentric_gap_strokes_clear_the_emitted_rings(tmp_path):
    from inkex import Path
    from inkex.bezier import cspsubdiv

    from penfill_core import _dist_to_segment_squared

    source = FIXTURE.replace(
        '<g id="extras">',
        '<path id="arms" d="M 91.879139,20.581232 V 49.53192 H 65.469232 '
        'V 94.681097 H 91.879139 V 123.63128 H 99.934314 V 94.681097 '
        'H 123.3706 V 49.53192 H 99.934314 V 20.581232 Z"/>'
        '<path id="bridge" d="M 133.94428,20.607011 V 48.132463 H 156.2933 '
        'V 94.643319 H 133.94428 V 122.16877 H 185.82897 V 94.643319 '
        'H 163.48046 V 48.132463 H 185.82897 V 20.607011 Z"/>'
        '<g id="extras">')
    svg, _ = run_extension(
        tmp_path, ["--fill_mode=concentric", "--pen_size=2.3", "--spacing_factor=1.3",
                   "--outline=true", "--fill_ring_gaps=true"],
        ids=("arms", "bridge"), source=source)

    for shape, expected_count in (("arms", 3), ("bridge", 1)):
        path_data = re.search(rf'label="penfill concentric {shape}"[^>]*>'
                              r'\s*<path[^>]*d="([^"]+)"', svg)[1]
        edges, gaps = [], []
        for path in Path(path_data).break_apart():
            points = path.to_superpath()
            cspsubdiv(points, 0.001)
            points = [tuple(node[1]) for node in points[0]]
            if path[-1].letter.upper() == "Z":
                edges.extend(zip(points, points[1:]))
            else:
                gaps.append(points)
        assert len(gaps) == expected_count
        horizontal = [gap for gap in gaps if abs(gap[-1][0] - gap[0][0]) > 10]
        assert len(horizontal) == (1 if shape == "arms" else 0)
        for gap in gaps:
            span_x = abs(gap[-1][0] - gap[0][0])
            span_y = abs(gap[-1][1] - gap[0][1])
            if shape == "bridge":
                assert span_y > 44
                assert max(abs(x - 159.887) for x, _ in gap) < 0.1
            elif span_x > span_y:
                assert len(gap) == 2
                assert span_x > 14 and span_y < 0.01
                assert abs(gap[0][1] - 72.1) < 0.2
            else:
                assert span_y > 22
            for a, b in zip(gap, gap[1:]):
                count = math.ceil(math.dist(a, b) / 0.1)
                for i in range(count + 1):
                    t = i / count
                    p = (a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1]))
                    assert min(_dist_to_segment_squared(p, u, v) for u, v in edges) >= 2.24 ** 2


def test_keep_original_false_removes_source(tmp_path):
    svg, _ = run_extension(
        tmp_path, ["--fill_mode=hatch", "--keep_original=false"])
    assert 'id="donut"' not in svg


def test_fill_is_tagged_with_its_source(tmp_path):
    svg, _ = run_extension(tmp_path, ["--fill_mode=hatch"])
    assert re.search(r'label="penfill hatch donut"[^>]*'
                     r'data-penfill-source="donut"', svg)


def fill_labels(svg):
    return re.findall(r'label="(penfill [^"]*)"', svg)


def test_reapply_replaces_earlier_fill(tmp_path):
    first, _ = run_extension(tmp_path, ["--fill_mode=hatch"])
    second, _ = run_extension(tmp_path, ["--fill_mode=spiral"],
                              source=first)
    assert fill_labels(second) == ["penfill spiral donut"]


def test_reapply_can_stack_fills(tmp_path):
    first, _ = run_extension(tmp_path, ["--fill_mode=hatch"])
    second, _ = run_extension(
        tmp_path, ["--fill_mode=spiral", "--replace=false"], source=first)
    assert sorted(fill_labels(second)) == ["penfill hatch donut",
                                           "penfill spiral donut"]


def test_v20_fill_is_replaced_too(tmp_path):
    first, _ = run_extension(tmp_path, ["--fill_mode=hatch"])
    legacy = first.replace('data-penfill-source="donut"', "")
    second, _ = run_extension(tmp_path, ["--fill_mode=spiral"],
                              source=legacy)
    assert fill_labels(second) == ["penfill spiral donut"]


def test_select_all_never_fills_fills(tmp_path):
    first, _ = run_extension(tmp_path, ["--fill_mode=hatch"])
    second, stderr = run_extension(tmp_path, ["--fill_mode=hatch"],
                                   ids=("layer1",), source=first)
    assert "<?>" not in stderr and "too small" not in stderr
    assert sorted(fill_labels(second)) == [
        "penfill hatch blob", "penfill hatch box", "penfill hatch donut",
        "penfill hatch shown"]


def test_hidden_objects_and_images_are_skipped(tmp_path):
    svg, _ = run_extension(tmp_path, ["--fill_mode=hatch"],
                           ids=("extras",))
    assert fill_labels(svg) == ["penfill hatch shown"]


def test_object_selected_twice_is_filled_once(tmp_path):
    svg, _ = run_extension(tmp_path, ["--fill_mode=hatch"],
                           ids=("extras", "shown"))
    assert fill_labels(svg) == ["penfill hatch shown"]


def test_outline_option_adds_a_loop(tmp_path):
    def loops(extra):
        svg, _ = run_extension(
            tmp_path, ["--fill_mode=hatch", "--pen_size=1.0"] + extra)
        m = re.search(r'label="penfill[^"]*"[^>]*>\s*<path[^>]*d="([^"]+)"',
                      svg)
        return m.group(1).count("Z")
    # the donut's outline is two closed loops: outer edge + hole edge
    assert loops(["--outline=true"]) == loops([]) + 2


@pytest.mark.parametrize("offset", [-4, 4])
def test_shape_offset_uses_mm_after_transform(tmp_path, offset):
    source = """<svg xmlns="http://www.w3.org/2000/svg"
        width="200mm" height="300mm" viewBox="0 0 100 100">
        <g transform="translate(20 20) scale(2)">
          <rect id="rect" width="10" height="8"/>
        </g>
    </svg>"""
    svg, _ = run_extension(
        tmp_path, ["--fill_mode=hatch", "--outline=true", "--keep_inside=false",
                   "--shape_offset={}".format(offset)], ids=("rect",),
        source=source)
    assert 'id="rect" width="10" height="8"' in svg
    m = re.search(r'label="penfill hatch rect"[^>]*>\s*<path[^>]*d="([^"]+)"',
                  svg)
    assert m and "Z" in m.group(1)
    xs, ys = zip(*path_points(m.group(1)))
    inset = -offset / 2  # 2 mm per user unit from the root viewBox
    assert (min(xs), max(xs), min(ys), max(ys)) == pytest.approx(
        (20 + inset, 40 - inset, 20 + inset, 36 - inset), abs=0.15)


def test_collapsed_shape_offset_keeps_source_and_previous_fill(tmp_path):
    first, _ = run_extension(tmp_path, ["--fill_mode=hatch"], ids=("box",))
    svg, stderr = run_extension(
        tmp_path, ["--fill_mode=concentric", "--shape_offset=-20",
                   "--keep_original=false"], ids=("box",), source=first)
    assert "<box>: shape offset leaves no fillable area" in stderr
    assert 'id="box"' in svg
    assert fill_labels(svg) == ["penfill hatch box"]


def test_inx_matches_arguments():
    import argparse
    import xml.etree.ElementTree as ET
    sys.path.insert(0, ROOT)
    import pen_fill
    ns = "{http://www.inkscape.org/namespace/inkscape/extension}"
    tree = ET.parse(os.path.join(ROOT, "pen_fill.inx"))
    params = {p.get("name") for p in tree.iter(ns + "param")}
    parser = argparse.ArgumentParser()
    pen_fill.PenFill.add_arguments(None, parser)
    args = {a.dest for a in parser._actions if a.dest != "help"}
    assert params == args


def test_color_from_shape(tmp_path):
    svg, _ = run_extension(
        tmp_path, ["--fill_mode=hatch", "--color_mode=shape"])
    m = re.search(r'label="penfill[^"]*"[^>]*>\s*<path[^>]*'
                  r'style="([^"]+)"', svg)
    assert m and "stroke:#ff0000" in m.group(1)


def test_transform_cancels_parent(tmp_path):
    svg, _ = run_extension(
        tmp_path, ["--fill_mode=hatch", "--pen_size=1.0"], ids=("blob",))
    m = re.search(r'label="penfill hatch blob"[^>]*transform='
                  r'"matrix\(([^)]+)\)"', svg)
    assert m, "wrapper should carry the inverse parent transform"
    a, b, c, d, e, f = [float(v) for v in re.split(r"[\s,]+",
                                                   m.group(1).strip())]
    # parent matrix(1.36941, 0.291076, -0.291076, 1.36941, 80, 10)
    pa, pb, pc, pd = 1.36941, 0.291076, -0.291076, 1.36941
    # linear part of parent @ wrapper must be identity
    assert pa * a + pc * b == pytest.approx(1.0, abs=1e-3)
    assert pb * a + pd * b == pytest.approx(0.0, abs=1e-3)
    assert pa * c + pc * d == pytest.approx(0.0, abs=1e-3)
    assert pb * c + pd * d == pytest.approx(1.0, abs=1e-3)


def test_rect_primitive_without_object_to_path(tmp_path):
    svg, _ = run_extension(
        tmp_path, ["--fill_mode=concentric", "--pen_size=1.0"], ids=("box",))
    assert "penfill concentric box" in svg


def test_stats_output(tmp_path):
    _, stderr = run_extension(
        tmp_path, ["--fill_mode=spiral", "--show_stats=true"])
    assert "mm of ink" in stderr and "pen lifts" in stderr


def test_density_from_fill_darker_is_denser(tmp_path):
    light_fixture = FIXTURE.replace("fill:#ff0000", "fill:#cccccc")
    src = tmp_path / "light.svg"
    src.write_text(light_fixture)

    def total_len(fixture_text):
        f = tmp_path / "in2.svg"
        f.write_text(fixture_text)
        out = tmp_path / "out2.svg"
        cmd = [sys.executable, os.path.join(ROOT, "pen_fill.py"),
               "--id=donut", "--fill_mode=hatch",
               "--density_from_fill=true", "--pen_size=1.0",
               "--output={}".format(out), str(f)]
        proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                              timeout=300)
        assert proc.returncode == 0, proc.stderr
        svg = out.read_text()
        m = re.search(r'label="penfill[^"]*"[^>]*>\s*<path[^>]*d="([^"]+)"',
                      svg)
        pts = path_points(m.group(1))
        return sum(1 for _ in pts)

    dark = total_len(FIXTURE)                       # red, lum 0.30
    light = total_len(light_fixture)                # light grey, lum 0.80
    assert dark > light * 1.5
