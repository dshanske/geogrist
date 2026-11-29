#!/usr/bin/env python3
"""The "boundaries" stage: complete what an extract's boundaries lack, in a separate file.

Writes boundaries-<extract>.osm.pbf next to the extract. The indexer pools boundaries
from all its input files, so the extract itself is left untouched and deleting the file
undoes the stage. It adds:

1. Cut-off country and state boundaries. A sub-country extract (a US state, Berlin,
   Greater London) holds its country's and often its state's boundary relation, cut
   off at the extract edge, so the indexer can't assemble it. For each such relation
   (admin_level 2 with ISO3166-1:alpha2, admin_level 4 with ISO3166-2), the stage adds
   the area Overture Maps has under the same code (its maritime area, so the coast
   and small islands are covered, or else its land area), with the OSM
   relation's own name and codes. It never adds a boundary the extract doesn't already
   have, and trims each added area so it never overlaps a boundary OSM has at that
   level, which keeps border slivers from answering the wrong country.

   Disputed borders: countries with a border Overture marks disputed, and their states,
   are not completed unless disputed = "include" (the server setting). Points there
   keep the extract's own answer, possibly no country, rather than one side's border.

2. Cities for city-states: a state-level boundary tagged linked_place=city, or whose label
   or admin centre is a city of the same name (Berlin, Hamburg, Vienna, Washington DC),
   is added again as a city area, so its points get the
   city instead of the nearest town node across the state line.

3. US census-designated places (unincorporated communities, Census TIGER/Line) that
   have no boundary in the extract, as boundary=place areas, so their points get a city.
   Trimmed so they never overlap a city or town boundary OSM has.

4. US postcodes: Census ZIP Code Tabulation Areas (ZCTAs) as boundary=postal_code areas,
   when postal_codes = true (the default). The server answers a matched address
   point's addr:postcode, and otherwise the postcode area the point is in; without
   these, US answers have a postcode only next to an address that carries one. A ZCTA
   agrees with the ZIP code of the addresses inside it about 98% of the time.

Synthetic objects use positive IDs from 10^15: the indexer ignores node locations with
negative IDs, and each input file is indexed separately, so IDs only need to be unique
within this file.

  boundaries.py EXTRACT.osm.pbf --url GEOFABRIK_URL [--out FILE]   # for testing
"""

import argparse
import json
import os
import time

import osmium
import shapely
from shapely.geometry import Point
from shapely.ops import unary_union
from shapely.prepared import prep

from common import WORK, duck, log, overture_release, place_keys, poly_wkt, tiger, us_counties

ID_BASE = 10 ** 15
SIMPLIFY = 0.0002            # degrees (~20 m), applied to added areas
MIN_COVERAGE = 0.01          # share of the extract's place nodes an added area must contain
CACHE_VERSION = 3
CLIP_MARGIN = 0.0003         # degrees (~30 m) kept between added areas and existing ones


# --- What the extract has --------------------------------------------------------

def osm_boundaries(path):
    """Assembled boundary geometry by kind, cut-off level 2/4 relations, local boundary
    names and place node positions. Cached next to the filtered extract."""
    cache = os.path.join(WORK, "cache", os.path.basename(path) + ".boundaries.json")
    if os.path.exists(cache) and os.path.getmtime(cache) >= os.path.getmtime(path):
        with open(cache) as fh:
            data = json.load(fh)
        if data.get("version") == CACHE_VERSION:
            return decode(data)
    log(f"    reading boundaries of {os.path.basename(path)} ...")
    wkb = osmium.geom.WKBFactory()
    relations, assembled = {}, set()
    geoms = {"2": [], "4": [], "local": []}
    names = set()
    places = []
    city_nodes = {}          # place=city node id -> name, to find boundaries that are cities
    city_labelled = {}       # relation id -> level, for boundaries whose label is a city
    cities = []              # [name, geometry] of those boundaries (city-states)
    for obj in osmium.FileProcessor(path).with_areas():
        if obj.is_node():
            if "place" in obj.tags and "name" in obj.tags and len(places) < 50000:
                places.append((obj.location.lon, obj.location.lat))
            if obj.tags.get("place") == "city":
                city_nodes[obj.id] = obj.tags.get("name")
        elif obj.is_relation():
            t = obj.tags
            if t.get("boundary") == "administrative" and t.get("admin_level") in ("2", "4"):
                relations[obj.id] = {k: v for k, v in t}
            if (t.get("boundary") == "administrative" and t.get("admin_level") in ("3", "4", "5")
                    and "place" not in t and "name" in t):
                # A city-state: tagged linked_place=city, or its label or admin centre
                # is a city node of the same name (not just a capital, like Munich
                # for Bavaria).
                centres = [m.ref for m in obj.members if m.type == "n" and m.role in ("label", "admin_centre")]
                if t.get("linked_place") == "city" or any(city_nodes.get(r) == t["name"] for r in centres):
                    city_labelled[obj.id] = t.get("admin_level")
        elif obj.is_area():
            t = obj.tags
            kind = t.get("boundary")
            if kind not in ("administrative", "place") or "name" not in t:
                continue
            if not obj.from_way():
                assembled.add(obj.orig_id())
            level = t.get("admin_level")
            try:
                g = shapely.from_wkb(bytes.fromhex(wkb.create_multipolygon(obj)))
            except Exception:
                continue
            if kind == "administrative" and level in ("2", "4"):
                geoms[level].append(g.simplify(SIMPLIFY).wkb_hex)
            if not obj.from_way() and obj.orig_id() in city_labelled:
                cities.append([t["name"], g.simplify(SIMPLIFY).wkb_hex])
            if kind == "place" or level in ("7", "8", "9", "10"):
                names.add(t["name"])
                if kind == "place" or level == "8":
                    geoms["local"].append(g.simplify(SIMPLIFY).wkb_hex)
    cut = [{"id": rid, "tags": tags} for rid, tags in relations.items() if rid not in assembled]
    data = {"version": CACHE_VERSION, "geoms": geoms, "cut": cut, "names": sorted(names), "places": places,
            "cities": cities}
    os.makedirs(os.path.dirname(cache), exist_ok=True)
    with open(cache + ".tmp", "w") as fh:
        json.dump(data, fh)
    os.replace(cache + ".tmp", cache)
    return decode(data)


