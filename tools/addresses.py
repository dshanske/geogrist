#!/usr/bin/env python3
"""The "addresses" stage: addresses the extract lacks, in a separate file.

Writes addresses-<extract>.osm.pbf next to the extract (the indexer reads address
points from every input file). It adds:

1. OSM addresses the indexer drops: a house number with addr:place but no addr:street
   (common in villages, e.g. Bulgaria) is written again with the place as its street.

2. Addresses from other sources, in the order given (address_sources), inside the
   extract's polygon:
     nad       US National Address Database (work/nad/nad.parquet, see common.prepare_nad);
     overture  Overture Maps addresses (cached per release in work/cache/);
     tiger     US Census TIGER/Line address ranges, as addr:interpolation ways, only for
               street segments with no accepted address on the same street nearby
               (see interpolation.py). Give it last.
   An address is added only if no address already accepted (OSM first, then earlier
   sources) has the same house number and street within about 50 m, and only once per
   source. Its street takes the spelling of a nearby OSM street with the same normalized
   name; otherwise an all-capitals name is put in title case.

   Imported addresses carry no addr:city unless address_city = "source": the server
   answers a matched address point's addr:city as the city, overriding the boundaries.
   With "source", placeholders such as "Unincorporated" are dropped.

   address_exclude_licenses drops source records by license (Overture's per-record
   license). By default it is ["LicenseRef-Proprietary"]: records whose source's terms
   aren't an open licence, which an index offered under the ODbL can't carry. Set it to
   [] to keep them (a server only you use). The NAD is public domain.

   Next to the output, addresses-<extract>.osm.pbf.json lists what was added per source
   dataset and licence ("credits"), for attribution.

For testing, --holdout TESTS.jsonl leaves out the source records that test points were
sampled from, so scores measure coverage gained rather than the test answers themselves.

  addresses.py EXTRACT.osm.pbf --url GEOFABRIK_URL [--sources nad,overture] [--holdout F]...
"""

import argparse
import csv
import json
import os
import re
import time

import osmium

from common import NAD_PARQUET, WORK, duck, log, overture_release, poly_wkt, prepare_nad, us_counties

ID_BASE = 2 * 10 ** 15          # boundaries.py uses 10^15
DEFAULT_EXCLUDED_LICENSES = ["LicenseRef-Proprietary"]
NEAR = 0.00045                  # degrees of latitude (~50 m); longitude scaled by latitude
CACHE_VERSION = 1
# Values sources put in the city field that are not a place.
JUNK_CITY = r"^(unincorporated|not stated|unknown|none|n/?a|null|-+)$"

# Street words compared in one form, so "N MAIN ST" matches "North Main Street": USPS
# suffix abbreviations (Publication 28, as TIGER and the NAD write them), directions,
# ordinals and a few common words.
STREET_WORDS = {
    "alley": "aly", "annex": "anx", "arcade": "arc", "avenue": "ave", "av": "ave", "bayou": "byu",
    "beach": "bch", "bend": "bnd", "bluff": "blf", "boulevard": "blvd", "branch": "br", "bridge": "brg",
    "brook": "brk", "bypass": "byp", "canyon": "cyn", "causeway": "cswy", "center": "ctr", "centre": "ctr",
    "circle": "cir", "cliff": "clf", "common": "cmn", "corner": "cor", "court": "ct", "cove": "cv",
    "creek": "crk", "crescent": "cres", "crest": "crst", "crossing": "xing", "drive": "dr",
    "estates": "ests", "expressway": "expy", "extension": "ext", "falls": "fls", "ferry": "fry",
    "field": "fld", "fields": "flds", "ford": "frd", "forest": "frst", "fork": "frk", "freeway": "fwy",
    "garden": "gdn", "gardens": "gdns", "gateway": "gtwy", "glen": "gln", "green": "grn", "grove": "grv",
    "harbor": "hbr", "haven": "hvn", "heights": "hts", "highway": "hwy", "hill": "hl", "hills": "hls",
    "hollow": "holw", "island": "is", "junction": "jct", "knoll": "knl", "lake": "lk", "lakes": "lks",
    "landing": "lndg", "lane": "ln", "lodge": "ldg", "manor": "mnr", "meadow": "mdw", "meadows": "mdws",
    "mill": "ml", "mills": "mls", "mountain": "mtn", "orchard": "orch", "oval": "ovl", "parkway": "pkwy",
    "pkwy": "pkwy", "place": "pl", "plaza": "plz", "point": "pt", "pointe": "pt", "port": "prt",
    "ridge": "rdg", "river": "riv", "road": "rd", "route": "rte", "shore": "shr", "shores": "shrs",
    "spring": "spg", "springs": "spgs", "square": "sq", "station": "sta", "street": "st", "summit": "smt",
    "terrace": "ter", "trace": "trce", "trail": "trl", "turnpike": "tpke", "valley": "vly", "view": "vw",
    "village": "vlg", "vista": "vis", "mount": "mt", "saint": "st", "fort": "ft",
    "north": "n", "south": "s", "east": "e", "west": "w", "northeast": "ne", "northwest": "nw",
    "southeast": "se", "southwest": "sw", "straße": "str", "strasse": "str",
    "first": "1st", "second": "2nd", "third": "3rd", "fourth": "4th", "fifth": "5th", "sixth": "6th",
    "seventh": "7th", "eighth": "8th", "ninth": "9th", "tenth": "10th", "eleventh": "11th",
    "twelfth": "12th", "thirteenth": "13th", "fourteenth": "14th", "fifteenth": "15th",
    "sixteenth": "16th", "seventeenth": "17th", "eighteenth": "18th", "nineteenth": "19th",
    "twentieth": "20th",
}


