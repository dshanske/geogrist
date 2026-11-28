"""TIGER/Line address ranges as addr:interpolation ways, where no address source has points.

Used by the addresses stage as the source "tiger" (US extracts). A TIGER ADDRFEAT segment
is a street centreline between intersections with a house-number range on each side. For
a segment with no accepted address on the same street within about 65 m, nor any
address within 30 m, each side with a
range becomes interpolation ways that traccar-geocoder 1.1.3 reads:

- straight two-node ways: the server places a number along a longer way by squared
  segment lengths, so numbers drift on curved ways. A curved segment is simplified and
  split, with the number at each joint interpolated by length;
- offset about 12 m to their side of the centreline, so a point at a house is nearer the
  way than the street (the server then answers its number), while a point on the street
  answers the street;
- ascending: the server's step calculation clamps a decreasing way to its first number;
- ending in address nodes with the range's numbers (the builder resolves a way's numbers
  from address points at its exact end coordinates), trimmed a few metres short of the
  segment ends, so neighbouring segments' ends never coincide and corner houses keep
  answering their own street. The nodes carry the side's
  ZIP code as addr:postcode.

TIGER ranges are potential ranges ("100-198"), not houses, so a number may not exist.
"""

import math
import time

import numpy as np
import shapely

from common import log, tiger, us_counties

OFFSET_M = 12.0
TRIM_M = 20.0            # corners belong to the cross street's houses
SIMPLIFY_M = 8.0
NEAR_DEG = 0.0006      # covered: an address on the same street within ~65 m,
ANY_DEG = 0.00027      # or any address within ~30 m (catches spellings that still differ)
M_PER_DEG = 111320.0


def load_segments(c, wkt):
    """Uncovered ADDRFEAT segments into the temp table tiger_seg; needs `accepted` (kn, ks, lon, lat)."""
    c.execute("""CREATE OR REPLACE TEMP TABLE tiger_seg (id BIGINT, ks VARCHAR, fullname VARCHAR,
                 lf VARCHAR, lt VARCHAR, rf VARCHAR, rt VARCHAR, pl VARCHAR, pr VARCHAR,
                 zl VARCHAR, zr VARCHAR, geom GEOMETRY)""")
    sid = 0
    for geoid, _, _ in us_counties(wkt):
        c.execute(f"""
            INSERT INTO tiger_seg
            SELECT {sid} + row_number() OVER (), norm_street(FULLNAME), FULLNAME,
                   LFROMHN, LTOHN, RFROMHN, RTOHN, PARITYL, PARITYR, ZIPL, ZIPR, geom
            FROM ST_Read('{tiger("ADDRFEAT", geoid)}')
            WHERE FULLNAME IS NOT NULL AND ST_Intersects(geom, ST_GeomFromText('{wkt}'))
        """)
        sid = c.execute("SELECT coalesce(max(id), 0) FROM tiger_seg").fetchone()[0]
    total = sid
    d = NEAR_DEG
    c.execute(f"""
        CREATE OR REPLACE TEMP TABLE tiger_cov AS
        WITH sc AS (
            SELECT id, ks, unnest(range(floor((ST_XMin(geom) - {d} * 1.4) * 100)::INT,
                                        floor((ST_XMax(geom) + {d} * 1.4) * 100)::INT + 1)) AS cx,
                   floor((ST_YMin(geom) - {d}) * 100)::INT AS y0, floor((ST_YMax(geom) + {d}) * 100)::INT AS y1
            FROM tiger_seg
        ), sc2 AS (SELECT id, ks, cx, unnest(range(y0, y1 + 1)) AS cy FROM sc),
        pc AS (SELECT DISTINCT ks, floor(lon * 100)::INT AS cx, floor(lat * 100)::INT AS cy, lon, lat FROM accepted)
        SELECT DISTINCT s.id FROM sc2 s JOIN pc p USING (ks, cx, cy) JOIN tiger_seg g ON g.id = s.id
        WHERE ST_DWithin(g.geom, ST_Point(p.lon, p.lat), {d})
    """)
    c.execute("DELETE FROM tiger_seg WHERE id IN (SELECT id FROM tiger_cov)")
    a = ANY_DEG
    c.execute(f"""
        CREATE OR REPLACE TEMP TABLE tiger_cov AS
        WITH sc AS (
            SELECT id, unnest(range(floor((ST_XMin(geom) - {a} * 1.4) * 1000)::INT,
                                    floor((ST_XMax(geom) + {a} * 1.4) * 1000)::INT + 1)) AS cx,
                   floor((ST_YMin(geom) - {a}) * 1000)::INT AS y0, floor((ST_YMax(geom) + {a}) * 1000)::INT AS y1
            FROM tiger_seg
        ), sc2 AS (SELECT id, cx, unnest(range(y0, y1 + 1)) AS cy FROM sc),
        pc AS (SELECT floor(lon * 1000)::INT AS cx, floor(lat * 1000)::INT AS cy, lon, lat FROM accepted)
        SELECT DISTINCT s.id FROM sc2 s JOIN pc p USING (cx, cy) JOIN tiger_seg g ON g.id = s.id
        WHERE ST_DWithin(g.geom, ST_Point(p.lon, p.lat), {a})
    """)
    c.execute("DELETE FROM tiger_seg WHERE id IN (SELECT id FROM tiger_cov)")
    return total