def decode(data):
    data = dict(data)
    data["geoms"] = {k: [shapely.from_wkb(bytes.fromhex(h)) for h in v] for k, v in data["geoms"].items()}
    data["cities"] = [(n, shapely.from_wkb(bytes.fromhex(h))) for n, h in data.get("cities", [])]
    return data


# --- Sources -----------------------------------------------------------------------

def overture_area(release, subtype, column, codes):
    """{code: geometry} of Overture division areas, e.g. ('region', 'region', ['US-CA']): the
    maritime area (land and territorial sea) where Overture has one, else the land area. The
    land area stops at the shoreline, which left piers, beaches and small islands (Ellis
    Island) without a country."""
    if not codes:
        return {}
    base = f"s3://overturemaps-us-west-2/release/{release}/theme=divisions/type=division_area/*"
    in_list = ", ".join("'" + c.replace("'", "") + "'" for c in codes)
    rows = duck().execute(f"""
        SELECT {column}, class, ST_AsWKB(geometry) FROM read_parquet('{base}')
        WHERE subtype = '{subtype}' AND class IN ('land', 'maritime') AND {column} IN ({in_list})
    """).fetchall()
    areas = {}
    for code, cls, g in sorted(rows, key=lambda r: r[1] == "maritime"):  # maritime last, so it wins
        areas[code] = shapely.from_wkb(bytes(g))
    return areas


def disputed_countries(release):
    """Countries (Overture codes) with at least one border Overture marks disputed."""
    base = f"s3://overturemaps-us-west-2/release/{release}/theme=divisions"
    cache = os.path.join(WORK, "cache", f"disputed-{release}.json")
    if os.path.exists(cache):
        with open(cache) as fh:
            return set(json.load(fh))
    rows = duck().execute(f"""
        WITH d AS (SELECT unnest(division_ids) AS did FROM read_parquet('{base}/type=division_boundary/*')
                   WHERE is_disputed AND subtype = 'country')
        SELECT DISTINCT a.country FROM d JOIN read_parquet('{base}/type=division_area/*') a
          ON a.division_id = d.did AND a.subtype = 'country'
    """).fetchall()
    codes = sorted(r[0] for r in rows if r[0])
    os.makedirs(os.path.dirname(cache), exist_ok=True)
    with open(cache, "w") as fh:
        json.dump(codes, fh)
    return set(codes)


def census_places(wkt):
    """[(name, geometry)] of US census-designated places intersecting the polygon."""
    out = []
    for sf in sorted({sf for _, sf, _ in us_counties(wkt)}):
        rows = duck().execute(f"""
            SELECT NAME, ST_AsWKB(geom) FROM ST_Read('{tiger("PLACE", sf)}')
            WHERE CLASSFP LIKE 'U%' AND ST_Intersects(geom, ST_GeomFromText('{wkt}'))
        """).fetchall()
        out += [(name, shapely.from_wkb(bytes(g))) for name, g in rows]
    return out


