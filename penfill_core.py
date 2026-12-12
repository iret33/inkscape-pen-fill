#!/usr/bin/env python3
"""
penfill_core — pure-geometry engine for the Pen Plotter Fill extension.

This module has NO Inkscape / inkex dependency, so it can be unit-tested
and reused standalone (e.g. by the demo generator). All coordinates are
plain (x, y) tuples in user units; the inkex glue in pen_fill.py handles
SVG parsing, transforms and unit conversion.

Contents
--------
* Region        — a filled area described by flattened rings + a fill rule
                  (even-odd or nonzero). Subpaths stay together, so holes
                  (donuts, letter "O") are respected.
* Hatch family  — parallel lines at any angle, cross-hatch, sine waves,
                  with optional serpentine connection of neighbouring rows
                  into long continuous strokes (fewer pen lifts).
* DistanceField — sampled signed distance to the region boundary
                  (scanline mask + exact near-boundary band + 5x5
                  chamfer transform; numpy-accelerated when available).
                  Its iso-contours give true lateral insets (keep ink
                  inside, outline pass).
* Marching squares contour extraction → robust concentric fills that
  survive holes, splits at narrow waists, and merges — where a naive
  polygon inset gives up.
* Continuous spiral linking of concentric rings, true Archimedean spiral
  fill centred on the pole of inaccessibility, Hilbert-curve fill.
* Plot optimizer — greedy nearest-neighbour ordering with endpoint
  reversal and chain merging; reports pen-lift / travel statistics.
* Schneider cubic-Bezier fitting (Graphics Gems 1990) so smooth fills
  are emitted as real `C` curves, not chunky polylines.

Compatible with Python 3.8+ (the oldest interpreter shipped by any
supported Inkscape 1.x). numpy is optional but used when present —
Inkscape always bundles it.
"""

import math

try:
    import numpy as _np
except ImportError:          # pragma: no cover - numpy ships with Inkscape
    _np = None

__version__ = "2.1.0"

EPS = 1e-9
INF = float("inf")

# Chamfer 5x5 weights (Borgefors-style optimized real weights, unit grid).
# Max radial error ~1.4% — invisible after contour smoothing, and isotropic
# enough that deep concentric rings stay round instead of going octagonal.
_CH_A = 0.9866   # orthogonal step
_CH_B = 1.4141   # diagonal step
_CH_C = 2.2062   # knight's-move step


# ----------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------

