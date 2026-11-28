#!/usr/bin/env python3
"""Measure what OSM extracts give traccar-geocoder, before deciding how to enhance them.

For each .osm.pbf it:
  1. filters it with `osmium tags-filter` down to what the v1.1.3 indexer reads, and
     reports the size reduction (the filtered file goes to work/filtered/ and is reused);
  2. reports, from the filtered file, the admin boundaries by admin_level: how many
     assemble into areas, how many are cut off by the extract edge (missing members),
     names missing or only in name:xx, level-2 boundaries with and without an ISO code;
  3. counts what the indexer turns into addresses, streets and place nodes, and the
     addresses it drops (a house number without addr:street);
  4. with --overture, counts Overture addresses and division areas inside the extract's
     Geofabrik polygon, for comparison;
  5. for extracts in the US: with --tiger, counts Census TIGER/Line incorporated places,
     census-designated places and governing towns/townships, how many have a same-name
     OSM boundary, and the street segments with address ranges; with --nad, counts
     National Address Database points (needs work/nad/TXT.zip, converted once to
     work/nad/nad.parquet; the zip is then deleted unless PIPELINE_KEEP_DOWNLOADS=1). TIGER files are downloaded as needed into work/tiger/.

Usage:
  .venv/bin/python tools/measure.py [--overture] [--json out.json] FILE.osm.pbf...
  .venv/bin/python tools/measure.py --overture --tiger --nad --urls regions.txt pbf/*.osm.pbf

Polygon URLs come from the Geofabrik URLs found in files given with --urls FILE (any
text, such as a regions list or a compose file) or PIPELINE_URL_SOURCES.
Working files go to work/ next to tools/, or PIPELINE_WORK.
"""

import argparse
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict

import osmium

from common import (
    TIGER_YEAR, duck, filter_extract, human, known_urls, log, norm_place, overture_release,
    place_keys, poly_wkt, prepare_nad, tiger, us_counties,
)


BOUNDARY_KINDS = ("administrative", "place", "postal_code")


# --- Step 1: filter ---------------------------------------------------------------


# --- Step 2 and 3: analyse ----------------------------------------------------------

class Stats:
    def __init__(self):
        self.way_ids = set()
        self.relations = {}  # id -> info dict
        self.assembled = set()  # relation ids that became areas
        self.closed_way_boundaries = Counter()  # (kind, level) from closed ways
        self.addr_nodes = 0
        self.addr_buildings = 0
        self.addr_no_street = 0  # house number but no addr:street: the indexer drops these
        self.addr_place_only = 0  # ... of which have addr:place instead
        self.interpolation = 0
        self.highways_named = 0
        self.highways_ref_only = 0
        self.highways_unnamed = 0
        self.place_nodes = Counter()
        self.place_nodes_unnamed = 0
        self.closed_way_names = []  # names of admin/place boundaries drawn as closed ways


REF_HIGHWAYS = {"motorway", "trunk", "primary", "secondary", "tertiary"}


def has_localised_name(tags):
    return any(t.k.startswith("name:") for t in tags)