ZCTA_SIMPLIFY = 0.0001       # degrees (~10 m): postcode borders run between houses


def us_postcodes(wkt):
    """[(code, geometry)] of US ZCTAs intersecting the polygon. The national shapefile is
    converted once to Parquet (with bounding boxes), which is much faster to query."""
    from common import TIGER_BASE, TIGER_YEAR, fetch
    name = f"tl_{TIGER_YEAR}_us_zcta520"
    parquet = os.path.join(WORK, "tiger", "zcta520", name + ".parquet")
    c = duck()
    if not os.path.exists(parquet):
        path = fetch(f"{TIGER_BASE}/ZCTA520/{name}.zip", os.path.join(WORK, "tiger", "zcta520", name + ".zip"))
        c.execute(f"""
            COPY (SELECT ZCTA5CE20 AS code, ST_XMin(geom) AS xmin, ST_YMin(geom) AS ymin,
                         ST_XMax(geom) AS xmax, ST_YMax(geom) AS ymax, ST_AsWKB(geom) AS wkb
                  FROM ST_Read('/vsizip/{path}')) TO '{parquet}.part' (FORMAT parquet)
        """)
        os.replace(parquet + ".part", parquet)
    x0, y0, x1, y1 = shapely.from_wkt(wkt).bounds
    rows = c.execute(f"""
        SELECT code, wkb FROM read_parquet('{parquet}')
        WHERE xmax >= {x0} AND xmin <= {x1} AND ymax >= {y0} AND ymin <= {y1}
          AND ST_Intersects(ST_GeomFromWKB(wkb), ST_GeomFromText('{wkt}'))
    """).fetchall()
    return [(code, shapely.from_wkb(bytes(g))) for code, g in rows]


# --- Building the additions ----------------------------------------------------------

def clean(geom):
    """Valid polygonal parts only, simplified, without slivers."""
    geom = shapely.make_valid(geom).simplify(SIMPLIFY)
    parts = [p for p in getattr(geom, "geoms", [geom]) if p.geom_type == "Polygon" and p.area > 1e-7]
    return shapely.MultiPolygon(parts) if parts else None


def coverage(geom, places):
    if not places:
        return 0.0
    prepared = prep(geom)
    return sum(1 for x, y in places if prepared.contains(Point(x, y))) / len(places)


KEEP_TAGS = ("boundary", "admin_level", "name", "name:en", "ISO3166-1", "ISO3166-1:alpha2",
             "ISO3166-2", "border_type", "wikidata")


