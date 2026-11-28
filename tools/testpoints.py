#!/usr/bin/env python3
"""Build test points with known answers for scoring a traccar-geocoder index.

Points are real addresses inside each extract's Geofabrik polygon, sampled from up to
three sources so that both what OSM already has and what other sources could add get
tested:
  osm       address nodes and buildings in the extract (filtered copy in work/filtered/);
  overture  Overture Maps addresses;
  nad       National Address Database points (US; needs work/nad/nad.parquet, see measure.py).

Each point records its source address (number, street and the postal city or town the
address uses) and the areas it lies in, as lists of acceptable names:
  country_code, state, county, city  from Overture divisions (country, region, county,
                                     locality/localadmin), everywhere;
  and, in the US, from Census TIGER/Line: state, county, and as city the incorporated
  place, census-designated place or governing town/township containing the point;
  within                             every containing area's name, at any level, so an
                                     answer naming a real but different level (a borough
                                     for a city) is told apart from a wrong place.

Names are each area's primary (local) name plus its names in the languages from
--languages or PIPELINE_NAME_LANGUAGES (comma-separated codes, or "all"; default en),
and, unless --no-local-names or PIPELINE_LOCAL_NAMES=0, in the official languages of
its country (Unicode CLDR), so Jerusalem is accepted in Hebrew, Arabic and English.

Usage:
  .venv/bin/python tools/testpoints.py --urls regions.txt [--n 1500] [--seed 1] [--languages en,de] EXTRACT.osm.pbf...

Writes work/tests/<extract>.jsonl (one JSON object per point), reused by evaluate.py.
The sources' own addresses are test answers: when the pipeline merges a source, hold
these points out of it, or address scores for that source become circular.
"""

import argparse
import csv
import json
import os
import random
from collections import Counter

import osmium

from common import (
    WORK, duck, filter_extract, known_urls, log, official_languages, overture_release, poly_wkt, tiger,
    us_counties,
)
from common import NAD_PARQUET


def osm_sample(path, n, seed):
    """Reservoir sample of addresses the indexer reads: (id, lon, lat, number, street, city)."""
    rng = random.Random(seed)
    sample, seen = [], 0
    fp = osmium.FileProcessor(path).with_locations()
    for obj in fp:
        if obj.is_relation():
            break
        tags = obj.tags
        if "addr:housenumber" not in tags or "addr:street" not in tags:
            continue
        if obj.is_node():
            lon, lat, oid = obj.location.lon, obj.location.lat, f"n{obj.id}"
        elif obj.is_way():
            locs = [nd.location for nd in obj.nodes if nd.location.valid()]
            if not locs:
                continue
            lon = sum(l.lon for l in locs) / len(locs)
            lat = sum(l.lat for l in locs) / len(locs)
            oid = f"w{obj.id}"
        else:
            continue
        item = (oid, lon, lat, tags["addr:housenumber"], tags["addr:street"], tags.get("addr:city"))
        seen += 1
        if len(sample) < n:
            sample.append(item)
        else:
            j = rng.randrange(seen)
            if j < n:
                sample[j] = item
    return sample


def bbox_filter(bounds, prefix="bbox."):
    xmin, ymin, xmax, ymax = bounds
    return (f"{prefix}xmin <= {xmax} AND {prefix}xmax >= {xmin} "
            f"AND {prefix}ymin <= {ymax} AND {prefix}ymax >= {ymin}")


def overture_sample(release, wkt, bounds, n, seed):
    base = f"s3://overturemaps-us-west-2/release/{release}"
    return duck().execute(f"""
        SELECT * FROM (
            SELECT 'o' || id, ST_X(geometry), ST_Y(geometry), number, street, postal_city
            FROM read_parquet('{base}/theme=addresses/type=address/*')
            WHERE {bbox_filter(bounds)} AND number IS NOT NULL AND street IS NOT NULL
              AND ST_Intersects(geometry, ST_GeomFromText('{wkt}'))
        ) USING SAMPLE reservoir({n} ROWS) REPEATABLE ({seed})
    """).fetchall()