def analyse(path):
    s = Stats()
    # The filtered file only holds boundary relations, so assembling every candidate is cheap.
    fp = osmium.FileProcessor(path).with_areas()
    for obj in fp:
        if obj.is_node():
            tags = obj.tags
            if "addr:housenumber" in tags:
                if "addr:street" in tags:
                    s.addr_nodes += 1
                else:
                    s.addr_no_street += 1
                    if "addr:place" in tags:
                        s.addr_place_only += 1
            if "place" in tags:
                if "name" in tags:
                    s.place_nodes[tags["place"]] += 1
                else:
                    s.place_nodes_unnamed += 1
        elif obj.is_way():
            s.way_ids.add(obj.id)
            tags = obj.tags
            if "addr:interpolation" in tags:
                s.interpolation += 1
                continue
            if "addr:housenumber" in tags:
                if "addr:street" in tags:
                    s.addr_buildings += 1
                else:
                    s.addr_no_street += 1
                    if "addr:place" in tags:
                        s.addr_place_only += 1
            hw = tags.get("highway")
            if hw:
                if "name" in tags:
                    s.highways_named += 1
                elif hw in REF_HIGHWAYS and "ref" in tags:
                    s.highways_ref_only += 1
                else:
                    s.highways_unnamed += 1
        elif obj.is_relation():
            tags = obj.tags
            kind = tags.get("boundary")
            if kind not in BOUNDARY_KINDS:
                continue
            s.relations[obj.id] = {
                "kind": kind,
                "level": tags.get("admin_level"),
                "name": tags.get("name"),
                "localised_name": has_localised_name(tags),
                "iso1": tags.get("ISO3166-1:alpha2") or tags.get("ISO3166-1"),
                "iso2": tags.get("ISO3166-2"),
                "place": tags.get("place"),
                "label": any(m.type == "n" and m.role == "label" for m in obj.members),
                "way_members": [m.ref for m in obj.members if m.type == "w"],
            }
        elif obj.is_area():
            kind = obj.tags.get("boundary")
            if kind not in BOUNDARY_KINDS:
                continue
            if obj.from_way():
                s.closed_way_boundaries[(kind, obj.tags.get("admin_level"))] += 1
                if kind != "postal_code" and "name" in obj.tags:
                    s.closed_way_names.append(obj.tags["name"])
            else:
                s.assembled.add(obj.orig_id())
    return s


def summarise(s):
    groups = defaultdict(lambda: Counter())
    countries = []
    no_iso_level2 = []
    for rid, r in s.relations.items():
        key = r["kind"] if r["kind"] != "administrative" else f"admin_level={r['level']}"
        g = groups[key]
        g["relations"] += 1
        missing = sum(1 for w in r["way_members"] if w not in s.way_ids)
        if missing:
            g["cut_off"] += 1
        if rid in s.assembled:
            g["assembled"] += 1
        elif not missing:
            g["failed_complete"] += 1  # all members present, still didn't assemble
        if not r["name"]:
            g["no_name"] += 1
            if r["localised_name"]:
                g["only_name_xx"] += 1
        if r["kind"] == "administrative" and r["level"] != "2":
            if r["place"]:
                g["place_tag"] += 1
            if r["label"]:
                g["label_node"] += 1
            if not r["place"] and not r["label"]:
                g["no_place_hint"] += 1
        if r["kind"] == "administrative" and r["level"] == "2":
            usable = rid in s.assembled and r["iso1"] and r["name"]
            (countries if usable else no_iso_level2).append(
                f"{r['name'] or '?'} ({r['iso1'] or 'no ISO'}, r{rid}"
                + (", cut off" if missing else "")
                + ("" if rid in s.assembled else ", not assembled")
                + ")"
            )

    def level_key(k):
        m = re.match(r"admin_level=(\d+)", k)
        return (0, int(m.group(1))) if m else (1, k)

    return {
        "boundaries": {k: dict(groups[k]) for k in sorted(groups, key=level_key)},
        "closed_way_boundaries": {f"{k}/{l or '-'}": n for (k, l), n in sorted(
            s.closed_way_boundaries.items(), key=lambda x: (x[0][0], str(x[0][1])))},
        "countries_usable": countries,
        "countries_unusable": no_iso_level2,
        "addresses": {
            "nodes": s.addr_nodes,
            "buildings": s.addr_buildings,
            "dropped_no_street": s.addr_no_street,
            "dropped_with_addr_place": s.addr_place_only,
            "interpolation_ways": s.interpolation,
        },
        "highways": {
            "named": s.highways_named,
            "ref_only": s.highways_ref_only,
            "unnamed": s.highways_unnamed,
        },
        "place_nodes": dict(s.place_nodes.most_common()),
        "place_nodes_unnamed": s.place_nodes_unnamed,
        # Names of the local boundaries the indexer has (levels 7-10, boundary=place),
        # for matching against TIGER. Not printed.
        "local_boundary_names": sorted({
            r["name"] for rid, r in s.relations.items()
            if rid in s.assembled and r["name"]
            and (r["kind"] == "place" or r["level"] in ("7", "8", "9", "10"))
        } | set(s.closed_way_names)),
    }