def additions(osm, poly, release, settings):
    """[(tags, geometry)] to add for one extract, and a log of what was decided."""
    out, notes = [], []
    disputed = set() if settings.get("disputed") == "include" else disputed_countries(release)

    wanted = {"2": {}, "4": {}}
    for rel in osm["cut"]:
        t = rel["tags"]
        level = t.get("admin_level")
        code = t.get("ISO3166-1:alpha2") if level == "2" else t.get("ISO3166-2")
        if code and level in wanted:
            wanted[level][code.upper()] = rel
    for level, subtype, column in (("2", "country", "country"), ("4", "region", "region")):
        if str(level) not in [str(x) for x in settings.get("boundary_levels", [2, 4])]:
            continue
        areas = overture_area(release, subtype, column, list(wanted[level]))
        existing = unary_union(osm["geoms"][level]).buffer(CLIP_MARGIN) if osm["geoms"][level] else None
        for code, rel in sorted(wanted[level].items()):
            country = code.split("-")[0]
            name = rel["tags"].get("name", code)
            if country in disputed:
                notes.append(f"skip {name} ({code}): disputed border (set disputed = \"include\" to add)")
                continue
            if code not in areas:
                notes.append(f"skip {name} ({code}): no Overture area")
                continue
            geom = areas[code]
            if existing is not None:
                geom = geom.difference(existing)
            geom = clean(geom)
            if geom is None:
                notes.append(f"skip {name} ({code}): nothing left outside existing boundaries")
                continue
            share = coverage(geom, osm["places"])
            if share < MIN_COVERAGE:
                notes.append(f"skip {name} ({code}): only {100 * share:.1f}% of the extract's places")
                continue
            tags = {k: v for k, v in rel["tags"].items() if k in KEEP_TAGS}
            tags["boundary"] = "administrative"
            tags["source"] = f"Overture Maps divisions {release}; tags from OSM r{rel['id']}"
            out.append((tags, geom))
            notes.append(f"add {name} ({code}), level {level}: {len(geom.geoms)} parts, "
                         f"{100 * share:.0f}% of the extract's places")

    # City-states: a state-level boundary tagged linked_place=city, or whose label or
    # admin centre is a city of the same name (Berlin, Hamburg, Vienna, Washington DC),
    # is also that city. Without a city area its points get no
    # city, or, once the extract has a country, the nearest town node, even across the
    # state line. Add the boundary again as a city.
    for name, geom in osm["cities"]:
        cleaned = clean(geom)
        if cleaned is not None:
            out.append(({"boundary": "place", "place": "city", "name": name,
                         "source": "OSM state-level boundary of a city-state"}, cleaned))
            notes.append(f"add {name} as a city: a city-state")

    if settings.get("census_places", True):
        cdps = census_places(poly.wkt)
        if cdps:
            local = osm["geoms"]["local"]
            tree = shapely.STRtree(local) if local else None
            have = set()
            for n in osm["names"]:
                have |= place_keys(n)
            added = skipped_named = skipped_covered = 0
            for name, geom in cdps:
                if place_keys(name) & have:
                    skipped_named += 1
                    continue
                if tree is not None:
                    near = [local[i] for i in tree.query(geom)]
                    if near:
                        geom = geom.difference(unary_union(near))
                cleaned = clean(geom)
                if cleaned is None or cleaned.area < 0.3 * geom.area:
                    skipped_covered += 1
                    continue
                out.append(({"boundary": "place", "place": "village", "name": name,
                             "source": "US Census TIGER/Line, census-designated place"}, cleaned))
                added += 1
            notes.append(f"census-designated places: added {added}; already in the extract by name "
                         f"{skipped_named}; mostly inside OSM city boundaries {skipped_covered}")

    if settings.get("postal_codes", True) and us_counties(poly.wkt):
        added = 0
        for code, geom in us_postcodes(poly.wkt):
            geom = shapely.make_valid(geom).simplify(ZCTA_SIMPLIFY)
            parts = [p for p in getattr(geom, "geoms", [geom]) if p.geom_type == "Polygon" and p.area > 1e-8]
            if parts:
                out.append(({"boundary": "postal_code", "postal_code": code,
                             "source": "US Census TIGER/Line, ZIP Code Tabulation Area"}, shapely.MultiPolygon(parts)))
                added += 1
        notes.append(f"US postcodes (ZCTAs): added {added}")
    return out, notes


def write_osm(features, path):
    """Write (tags, multipolygon) features as closed ways, one per outer ring."""
    if os.path.exists(path):
        os.remove(path)
    writer = osmium.SimpleWriter(path)
    nid = wid = ID_BASE
    ways = []
    try:
        for tags, geom in features:
            for part in geom.geoms:
                coords = list(part.exterior.coords)[:-1]
                if len(coords) < 3:
                    continue
                refs = []
                for lon, lat in coords:
                    writer.add_node(osmium.osm.mutable.Node(id=nid, location=osmium.osm.Location(lon, lat)))
                    refs.append(nid)
                    nid += 1
                ways.append((wid, refs + [refs[0]], tags))
                wid += 1
        for w, refs, tags in ways:
            writer.add_way(osmium.osm.mutable.Way(id=w, nodes=refs, tags=tags))
    finally:
        writer.close()
    return len(ways)


def make_boundaries(extract, url, settings, out=None):
    """Build boundaries-<extract name>.osm.pbf for an (ideally filtered) extract; returns
    its path, or None when there is nothing to add."""
    name = os.path.basename(extract)
    out = out or os.path.join(WORK, "boundaries", "boundaries-" + name)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    t = time.time()
    log(f"    boundaries for {name}:")
    wkt, _ = poly_wkt(url)
    poly = shapely.from_wkt(wkt)
    release = overture_release()
    osm = osm_boundaries(extract)
    features, notes = additions(osm, poly, release, settings)
    for n in notes:
        log(f"      {n}")
    if not features:
        if os.path.exists(out):
            os.remove(out)
        log(f"      nothing to add ({time.time() - t:.0f}s)")
        return None
    ways = write_osm(features, out)
    log(f"      wrote {len(features)} areas ({ways} rings) to {os.path.basename(out)} in {time.time() - t:.0f}s")
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("extract")
    ap.add_argument("--url", required=True, help="the extract's Geofabrik URL (for its polygon)")
    ap.add_argument("--out")
    ap.add_argument("--disputed", choices=["skip", "include"], default="skip")
    ap.add_argument("--no-census-places", action="store_true")
    ap.add_argument("--no-postal-codes", action="store_true")
    args = ap.parse_args()
    make_boundaries(args.extract, args.url, {"disputed": args.disputed,
                                             "census_places": not args.no_census_places,
                                             "postal_codes": not args.no_postal_codes}, args.out)


if __name__ == "__main__":
    main()