def nad_sample(wkt, bounds, n, seed):
    xmin, ymin, xmax, ymax = bounds
    return duck().execute(f"""
        SELECT * FROM (
            SELECT 'nad:' || lon || ',' || lat || ':' || number, lon, lat, number, street,
                   coalesce(nullif(postal_city, 'Not stated'), municipality)
            FROM read_parquet('{NAD_PARQUET}')
            WHERE lon BETWEEN {xmin} AND {xmax} AND lat BETWEEN {ymin} AND {ymax}
              AND number IS NOT NULL AND street IS NOT NULL
              AND ST_Intersects(ST_Point(lon, lat), ST_GeomFromText('{wkt}'))
        ) USING SAMPLE reservoir({n} ROWS) REPEATABLE ({seed})
    """).fetchall()


# Languages whose names are kept beside the primary (local) name of each area, as
# acceptable answers: comma-separated codes, or "all". --languages overrides it.
NAME_LANGUAGES = os.environ.get("PIPELINE_NAME_LANGUAGES", "en")
# Also keep each area's names in its country's official languages (national or regional,
# from Unicode CLDR), e.g. Arabic as well as Hebrew in Israel. On unless set to 0;
# --no-local-names turns it off.
LOCAL_NAMES = os.environ.get("PIPELINE_LOCAL_NAMES", "1").lower() not in ("0", "false", "no")

_official = None


def pick_names(primary, common, country):
    """Acceptable names of an area: its primary name, then its names in NAME_LANGUAGES and,
    with LOCAL_NAMES, in its country's official languages."""
    global _official
    common = common or {}
    langs = [x.strip() for x in NAME_LANGUAGES.split(",") if x.strip()]
    if "all" in langs:
        wanted = list(common)
    else:
        wanted = list(langs)
        if LOCAL_NAMES and country:
            if _official is None:
                _official = official_languages()
            wanted += sorted(_official.get(country.upper(), set()) - set(wanted))
    names = [primary] + [common.get(lang) for lang in wanted]
    out = []
    for n in names:
        if n and n not in out:
            out.append(n)
    return out


# How Overture's codes for territories without an ISO 3166-1 code of their own are
# scored: data/territories.csv (instructions inside), or --territories / PIPELINE_TERRITORIES.
TERRITORIES_FILE = os.environ.get("PIPELINE_TERRITORIES") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "territories.csv")
TERRITORIES = {}  # overture code -> (expected ISO code or None, [codes reported as disputed])


def load_territories(path):
    rows = [line for line in open(path, encoding="utf-8") if line.strip() and not line.lstrip().startswith("#")]
    table = {}
    for row in csv.DictReader(rows):
        code = (row.get("overture_code") or "").strip().lower()
        if not code:
            continue
        iso = (row.get("iso_code") or "").strip().lower() or None
        also = [x.strip().lower() for x in (row.get("also_answers") or "").split("|") if x.strip()]
        table[code] = (iso, also)
    return table

FIELD_OF_SUBTYPE = {"country": "country", "region": "state", "county": "county",
                    "locality": "city", "localadmin": "city"}


def overture_truth(release, bounds):
    """Per point id: {field: [names]} from the smallest containing Overture area per field,
    and 'within': the names of every containing area, at any level."""
    base = f"s3://overturemaps-us-west-2/release/{release}"
    rows = duck().execute(f"""
        SELECT p.id, d.subtype, d.country, ST_Area(d.geometry), d.names."primary", d.names.common
        FROM pts p JOIN read_parquet('{base}/theme=divisions/type=division_area/*') d
          ON {bbox_filter(bounds, 'd.bbox.')} AND ST_Intersects(d.geometry, ST_Point(p.lon, p.lat))
    """).fetchall()
    best = {}
    truth = {}
    for pid, subtype, country, size, primary, common in rows:
        names = pick_names(primary, common, country)
        t = truth.setdefault(pid, {"within": []})
        t["within"] += [x for x in names if x not in t["within"]]
        field = FIELD_OF_SUBTYPE.get(subtype)
        if field and size < best.get((pid, field), float("inf")):
            best[(pid, field)] = size
            t[field] = names
            if field == "country":
                code = country.lower() if country else None
                iso, claimants = TERRITORIES.get(code, (code, []))
                t["country_code"] = [iso] if iso else []
                if claimants:
                    t["country_disputed"] = claimants
                else:
                    t.pop("country_disputed", None)
    return truth