def sql_macros(c):
    pairs = ", ".join(f"'{k}': '{v}'" for k, v in STREET_WORDS.items())
    c.execute(f"""
        CREATE OR REPLACE MACRO norm_street(s) AS array_to_string(list_transform(
            list_filter(string_split(regexp_replace(regexp_replace(lower(strip_accents(coalesce(s, ''))),
                        '[''’]', '', 'g'), '[[:punct:][:space:]]+', ' ', 'g'), ' '), lambda w: w <> ''),
            lambda w: coalesce(MAP {{{pairs}}}[w], w)), ' ')
    """)
    c.execute("""CREATE OR REPLACE MACRO norm_number(s) AS
                 regexp_replace(lower(coalesce(s, '')), '[[:punct:][:space:]]+', '', 'g')""")
    # Grid cells (~1 km) a point's 50 m box touches, so near pairs share a cell.
    c.execute(f"""
        CREATE OR REPLACE MACRO near_cells(lon, lat) AS list_distinct([
            [floor((lon - {NEAR} * 1.6) * 100), floor((lat - {NEAR}) * 100)],
            [floor((lon - {NEAR} * 1.6) * 100), floor((lat + {NEAR}) * 100)],
            [floor((lon + {NEAR} * 1.6) * 100), floor((lat - {NEAR}) * 100)],
            [floor((lon + {NEAR} * 1.6) * 100), floor((lat + {NEAR}) * 100)]])
    """)


# --- OSM -----------------------------------------------------------------------------