def _dist(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


def polyline_length(pts):
    total = 0.0
    for i in range(len(pts) - 1):
        total += _dist(pts[i], pts[i + 1])
    return total


def signed_area(poly):
    n = len(poly)
    if n < 3:
        return 0.0
    # Use local coordinates so small loops far from the origin keep their area.
    ox, oy = poly[0]
    s = 0.0
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        s += (x1 - ox) * (y2 - oy) - (x2 - ox) * (y1 - oy)
    return s * 0.5


def rotate_points(pts, angle_rad):
    c, s = math.cos(angle_rad), math.sin(angle_rad)
    return [(x * c - y * s, x * s + y * c) for x, y in pts]


def _dist_to_segment_squared(p, a, b):
    px, py = p
    ax, ay = a
    bx, by = b
    dx, dy = bx - ax, by - ay
    seg2 = dx * dx + dy * dy
    t = 0.0 if seg2 < EPS else ((px - ax) * dx + (py - ay) * dy) / seg2
    t = max(0.0, min(1.0, t))
    return (px - ax - t * dx) ** 2 + (py - ay - t * dy) ** 2


def _dist_to_loop(p, loop):
    """Distance from point p to a closed polyline."""
    return math.sqrt(min((_dist_to_segment_squared(p, loop[i - 1], point)
                          for i, point in enumerate(loop)), default=INF))


def simplify_polyline(pts, tol, closed=False):
    """Iterative Douglas-Peucker (stack based, no recursion limit)."""
    if tol <= 0 or len(pts) < 3:
        return list(pts)
    if closed:
        # anchor at two far-apart points to keep the loop shape
        far = max(range(len(pts)), key=lambda i: _dist(pts[0], pts[i]))
        if far == 0:
            return list(pts)
        a = simplify_polyline(pts[: far + 1], tol, False)
        b = simplify_polyline(pts[far:] + [pts[0]], tol, False)
        return a[:-1] + b[:-1]

    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        i0, i1 = stack.pop()
        if i1 <= i0 + 1:
            continue
        ax, ay = pts[i0]
        bx, by = pts[i1]
        dx, dy = bx - ax, by - ay
        seg2 = dx * dx + dy * dy
        worst, worst_d2 = -1, tol * tol
        for i in range(i0 + 1, i1):
            px, py = pts[i][0] - ax, pts[i][1] - ay
            if seg2 < EPS:
                d2 = px * px + py * py
            else:
                t = (px * dx + py * dy) / seg2
                t = 0.0 if t < 0 else (1.0 if t > 1 else t)
                ex, ey = px - t * dx, py - t * dy
                d2 = ex * ex + ey * ey
            if d2 > worst_d2:
                worst_d2 = d2
                worst = i
        if worst >= 0:
            keep[worst] = True
            stack.append((i0, worst))
            stack.append((worst, i1))
    return [p for p, k in zip(pts, keep) if k]


# ----------------------------------------------------------------------
# Region — polygons + fill rule
# ----------------------------------------------------------------------

class Region:
    """A filled area: a list of flattened closed rings plus a fill rule.

    Rings keep their original orientation; insideness is decided by the
    fill rule (SVG semantics), so holes work exactly like they render.
    """

    def __init__(self, rings, fill_rule="evenodd"):
        self.rings = [list(r) for r in rings if len(r) >= 3]
        self.fill_rule = "nonzero" if fill_rule == "nonzero" else "evenodd"
        xs = [p[0] for r in self.rings for p in r]
        ys = [p[1] for r in self.rings for p in r]
        if xs:
            self.xmin, self.xmax = min(xs), max(xs)
            self.ymin, self.ymax = min(ys), max(ys)
        else:
            self.xmin = self.xmax = self.ymin = self.ymax = 0.0
        self._rows = None            # edge index, built on first scanline

    def is_empty(self):
        return not self.rings

    def rotated(self, angle_rad):
        return Region([rotate_points(r, angle_rad) for r in self.rings],
                      self.fill_rule)

    # -- scanline machinery ------------------------------------------------

    def _edge_rows(self):
        """Bucket the non-horizontal edges by y, so a scanline only tests
        the few edges that can reach it instead of every edge."""
        if self._rows is None:
            edges = []
            for ring in self.rings:
                n = len(ring)
                for i in range(n):
                    x1, y1 = ring[i]
                    x2, y2 = ring[(i + 1) % n]
                    if y1 != y2:
                        edges.append((x1, y1, x2, y2))
            nb = max(1, min(len(edges), 4096))
            self._row_h = max(self.ymax - self.ymin, EPS) / nb
            self._rows = [[] for _ in range(nb)]
            for e in edges:
                for b in range(self._row(min(e[1], e[3])),
                               self._row(max(e[1], e[3])) + 1):
                    self._rows[b].append(e)
        return self._rows

    def _row(self, y):
        b = int((y - self.ymin) / self._row_h)
        return 0 if b < 0 else min(b, len(self._rows) - 1)

    def crossings(self, y):
        """All edge crossings of the horizontal line at `y`, as a list of
        (x, direction) with direction +1 for upward edges, -1 for downward.
        Uses the half-open rule [ymin, ymax) so vertices count once."""
        if not self.rings or y < self.ymin or y >= self.ymax:
            return []
        out = []
        for x1, y1, x2, y2 in self._edge_rows()[self._row(y)]:
            if y1 <= y < y2:
                out.append((x1 + (y - y1) / (y2 - y1) * (x2 - x1), 1))
            elif y2 <= y < y1:
                out.append((x1 + (y - y1) / (y2 - y1) * (x2 - x1), -1))
        out.sort(key=lambda c: c[0])
        return out

    def intervals(self, y):
        """Inside intervals [(x0, x1), ...] along the horizontal at `y`."""
        cr = self.crossings(y)
        out = []
        if self.fill_rule == "evenodd":
            for k in range(0, len(cr) - 1, 2):
                out.append((cr[k][0], cr[k + 1][0]))
        else:
            w = 0
            start = 0.0
            for x, d in cr:
                prev = w
                w += d
                if prev == 0 and w != 0:
                    start = x
                elif prev != 0 and w == 0:
                    out.append((start, x))
        return [(a, b) for a, b in out if b - a > EPS]

    def contains(self, x, y):
        cr = self.crossings(y)
        if self.fill_rule == "evenodd":
            cnt = sum(1 for cx, _ in cr if cx > x)
            return cnt % 2 == 1
        w = sum(d for cx, d in cr if cx > x)
        return w != 0

    def segment_inside(self, a, b, samples=5):
        """True if the open segment a-b stays inside (sampled test)."""
        for k in range(1, samples + 1):
            t = k / (samples + 1)
            if not self.contains(a[0] + (b[0] - a[0]) * t,
                                 a[1] + (b[1] - a[1]) * t):
                return False
        return True

    def on_boundary(self, a, b):
        """True when a-b has filled area on just one side. Internal shared
        edges and coincident edges that cancel are omitted."""
        dx, dy = b[0] - a[0], b[1] - a[1]
        length = math.hypot(dx, dy)
        if length < EPS:
            return False
        off = max(length * 1e-4, 1e-7)
        mx, my = (a[0] + b[0]) * 0.5, (a[1] + b[1]) * 0.5
        if abs(dy) < abs(dx) * 0.05:
            # near-horizontal: probe a hair above and below the midpoint
            return self.contains(mx, my - off) != self.contains(mx, my + off)
        # otherwise the scanline through the midpoint crosses the piece
        # right there: one pass gives the winding just left and right
        count_l = count_r = wind_l = wind_r = 0
        for cx, d in self.crossings(my):
            if cx > mx - off:
                count_l += 1
                wind_l += d
                if cx > mx + off:
                    count_r += 1
                    wind_r += d
        if self.fill_rule == "evenodd":
            return count_l % 2 != count_r % 2
        return bool(wind_l) != bool(wind_r)


# ----------------------------------------------------------------------
# Generic polyline clipping against an inside-predicate
# ----------------------------------------------------------------------

def clip_polyline(pts, inside_fn, refine_iters=20):
    """Split a dense polyline into the runs that satisfy `inside_fn`.
    Boundary crossings are refined by bisection between samples."""

    def crossing(p_in, p_out):
        a, b = p_in, p_out
        for _ in range(refine_iters):
            m = ((a[0] + b[0]) * 0.5, (a[1] + b[1]) * 0.5)
            if inside_fn(m[0], m[1]):
                a = m
            else:
                b = m
        return ((a[0] + b[0]) * 0.5, (a[1] + b[1]) * 0.5)

    runs = []
    cur = []
    prev = None
    prev_in = False
    for p in pts:
        p_in = inside_fn(p[0], p[1])
        if p_in:
            if not prev_in and prev is not None:
                cur.append(crossing(p, prev))
            cur.append(p)
        else:
            if prev_in and prev is not None:
                cur.append(crossing(prev, p))
                if len(cur) >= 2:
                    runs.append(cur)
                cur = []
        prev, prev_in = p, p_in
    if len(cur) >= 2:
        runs.append(cur)
    return runs


# ----------------------------------------------------------------------
# Hatch family
# ----------------------------------------------------------------------

def _scanline_ys(ymin, ymax, spacing):
    """Scanline positions with a tiny irrational phase nudge so lines never
    align exactly with horizontal geometry (keeps parity counts stable)."""
    nudge = spacing * 0.017632
    y = ymin + spacing * 0.5 + nudge
    out = []
    while y < ymax:
        out.append(y)
        y += spacing
    return out


def _serpentine_connect(rows, bridge_ok, max_bridge):
    """Connect per-row polylines into serpentine chains.

    `rows` is a list (in scan order) of lists of open polylines whose
    endpoints sit on that row. Consecutive rows are joined when a straight
    bridge between endpoints is short enough and `bridge_ok(a, b)` accepts
    it (i.e. it stays inside the shape). Returns a flat list of polylines.
    """
    free = [[True] * len(row) for row in rows]
    chains = []
    for i0, row0 in enumerate(rows):
        for j0, seg0 in enumerate(row0):
            if not free[i0][j0]:
                continue
            free[i0][j0] = False
            chain = list(seg0)
            for i in range(i0 + 1, len(rows)):
                step = _next_segment(rows[i], free[i], chain[-1],
                                     bridge_ok, max_bridge)
                if step is None:
                    break
                j, seg = step
                free[i][j] = False
                chain.extend(seg)
            chains.append(chain)
    return chains


def _next_segment(row, free, end, bridge_ok, max_bridge):
    """Nearest free segment of `row` that a good bridge from `end` reaches,
    oriented to start at the bridge: (index, points), or None."""
    options = []
    for j, seg in enumerate(row):
        if free[j]:
            options.append((_dist(end, seg[0]), j, seg))
            options.append((_dist(end, seg[-1]), j, seg[::-1]))
    options.sort(key=lambda o: o[0])
    for gap, j, seg in options:
        if gap > max_bridge:
            break
        if bridge_ok(end, seg[0]):
            return j, seg
    return None


def hatch_fill(region, spacing, angle_deg, connect=False, bridge_ok=None,
               connect_factor=3.0, min_len=1e-4):
    """Parallel straight-line fill.

    spacing   — distance between lines (user units)
    angle_deg — line direction, 0 = horizontal
    connect   — serpentine-join neighbouring lines into long chains
    bridge_ok — optional test for joining bridges (default: stays inside
                `region`)
    Returns list of open polylines in world coordinates. To keep ink off
    the outline, pass an inset region (see generate_fill).
    """
    if region.is_empty() or spacing <= 0:
        return []
    theta = math.radians(angle_deg)
    rot = region.rotated(-theta)

    rows = []
    for y in _scanline_ys(rot.ymin, rot.ymax, spacing):
        rows.append([[(x0, y), (x1, y)] for x0, x1 in rot.intervals(y)
                     if x1 - x0 >= max(min_len, EPS)])

    return _finish_rows(rows, theta, region, connect, bridge_ok,
                        spacing * connect_factor)


def _finish_rows(rows, theta, region, connect, bridge_ok, max_bridge):
    """Rotate scan rows back to world space; optionally serpentine-join."""
    rows = [[rotate_points(seg, theta) for seg in row] for row in rows]
    if connect:
        return _serpentine_connect(rows, bridge_ok or region.segment_inside,
                                   max_bridge)
    return [seg for row in rows for seg in row]


def cross_hatch_fill(region, spacing, angle_deg, cross_angle_deg=90.0,
                     connect=False, bridge_ok=None):
    """Two hatch passes: angle and angle+cross_angle."""
    return (hatch_fill(region, spacing, angle_deg, connect, bridge_ok)
            + hatch_fill(region, spacing, angle_deg + cross_angle_deg,
                         connect, bridge_ok))


def sine_fill(region, spacing, angle_deg, amplitude, wavelength,
              connect=False, bridge_ok=None, connect_factor=3.0):
    """Sine-wave hatch: each scan row is a sine stroke clipped to the shape.
    All rows share one phase, so neighbouring waves run parallel and never
    cross (crossing rows would double-ink the paper), whatever the height."""
    if region.is_empty() or spacing <= 0 or wavelength <= 0:
        return []
    theta = math.radians(angle_deg)
    rot = region.rotated(-theta)

    sample = max(wavelength / 24.0, 1e-3)
    x_start = rot.xmin - wavelength
    x_end = rot.xmax + wavelength
    n = max(2, int(math.ceil((x_end - x_start) / sample)))
    xs = [x_start + (x_end - x_start) * k / n for k in range(n + 1)]
    offsets = [amplitude * math.sin(2 * math.pi * x / wavelength) for x in xs]

    rows = []
    for y in _scanline_ys(rot.ymin - amplitude, rot.ymax + amplitude,
                          spacing):
        wave = [(x, y + dy) for x, dy in zip(xs, offsets)]
        rows.append(clip_polyline(wave, rot.contains))

    # wave crests swing endpoints up to ±amplitude, so allow for it
    return _finish_rows(rows, theta, region, connect, bridge_ok,
                        spacing * connect_factor + 2 * amplitude)


# ----------------------------------------------------------------------
# Distance field
# ----------------------------------------------------------------------

class DistanceField:
    """Sampled signed distance to the region boundary (inside positive).

    Built from a scanline inside-mask, an exact distance band along the
    boundary (point-to-edge distances), and a two-sweep 5x5 chamfer
    transform to propagate the band across the grid.
    """

    def __init__(self, region, cell, x0, y0, nx, ny, values, coarsened):
        self.region = region
        self.cell = cell
        self.x0 = x0
        self.y0 = y0
        self.nx = nx
        self.ny = ny
        self.values = values          # row-major list/ndarray, len nx*ny
        self.coarsened = coarsened

    # -- construction ------------------------------------------------------

    @classmethod
    def build(cls, region, cell, max_cells=None, *, padding=0.0):
        """Build the grid with optional exterior padding in user units."""
        if max_cells is None:
            max_cells = 4_000_000 if _np is not None else 700_000
        margin_cells = 3
        w = region.xmax - region.xmin
        h = region.ymax - region.ymin
        if w <= 0 or h <= 0:
            raise ValueError("empty region")
        w += 2 * padding
        h += 2 * padding

        coarsened = False
        need = ((w / cell) + 2 * margin_cells) * ((h / cell) + 2 * margin_cells)
        if need > max_cells:
            cell = cell * math.sqrt(need / max_cells) * 1.01
            coarsened = True

        x0 = region.xmin - padding - margin_cells * cell
        y0 = region.ymin - padding - margin_cells * cell
        nx = int(math.ceil(w / cell)) + 2 * margin_cells + 1
        ny = int(math.ceil(h / cell)) + 2 * margin_cells + 1

        mask = cls._build_mask(region, x0, y0, nx, ny, cell)
        seed = cls._build_band(region, x0, y0, nx, ny, cell)
        dist = cls._chamfer(seed, nx, ny, cell)

        if _np is not None:
            values = _np.where(mask, dist, -dist)
        else:
            values = [d if m else -d for m, d in zip(mask, dist)]
        return cls(region, cell, x0, y0, nx, ny, values, coarsened)

    @staticmethod
    def _build_mask(region, x0, y0, nx, ny, cell):
        if _np is not None:
            mask = _np.zeros(nx * ny, dtype=bool)
        else:
            mask = [False] * (nx * ny)
        for j in range(ny):
            y = y0 + j * cell
            base = j * nx
            for xa, xb in region.intervals(y):
                ia = int(math.ceil((xa - x0) / cell))
                ib = int(math.floor((xb - x0) / cell))
                if ia < 0:
                    ia = 0
                if ib > nx - 1:
                    ib = nx - 1
                if ib >= ia:
                    if _np is not None:
                        mask[base + ia: base + ib + 1] = True
                    else:
                        for i in range(ia, ib + 1):
                            mask[base + i] = True
        return mask

    @staticmethod
    def _boundary_pieces(region, cell):
        """The visible outline as short pieces (at most one cell long)."""
        for ring in region.rings:
            n = len(ring)
            for k in range(n):
                a = ring[k]
                b = ring[(k + 1) % n]
                count = max(1, int(math.ceil(_dist(a, b) / cell)))
                prev = a
                for s in range(1, count + 1):
                    t = s / count
                    cur = (a[0] + (b[0] - a[0]) * t,
                           a[1] + (b[1] - a[1]) * t)
                    if region.on_boundary(prev, cur):
                        yield prev, cur
                    prev = cur

    @staticmethod
    def _build_band(region, x0, y0, nx, ny, cell):
        """Exact point-to-edge distances for cells within ~2 cells of the
        boundary; INF elsewhere."""
        if _np is not None:
            seed = _np.full(nx * ny, INF)
        else:
            seed = [INF] * (nx * ny)
        reach = 2
        for (ax, ay), (bx, by) in DistanceField._boundary_pieces(region, cell):
            i_lo = int((min(ax, bx) - x0) / cell) - reach
            i_hi = int((max(ax, bx) - x0) / cell) + reach
            j_lo = int((min(ay, by) - y0) / cell) - reach
            j_hi = int((max(ay, by) - y0) / cell) + reach
            if i_lo < 0:
                i_lo = 0
            if j_lo < 0:
                j_lo = 0
            if i_hi > nx - 1:
                i_hi = nx - 1
            if j_hi > ny - 1:
                j_hi = ny - 1
            ex, ey = bx - ax, by - ay
            ee = ex * ex + ey * ey
            for j in range(j_lo, j_hi + 1):
                py = y0 + j * cell
                base = j * nx
                for i in range(i_lo, i_hi + 1):
                    px = x0 + i * cell
                    if ee < EPS:
                        dx, dy = px - ax, py - ay
                    else:
                        t = ((px - ax) * ex + (py - ay) * ey) / ee
                        t = 0.0 if t < 0 else (1.0 if t > 1 else t)
                        dx = px - (ax + t * ex)
                        dy = py - (ay + t * ey)
                    d = math.hypot(dx, dy)
                    idx = base + i
                    if d < seed[idx]:
                        seed[idx] = d
        return seed

    # -- chamfer propagation ----------------------------------------------

    @staticmethod
    def _chamfer(seed, nx, ny, cell):
        a = _CH_A * cell
        b = _CH_B * cell
        c = _CH_C * cell
        if _np is not None:
            return DistanceField._chamfer_np(seed, nx, ny, a, b, c)
        return DistanceField._chamfer_py(seed, nx, ny, a, b, c)

    @staticmethod
    def _chamfer_np(seed, nx, ny, a, b, c):
        d = seed.reshape(ny, nx).copy()
        idx = _np.arange(nx, dtype=float)

        def scan_row(row):
            # in-row propagation both directions via the cummin trick:
            # min_k<=i (v_k + (i-k)*a)  ==  i*a + cummin(v_k - k*a)
            t = _np.minimum.accumulate(row - idx * a) + idx * a
            u = _np.minimum.accumulate((row - (nx - 1 - idx) * a)[::-1])[::-1] \
                + (nx - 1 - idx) * a
            return _np.minimum(t, u)

        def shift(row, k, fill):
            out = _np.full_like(row, fill)
            if k > 0:
                out[k:] = row[:-k]
            elif k < 0:
                out[:k] = row[-k:]
            else:
                out[:] = row
            return out

        for sweep in (1, -1):
            rows = range(ny) if sweep == 1 else range(ny - 1, -1, -1)
            for j in rows:
                row = d[j]
                j1 = j - sweep
                j2 = j - 2 * sweep
                if 0 <= j1 < ny:
                    p = d[j1]
                    row = _np.minimum(row, p + a)
                    row = _np.minimum(row, shift(p, 1, INF) + b)
                    row = _np.minimum(row, shift(p, -1, INF) + b)
                    row = _np.minimum(row, shift(p, 2, INF) + c)
                    row = _np.minimum(row, shift(p, -2, INF) + c)
                if 0 <= j2 < ny:
                    p2 = d[j2]
                    row = _np.minimum(row, shift(p2, 1, INF) + c)
                    row = _np.minimum(row, shift(p2, -1, INF) + c)
                d[j] = scan_row(row)
        return d.reshape(nx * ny)

    @staticmethod
    def _chamfer_py(seed, nx, ny, a, b, c):
        d = list(seed)

        def scan_row(base):
            run = INF
            for i in range(nx):
                v = d[base + i]
                run = v if v < run else run
                if run < v:
                    d[base + i] = run
                run += a
            run = INF
            for i in range(nx - 1, -1, -1):
                v = d[base + i]
                run = v if v < run else run
                if run < v:
                    d[base + i] = run
                run += a

        for sweep in (1, -1):
            rows = range(ny) if sweep == 1 else range(ny - 1, -1, -1)
            for j in rows:
                base = j * nx
                j1 = j - sweep
                j2 = j - 2 * sweep
                if 0 <= j1 < ny:
                    b1 = j1 * nx
                    for i in range(nx):
                        best = d[b1 + i] + a
                        if i > 0:
                            v = d[b1 + i - 1] + b
                            if v < best:
                                best = v
                            if i > 1:
                                v = d[b1 + i - 2] + c
                                if v < best:
                                    best = v
                        if i < nx - 1:
                            v = d[b1 + i + 1] + b
                            if v < best:
                                best = v
                            if i < nx - 2:
                                v = d[b1 + i + 2] + c
                                if v < best:
                                    best = v
                        if best < d[base + i]:
                            d[base + i] = best
                if 0 <= j2 < ny:
                    b2 = j2 * nx
                    for i in range(nx):
                        best = d[base + i]
                        if i > 0:
                            v = d[b2 + i - 1] + c
                            if v < best:
                                best = v
                        if i < nx - 1:
                            v = d[b2 + i + 1] + c
                            if v < best:
                                best = v
                        d[base + i] = best
                scan_row(base)
        return d

    # -- queries -----------------------------------------------------------

    def value(self, i, j):
        return self.values[j * self.nx + i]

    def sample(self, x, y):
        """Bilinear interpolation; far outside the grid returns -INF-ish."""
        fx = (x - self.x0) / self.cell
        fy = (y - self.y0) / self.cell
        i = int(math.floor(fx))
        j = int(math.floor(fy))
        if i < 0 or j < 0 or i >= self.nx - 1 or j >= self.ny - 1:
            return -1e30
        tx = fx - i
        ty = fy - j
        v00 = self.value(i, j)
        v10 = self.value(i + 1, j)
        v01 = self.value(i, j + 1)
        v11 = self.value(i + 1, j + 1)
        return (v00 * (1 - tx) * (1 - ty) + v10 * tx * (1 - ty)
                + v01 * (1 - tx) * ty + v11 * tx * ty)

    def max_point(self):
        """Deepest interior point (pole of inaccessibility) and its depth."""
        if _np is not None:
            k = int(_np.argmax(self.values))
            best = float(self.values[k])
        else:
            k = max(range(len(self.values)), key=lambda t: self.values[t])
            best = self.values[k]
        j, i = divmod(k, self.nx)
        return (self.x0 + i * self.cell, self.y0 + j * self.cell, best)

    def max_value(self):
        return self.max_point()[2]

    def inset(self, depth):
        """The region at signed `depth`, or None if no loops remain.

        Negative depths expand the region and require exterior padding.
        """
        cells = _cells_crossing(self, [depth])[0]
        loops = [simplify_polyline(loop, self.cell * 0.2, closed=True)
                 for loop in marching_squares(self, depth, cells)]
        loops = [loop for loop in loops if len(loop) >= 3]
        return Region(loops, "evenodd") if loops else None

    def segment_deeper(self, a, b, depth, samples=5):
        """True if sampled points of segment a-b all lie >= depth inside."""
        for k in range(1, samples + 1):
            t = k / (samples + 1)
            if self.sample(a[0] + (b[0] - a[0]) * t,
                           a[1] + (b[1] - a[1]) * t) < depth:
                return False
        return True


# ----------------------------------------------------------------------
# Marching squares
# ----------------------------------------------------------------------

def _cells_crossing(df, level_values):
    """For each level, the grid cells its contour passes through.
    One classification pass over the grid instead of one per level —
    this is what makes dense concentric fills fast."""
    nx, ny = df.nx, df.ny
    buckets = [[] for _ in level_values]
    if _np is not None:
        v = _np.asarray(df.values, dtype=float).reshape(ny, nx)
        c00 = v[:-1, :-1]
        c10 = v[:-1, 1:]
        c01 = v[1:, :-1]
        c11 = v[1:, 1:]
        cmin = _np.minimum(_np.minimum(c00, c10), _np.minimum(c01, c11))
        cmax = _np.maximum(_np.maximum(c00, c10), _np.maximum(c01, c11))
        lv = _np.asarray(level_values, dtype=float)
        lo = _np.searchsorted(lv, cmin, side="right")
        hi = _np.searchsorted(lv, cmax, side="right")
        js, is_ = _np.nonzero(hi > lo)
        los = lo[js, is_].tolist()
        his = hi[js, is_].tolist()
        for j, i, l0, l1 in zip(js.tolist(), is_.tolist(), los, his):
            for k in range(l0, l1):
                buckets[k].append((i, j))
    else:
        import bisect as _bisect
        vals = df.values
        for j in range(ny - 1):
            base = j * nx
            for i in range(nx - 1):
                v00 = vals[base + i]
                v10 = vals[base + i + 1]
                v01 = vals[base + nx + i]
                v11 = vals[base + nx + i + 1]
                cmin = min(v00, v10, v01, v11)
                cmax = max(v00, v10, v01, v11)
                l0 = _bisect.bisect_right(level_values, cmin)
                l1 = _bisect.bisect_right(level_values, cmax)
                for k in range(l0, l1):
                    buckets[k].append((i, j))
    return buckets


def marching_squares(df, level, cells=None):
    """Extract iso-contours `field == level` as closed loops.

    Returns a list of loops (each a list of points, implicitly closed).
    Segment endpoints are keyed by grid edge, so loops stitch exactly.
    `cells` optionally restricts processing to a pre-computed list of
    (i, j) cells the contour crosses (see _cells_crossing).
    """
    nx, ny = df.nx, df.ny
    vals = df.values
    cell = df.cell
    x0, y0 = df.x0, df.y0

    # edge key: (j * nx + i) * 2 + orient   orient 0: (i,j)-(i+1,j)
    #                                       orient 1: (i,j)-(i,j+1)
    pts = {}

    def edge_point(i, j, orient, va, vb):
        key = (j * nx + i) * 2 + orient
        p = pts.get(key)
        if p is None:
            t = (level - va) / (vb - va)
            if t < 0.0:
                t = 0.0
            elif t > 1.0:
                t = 1.0
            if orient == 0:
                p = (x0 + (i + t) * cell, y0 + j * cell)
            else:
                p = (x0 + i * cell, y0 + (j + t) * cell)
            pts[key] = p
        return key

    if cells is None:
        cells = ((i, j) for j in range(ny - 1) for i in range(nx - 1))

    segs = []
    for i, j in cells:
        base = j * nx
        v00 = vals[base + i]
        v10 = vals[base + i + 1]
        v01 = vals[base + nx + i]
        v11 = vals[base + nx + i + 1]
        case = ((1 if v00 >= level else 0)
                | (2 if v10 >= level else 0)
                | (4 if v11 >= level else 0)
                | (8 if v01 >= level else 0))
        if case == 0 or case == 15:
            continue

        top = lambda: edge_point(i, j, 0, v00, v10)          # noqa: E731
        bottom = lambda: edge_point(i, j + 1, 0, v01, v11)   # noqa: E731
        left = lambda: edge_point(i, j, 1, v00, v01)         # noqa: E731
        right = lambda: edge_point(i + 1, j, 1, v10, v11)    # noqa: E731

        if case == 1:
            segs.append((top(), left()))
        elif case == 2:
            segs.append((right(), top()))
        elif case == 3:
            segs.append((right(), left()))
        elif case == 4:
            segs.append((bottom(), right()))
        elif case == 5:
            # saddle — disambiguate with centre sample
            centre = (v00 + v10 + v01 + v11) * 0.25
            if centre >= level:
                segs.append((bottom(), left()))
                segs.append((top(), right()))
            else:
                segs.append((top(), left()))
                segs.append((bottom(), right()))
        elif case == 6:
            segs.append((bottom(), top()))
        elif case == 7:
            segs.append((bottom(), left()))
        elif case == 8:
            segs.append((left(), bottom()))
        elif case == 9:
            segs.append((top(), bottom()))
        elif case == 10:
            centre = (v00 + v10 + v01 + v11) * 0.25
            if centre >= level:
                segs.append((left(), top()))
                segs.append((right(), bottom()))
            else:
                segs.append((left(), bottom()))
                segs.append((right(), top()))
        elif case == 11:
            segs.append((right(), bottom()))
        elif case == 12:
            segs.append((left(), right()))
        elif case == 13:
            segs.append((top(), right()))
        elif case == 14:
            segs.append((left(), top()))

    # stitch segments into loops (undirected walk; every contour key has
    # exactly two incident segments, so cycles are unambiguous)
    adj = {}
    for a, b in segs:
        adj.setdefault(a, []).append(b)
        adj.setdefault(b, []).append(a)

    loops = []
    visited = set()
    for start, nbrs in adj.items():
        if start in visited or len(nbrs) != 2:
            continue
        loop_keys = [start]
        visited.add(start)
        prev, cur = start, nbrs[0]
        ok = True
        while cur != start:
            loop_keys.append(cur)
            visited.add(cur)
            nb = adj.get(cur)
            if not nb or len(nb) != 2:
                ok = False
                break
            step = nb[0] if nb[1] == prev else (nb[1] if nb[0] == prev else None)
            if step is None:
                ok = False
                break
            prev, cur = cur, step
        if ok and len(loop_keys) >= 3:
            loops.append([pts[k] for k in loop_keys])
    return loops


# ----------------------------------------------------------------------
# Concentric / spiral fills on top of the distance field
# ----------------------------------------------------------------------

def _ring_perimeter(loop):
    return polyline_length(loop) + _dist(loop[-1], loop[0])


def _smooth_ring(loop, perimeter, radius):
    """Round a closed contour with a short, periodic arc-length filter."""
    count = max(8, math.ceil(2.0 * perimeter / radius))
    step = perimeter / count
    samples = []
    start = 0.0
    for a, b in zip(loop, loop[1:] + loop[:1]):
        length = _dist(a, b)
        end = start + length
        while len(samples) < count and len(samples) * step < end:
            t = (len(samples) * step - start) / length
            samples.append((a[0] + (b[0] - a[0]) * t,
                            a[1] + (b[1] - a[1]) * t))
        start = end

    # Two passes of the same three-point average give binomial weights.
    # Sampling at equal distances keeps the filter uniform across grid cells.
    for _ in range(2):
        samples = [((a[0] + 2.0 * b[0] + c[0]) * 0.25,
                    (a[1] + 2.0 * b[1] + c[1]) * 0.25)
                   for a, b, c in zip(samples[-1:] + samples[:-1], samples,
                                      samples[1:] + samples[:1])]
    return samples


def concentric_rings(df, spacing, start, min_perimeter=0.0, simplify_tol=None,
                     *, smooth_radius=0.0):
    """All iso-rings at levels start, start+spacing, ... grouped per level.
    Returns list of levels, each a list of loops.

    A positive smooth_radius rounds inner contours before simplification.
    Near a ridge, a contour can fragment into sub-cell loops while other
    parts of the shape still have room for many rings. Cull the small loops
    individually and keep extracting the deeper contours."""
    dmax = df.max_value()
    if simplify_tol is None:
        # keep enough vertices that the later Bezier fit is well-sampled
        simplify_tol = df.cell * 0.2
    min_area = df.cell ** 2

    def extract(level, cells):
        loops = []
        for loop in marching_squares(df, level, cells):
            perimeter = _ring_perimeter(loop)
            if perimeter < min_perimeter or abs(signed_area(loop)) < min_area:
                continue
            tol = simplify_tol
            # Preserve the outside pass, which sets the clearance to the
            # outline. Keep the filter at pen scale even on a coarsened grid.
            if level > start and smooth_radius >= df.cell * 0.5:
                loop = _smooth_ring(loop, perimeter, smooth_radius)
                # Retain the samples around narrow turns for tangent fitting.
                tol = min(tol, smooth_radius * 0.0125)
            loop = simplify_polyline(loop, tol, closed=True)
            if len(loop) >= 3:
                loops.append(loop)
        return loops

    level_values = []
    level = start
    while level < dmax:
        level_values.append(level)
        level += spacing
    if not level_values:
        return []
    buckets = _cells_crossing(df, level_values)

    levels = []
    last_level = None
    for level, cells in zip(level_values, buckets):
        loops = extract(level, cells)
        if loops:
            levels.append(loops)
            last_level = level

    # one gap-filling pass halfway between the last ring and the ridge
    if last_level is not None and dmax - last_level > spacing * 0.75:
        mid = (last_level + dmax) / 2.0
        cells = _cells_crossing(df, [mid])[0]
        loops = extract(mid, cells)
        if loops:
            levels.append(loops)

    return levels


def _ring_gap_field(df, rings, radius, edge_gap):
    """Positive in usable space left by the rings, in grid-cell units."""
    radius /= df.cell
    reach = radius + 1
    if _np is None:
        values = [max(-1, min(1, (value - edge_gap) / df.cell))
                  for value in df.values]
    else:
        values = _np.clip((df.values - edge_gap) / df.cell, -1, 1)
        grid = values.reshape(df.ny, df.nx)
    for ring in rings:
        for a, b in zip(ring, ring[1:]):
            ax = (a[0] - df.x0) / df.cell
            ay = (a[1] - df.y0) / df.cell
            dx = (b[0] - a[0]) / df.cell
            dy = (b[1] - a[1]) / df.cell
            length2 = dx * dx + dy * dy
            if length2 <= EPS:
                continue
            # Bound work on a long diagonal by checking short sections.
            span = max(abs(dx), abs(dy))
            vectorized = _np is not None and span >= 8
            chunk = max(reach, 32) if vectorized else reach
            count = max(1, math.ceil(span / chunk))
            for k in range(count):
                x0, x1 = sorted((ax + dx * k / count, ax + dx * (k + 1) / count))
                y0, y1 = sorted((ay + dy * k / count, ay + dy * (k + 1) / count))
                i0 = max(0, math.ceil(x0 - reach))
                i1 = min(df.nx, math.floor(x1 + reach) + 1)
                j0 = max(0, math.ceil(y0 - reach))
                j1 = min(df.ny, math.floor(y1 + reach) + 1)
                if vectorized:
                    x = _np.arange(i0, i1)[None, :] - ax
                    y = _np.arange(j0, j1)[:, None] - ay
                    t = _np.clip((x * dx + y * dy) / length2, 0, 1)
                    distance = _np.hypot(x - dx * t, y - dy * t)
                    band = grid[j0:j1, i0:i1]
                    _np.minimum(band, _np.maximum(-1, distance - radius), out=band)
                    continue
                for j in range(j0, j1):
                    for i in range(i0, i1):
                        idx = j * df.nx + i
                        threshold = values[idx] + radius
                        if values[idx] > -1 and threshold > 0:
                            x, y = i - ax, j - ay
                            t = max(0.0, min(1.0, (x * dx + y * dy) / length2))
                            distance2 = (x - dx * t) ** 2 + (y - dy * t) ** 2
                            if distance2 < threshold * threshold:
                                values[idx] = max(-1, math.sqrt(distance2) - radius)
    return DistanceField(df.region, df.cell, df.x0, df.y0, df.nx, df.ny,
                         values, df.coarsened)


def _thin_gaps(pixels, nx):
    """Thin the residual mask in place using the two Zhang–Suen passes."""
    offsets = (-nx, 1 - nx, 1, 1 + nx, nx, nx - 1, -1, -nx - 1)
    border = {p for p in pixels if any(p + d not in pixels for d in offsets[::2])}
    while True:
        changed = False
        for pass_no in (0, 1):
            removed = []
            for p in border:
                neighbours = [p + d in pixels for d in offsets]
                if not 2 <= sum(neighbours) <= 6:
                    continue
                north, east, south, west = neighbours[::2]
                if pass_no == 0:
                    blocked = east and south and (north or west)
                else:
                    blocked = north and west and (east or south)
                if blocked:
                    continue
                transitions = sum(on and not neighbours[i - 1]
                                  for i, on in enumerate(neighbours))
                if transitions == 1:
                    removed.append(p)
            pixels.difference_update(removed)
            border.difference_update(removed)
            border.update(p + d for p in removed for d in offsets
                          if p + d in pixels)
            changed |= bool(removed)
        if not changed:
            return


def _center_gap_path(path, gap):
    """Center a grid path between the two sides of its local channel."""
    def distance_to_side(point, direction):
        prev_depth = gap.sample(*point)
        if prev_depth <= 0:
            return None
        for step in range(1, 5):
            depth = gap.sample(*_vadd(point, _vmul(direction, step)))
            if depth <= 0:
                return step - 1 + prev_depth / (prev_depth - depth)
            prev_depth = depth
        return None

    centered = []
    for i, point in enumerate(path):
        dx, dy = _vsub(path[min(i + 3, len(path) - 1)], path[max(i - 3, 0)])
        normal = _vmul(_vunit((-dy, dx)), gap.cell * 0.5)
        left = distance_to_side(point, _vneg(normal))
        right = distance_to_side(point, normal)
        if left is not None and right is not None:
            shift = (right - left) * 0.5
            point = _vadd(point, _vmul(normal, shift))
        centered.append(point)
    return centered


def _gap_inside_outline(df, line, edge_gap):
    return (all(df.sample(*p) >= edge_gap for p in line)
            and all(df.segment_deeper(a, b, edge_gap,
                                      math.ceil(2 * _dist(a, b) / df.cell))
                    for a, b in zip(line, line[1:])))


def _ring_gap_lines(df, rings, pen_width, spacing, edge_gap):
    """Trace single strokes down the uncovered channels between rings."""
    # Reserve the chosen spacing even when the strokes are thinner, so
    # intentional space between neighbouring rings stays open.
    radius = max(pen_width, spacing) * 0.5 + df.cell * 0.1
    gap = _ring_gap_field(df, rings, radius, edge_gap)
    if _np is None:
        pixels = {p for p, value in enumerate(gap.values) if value > 0}
    else:
        pixels = set(_np.flatnonzero(gap.values > 0).tolist())
    _thin_gaps(pixels, df.nx)

    points = {}
    for p in sorted(pixels):
        j, i = divmod(p, df.nx)
        points[p] = (df.x0 + i * df.cell, df.y0 + j * df.cell)
    graph = {}
    for p, point in points.items():
        for dy, dx in ((0, 1), (1, 0), (1, 1), (1, -1)):
            q = p + dy * df.nx + dx
            if q not in points:
                continue
            # A diagonal shortcut across a corner would invent a junction.
            if dx and dy and (p + dx in points or p + dy * df.nx in points
                              or not df.segment_deeper(point, points[q], edge_gap)):
                continue
            graph.setdefault(p, []).append(q)
            graph.setdefault(q, []).append(p)

    # Follow each branch between its endpoints or junctions. Components
    # made entirely of degree-two vertices are cycles.
    min_length = max(2 * pen_width, spacing)
    visited = set()
    for start, neighbours in graph.items():
        if len(neighbours) == 2:
            continue
        for end in neighbours:
            if (start, end) in visited:
                continue
            path = [points[start]]
            prev = start
            while True:
                visited.update(((prev, end), (end, prev)))
                path.append(points[end])
                if len(graph[end]) != 2:
                    break
                a, b = graph[end]
                prev, end = end, b if a == prev else a
            if end == start or polyline_length(path) < min_length:
                continue
            # Keep the centered path accurate enough for the later clearance
            # check, particularly where both sides of a channel are close.
            line = simplify_polyline(_center_gap_path(path, gap), df.cell * 0.1)
            if _gap_inside_outline(df, line, edge_gap):
                yield line
            else:
                yield simplify_polyline(path, EPS)


def _space_gap_lines(lines, rings, pen_width, spacing, fit_tol):
    """Trim gap strokes against the plotted rings and earlier gap strokes."""
    lines = sorted(lines, key=polyline_length, reverse=True)
    if not lines:
        return

    # A single pass may have a small overlap at solid spacing. In sparse
    # fills keep the centerline clearance close to one full pen width.
    clearance = min(spacing * 0.78, pen_width * 0.975)
    step = clearance / 64
    flatness = clearance / 512 if fit_tol is not None else 0.0
    # Distance can drop by at most half a sample step between tested
    # points. Leave room for that, curve flattening and SVG rounding.
    radius = clearance + step * 0.5 + flatness + 0.00015
    radius2 = radius * radius
    bucket = radius * 4
    index = {}

    def add_segments(line):
        for a, b in zip(line, line[1:]):
            dx, dy = _vsub(b, a)
            count = max(1, math.ceil(max(abs(dx), abs(dy)) / bucket))
            for k in range(count):
                x0, x1 = sorted((a[0] + dx * k / count, a[0] + dx * (k + 1) / count))
                y0, y1 = sorted((a[1] + dy * k / count, a[1] + dy * (k + 1) / count))
                for i in range(math.floor((x0 - radius) / bucket),
                               math.floor((x1 + radius) / bucket) + 1):
                    for j in range(math.floor((y0 - radius) / bucket),
                                   math.floor((y1 + radius) / bucket) + 1):
                        index.setdefault((i, j), set()).add((a, b))

    def has_clearance(x, y):
        key = math.floor(x / bucket), math.floor(y / bucket)
        return all(_dist_to_segment_squared((x, y), a, b) >= radius2
                   for a, b in index.get(key, ()))

    for ring in rings:
        if fit_tol is not None and ring[0] == ring[-1]:
            ring = [ring[0]] + [p for curve in fit_beziers(ring, fit_tol, closed=True)
                                for p in _flatten_cubic(curve, flatness)]
        add_segments(ring)

    for line in lines:
        samples = [line[0]]
        for a, b in zip(line, line[1:]):
            count = max(1, math.ceil(_dist(a, b) / step))
            delta = _vsub(b, a)
            samples.extend(_vadd(a, _vmul(delta, k / count)) for k in range(1, count))
            samples.append(b)
        for run in clip_polyline(samples, has_clearance, refine_iters=12):
            stroke = simplify_polyline(run, EPS)
            # A short remnant of a trimmed bend reads as a hook at the cap.
            if (len(stroke) > 2 and _dist(stroke[0], line[0]) > EPS
                    and _dist(stroke[0], stroke[1]) < pen_width * 0.25):
                stroke = stroke[1:]
            if (len(stroke) > 2 and _dist(stroke[-1], line[-1]) > EPS
                    and _dist(stroke[-1], stroke[-2]) < pen_width * 0.25):
                stroke = stroke[:-1]
            if polyline_length(stroke) >= max(2 * pen_width, spacing):
                add_segments(stroke)
                yield stroke


def _replace_flat_ring_tips(df, rings, pen_width, spacing, edge_gap, fit_tol):
    """Replace a narrow inner loop when a straight pass covers more area."""
    kept = list(rings)
    strokes = []
    for i in range(len(rings) - 1, 0, -1):
        ring = rings[i]
        edges = [_vsub(b, a) for a, b in zip(ring, ring[1:])]
        angle = 0.5 * math.atan2(sum(2 * dx * dy for dx, dy in edges),
                                 sum(dx * dx - dy * dy for dx, dy in edges))
        # Preserve an axis-aligned stroke when the contour is slightly
        # skewed by sampling the distance field.
        axis = round(angle / (math.pi * 0.5)) * (math.pi * 0.5)
        if abs(angle - axis) < math.radians(2):
            angle = axis
        rotated = rotate_points(ring, -angle)
        xs, ys = zip(*rotated)
        width, height = max(xs) - min(xs), max(ys) - min(ys)
        if height >= pen_width or width < 1.5 * height:
            continue
        x, y = (min(xs) + max(xs)) * 0.5, (min(ys) + max(ys)) * 0.5
        center, = rotate_points([(x, y)], angle)
        # A hole boundary has shallower distances on its inside. Only
        # consider the filled pocket on the inside of a narrow inset ring.
        if df.sample(*center) <= min(df.sample(*point) for point in ring):
            continue
        bounds = None
        for parent in reversed(rings[:i]):
            section = Region([rotate_points(parent[:-1], -angle)]).intervals(y)
            bounds = next(((lo, hi) for lo, hi in section if lo < x < hi), None)
            if bounds is not None:
                break
        # For a loop thinner than the pen, the ink covers its interior and
        # a border of half a pen width. Compare with the strip a line inks,
        # omitting the round-cap area common to both estimates.
        covered = abs(signed_area(ring)) + polyline_length(ring) * pen_width * 0.5
        if bounds is None or (bounds[1] - bounds[0]) * pen_width <= covered:
            continue
        line = rotate_points([(bounds[0], y), (bounds[1], y)], angle)
        neighbors = [other for j, other in enumerate(kept) if j != i and other is not None]
        for stroke in _space_gap_lines([line], neighbors + strokes, pen_width, spacing, fit_tol):
            if (_dist_to_segment_squared(center, stroke[0], stroke[-1]) <= EPS ** 2
                    and polyline_length(stroke) * pen_width > covered
                    and _gap_inside_outline(df, stroke, edge_gap)):
                kept[i] = None
                strokes.append(stroke)
                break
    return [ring for ring in kept if ring is not None], strokes


def link_rings_spiral(levels, region):
    """Link nested concentric rings into continuous spiral chains.

    Each ring at level k+1 hangs under the NEAREST ring at level k (the
    ring it was offset from — for a donut, rings around the hole follow
    the hole, not the outer edge). A chain walks a ring, then steps into
    its nearest unvisited child; other children (splits at narrow waists)
    start fresh chains. Every ring ends up in exactly one chain.
    Returns a list of open polylines.
    """
    children = [[[] for _ in lvl] for lvl in levels]
    for k in range(1, len(levels)):
        outer = levels[k - 1]
        for ci, ring in enumerate(levels[k]):
            parent = min(range(len(outer)),
                         key=lambda pi: _dist_to_loop(ring[0], outer[pi]))
            children[k - 1][parent].append(ci)

    visited = [[False] * len(lvl) for lvl in levels]
    chains = []
    for k0, lvl in enumerate(levels):
        for i0 in range(len(lvl)):
            if visited[k0][i0]:
                continue
            k, idx = k0, i0
            chain = []
            entry = levels[k][idx][0]
            while True:
                visited[k][idx] = True
                ring = levels[k][idx]
                s = min(range(len(ring)),
                        key=lambda t: _dist(ring[t], entry))
                walk_pts = ring[s:] + ring[:s + 1]
                if chain and not region.segment_inside(chain[-1],
                                                       walk_pts[0], 3):
                    chains.append(chain)
                    chain = []
                chain.extend(walk_pts)
                kids = [] if k + 1 >= len(levels) else [
                    ci for ci in children[k][idx] if not visited[k + 1][ci]]
                if not kids:
                    break
                entry = chain[-1]
                idx = min(kids, key=lambda ci: _dist_to_loop(
                    entry, levels[k + 1][ci]))
                k += 1
            chains.append(chain)
    return chains


def archimedean_spiral_fill(df, spacing, edge_gap):
    """A single Archimedean spiral centred on the pole of inaccessibility,
    clipped to the region eroded by `edge_gap`. Concave shapes yield
    multiple arcs; the optimizer orders them."""
    cx, cy, dmax = df.max_point()
    if dmax <= edge_gap:
        return []
    region = df.region
    r_need = max(_dist((cx, cy), corner) for corner in (
        (region.xmin, region.ymin), (region.xmax, region.ymin),
        (region.xmin, region.ymax), (region.xmax, region.ymax)))

    a = spacing / (2 * math.pi)
    ds = max(spacing / 2.0, 0.02)
    pts = [(cx, cy)]
    theta = 0.0
    r = 0.0
    while r <= r_need:
        theta += ds / max(r, ds)       # constant arc-length steps
        r = a * theta
        pts.append((cx + r * math.cos(theta), cy + r * math.sin(theta)))

    return clip_polyline(pts, lambda x, y: df.sample(x, y) >= edge_gap)


def _hilbert_d2xy(order, d):
    """Map index d to (x, y) on a 2^order x 2^order Hilbert curve."""
    rx = ry = 0
    x = y = 0
    t = d
    s = 1
    n = 1 << order
    while s < n:
        rx = 1 & (t // 2)
        ry = 1 & (t ^ rx)
        if ry == 0:
            if rx == 1:
                x = s - 1 - x
                y = s - 1 - y
            x, y = y, x
        x += s * rx
        y += s * ry
        t //= 4
        s *= 2
    return x, y


def hilbert_fill(df, spacing, edge_gap, max_points=600_000, warnings=None):
    """Hilbert space-filling curve clipped to the eroded region. Neighbouring
    runs of the curve sit exactly `spacing` apart; the curve is centred on
    the shape and grown until it covers it."""
    region = df.region
    side = max(region.xmax - region.xmin, region.ymax - region.ymin)
    if side <= 0 or spacing <= 0:
        return []
    order = max(1, int(math.ceil(math.log(side / spacing + 1, 2))))
    step = spacing
    while (1 << (2 * order)) > max_points and order > 1:
        order -= 1
    n = 1 << order
    if (n - 1) * step < side:            # capped: stretch to cover the shape
        step = side / (n - 1)
        if warnings is not None:
            warnings.append(
                "Hilbert maze capped at {0}x{0} cells — lines are {1:.2f}x "
                "further apart than asked".format(n, step / spacing))
    ox = (region.xmin + region.xmax - (n - 1) * step) / 2.0
    oy = (region.ymin + region.ymax - (n - 1) * step) / 2.0

    pts = []
    for d in range(n * n):
        hx, hy = _hilbert_d2xy(order, d)
        pts.append((ox + hx * step, oy + hy * step))

    runs = clip_polyline(pts, lambda x, y: df.sample(x, y) >= edge_gap)
    # drop the in-between points of straight runs: same drawing, far
    # smaller path data
    return [simplify_polyline(run, step * 1e-3) for run in runs]


# ----------------------------------------------------------------------
# Plot-order optimizer
# ----------------------------------------------------------------------

def path_stats(chains):
    """(draw_length, travel_length, pen_lifts) for chains plotted in order."""
    draw = 0.0
    travel = 0.0
    for i, ch in enumerate(chains):
        draw += polyline_length(ch)
        if i > 0:
            travel += _dist(chains[i - 1][-1], ch[0])
    return draw, travel, len(chains)


class _EndpointIndex:
    """Spatial hash over chain endpoints for nearest-neighbour queries."""

    def __init__(self, chains, bucket):
        self.chains = chains
        self.bucket = max(bucket, EPS)
        self.grid = {}
        self.alive = [True] * len(chains)
        self.ends = []
        for idx, ch in enumerate(chains):
            for end in (0, 1):
                p = ch[0] if end == 0 else ch[-1]
                self.ends.append((idx, end, p))
                key = self._key(p)
                self.grid.setdefault(key, []).append(len(self.ends) - 1)

    def _key(self, p):
        return (int(math.floor(p[0] / self.bucket)),
                int(math.floor(p[1] / self.bucket)))

    def kill(self, idx):
        self.alive[idx] = False

    def nearest(self, p):
        """Nearest endpoint of any living chain. Returns (idx, end, pt)."""
        kx, ky = self._key(p)
        best = None
        best_d2 = INF
        for radius in range(0, 64):
            if best is not None and (radius - 1) * self.bucket > math.sqrt(best_d2):
                break
            found_any = False
            for gx in range(kx - radius, kx + radius + 1):
                for gy in range(ky - radius, ky + radius + 1):
                    if max(abs(gx - kx), abs(gy - ky)) != radius:
                        continue
                    for ei in self.grid.get((gx, gy), ()):
                        idx, end, q = self.ends[ei]
                        if not self.alive[idx]:
                            continue
                        found_any = True
                        d2 = (q[0] - p[0]) ** 2 + (q[1] - p[1]) ** 2
                        if d2 < best_d2:
                            best_d2 = d2
                            best = (idx, end, q)
            if radius > 40 and not found_any and best is None:
                # sparse fallback: brute force the stragglers
                for idx, ch in enumerate(self.chains):
                    if not self.alive[idx]:
                        continue
                    for end in (0, 1):
                        q = ch[0] if end == 0 else ch[-1]
                        d2 = (q[0] - p[0]) ** 2 + (q[1] - p[1]) ** 2
                        if d2 < best_d2:
                            best_d2 = d2
                            best = (idx, end, q)
                return best
        return best


def optimize_order(chains, join_tol=0.0):
    """Greedy nearest-neighbour re-ordering (with reversal), optionally
    merging chains whose gap is <= join_tol into one stroke.

    Returns (new_chains, stats_before, stats_after)."""
    chains = [list(c) for c in chains if len(c) >= 2]
    before = path_stats(chains)
    if len(chains) <= 1:
        return chains, before, before

    xs = [p[0] for c in chains for p in (c[0], c[-1])]
    ys = [p[1] for c in chains for p in (c[0], c[-1])]
    diag = math.hypot(max(xs) - min(xs), max(ys) - min(ys))
    index = _EndpointIndex(chains, diag / 48.0 if diag > 0 else 1.0)

    # start from the chain whose endpoint is closest to the top-left
    start_corner = (min(xs), min(ys))
    first = index.nearest(start_corner)
    ordered = []
    idx, end, _ = first
    cur = chains[idx] if end == 0 else list(reversed(chains[idx]))
    index.kill(idx)
    ordered.append(cur)

    for _ in range(len(chains) - 1):
        tail = ordered[-1][-1]
        found = index.nearest(tail)
        if found is None:
            break
        idx, end, q = found
        index.kill(idx)
        nxt = chains[idx] if end == 0 else list(reversed(chains[idx]))
        gap = _dist(tail, nxt[0])
        if join_tol > 0 and gap <= join_tol:
            # continue the same stroke: bridge (if any gap) then the chain
            if gap > EPS:
                ordered[-1].append(nxt[0])
            ordered[-1].extend(nxt[1:])
        else:
            ordered.append(nxt)

    after = path_stats(ordered)
    # Some fills (serpentine hatch, Hilbert) already come out in a
    # near-optimal order; keep whichever order costs less overall. A pen
    # lift costs real time on hardware — count it like ~8 uu of travel.
    lift_cost = 8.0
    if after[1] + after[2] * lift_cost >= before[1] + before[2] * lift_cost:
        return chains, before, before
    return ordered, before, after


# ----------------------------------------------------------------------
# Cubic-Bezier curve fitting (Schneider, Graphics Gems 1990)
# ----------------------------------------------------------------------

def _vsub(a, b):
    return (a[0] - b[0], a[1] - b[1])


def _vadd(a, b):
    return (a[0] + b[0], a[1] + b[1])


def _vmul(v, s):
    return (v[0] * s, v[1] * s)


def _vdot(a, b):
    return a[0] * b[0] + a[1] * b[1]


def _vneg(v):
    return (-v[0], -v[1])


def _vunit(v):
    L = math.hypot(v[0], v[1])
    return (v[0] / L, v[1] / L) if L > 1e-12 else (0.0, 0.0)


def _bernstein(u):
    om = 1.0 - u
    return (om * om * om, 3 * om * om * u, 3 * om * u * u, u * u * u)


def _bezier_eval(P, u):
    B = _bernstein(u)
    return (
        P[0][0] * B[0] + P[1][0] * B[1] + P[2][0] * B[2] + P[3][0] * B[3],
        P[0][1] * B[0] + P[1][1] * B[1] + P[2][1] * B[2] + P[3][1] * B[3],
    )


def _flatten_cubic(curve, tolerance):
    """Yield chord endpoints with a bound on the curve's distance to the chords."""
    a, b, c, d = curve
    if max(_dist_to_segment_squared(p, a, d) for p in (b, c)) <= tolerance ** 2:
        yield d
        return
    ab, bc, cd = (_vmul(_vadd(p, q), 0.5) for p, q in zip(curve, curve[1:]))
    abc, bcd = _vmul(_vadd(ab, bc), 0.5), _vmul(_vadd(bc, cd), 0.5)
    middle = _vmul(_vadd(abc, bcd), 0.5)
    yield from _flatten_cubic((a, ab, abc, middle), tolerance)
    yield from _flatten_cubic((middle, bcd, cd, d), tolerance)


def _chord_param(pts, first, last):
    n = last - first + 1
    u = [0.0] * n
    for i in range(1, n):
        u[i] = u[i - 1] + _dist(pts[first + i], pts[first + i - 1])
    total = u[-1]
    if total < 1e-12:
        return [i / max(n - 1, 1) for i in range(n)]
    return [v / total for v in u]


def _generate_bezier(pts, first, last, u, t1, t2):
    P0 = pts[first]
    P3 = pts[last]
    n = last - first + 1

    C00 = C01 = C11 = X0 = X1 = 0.0
    for i in range(n):
        B = _bernstein(u[i])
        A0 = _vmul(t1, B[1])
        A1 = _vmul(t2, B[2])
        C00 += _vdot(A0, A0)
        C01 += _vdot(A0, A1)
        C11 += _vdot(A1, A1)
        rx = pts[first + i][0] - (B[0] + B[1]) * P0[0] - (B[2] + B[3]) * P3[0]
        ry = pts[first + i][1] - (B[0] + B[1]) * P0[1] - (B[2] + B[3]) * P3[1]
        X0 += A0[0] * rx + A0[1] * ry
        X1 += A1[0] * rx + A1[1] * ry

    det_C = C00 * C11 - C01 * C01
    seg_len = _dist(P3, P0)

    if abs(det_C) < 1e-12:
        a_l = a_r = seg_len / 3.0
    else:
        a_l = (X0 * C11 - C01 * X1) / det_C
        a_r = (C00 * X1 - X0 * C01) / det_C
        # Guard the classic Schneider blow-up: near-parallel tangents make
        # the normal equations ill-conditioned and the alphas explode,
        # which draws a huge spike between two sample points.
        cap = seg_len * 2.5 if seg_len > EPS else 1e-6
        if not (1e-6 < a_l < cap) or not (1e-6 < a_r < cap):
            a_l = a_r = seg_len / 3.0

    return (P0, _vadd(P0, _vmul(t1, a_l)), _vadd(P3, _vmul(t2, a_r)), P3)


def _fit_error(pts, first, last, bez, u):
    """Bound how far the cubic strays from the polyline between vertices."""
    d0 = _vsub(bez[1], bez[0])
    d1 = _vsub(bez[2], bez[1])
    d2 = _vsub(bez[3], bez[2])

    def tangent(t):
        # The derivative divided by three gives the handle of a subcurve
        # after scaling by the subcurve's parameter span.
        s = 1.0 - t
        return _vadd(_vadd(_vmul(d0, s * s), _vmul(d1, 2.0 * s * t)),
                     _vmul(d2, t * t))

    left_tangent = d0
    left_error = (0.0, 0.0)
    max_d2 = 0.0
    split = (first + last) // 2
    for i in range(1, len(u)):
        t = u[i]
        span = t - u[i - 1]
        point = pts[first + i]
        right_tangent = tangent(t)
        right_error = _vsub(_bezier_eval(bez, t), point)
        line_handle = _vmul(_vsub(point, pts[first + i - 1]), 1.0 / 3.0)
        # The difference between this subcurve and its line segment is
        # itself a cubic, bounded by the convex hull of its controls.
        left_handle = _vsub(_vmul(left_tangent, span), line_handle)
        right_handle = _vsub(_vmul(right_tangent, span), line_handle)
        errors = (left_error, _vadd(left_error, left_handle),
                  _vsub(right_error, right_handle), right_error)
        for j, error in enumerate(errors):
            error_d2 = _vdot(error, error)
            if error_d2 > max_d2:
                max_d2 = error_d2
                split = first + i - (1 if j < 2 else 0)
        left_tangent, left_error = right_tangent, right_error
    return math.sqrt(max_d2), max(first + 1, min(last - 1, split))


def _bounded_handle(tangent, chord, tol):
    """A chord-length handle shortened to keep its normal offset within tol."""
    length = math.hypot(*chord) / 3.0
    offset = abs(chord[0] * tangent[1] - chord[1] * tangent[0]) / 3.0
    if offset > tol:
        length *= tol / offset
    return _vmul(tangent, length)


def _fit_recursive(pts, first, last, t1, t2, tol, depth=0):
    n = last - first + 1
    if n == 2:
        a, b = pts[first], pts[last]
        # Shorten the handles to stay within tolerance of the chord while
        # sharing a tangent with the curves on either side.
        chord = _vsub(b, a)
        return [(a, _vadd(a, _bounded_handle(t1, chord, tol)),
                 _vadd(b, _bounded_handle(t2, chord, tol)), b)]

    if depth < 24:
        u = _chord_param(pts, first, last)
        bez = _generate_bezier(pts, first, last, u, t1, t2)
        err, split = _fit_error(pts, first, last, bez, u)
        if err <= tol:
            return [bez]
    else:
        split = (first + last) // 2

    t_mid = _fit_tangent(pts[split - 1], pts[split], pts[split + 1])
    return (
        _fit_recursive(pts, first, split, t1, _vneg(t_mid), tol, depth + 1)
        + _fit_recursive(pts, split, last, t_mid, t2, tol, depth + 1)
    )


def _fit_tangent(before, point, after):
    # Bisect the two directions so a long edge cannot pull the tangent
    # backwards along a much shorter neighbour.
    incoming = _vunit(_vsub(point, before))
    outgoing = _vunit(_vsub(after, point))
    return _vunit(_vadd(incoming, outgoing))


def fit_beziers(points, tol, closed=False):
    """Fit cubic Beziers to a polyline within `tol`; list of (P0,P1,P2,P3).
    For closed loops (first point == last), tangents wrap around the seam
    so the join stays smooth."""
    if len(points) < 2:
        return []
    tol = max(0.0, tol)
    cleaned = [points[0]]
    for point in points[1:]:
        if _dist(cleaned[-1], point) > EPS:
            cleaned.append(point)
    points = cleaned
    if len(points) < 2:
        return []
    if closed and len(points) >= 3:
        points[-1] = points[0]
        t1 = _fit_tangent(points[-2], points[0], points[1])
        t2 = _vneg(t1)
    else:
        t1 = _vunit(_vsub(points[1], points[0]))
        t2 = _vunit(_vsub(points[-2], points[-1]))
    return _fit_recursive(points, 0, len(points) - 1, t1, t2, tol)


# ----------------------------------------------------------------------
# Path-data emission
# ----------------------------------------------------------------------

def chains_to_path_d(chains, smooth=False, fit_tol=0.05, *, smooth_open=True):
    """Serialize polyline chains to an SVG path `d` string.

    smooth=True re-fits each chain with cubic Beziers (Schneider) so the
    output is compact and silky; otherwise plain L polylines are emitted.
    With smooth_open=False, only closed loops are fitted.
    A chain that ends where it starts is written as a closed loop (Z).
    """
    parts = []
    for ch in chains:
        if len(ch) < 2:
            continue
        closed = len(ch) > 3 and _dist(ch[0], ch[-1]) <= EPS
        if smooth and len(ch) >= 3 and (closed or smooth_open):
            # Keep short handles distinct from their nodes after rounding.
            parts.append("M {:.8f},{:.8f}".format(*ch[0]))
            for _, P1, P2, P3 in fit_beziers(ch, fit_tol, closed=closed):
                parts.append(
                    "C {:.8f},{:.8f} {:.8f},{:.8f} {:.8f},{:.8f}".format(
                        P1[0], P1[1], P2[0], P2[1], P3[0], P3[1]))
        else:
            parts.append("M {:.4f},{:.4f}".format(*ch[0]))
            for x, y in ch[1:]:
                parts.append("L {:.4f},{:.4f}".format(x, y))
        if closed:
            parts.append("Z")
    return " ".join(parts)


# ----------------------------------------------------------------------
# High-level entry point
# ----------------------------------------------------------------------

MODES = ("hatch", "crosshatch", "sine", "concentric", "spiral",
         "archimedean", "hilbert")

_HATCH_MODES = {"hatch", "crosshatch", "sine"}


class FillResult:
    def __init__(self, chains, smooth, warnings):
        self.chains = chains              # list of point lists
        self.smooth = smooth              # emit as fitted curves?
        self.warnings = warnings          # list of str


def _closed(loops):
    """Loops as chains that return to their start point."""
    return [list(loop) + [loop[0]] for loop in loops]


def generate_fill(region, mode, pen_width, spacing, angle=45.0,
                  cross_angle=90.0, sine_amplitude=1.5, sine_wavelength=6.0,
                  edge_gap=None, connect=True, outline=False, max_cells=None,
                  *, shape_offset=0.0, fill_ring_gaps=False, ring_fit_tol=None):
    """Produce fill chains for `region`.

    pen_width / spacing / lengths are in user units. `edge_gap` defaults
    to pen_width / 2 so the ink stays inside the outline; pass 0 to run
    the pen right up to (and onto) the boundary. `outline=True` also
    traces the shape's edge (at the same edge_gap) once.
    `shape_offset` expands (positive) or shrinks (negative) the region
    before applying pen clearance, the fill and the optional outline.
    `fill_ring_gaps` adds open gap strokes in concentric mode. If rings
    will be plotted as Béziers, pass their fitting tolerance as `ring_fit_tol`
    to measure gap-stroke clearance from the fitted curves.
    """
    if (region.is_empty() or region.xmax <= region.xmin
            or region.ymax <= region.ymin):
        return FillResult([], False, ["selection contains no closed area"])
    if mode not in MODES:
        raise ValueError("unknown fill mode: {!r}".format(mode))
    if not math.isfinite(shape_offset):
        raise ValueError("shape offset must be finite")
    if edge_gap is None:
        edge_gap = pen_width * 0.5
    warnings = []
    if shape_offset:
        cell = max(min(pen_width / 3.0, abs(shape_offset)), 1e-3)
        # Allow for the chamfer metric underestimating exterior distances.
        padding = max(shape_offset / _CH_A, 0.0)
        df = DistanceField.build(region, cell, max_cells, padding=padding)
        if df.coarsened:
            warnings.append("shape offset grid was coarsened (cell {:.3f} uu); "
                            "fine detail may soften".format(df.cell))
        region = df.inset(-shape_offset)
        if region is None:
            warnings.append("shape offset leaves no fillable area")
            return FillResult([], False, warnings)

    too_small = FillResult([], False, warnings + [
        "shape is too small for this pen size — nothing fits inside"])
    edge = []                 # outline loops, drawn when outline=True
    smooth = mode not in ("hatch", "crosshatch", "hilbert")
    gap_fill = mode == "concentric" and fill_ring_gaps

    if mode in _HATCH_MODES:
        # True lateral inset: hatch the region eroded by edge_gap, so ink
        # stays inside even where a line runs parallel to the boundary.
        # Stroke ends then land ON the inset outline and the round pen
        # tip just kisses the original edge.
        work, bridge_ok = region, None
        if edge_gap > 0:
            df = DistanceField.build(
                region, max(min(spacing / 2.0, edge_gap * 0.9), 1e-3),
                max_cells)
            work = df.inset(edge_gap)
            if work is None:
                return too_small
            # Joining bridges run between points ON the inset outline, so
            # let them graze it by a hair (≤ 7.5% of the pen width) instead
            # of rejecting every bridge that touches a wiggle of the contour.
            floor = edge_gap * 0.85
            bridge_ok = lambda a, b: df.segment_deeper(a, b, floor)  # noqa: E731
        edge = work.rings
        if mode == "hatch":
            chains = hatch_fill(work, spacing, angle, connect, bridge_ok)
        elif mode == "crosshatch":
            chains = cross_hatch_fill(work, spacing, angle, cross_angle,
                                      connect, bridge_ok)
        else:
            chains = sine_fill(work, spacing, angle, sine_amplitude,
                               sine_wavelength, connect, bridge_ok)
    else:
        cell = max(min(spacing / 3.0, pen_width / 1.5), 1e-3)
        df = DistanceField.build(region, cell, max_cells)
        if df.coarsened:
            warnings.append(
                "shape is large relative to the pen size — distance grid "
                "was coarsened (cell {:.3f} uu); fine detail may soften"
                .format(df.cell))
        start = edge_gap if edge_gap > 0 else spacing * 0.5
        if df.max_value() <= (edge_gap if gap_fill else start):
            return too_small
        if mode in ("concentric", "spiral"):
            # Keep the smoothing local to each inset and at pen scale when
            # the rings are spaced far apart.
            radius = min(spacing * 0.6, 2.0 * pen_width)
            levels = concentric_rings(df, spacing, start,
                                      min_perimeter=pen_width * 2.0,
                                      smooth_radius=radius if mode == "concentric" else 0.0)
            if mode == "concentric":
                # bake the closure into the points so rings survive
                # re-ordering / reversal in the optimizer intact
                chains = _closed(loop for lvl in levels for loop in lvl)
            else:
                chains = link_rings_spiral(levels, region)
        elif mode == "archimedean":
            chains = archimedean_spiral_fill(df, spacing, start)
        else:
            chains = hilbert_fill(df, spacing, start, warnings=warnings)
        # concentric/spiral with keep-inside: the first ring IS the outline
        if outline and (mode in ("archimedean", "hilbert")
                        or start != edge_gap):
            inset = df.inset(edge_gap) if edge_gap > 0 else region
            edge = inset.rings if inset else []

    if gap_fill:
        rings, tips = _replace_flat_ring_tips(df, chains, pen_width, spacing,
                                             edge_gap, ring_fit_tol)
        chains = rings + tips
    if outline:
        chains = chains + _closed(e for e in edge if len(e) >= 3)
    if gap_fill:
        lines = _ring_gap_lines(df, chains, pen_width, spacing, edge_gap)
        chains = chains + list(_space_gap_lines(lines, chains, pen_width, spacing, ring_fit_tol))
    chains = [c for c in chains if len(c) >= 2
              and polyline_length(c) > pen_width * 0.25]
    if not chains:
        warnings.append("no fill fits — try a smaller pen or tighter spacing")
    return FillResult(chains, smooth, warnings)