def tiger_truth(counties):
    """Per point id: state, county, city (place or governing town) names from TIGER."""
    c = duck()
    states = sorted({sf for _, sf, _ in counties})
    truth = {}

    def add(rows, field, detail=None):
        for pid, *vals in rows:
            t = truth.setdefault(pid, {})
            t.setdefault(field, [])
            for v in vals[:-1] if detail else vals:
                if v and v not in t[field]:
                    t[field].append(v)
            if detail:
                t.setdefault("city_detail", []).append(f"{vals[0]} ({vals[-1]})")

    add(c.execute(f"""
        SELECT p.id, s.NAME FROM pts p JOIN ST_Read('{tiger("STATE", "us")}') s
        ON ST_Intersects(s.geom, ST_Point(p.lon, p.lat))
    """).fetchall(), "state")
    add(c.execute(f"""
        SELECT p.id, co.NAMELSAD, co.NAME FROM pts p JOIN ST_Read('{tiger("COUNTY", "us")}') co
        ON ST_Intersects(co.geom, ST_Point(p.lon, p.lat))
    """).fetchall(), "county")
    for sf in states:
        add(c.execute(f"""
            SELECT p.id, pl.NAME,
                   CASE WHEN pl.CLASSFP LIKE 'C%' THEN 'incorporated place' ELSE 'census-designated place' END
            FROM pts p JOIN ST_Read('{tiger("PLACE", sf)}') pl
            ON (pl.CLASSFP LIKE 'C%' OR pl.CLASSFP LIKE 'U%') AND ST_Intersects(pl.geom, ST_Point(p.lon, p.lat))
        """).fetchall(), "city", detail=True)
        add(c.execute(f"""
            SELECT p.id, cs.NAME, 'town/township'
            FROM pts p JOIN ST_Read('{tiger("COUSUB", sf)}') cs
            ON cs.FUNCSTAT = 'A' AND cs.CLASSFP NOT LIKE 'C%' AND ST_Intersects(cs.geom, ST_Point(p.lon, p.lat))
        """).fetchall(), "city", detail=True)
    for t in truth.values():
        t["country_code"] = ["us"]
        t["within"] = [x for f in ("state", "county", "city") for x in t.get(f, [])]
    return truth


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="+")
    ap.add_argument("--urls", action="append", help="file listing the extracts' Geofabrik URLs")
    ap.add_argument("--n", type=int, default=1500, help="points per extract, split between sources (default 1500)")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--languages", help="name languages kept besides the local name, comma-separated "
                    "or 'all' (default PIPELINE_NAME_LANGUAGES, else en)")
    ap.add_argument("--territories", help=f"territory scoring table (default {TERRITORIES_FILE})")
    ap.add_argument("--no-local-names", action="store_true",
                    help="don't add names in each country's official languages (PIPELINE_LOCAL_NAMES=0)")
    args = ap.parse_args()
    global NAME_LANGUAGES, LOCAL_NAMES, TERRITORIES
    territories = args.territories or TERRITORIES_FILE
    TERRITORIES = load_territories(territories) if os.path.exists(territories) else {}
    log(f"territories: {len(TERRITORIES)} from {territories}" if TERRITORIES else "territories: none")
    if args.languages:
        NAME_LANGUAGES = args.languages
    if args.no_local_names:
        LOCAL_NAMES = False

    urls = known_urls(args.urls)
    release = overture_release()
    out_dir = os.path.join(WORK, "tests")
    os.makedirs(out_dir, exist_ok=True)
    for f in args.files:
        name = os.path.basename(f)
        if name not in urls:
            log(f"{name}: no Geofabrik URL known; pass --urls")
            continue
        log(f"{name}:")
        wkt, bounds = poly_wkt(urls[name])
        counties = us_counties(wkt)
        sources = ["osm", "overture"] + (["nad"] if counties and os.path.exists(NAD_PARQUET) else [])
        per = args.n // len(sources)

        points = []
        log("  sampling OSM addresses ...")
        points += [("osm", *p) for p in osm_sample(filter_extract(f), per, args.seed)]
        log(f"  sampling Overture {release} addresses ...")
        points += [("overture", *p) for p in overture_sample(release, wkt, bounds, per, args.seed)]
        if "nad" in sources:
            log("  sampling NAD addresses ...")
            points += [("nad", *p) for p in nad_sample(wkt, bounds, per, args.seed)]
        # Top up from OSM when another source has too few points here.
        if len(points) < args.n:
            extra = osm_sample(filter_extract(f), per + args.n - len(points), args.seed + 1)
            have = {p[1] for p in points}
            points += [("osm", *p) for p in extra if p[0] not in have][: args.n - len(points)]

        # Keep only points in countries the extract has OSM data for: an extract's polygon
        # reaches past its borders, where other sources have addresses the index lacks.
        c = duck()
        c.execute("CREATE OR REPLACE TEMP TABLE pts (id VARCHAR, lon DOUBLE, lat DOUBLE)")
        c.executemany("INSERT INTO pts VALUES (?, ?, ?)", [(p[1], p[2], p[3]) for p in points])
        log("  finding Overture areas ...")
        truth = overture_truth(release, bounds)
        if counties:
            log(f"  finding TIGER areas ({len(counties)} counties) ...")
            # TIGER replaces Overture for the fields it has; Overture localities stay as
            # extra acceptable city names.
            for pid, t in tiger_truth(counties).items():
                base = truth.setdefault(pid, {})
                overture_city = base.get("city", [])
                overture_within = base.get("within", [])
                base.update(t)
                base["within"] = overture_within
                base["city"] = t.get("city", []) + [x for x in overture_city if x not in t.get("city", [])]
                base["within"] = t["within"] + [x for x in overture_within if x not in t["within"]]

        def country_of(pid):
            return tuple(truth.get(pid, {}).get("country_code") or ())
        osm_countries = Counter(country_of(p[1]) for p in points if p[0] == "osm")
        osm_total = sum(osm_countries.values()) or 1
        covered = {cc for cc, n in osm_countries.items() if cc and n / osm_total >= 0.02}
        dropped = Counter(p[0] for p in points if p[0] != "osm" and country_of(p[1]) not in covered)
        if dropped:
            log("  dropping points outside the extract's countries: "
                + ", ".join(f"{src} {n}" for src, n in dropped.items()))
            points = [p for p in points if p[0] == "osm" or country_of(p[1]) in covered]

        out = os.path.join(out_dir, name.replace("-latest.osm.pbf", "") + ".jsonl")
        with open(out, "w") as fh:
            for src, pid, lon, lat, number, street, city in points:
                fh.write(json.dumps({
                    "id": pid, "source": src, "lat": round(lat, 7), "lon": round(lon, 7),
                    "address": {"number": number, "street": street, "city": city},
                    "truth": truth.get(pid, {}),
                }, ensure_ascii=False) + "\n")
        counts = {src: sum(1 for p in points if p[0] == src) for src in sources}
        log(f"  wrote {len(points)} points to {out}: " + ", ".join(f"{src} {n}" for src, n in counts.items()))


if __name__ == "__main__":
    main()