def osm_tables(path):
    """CSV files of the extract's addresses, addr:place-only addresses and street vertices.
    Cached next to the filtered extract."""
    base = os.path.join(WORK, "cache", os.path.basename(path))
    files = {k: f"{base}.{k}.csv" for k in ("addr", "placeaddr", "streets")}
    stamp = f"{base}.addresses.json"
    if os.path.exists(stamp) and os.path.getmtime(stamp) >= os.path.getmtime(path):
        with open(stamp) as fh:
            if json.load(fh).get("version") == CACHE_VERSION:
                return files
    log(f"    reading addresses of {os.path.basename(path)} ...")
    os.makedirs(os.path.dirname(base), exist_ok=True)
    out = {k: open(f + ".tmp", "w", newline="") for k, f in files.items()}
    w = {k: csv.writer(fh) for k, fh in out.items()}
    w["addr"].writerow(["number", "street", "lon", "lat"])
    w["placeaddr"].writerow(["number", "street", "city", "postcode", "lon", "lat"])
    w["streets"].writerow(["name", "lon", "lat"])
    for obj in osmium.FileProcessor(path).with_locations():
        if obj.is_relation():
            break
        t = obj.tags
        if obj.is_way() and "highway" in t and "name" in t:
            locs = [n.location for n in obj.nodes if n.location.valid()]
            for loc in locs[::4] + locs[-1:]:
                w["streets"].writerow([t["name"], loc.lon, loc.lat])
        if "addr:housenumber" not in t:
            continue
        if obj.is_node():
            lon, lat = obj.location.lon, obj.location.lat
        elif obj.is_way():
            locs = [n.location for n in obj.nodes if n.location.valid()]
            if not locs:
                continue
            lon, lat = sum(l.lon for l in locs) / len(locs), sum(l.lat for l in locs) / len(locs)
        else:
            continue
        if "addr:street" in t:
            w["addr"].writerow([t["addr:housenumber"], t["addr:street"], lon, lat])
        elif "addr:place" in t:
            w["placeaddr"].writerow([t["addr:housenumber"], t["addr:place"], t.get("addr:city"),
                                     t.get("addr:postcode"), lon, lat])
    for k, fh in out.items():
        fh.close()
        os.replace(files[k] + ".tmp", files[k])
    with open(stamp, "w") as fh:
        json.dump({"version": CACHE_VERSION}, fh)
    return files


# --- Sources -------------------------------------------------------------------------

def overture_addresses(name, wkt, bounds, release):
    """Parquet of Overture addresses inside the polygon, cached per extract and release."""
    path = os.path.join(WORK, "cache", f"overture-addresses-{name}-{release}-v2.parquet")
    if os.path.exists(path):
        return path
    log(f"    fetching Overture {release} addresses ...")
    xmin, ymin, xmax, ymax = bounds
    base = f"s3://overturemaps-us-west-2/release/{release}/theme=addresses/type=address/*"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    duck().execute(f"""
        COPY (
            SELECT 'o' || id AS id, number, street, postal_city AS city, postcode,
                   ST_X(geometry) AS lon, ST_Y(geometry) AS lat, sources[1].license AS license,
                   sources[1].dataset AS dataset
            FROM read_parquet('{base}')
            WHERE bbox.xmin <= {xmax} AND bbox.xmax >= {xmin} AND bbox.ymin <= {ymax} AND bbox.ymax >= {ymin}
              AND number IS NOT NULL AND street IS NOT NULL
              AND ST_Intersects(geometry, ST_GeomFromText('{wkt}'))
        ) TO '{path}.part' (FORMAT parquet)
    """)
    os.replace(path + ".part", path)
    return path


def source_query(source, name, wkt, bounds, release):
    """SQL selecting id, number, street, city, postcode, lon, lat, license, dataset from a source."""
    xmin, ymin, xmax, ymax = bounds
    if source == "overture":
        return f"SELECT * FROM read_parquet('{overture_addresses(name, wkt, bounds, release)}')"
    if source == "nad":
        return f"""
            SELECT 'nad:' || lon || ',' || lat || ':' || number AS id, number, street,
                   coalesce(nullif(postal_city, 'Not stated'), municipality) AS city, postcode,
                   lon, lat, 'LicenseRef-Public-Domain-US' AS license, 'National Address Database (US DOT, not via Overture)' AS dataset
            FROM read_parquet('{prepare_nad()}')
            WHERE lon BETWEEN {xmin} AND {xmax} AND lat BETWEEN {ymin} AND {ymax}
              AND number IS NOT NULL AND street IS NOT NULL
              AND ST_Intersects(ST_Point(lon, lat), ST_GeomFromText('{wkt}'))
        """
    raise SystemExit(f"unknown address source {source!r}; known: nad, overture, tiger")


def holdout_ids(paths):
    ids = set()
    for p in paths or []:
        with open(p) as fh:
            for line in fh:
                if line.strip():
                    pt = json.loads(line)
                    if pt.get("source") != "osm":
                        ids.add(pt["id"])
    return ids


# --- Street names ----------------------------------------------------------------------

ORDINAL = re.compile(r"\b(\d+)(St|Nd|Rd|Th)\b")
SMALL = {"Of", "The", "And", "De", "La", "Du", "Del"}