def _num(s):
    return int(s) if s and s.isdigit() else None


def side_ways(coords, lat0, frm, to, side, step):
    """Pieces [(lon0, lat0, n0, lon1, lat1, n1)] for one side of a segment, ascending numbers."""
    kx = math.cos(math.radians(lat0)) * M_PER_DEG  # metres per degree of longitude
    xy = np.column_stack([coords[:, 0] * kx, coords[:, 1] * M_PER_DEG])
    if frm > to:
        xy, frm, to = xy[::-1], to, frm
        side = -side  # reversing the line swaps left and right
    line = shapely.simplify(shapely.LineString(xy), SIMPLIFY_M)
    pts = shapely.get_coordinates(line)
    seg = np.diff(pts, axis=0)
    seglen = np.hypot(seg[:, 0], seg[:, 1])
    keep = seglen > 0.5
    if not keep.any():
        return []
    total = seglen.sum()
    if total < 2 * TRIM_M + 4:
        return []
    cum = np.concatenate([[0.0], np.cumsum(seglen)])
    out = []
    for i in range(len(seg)):
        if seglen[i] <= 0.5:
            continue
        a, b = cum[i], cum[i + 1]
        a2, b2 = max(a, TRIM_M), min(b, total - TRIM_M)
        if b2 - a2 < 2:
            continue
        u = seg[i] / seglen[i]
        normal = np.array([-u[1], u[0]]) * side * OFFSET_M  # left of the direction is +
        p0 = pts[i] + u * (a2 - a) + normal
        p1 = pts[i] + u * (b2 - a) + normal

        def number(dist):
            raw = frm + (to - frm) * dist / total
            return int(frm + round((raw - frm) / step) * step)
        n0, n1 = number(a2), number(b2)
        if n1 <= n0:
            continue
        out.append((p0[0] / kx, p0[1] / M_PER_DEG, n0, p1[0] / kx, p1[1] / M_PER_DEG, n1))
    return out


def interpolation_rows(c):
    """Interpolation pieces for the segments left in tiger_seg:
    [(street, interpolation, postcode, lon0, lat0, n0, lon1, lat1, n1)].
    The street is OSM's spelling where a nearby OSM street has the same normalized name."""
    t = time.time()
    cur = c.execute("""
        SELECT coalesce(st.name, g.fullname), lf, lt, rf, rt, pl, pr, zl, zr, ST_AsWKB(geom)
        FROM tiger_seg g LEFT JOIN (SELECT ks, cx, cy, min(name) AS name FROM streets GROUP BY ALL) st
          ON st.ks = g.ks AND st.cx = floor(ST_X(ST_Centroid(g.geom)) * 100)
                          AND st.cy = floor(ST_Y(ST_Centroid(g.geom)) * 100)
    """)
    rows = []
    while True:
        batch = cur.fetchmany(50000)
        if not batch:
            break
        geoms = shapely.from_wkb([bytes(b[9]) for b in batch])
        for (street, lf, lt, rf, rt, pl, pr, zl, zr, _), g in zip(batch, geoms):
            coords = shapely.get_coordinates(g)
            if len(coords) < 2:
                continue
            lat0 = float(coords[:, 1].mean())
            for frm, to, parity, zip_, side in ((_num(lf), _num(lt), pl, zl, 1), (_num(rf), _num(rt), pr, zr, -1)):
                if frm is None or to is None or frm == to:
                    continue
                if parity == "E" or (parity is None and frm % 2 == 0 and to % 2 == 0):
                    interp = "even"
                elif parity == "O" or (parity is None and frm % 2 == 1 and to % 2 == 1):
                    interp = "odd"
                else:
                    interp = "all"
                if interp != "all" and (frm - to) % 2:
                    interp = "all"
                for piece in side_ways(coords, lat0, frm, to, side, 1 if interp == "all" else 2):
                    rows.append((street, interp, zip_) + piece)
    log(f"      tiger: {len(rows):,} interpolation ways in {time.time() - t:.0f}s")
    return rows