# --- Step 4: Overture -----------------------------------------------------------------


def overture_counts(release, wkt, bounds):
    base = f"s3://overturemaps-us-west-2/release/{release}"
    xmin, ymin, xmax, ymax = bounds
    bbox = (f"bbox.xmin <= {xmax} AND bbox.xmax >= {xmin} "
            f"AND bbox.ymin <= {ymax} AND bbox.ymax >= {ymin}")
    c = duck()
    c.execute(f"CREATE OR REPLACE TEMP TABLE area AS SELECT ST_GeomFromText('{wkt}') AS g")
    addr = c.execute(f"""
        SELECT count(*),
               count(*) FILTER (WHERE street IS NULL OR number IS NULL),
               count(DISTINCT country)
        FROM read_parquet('{base}/theme=addresses/type=address/*'), area
        WHERE {bbox} AND ST_Intersects(geometry, area.g)
    """).fetchone()
    datasets = c.execute(f"""
        SELECT s.dataset, any_value(s.license), count(*) n
        FROM (SELECT unnest(sources) s, geometry, bbox
              FROM read_parquet('{base}/theme=addresses/type=address/*')), area
        WHERE {bbox} AND ST_Intersects(geometry, area.g)
        GROUP BY 1 ORDER BY n DESC LIMIT 8
    """).fetchall()
    divisions = c.execute(f"""
        SELECT subtype, count(*), string_agg(DISTINCT country, ',')
        FROM read_parquet('{base}/theme=divisions/type=division_area/*'), area
        WHERE {bbox} AND ST_Intersects(geometry, area.g)
        GROUP BY 1 ORDER BY 2 DESC
    """).fetchall()
    return {
        "addresses": addr[0],
        "addresses_missing_street_or_number": addr[1],
        "address_sources": [{"dataset": d, "license": l, "count": n} for d, l, n in datasets],
        "division_areas": {st: {"count": n, "countries": cc} for st, n, cc in divisions},
    }


# --- US sources: TIGER/Line and the National Address Database --------------------------


def tiger_counts(wkt, counties, osm_names):
    """Boundaries and address ranges TIGER has inside the polygon, against OSM's boundaries."""
    c = duck()
    states = sorted({sf for _, sf, _ in counties})
    area = f"ST_GeomFromText('{wkt}')"
    places = []  # (kind, name)
    for sf in states:
        # Incorporated places (CLASSFP C*), census-designated places (U*: unincorporated communities).
        places += c.execute(f"""
            SELECT CASE WHEN CLASSFP LIKE 'C%' THEN 'incorporated place' ELSE 'census-designated place' END, NAME
            FROM ST_Read('{tiger("PLACE", sf)}')
            WHERE (CLASSFP LIKE 'C%' OR CLASSFP LIKE 'U%') AND ST_Intersects(geom, {area})
        """).fetchall()
        # County subdivisions with their own active government (towns, townships), not
        # those that only duplicate an incorporated place (FUNCSTAT F).
        places += c.execute(f"""
            SELECT 'town/township (county subdivision)', NAME
            FROM ST_Read('{tiger("COUSUB", sf)}')
            WHERE FUNCSTAT = 'A' AND CLASSFP NOT LIKE 'C%' AND ST_Intersects(geom, {area})
        """).fetchall()
    osm = {norm_place(n) for n in osm_names}
    kinds = {}
    for kind, name in places:
        k = kinds.setdefault(kind, {"count": 0, "in_osm": 0, "missing_examples": []})
        k["count"] += 1
        if place_keys(name) & osm:
            k["in_osm"] += 1
        elif len(k["missing_examples"]) < 6:
            k["missing_examples"].append(name)

    # ADDRFEAT only holds street segments that have address ranges.
    segs = 0
    for geoid, _, _ in counties:
        segs += c.execute(f"""
            SELECT count(*) FROM ST_Read('{tiger("ADDRFEAT", geoid)}') WHERE ST_Intersects(geom, {area})
        """).fetchone()[0]
    return {
        "states": sorted({st for _, _, st in counties}),
        "counties": len(counties),
        "places": kinds,
        "address_range_segments": segs,
    }