def tidy_street(name):
    """Title case for all-capitals names: 'N MAIN ST' -> 'N Main St', '1ST AVE' -> '1st Ave'."""
    if not name or not name.isupper():
        return name
    words = name.title().split(" ")
    words = [w.lower() if i and w in SMALL else w for i, w in enumerate(words)]
    return ORDINAL.sub(lambda m: m.group(1) + m.group(2).lower(), " ".join(words))


# --- The stage -------------------------------------------------------------------------

def make_addresses(extract, url, settings, out=None):
    """Build addresses-<extract name>.osm.pbf; returns its path, or None if nothing to add."""
    name = os.path.basename(extract).replace("-latest.osm.pbf", "").replace(".osm.pbf", "")
    out = out or os.path.join(WORK, "addresses", "addresses-" + os.path.basename(extract))
    os.makedirs(os.path.dirname(out), exist_ok=True)
    t0 = time.time()
    log(f"    addresses for {os.path.basename(extract)}:")
    wkt, bounds = poly_wkt(url)
    files = osm_tables(extract)
    c = duck()
    sql_macros(c)

    c.execute(f"""
        CREATE OR REPLACE TEMP TABLE accepted AS
        SELECT norm_number(number) AS kn, norm_street(street) AS ks, lon, lat
        FROM read_csv('{files['addr']}', header = true, delim = ',', quote = '"', escape = '"', auto_detect = false,
                      columns = {{'number': 'VARCHAR', 'street': 'VARCHAR', 'lon': 'DOUBLE', 'lat': 'DOUBLE'}})
    """)
    log(f"      OSM: {c.execute('SELECT count(*) FROM accepted').fetchone()[0]:,} addresses")
    c.execute(f"""
        CREATE OR REPLACE TEMP TABLE streets AS
        SELECT DISTINCT name, norm_street(name) AS ks, floor(lon * 100) AS cx, floor(lat * 100) AS cy
        FROM read_csv('{files['streets']}', header = true, delim = ',', quote = '"', escape = '"', auto_detect = false,
                      columns = {{'name': 'VARCHAR', 'lon': 'DOUBLE', 'lat': 'DOUBLE'}})
    """)

    c.execute("""CREATE OR REPLACE TEMP TABLE added (source VARCHAR, number VARCHAR, street VARCHAR,
                 city VARCHAR, postcode VARCHAR, lon DOUBLE, lat DOUBLE)""")
    counts = {}
    credits = []  # {"source", "dataset", "license", "count"} of what was added
    if settings.get("addr_place", True):
        c.execute(f"""
            INSERT INTO added SELECT 'addr:place', number, street, city, postcode, lon, lat
            FROM read_csv('{files['placeaddr']}', header = true, delim = ',', quote = '"', escape = '"', auto_detect = false,
                          columns = {{'number': 'VARCHAR', 'street': 'VARCHAR', 'city': 'VARCHAR',
                                      'postcode': 'VARCHAR', 'lon': 'DOUBLE', 'lat': 'DOUBLE'}})
        """)
        counts["addr:place"] = c.execute("SELECT count(*) FROM added").fetchone()[0]
        log(f"      addr:place without a street: {counts['addr:place']:,} written with the place as street")

    sources = settings.get("address_sources", [])
    use_tiger = "tiger" in sources and bool(us_counties(wkt))
    sources = [s for s in sources if s != "tiger"]
    if "nad" in sources and not (us_counties(wkt) and (os.path.exists(NAD_PARQUET) or settings.get("nad_download"))):
        sources = [s for s in sources if s != "nad"]
    release = overture_release() if "overture" in sources else None
    excluded = [x.replace("'", "") for x in settings.get("address_exclude_licenses", DEFAULT_EXCLUDED_LICENSES)]
    holdout = holdout_ids(settings.get("holdout"))
    c.execute("CREATE OR REPLACE TEMP TABLE holdout (id VARCHAR)")
    if holdout:
        c.executemany("INSERT INTO holdout VALUES (?)", [(i,) for i in holdout])

    type_words = ", ".join(f"'{k}': '{v}'" for k, v in STREET_WORDS.items()
                           if v in ("st", "ave", "rd", "dr", "blvd", "ln", "ct", "pl", "hwy", "pkwy",
                                    "ter", "cir", "sq", "trl"))
    # The server answers a matched address point's addr:city as the city, overriding the
    # boundaries; by default imported addresses carry none.
    city_expr = "NULL"
    if settings.get("address_city", "none") == "source":
        city_expr = f"CASE WHEN regexp_matches(lower(trim(f.city)), '{JUNK_CITY}') THEN NULL ELSE f.city END"
    for source in sources:
        t = time.time()
        where_license = (" AND license NOT IN (" + ", ".join(f"'{x}'" for x in excluded) + ")") if excluded else ""
        c.execute(f"""
            CREATE OR REPLACE TEMP TABLE cand AS
            SELECT * FROM (
                SELECT s.*, norm_number(number) AS kn, norm_street(street) AS ks,
                       row_number() OVER (PARTITION BY norm_number(number), norm_street(street),
                                          round(lat, 3), round(lon, 3) ORDER BY id) AS dup
                FROM ({source_query(source, name, wkt, bounds, release)}) s
                WHERE id NOT IN (SELECT id FROM holdout) {where_license}
            ) WHERE dup = 1 AND kn <> '' AND ks <> ''
                -- a street that is only a street type ("St", "Ave") is not a street name
                AND ks NOT IN (SELECT DISTINCT unnest(map_values(MAP {{{type_words}}})))
                AND ks NOT IN ('way', 'alley', 'loop', 'row', 'walk', 'path', 'run')
        """)
        total = c.execute("SELECT count(*) FROM cand").fetchone()[0]
        # Already accepted: same keys within ~50 m.
        c.execute("""
            CREATE OR REPLACE TEMP TABLE acc_cells AS
            SELECT kn, ks, lon, lat, floor(lon * 100) AS cx, floor(lat * 100) AS cy FROM accepted
        """)
        c.execute(f"""
            CREATE OR REPLACE TEMP TABLE matched AS
            SELECT DISTINCT x.id FROM (
                SELECT id, kn, ks, lon, lat, unnest(near_cells(lon, lat)) AS cell FROM cand
            ) x JOIN acc_cells a
              ON a.cx = x.cell[1] AND a.cy = x.cell[2] AND a.kn = x.kn AND a.ks = x.ks
             AND abs(a.lat - x.lat) < {NEAR}
             AND abs(a.lon - x.lon) < {NEAR} / greatest(cos(radians(x.lat)), 0.2)
        """)
        c.execute("CREATE OR REPLACE TEMP TABLE fresh AS SELECT * FROM cand ANTI JOIN matched USING (id)")
        new = c.execute("SELECT count(*) FROM fresh").fetchone()[0]
        # OSM spelling of the street, where a nearby OSM street has the same normalized name.
        c.execute(f"""
            INSERT INTO added
            SELECT '{source}', f.number, coalesce(st.name, f.street), {city_expr}, f.postcode, f.lon, f.lat
            FROM fresh f LEFT JOIN (
                SELECT ks, cx, cy, min(name) AS name FROM streets GROUP BY ALL
            ) st ON st.ks = f.ks AND st.cx = floor(f.lon * 100) AND st.cy = floor(f.lat * 100)
        """)
        c.execute("INSERT INTO accepted SELECT kn, ks, lon, lat FROM fresh")
        counts[source] = new
        log(f"      {source}: {total:,} in the polygon, {new:,} new ({total - new:,} already there)"
            f" in {time.time() - t:.0f}s")
        if new:
            by_license = c.execute("SELECT coalesce(license, '(none)'), count(*) FROM fresh GROUP BY 1 ORDER BY 2 DESC").fetchall()
            log("        new by license: " + ", ".join(f"{lic} {n:,}" for lic, n in by_license))
            for dataset, lic, n in c.execute("""SELECT coalesce(dataset, '(unknown)'), coalesce(license, '(none)'), count(*)
                                                FROM fresh GROUP BY 1, 2 ORDER BY 3 DESC""").fetchall():
                credits.append({"source": source, "dataset": dataset, "license": lic, "count": n})
        if excluded:
            log(f"        left out by license: {', '.join(excluded)}")

    interp = []
    if use_tiger:
        from interpolation import interpolation_rows, load_segments
        t = time.time()
        total = load_segments(c, wkt)
        left = c.execute("SELECT count(*) FROM tiger_seg").fetchone()[0]
        log(f"      tiger: {total:,} address-range segments, {left:,} with no address nearby ({time.time() - t:.0f}s)")
        interp = interpolation_rows(c)
        counts["tiger"] = len(interp)
        if interp:
            credits.append({"source": "tiger", "dataset": "US Census TIGER/Line address ranges (not via Overture)",
                            "license": "LicenseRef-Public-Domain-US", "count": len(interp)})

    n = c.execute("SELECT count(*) FROM added").fetchone()[0]
    if not n and not interp:
        for f in (out, out + ".json"):
            if os.path.exists(f):
                os.remove(f)
        log(f"      nothing to add ({time.time() - t0:.0f}s)")
        return None
    if os.path.exists(out):
        os.remove(out)
    writer = osmium.SimpleWriter(out)
    nid = ID_BASE
    try:
        cur = c.execute("SELECT number, street, city, postcode, lon, lat FROM added ORDER BY lat, lon")
        while True:
            rows = cur.fetchmany(100000)
            if not rows:
                break
            for number, street, city, postcode, lon, lat in rows:
                tags = {"addr:housenumber": number, "addr:street": tidy_street(street)}
                if city:
                    tags["addr:city"] = tidy_street(city)
                if postcode:
                    tags["addr:postcode"] = postcode
                writer.add_node(osmium.osm.mutable.Node(id=nid, location=osmium.osm.Location(lon, lat), tags=tags))
                nid += 1
        # Interpolation: the end nodes first (address points carrying the end numbers), then the ways.
        first = nid
        for street, _, postcode, lon0, lat0, n0, lon1, lat1, n1 in interp:
            for lon, lat, num in ((lon0, lat0, n0), (lon1, lat1, n1)):
                tags = {"addr:housenumber": str(num), "addr:street": tidy_street(street)}
                if postcode:
                    tags["addr:postcode"] = postcode
                writer.add_node(osmium.osm.mutable.Node(id=nid, location=osmium.osm.Location(lon, lat), tags=tags))
                nid += 1
        for i, (street, kind, _, *_rest) in enumerate(interp):
            writer.add_way(osmium.osm.mutable.Way(
                id=ID_BASE + i, nodes=[first + 2 * i, first + 2 * i + 1],
                tags={"addr:interpolation": kind, "addr:street": tidy_street(street)}))
    finally:
        writer.close()
    log(f"      wrote {n:,} addresses and {len(interp):,} interpolation ways to {os.path.basename(out)} in {time.time() - t0:.0f}s: "
        + ", ".join(f"{k} {v:,}" for k, v in counts.items()))
    with open(out + ".json", "w") as fh:
        json.dump({"credits": credits, "excluded_licenses": excluded}, fh, indent=1)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("extract")
    ap.add_argument("--url", required=True, help="the extract's Geofabrik URL (for its polygon)")
    ap.add_argument("--sources", default="nad,overture", help="comma-separated, in priority order (nad, overture, tiger)")
    ap.add_argument("--exclude-license", action="append", default=None,
                    help=f"leave out records with this licence (default: {', '.join(DEFAULT_EXCLUDED_LICENSES)})")
    ap.add_argument("--all-licenses", action="store_true", help="keep records of every licence")
    ap.add_argument("--no-addr-place", action="store_true")
    ap.add_argument("--address-city", choices=["none", "source"], default="none")
    ap.add_argument("--holdout", action="append", help="test points (jsonl) to leave out")
    ap.add_argument("--out")
    args = ap.parse_args()
    make_addresses(args.extract, args.url, {
        "address_sources": [s for s in args.sources.split(",") if s],
        "address_exclude_licenses": [] if args.all_licenses else (args.exclude_license or DEFAULT_EXCLUDED_LICENSES),
        "addr_place": not args.no_addr_place,
        "address_city": args.address_city,
        "holdout": args.holdout,
    }, args.out)


if __name__ == "__main__":
    main()