def nad_counts(wkt, bounds):
    c = duck()
    xmin, ymin, xmax, ymax = bounds
    where = (f"lon BETWEEN {xmin} AND {xmax} AND lat BETWEEN {ymin} AND {ymax} "
             f"AND ST_Intersects(ST_Point(lon, lat), ST_GeomFromText('{wkt}'))")
    src = f"read_parquet('{prepare_nad()}')"
    total, incomplete = c.execute(
        f"SELECT count(*), count(*) FILTER (WHERE street IS NULL OR number IS NULL) FROM {src} WHERE {where}"
    ).fetchone()
    by_state = c.execute(f"SELECT state, count(*) FROM {src} WHERE {where} GROUP BY 1 ORDER BY 2 DESC").fetchall()
    placement = c.execute(
        f"SELECT coalesce(placement, '?'), count(*) FROM {src} WHERE {where} GROUP BY 1 ORDER BY 2 DESC LIMIT 6"
    ).fetchall()
    sources = c.execute(
        f"SELECT source, count(*) FROM {src} WHERE {where} GROUP BY 1 ORDER BY 2 DESC LIMIT 8"
    ).fetchall()
    return {"addresses": total, "missing_street_or_number": incomplete,
            "by_state": dict(by_state), "placement": dict(placement), "sources": dict(sources)}


# --- Report ------------------------------------------------------------------------

def print_report(name, r):
    print(f"\n=== {name} ===")
    print(f"size: {human(r['size'])} -> filtered {human(r['filtered_size'])} "
          f"({100 * r['filtered_size'] / r['size']:.0f}%)")
    a = r["summary"]["addresses"]
    print(f"addresses indexed: {a['nodes'] + a['buildings']:,} "
          f"({a['nodes']:,} nodes, {a['buildings']:,} buildings), "
          f"{a['interpolation_ways']:,} interpolation ways")
    print(f"addresses dropped (no addr:street): {a['dropped_no_street']:,} "
          f"({a['dropped_with_addr_place']:,} with addr:place)")
    h = r["summary"]["highways"]
    print(f"highways: {h['named']:,} named, {h['ref_only']:,} ref only, {h['unnamed']:,} unnamed (skipped)")
    pn = r["summary"]["place_nodes"]
    print("place nodes: " + ", ".join(f"{k} {v:,}" for k, v in list(pn.items())[:8])
          + f"; unnamed {r['summary']['place_nodes_unnamed']:,}")
    print("countries usable by the indexer: " + ("; ".join(r["summary"]["countries_usable"]) or "NONE"))
    if r["summary"]["countries_unusable"]:
        print("level-2 boundaries it can't use: " + "; ".join(r["summary"]["countries_unusable"]))
    print("boundary relations:")
    cols = ["relations", "assembled", "cut_off", "failed_complete", "no_name", "only_name_xx",
            "place_tag", "label_node", "no_place_hint"]
    print("  " + f"{'':18}" + "".join(f"{c:>16}" for c in cols))
    for k, g in r["summary"]["boundaries"].items():
        print("  " + f"{k:18}" + "".join(f"{g.get(c, 0):>16,}" for c in cols))
    if r["summary"]["closed_way_boundaries"]:
        print("boundaries as closed ways: " + ", ".join(
            f"{k} {v:,}" for k, v in r["summary"]["closed_way_boundaries"].items()))
    o = r.get("overture")
    if o and "error" in o:
        print(f"overture: {o['error']}")
    elif o:
        osm = a["nodes"] + a["buildings"]
        print(f"overture {o['release']}: {o['addresses']:,} addresses in the extract polygon "
              f"(OSM {osm:,}; {o['addresses_missing_street_or_number']:,} lack street or number)")
        for d in o["address_sources"]:
            print(f"  source {d['dataset']}: {d['count']:,} ({d['license']})")
        print("  division areas: " + ", ".join(
            f"{st} {v['count']:,} [{v['countries']}]" for st, v in o["division_areas"].items()))
    t = r.get("tiger")
    if t and "error" in t:
        print(f"tiger: {t['error']}")
    elif t:
        print(f"tiger {TIGER_YEAR}: {', '.join(t['states'])}; {t['counties']} counties; "
              f"{t['address_range_segments']:,} street segments with address ranges "
              f"(OSM: {r['summary']['highways']['named']:,} named highway ways)")
        for kind, k in t["places"].items():
            pct = 100 * k["in_osm"] / k["count"] if k["count"] else 0
            print(f"  {kind}: {k['count']:,}, {k['in_osm']:,} ({pct:.0f}%) with a same-name OSM boundary"
                  + (f"; missing e.g. {', '.join(k['missing_examples'])}" if k["missing_examples"] else ""))
    n = r.get("nad")
    if n and "error" in n:
        print(f"nad: {n['error']}")
    elif n:
        print(f"nad: {n['addresses']:,} addresses ({n['missing_street_or_number']:,} lack street or number); "
              + ", ".join(f"{k} {v:,}" for k, v in n["by_state"].items()))
        print("  placement: " + ", ".join(f"{k} {v:,}" for k, v in n["placement"].items()))
        print("  sources: " + ", ".join(f"{k} {v:,}" for k, v in n["sources"].items()))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="+")
    ap.add_argument("--overture", action="store_true", help="compare with Overture inside each extract polygon")
    ap.add_argument("--tiger", action="store_true", help="compare US extracts with Census TIGER/Line")
    ap.add_argument("--nad", action="store_true", help="compare US extracts with the National Address Database")
    ap.add_argument("--urls", action="append", help="extra file listing Geofabrik URLs")
    ap.add_argument("--json", help="also write the full results here")
    args = ap.parse_args()

    need_poly = args.overture or args.tiger or args.nad
    urls = known_urls(args.urls) if need_poly else {}
    release = None
    results = {}

    def section(r, key, fn):
        try:
            r[key] = fn()
        except Exception as e:  # keep going with the other sections and extracts
            r[key] = {"error": f"{type(e).__name__}: {e}"}

    for f in args.files:
        name = os.path.basename(f)
        log(f"{name}:")
        t = time.time()
        filt = filter_extract(f)
        log("  analysing ...")
        r = {"size": os.path.getsize(f), "filtered_size": os.path.getsize(filt),
             "summary": summarise(analyse(filt))}
        if need_poly:
            if name not in urls:
                r["error"] = f"no Geofabrik URL known for {name}; pass --urls"
            else:
                wkt, bounds = poly_wkt(urls[name])
                counties = []
                if args.tiger or args.nad:
                    log("  finding US counties ...")
                    counties = us_counties(wkt)
                if args.overture:
                    release = release or overture_release()
                    log(f"  querying Overture {release} ...")
                    section(r, "overture", lambda: {"release": release, **overture_counts(release, wkt, bounds)})
                if args.tiger and counties:
                    log(f"  querying TIGER ({len(counties)} counties) ...")
                    section(r, "tiger", lambda: tiger_counts(wkt, counties, r["summary"]["local_boundary_names"]))
                if args.nad and counties:
                    log("  querying NAD ...")
                    section(r, "nad", lambda: nad_counts(wkt, bounds))
        log(f"  done in {time.time() - t:.0f}s")
        results[name] = r
        print_report(name, r)
        sys.stdout.flush()
    if args.json:
        with open(args.json, "w") as out:
            json.dump(results, out, indent=1)


if __name__ == "__main__":
    main()
