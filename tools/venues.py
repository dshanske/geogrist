#!/usr/bin/env python3
"""The "venues" output: a database of named places for a venue server (Thereabouts).

Unlike the stages, this doesn't feed traccar-geocoder's index. For a server with
venues = true, prepare writes <data_dir>/venues/venues.sqlite from all its extracts,
in the layout Thereabouts reads (its docs/schema.md, schema version 1, or 2 with closed venues).

Sources (venue_sources):
  osm       named objects with one of the keys Simple Location's Overpass provider asks
            for (amenity, shop, tourism, leisure, craft, office, historic), and with
            venue_extra_kinds also airports, stations, peaks, beaches, squares, national
            parks and named buildings. Points, and outlines for areas. Read from the
            unfiltered extract, since the filter stage keeps only what the geocoder reads.
  overture  Overture Maps places in venue_overture_categories (top levels of Overture's
            taxonomy; by default places people visit, not business services or outpatient
            medical care), with confidence >= venue_min_confidence, not marked closed,
            and (venue_overture_require_contact) with a website or phone number: places
            without either are mostly user-made pages, such as an artwork or a museum
            again under a visitor's name for it.
            A place matching an OSM venue (similar name within 100 m) isn't added; it
            fills the OSM venue's missing website, phone and so on instead.

Closed venues (venue_closed, false by default): also OSM venues whose kind survives only
  behind a lifecycle prefix (disused:shop=*, was:amenity=*, abandoned:*), named by name or
  was:/disused:/abandoned:name, and Overture places marked permanently or temporarily closed
  (without the confidence threshold, since closing lowers it). They get status "closed" or
  "temporarily_closed", for clients that look up places from the past; servers hide them
  unless asked. A closed place only merges with a closed one, and an open with an open.
  Without closed venues the file is schema version 1; with them, version 2, so a server
  that doesn't know the status column refuses it instead of showing them as open.

What is stored can be turned off, each with a setting (all true by default):
  venue_outlines    area outlines, and each venue's parent: the smallest venue outline
                    containing it (a shop in a mall, a mall in a city park);
  venue_hours       opening_hours, for ranking by whether a venue was open;
  venue_extra_kinds the extra kinds of places listed above;
  venue_ranking     a prominence score (Wikidata, website, size, Overture confidence);
  venue_details     Wikidata, brand, operator, cuisine, socials, email, names in
                    venue_languages (plus the country's official languages) and alternate
                    names.

  venues.py OUT.sqlite --extract RAW.osm.pbf --url GEOFABRIK_URL [--extract ... --url ...]
"""

import argparse
import json
import math
import os
import sqlite3
import subprocess
import tempfile
import time

import osmium
import shapely

from common import WORK, duck, log, overture_release, poly_wkt

SCHEMA_VERSION = 1          # 2 when the file holds closed venues
LIFECYCLE = ("disused:", "was:", "abandoned:")
BASE_KEYS = ["amenity", "shop", "tourism", "leisure", "craft", "office", "historic"]
# Extra kinds: key -> accepted values (None: any value).
EXTRA_KINDS = {
    "aeroway": {"aerodrome", "terminal", "heliport"},
    "railway": {"station", "halt"},
    "public_transport": {"station"},
    "natural": {"peak", "volcano", "beach", "cave_entrance", "spring", "glacier", "arch", "bay", "cape"},
    "waterway": {"waterfall"},
    "place": {"square"},
    "boundary": {"national_park", "protected_area"},
    "man_made": {"lighthouse", "pier", "observatory", "windmill", "tower", "bridge"},
    "building": None,
}
# Values of the base keys that are street furniture, not places anyone goes to.
SKIP_VALUES = {
    "amenity": {"bench", "waste_basket", "waste_disposal", "parking_space", "parking_entrance",
                "bicycle_parking", "motorcycle_parking", "vending_machine", "post_box", "recycling",
                "drinking_water", "telephone", "clock", "atm", "toilets", "shelter", "fire_hydrant",
                "grit_bin", "letter_box", "water_point", "bbq", "hunting_stand", "loading_dock"},
    "leisure": {"picnic_table", "firepit", "slipway", "track", "outdoor_seating", "swimming_pool"},
    "tourism": {"information"},
    "historic": {"boundary_stone", "milestone", "memorial"},
}
DEFAULT_OVERTURE_CATEGORIES = [
    "food_and_drink", "shopping", "lodging", "travel_and_transportation", "sports_and_recreation",
    "cultural_and_historic", "arts_and_entertainment", "education", "community_and_government",
    "geographic_entities", "lifestyle_services",
]
# Second-level Overture categories added on top of the top levels above.
DEFAULT_OVERTURE_EXTRA = ["hospital", "emergency_or_urgent_care_facility"]
# Overture basic categories mapped to the OSM key=value Simple Location understands.
OVERTURE_TO_OSM = {
    "restaurant": ("amenity", "restaurant"), "casual_eatery": ("amenity", "fast_food"),
    "fast_food_restaurant": ("amenity", "fast_food"), "coffee_shop": ("amenity", "cafe"),
    "cafe": ("amenity", "cafe"), "bar": ("amenity", "bar"), "pub": ("amenity", "pub"),
    "bakery": ("shop", "bakery"), "ice_cream_shop": ("amenity", "ice_cream"),
    "hotel": ("tourism", "hotel"), "motel": ("tourism", "motel"), "hostel": ("tourism", "hostel"),
    "bed_and_breakfast": ("tourism", "guest_house"), "campground": ("tourism", "camp_site"),
    "museum": ("tourism", "museum"), "art_gallery": ("tourism", "gallery"), "zoo": ("tourism", "zoo"),
    "aquarium": ("tourism", "aquarium"), "theme_park": ("tourism", "theme_park"),
    "park": ("leisure", "park"), "playground": ("leisure", "playground"), "gym": ("leisure", "fitness_centre"),
    "golf_course": ("leisure", "golf_course"), "stadium": ("leisure", "stadium"),
    "movie_theater": ("amenity", "cinema"), "theatre": ("amenity", "theatre"), "library": ("amenity", "library"),
    "school": ("amenity", "school"), "college_university": ("amenity", "university"),
    "hospital": ("amenity", "hospital"), "pharmacy": ("amenity", "pharmacy"),
    "place_of_worship": ("amenity", "place_of_worship"),
    "christian_place_of_worship": ("amenity", "place_of_worship"), "gas_station": ("amenity", "fuel"),
    "supermarket": ("shop", "supermarket"), "grocery_store": ("shop", "supermarket"),
    "convenience_store": ("shop", "convenience"), "clothing_store": ("shop", "clothes"),
    "fashion_and_apparel_store": ("shop", "clothes"), "bookstore": ("shop", "books"),
    "hardware_store": ("shop", "hardware"), "shopping_mall": ("shop", "mall"),
    "airport": ("aeroway", "aerodrome"), "train_station": ("railway", "station"),
    "beach": ("natural", "beach"), "historic_site": ("historic", "yes"), "monument": ("historic", "monument"),
    "landmark_and_historical_building": ("historic", "building"), "post_office": ("amenity", "post_office"),
    "bank": ("amenity", "bank"), "hair_salon": ("shop", "hairdresser"), "beauty_salon": ("shop", "beauty"),
    "spa": ("leisure", "spa"), "car_wash": ("amenity", "car_wash"), "parking": ("amenity", "parking"),
}
SOCIAL_KEYS = ("contact:facebook", "contact:instagram", "contact:twitter", "contact:mastodon",
               "contact:youtube", "contact:tiktok", "facebook", "instagram", "twitter")
OUTLINE_SIMPLIFY = 0.00002  # degrees (~2 m)
MATCH_M = 100           # an Overture place within this distance with a similar name is the same venue
CELL = 0.001            # degrees, for near lookups


def settings_defaults(settings):
    d = {"venue_sources": ["osm", "overture"], "venue_outlines": True, "venue_hours": True,
         "venue_extra_kinds": True, "venue_ranking": True, "venue_details": True,
         "venue_min_confidence": 0.7, "venue_overture_require_contact": True, "venue_overture_categories": DEFAULT_OVERTURE_CATEGORIES,
         "venue_languages": ["en"], "venue_closed": False}
    d.update({k: v for k, v in settings.items() if k.startswith("venue_") and v is not None})
    return d


# --- OSM -------------------------------------------------------------------------------

def osm_filter(raw, extra_kinds, tmpdir, closed=False):
    """A small file of named venue candidates (and the nodes and ways they need)."""
    keys = BASE_KEYS + (list(EXTRA_KINDS) if extra_kinds else [])
    names = ["name"]
    if closed:
        keys += [p + k for p in LIFECYCLE for k in keys]
        names += [p + "name" for p in LIFECYCLE]
    step1 = os.path.join(tmpdir, "keys.osm.pbf")
    step2 = os.path.join(tmpdir, "named.osm.pbf")
    subprocess.run(["osmium", "tags-filter", "--overwrite", "-o", step1, raw] + [f"nwr/{k}" for k in keys],
                   check=True, stdout=subprocess.DEVNULL)
    subprocess.run(["osmium", "tags-filter", "--overwrite", "-o", step2, step1] + [f"nwr/{k}" for k in names],
                   check=True, stdout=subprocess.DEVNULL)
    os.remove(step1)
    return step2


def kind_of(tags, extra_kinds):
    boundary = tags.get("boundary")
    if boundary and boundary not in EXTRA_KINDS["boundary"]:
        return None  # historic wards, parishes, registration districts: areas, not places to go
    for k in BASE_KEYS:
        v = tags.get(k)
        if v and v not in ("no", "vacant", "disused") and v not in SKIP_VALUES.get(k, ()):
            return k, v
    if extra_kinds:
        for k, values in EXTRA_KINDS.items():
            v = tags.get(k)
            if v and v != "no" and (values is None or v in values):
                if k == "building" and v in ("house", "garage", "shed", "roof", "detached", "residential"):
                    continue
                if k == "man_made" and v == "tower" and tags.get("tower:type") in ("communication", "cooling", "lighting"):
                    continue  # transmitters named after radio stations, not places to go
                return k, v
    return None


def closed_kind(tags, extra_kinds):
    """(kind, name) of a venue that closed: its kind only behind a lifecycle prefix
    (disused:shop=bakery), its name as name or with the same prefix (was:name)."""
    for p in LIFECYCLE:
        bare = {k[len(p):]: v for k, v in tags.items() if k.startswith(p)}
        if not bare:
            continue
        kind = kind_of(bare, extra_kinds)  # from the prefixed keys only: a live building=yes stays
        name = tags.get("name") or bare.get("name")
        if kind and name:
            return kind, name
    return None, None


def osm_venues(raw, s):
    """Venue dicts from an unfiltered extract."""
    t = time.time()
    rows = []
    wkb = osmium.geom.WKBFactory()
    with tempfile.TemporaryDirectory(dir=os.path.join(WORK, "tmp") if os.path.isdir(os.path.join(WORK, "tmp")) else None) as tmp:
        small = osm_filter(raw, s["venue_extra_kinds"], tmp, s["venue_closed"])
        for o in osmium.FileProcessor(small).with_areas():
            if o.is_way() or o.is_relation():
                continue  # closed ways and multipolygons come back as areas
            tags = {t.k: t.v for t in o.tags}
            status = None
            kind = kind_of(tags, s["venue_extra_kinds"]) if "name" in tags else None
            if not kind and s["venue_closed"]:
                kind, name = closed_kind(tags, s["venue_extra_kinds"])
                if kind:
                    tags["name"], status = name, "closed"
            if not kind:
                continue
            geom = None
            if o.is_node():
                if not o.location.valid():
                    continue
                lon, lat = o.location.lon, o.location.lat
                uid = f"osm:node/{o.id}"
            else:  # area
                try:
                    geom = shapely.from_wkb(wkb.create_multipolygon(o))
                except Exception:
                    continue
                if geom.is_empty:
                    continue
                # ~2 m: invisible at venue scale, and coastlines of bays and reserves shrink a lot.
                geom = geom.simplify(OUTLINE_SIMPLIFY, preserve_topology=True)
                pt = geom.representative_point()
                lon, lat = pt.x, pt.y
                uid = f"osm:{'way' if o.from_way() else 'relation'}/{o.orig_id()}"
            r = osm_row(uid, tags, kind, lon, lat, geom, s)
            r["status"] = status
            rows.append(r)
    log(f"      osm: {len(rows):,} venues from {os.path.basename(raw)} in {time.time() - t:.0f}s")
    return rows


def first(tags, *keys):
    for k in keys:
        if tags.get(k):
            return tags[k]
    return None


def osm_row(uid, tags, kind, lon, lat, geom, s):
    url = first(tags, "website", "contact:website", "url")
    r = {
        "uid": uid, "source": "osm", "name": tags["name"], "category_key": kind[0], "category": kind[1],
        "lon": lon, "lat": lat,
        "street_number": tags.get("addr:housenumber"), "street": tags.get("addr:street"),
        "locality": first(tags, "addr:city", "addr:place"), "region": tags.get("addr:state"),
        "postcode": tags.get("addr:postcode"),
        "country_code": (tags.get("addr:country") or "").upper()[:2] or None,
        "url": url, "phone": first(tags, "phone", "contact:phone"), "photo": tags.get("image"),
        "wikipedia": tags.get("wikipedia"),
        "geom": geom,
    }
    if s["venue_hours"]:
        r["opening_hours"] = tags.get("opening_hours")
    if s["venue_details"] or s["venue_ranking"]:
        r["wikidata"] = tags.get("wikidata")
    if s["venue_details"]:
        # All languages for now; prune_names() keeps the configured and local ones.
        names = {k[5:]: v for k, v in tags.items() if k.startswith("name:") and len(k) <= 10}
        alt = [x.strip() for k in ("alt_name", "short_name", "official_name", "old_name")
               for x in tags.get(k, "").split(";") if x.strip()]
        extra = {k: tags[k] for k in ("operator", "wheelchair", "description", "internet_access", "takeaway",
                                      "outdoor_seating", "diet:vegetarian", "diet:vegan") if k in tags}
        socials = {k.split(":")[-1]: tags[k] for k in SOCIAL_KEYS if k in tags}
        r.update({"brand": tags.get("brand"), "cuisine": tags.get("cuisine"),
                  "email": first(tags, "email", "contact:email"),
                  "names": names or None, "alt_names": alt or None,
                  "socials": socials or None, "extra": extra or None})
    return r


# --- Overture ----------------------------------------------------------------------------

def overture_places(name, wkt, bounds, release):
    """Parquet of Overture places inside the polygon, cached per extract and release."""
    path = os.path.join(WORK, "cache", f"overture-places-{name}-{release}.parquet")
    if os.path.exists(path):
        return path
    log(f"      fetching Overture {release} places ...")
    x0, y0, x1, y1 = bounds
    base = f"s3://overturemaps-us-west-2/release/{release}/theme=places/type=place/*"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    duck().execute(f"""
        COPY (SELECT * FROM read_parquet('{base}')
              WHERE bbox.xmin <= {x1} AND bbox.xmax >= {x0} AND bbox.ymin <= {y1} AND bbox.ymax >= {y0}
                AND ST_Intersects(geometry, ST_GeomFromText('{wkt}')))
        TO '{path}.part' (FORMAT parquet)
    """)
    os.replace(path + ".part", path)
    return path


def overture_table(c, n0, name, wkt, bounds, release, s):
    """Append the extract's kept Overture places to the DuckDB table ovt; returns how many.
    They stay in DuckDB (a large US extract has over a million) until written out."""
    t = time.time()
    path = overture_places(name, wkt, bounds, release)
    tops = ", ".join("'" + x.replace("'", "") + "'" for x in s["venue_overture_categories"]) or "''"
    extra = ", ".join(f"'{x}'" for x in DEFAULT_OVERTURE_EXTRA)
    contact = "AND (websites[1] IS NOT NULL OR phones[1] IS NOT NULL)" if s["venue_overture_require_contact"] else ""
    keep = f"(confidence >= {float(s['venue_min_confidence'])} AND coalesce(operating_status, 'open') = 'open')"
    if s["venue_closed"]:
        keep = f"({keep} OR operating_status IN ('permanently_closed', 'temporarily_closed'))"
    c.execute(f"""
        INSERT INTO ovt
        SELECT {n0} + row_number() OVER () AS n, 'overture:' || id, names.primary, norm_name(names.primary),
               basic_category, taxonomy.hierarchy[-1], confidence, websites[1], phones[1], emails[1],
               to_json(socials)::VARCHAR, brand.names.primary, brand.wikidata, to_json(names.common)::VARCHAR,
               addresses[1].freeform, addresses[1].locality, addresses[1].region, addresses[1].postcode,
               upper(left(addresses[1].country, 2)), ST_X(geometry), ST_Y(geometry),
               CASE operating_status WHEN 'permanently_closed' THEN 'closed'
                                     WHEN 'temporarily_closed' THEN 'temporarily_closed' END
        FROM read_parquet('{path}')
        WHERE names.primary IS NOT NULL AND {keep} {contact}
          AND (taxonomy.hierarchy[1] IN ({tops}) OR taxonomy.hierarchy[2] IN ({extra}) OR basic_category IN ({extra}))
    """)
    n = c.execute(f"SELECT count(*) FROM ovt WHERE n > {n0}").fetchone()[0]
    log(f"      overture: {n:,} places kept in {time.time() - t:.0f}s")
    return n


def script(name):
    """The Unicode script of a name's first letter: LATIN, CYRILLIC, HEBREW, CJK, ..."""
    import unicodedata
    for ch in name or "":
        if ch.isalpha():
            return unicodedata.name(ch, "UNKNOWN").split(" ")[0]
    return None


def similarity(a, b, matcher):
    """1.0 when one name starts the other ("Primark" and "Primark Berlin"), otherwise
    difflib's ratio. "Alexanderplatz" doesn't match "JD Sports Alexanderplatz"."""
    short, long_ = sorted((a, b), key=len)
    if len(short) >= 4 and (long_ == short or long_.startswith(short + " ")):
        return 1.0
    return matcher(None, a, b).ratio()


NORM_SQL = r"""CREATE OR REPLACE MACRO norm_name(s) AS trim(regexp_replace(regexp_replace(
    regexp_replace(lower(coalesce(s, '')), '[^\w\s]', ' ', 'g'),
    '\b(the|of|and|inc|llc|ltd|co)\b', ' ', 'g'), '\s+', ' ', 'g'))"""


def merge(c, osm, n0, n1, tmpdir):
    """Match the Overture places n0 < n <= n1 against the OSM venues: a similar name within
    100 m, or inside the venue's outline with a closer name. Matches fill the OSM venue's
    gaps and are deleted from ovt; what is left in ovt is added. Places named in a script
    that under 1% of the OSM names use are deleted too: mostly copies of a place under a
    visitor's name for it."""
    import csv
    import numpy as np
    from collections import Counter
    from difflib import SequenceMatcher
    t = time.time()
    if not osm:
        return
    scripts = Counter(script(r["name"]) for r in osm)
    common = {k for k, v in scripts.items() if v >= 0.01 * len(osm)}
    names = c.execute(f"SELECT n, name FROM ovt WHERE n > {n0} AND n <= {n1}").fetchall()
    foreign = [(n,) for n, name in names if script(name) not in common]
    if foreign:
        c.execute("CREATE OR REPLACE TEMP TABLE drop_n (n BIGINT)")
        c.executemany("INSERT INTO drop_n VALUES (?)", foreign)
        c.execute("DELETE FROM ovt WHERE n IN (SELECT n FROM drop_n)")
        log(f"      overture: {len(foreign):,} places dropped, named in a script the extract barely uses")

    # Every OSM name variant, normalized in SQL like the Overture names.
    keys = os.path.join(tmpdir, "osm_names.csv")
    with open(keys, "w", newline="") as fh:
        w = csv.writer(fh)
        for i, r in enumerate(osm):
            for v in {r["name"], *(r.get("names") or {}).values(), *(r.get("alt_names") or [])}:
                if v:
                    w.writerow([i, v, r["lon"], r["lat"]])
    c.execute(f"""
        CREATE OR REPLACE TEMP TABLE osm_names AS
        SELECT i, norm_name(v) AS ko, lon, lat, floor(lon / {CELL})::BIGINT AS cx, floor(lat / {CELL})::BIGINT AS cy
        FROM read_csv('{keys}', header = false, columns = {{'i': 'BIGINT', 'v': 'VARCHAR', 'lon': 'DOUBLE', 'lat': 'DOUBLE'}},
                      delim = ',', quote = '"', escape = '"', auto_detect = false)
    """)
    c.execute("DELETE FROM osm_names WHERE ko = ''")
    # Places inside OSM outlines: distance 0, however large the outline.
    c.execute("CREATE OR REPLACE TEMP TABLE within_pairs (n BIGINT, i BIGINT)")
    outlined = [i for i, r in enumerate(osm) if r.get("geom") is not None]
    if outlined:
        pts = c.execute(f"SELECT n, lon, lat FROM ovt WHERE n > {n0} AND n <= {n1}").fetchnumpy()
        if len(pts["n"]):
            tree = shapely.STRtree([osm[i]["geom"] for i in outlined])
            src, dst = tree.query(shapely.points(pts["lon"], pts["lat"]), predicate="within")
            pairs = np.column_stack([pts["n"][src], np.asarray(outlined)[dst]])
            pfile = os.path.join(tmpdir, "within.csv")
            np.savetxt(pfile, pairs, fmt="%d", delimiter=",")
            c.execute(f"INSERT INTO within_pairs SELECT * FROM read_csv('{pfile}', header = false, "
                      "columns = {'n': 'BIGINT', 'i': 'BIGINT'})")
    # Candidate pairs, generously; Python decides with similarity().
    cand = c.execute(f"""
        WITH o AS (
            SELECT n, kn, lon, lat, floor(lon / {CELL})::BIGINT + dx AS cx, floor(lat / {CELL})::BIGINT + dy AS cy
            FROM ovt, (SELECT unnest([-1, 0, 1]) AS dx), (SELECT unnest([-1, 0, 1]) AS dy)
            WHERE n > {n0} AND n <= {n1} AND kn <> ''
        ), near AS (
            SELECT o.n, k.i, k.ko, o.kn,
                   sqrt(power((k.lon - o.lon) * 111320 * cos(radians(o.lat)), 2) + power((k.lat - o.lat) * 111320, 2)) AS d,
                   false AS inside
            FROM o JOIN osm_names k USING (cx, cy)
        ), inside AS (
            SELECT w.n, w.i, k.ko, v.kn, 0.0 AS d, true AS inside
            FROM within_pairs w JOIN osm_names k ON k.i = w.i JOIN ovt v ON v.n = w.n WHERE v.kn <> ''
        )
        SELECT n, i, ko, kn, min(d), bool_or(inside) FROM (
            SELECT * FROM near WHERE d <= {MATCH_M} UNION ALL SELECT * FROM inside
        ) WHERE starts_with(ko, kn) OR starts_with(kn, ko) OR jaro_winkler_similarity(ko, kn) >= 0.7
        GROUP BY n, i, ko, kn
    """).fetchall()
    closed_n = {n for (n,) in c.execute(f"SELECT n FROM ovt WHERE n > {n0} AND n <= {n1} AND status IS NOT NULL").fetchall()}
    best = {}
    for n, i, ko, kn, d, inside in cand:
        if (n in closed_n) != bool(osm[i].get("status")):
            continue  # an open place and a closed one with the same name: a successor, not the same venue
        if similarity(ko, kn, SequenceMatcher) >= (0.9 if inside else 0.8):
            if n not in best or d < best[n][0]:
                best[n] = (d, i)
    if best:
        c.execute("CREATE OR REPLACE TEMP TABLE matched (n BIGINT, i BIGINT)")
        c.executemany("INSERT INTO matched VALUES (?, ?)", [(n, i) for n, (_, i) in best.items()])
        fields = ("url", "phone", "email", "brand", "postcode", "locality", "region", "country_code", "confidence")
        for row in c.execute(f"SELECT m.i, {', '.join('v.' + f for f in fields)}, v.basic "
                             "FROM matched m JOIN ovt v USING (n)").fetchall():
            o = osm[row[0]]
            o["source"] = "osm+overture"
            for f, v in zip(fields, row[1:]):
                if v and not o.get(f):
                    o[f] = v
            o.setdefault("overture_category", row[-1])
        c.execute("DELETE FROM ovt WHERE n IN (SELECT n FROM matched)")
    left = c.execute(f"SELECT count(*) FROM ovt WHERE n > {n0} AND n <= {n1}").fetchone()[0]
    log(f"      merged: {len(best):,} Overture places matched OSM venues, {left:,} added ({time.time() - t:.0f}s)")


def languages(c, osm, wanted):
    """The configured languages plus the official languages of the countries the venues
    are in (from their addresses; a country needs 2% of the venues)."""
    from collections import Counter
    from common import official_languages
    if "all" in wanted:
        return None
    counts = Counter(r.get("country_code") for r in osm if r.get("country_code"))
    for cc, n in c.execute("SELECT country_code, count(*) FROM ovt WHERE country_code IS NOT NULL GROUP BY 1").fetchall():
        counts[cc] += n
    total = sum(counts.values())
    official = official_languages()
    langs = set(wanted)
    for cc, n in counts.items():
        if total and n / total >= 0.02:
            langs |= official.get(cc, set())
    return langs


def keep_names(names, langs):
    if not names or langs is None:
        return names or None
    return {k: v for k, v in names.items() if k.split("-")[0] in langs} or None


# --- Hierarchy and ranking ----------------------------------------------------------------

def area_m2(geom, lat):
    return geom.area * (111320 ** 2) * math.cos(math.radians(lat))


def parents(osm, lons, lats, own=None):
    """For each point, the uid of the smallest OSM outline containing it (larger than the
    point's own outline, when it has one); own[k] is the OSM index of point k, if any."""
    outlined = [i for i, r in enumerate(osm) if r.get("geom") is not None]
    out = {}
    if not outlined or not len(lons):
        return out
    tree = shapely.STRtree([osm[i]["geom"] for i in outlined])
    src, dst = tree.query(shapely.points(lons, lats), predicate="within")
    for p, g in zip(src, dst):
        j = outlined[g]
        mine = own[p] if own is not None else None
        if j == mine:
            continue
        a = osm[j]["area"]
        if mine is not None and osm[mine].get("area") is not None and a <= osm[mine]["area"]:
            continue  # a parent is larger than its child
        if p not in out or a < out[p][0]:
            out[p] = (a, osm[j]["uid"])
    return {p: uid for p, (_, uid) in out.items()}


def prominence(r):
    """0..1: how likely a venue is to be the one meant, all else equal."""
    score = 0.2
    if r.get("wikidata") or r.get("wikipedia"):
        score += 0.35
    if r.get("url"):
        score += 0.1
    if r.get("area"):
        score += min(0.25, math.log10(max(r["area"], 1)) / 24)  # 1 km² adds 0.25
    if r.get("confidence") is not None:
        score += 0.1 * r["confidence"]
    return round(min(score, 1.0), 3)


# --- Writing --------------------------------------------------------------------------------

COLUMNS = ["uid", "source", "name", "category_key", "category", "overture_category", "lat", "lon",
           "street_number", "street", "locality", "region", "postcode", "country_code",
           "url", "phone", "email", "photo", "wikipedia", "wikidata", "brand", "cuisine", "opening_hours",
           "names", "alt_names", "socials", "extra", "confidence", "prominence", "area", "parent", "outline",
           "status"]

DDL = """
    PRAGMA journal_mode = OFF;
    PRAGMA page_size = 4096;
    CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE venue (
        id INTEGER PRIMARY KEY, uid TEXT UNIQUE NOT NULL, source TEXT NOT NULL, name TEXT NOT NULL,
        category_key TEXT, category TEXT, overture_category TEXT, lat REAL NOT NULL, lon REAL NOT NULL,
        street_number TEXT, street TEXT, locality TEXT, region TEXT, postcode TEXT, country_code TEXT,
        url TEXT, phone TEXT, email TEXT, photo TEXT, wikipedia TEXT, wikidata TEXT, brand TEXT,
        cuisine TEXT, opening_hours TEXT, names TEXT, alt_names TEXT, socials TEXT, extra TEXT,
        confidence REAL, prominence REAL, area REAL, parent TEXT, outline BLOB, status TEXT);
    CREATE VIRTUAL TABLE venue_rtree USING rtree(id, min_lon, max_lon, min_lat, max_lat);
    CREATE VIRTUAL TABLE venue_fts USING fts5(name, alt_names, content='venue', content_rowid='id',
                                              tokenize='unicode61 remove_diacritics 2');
"""


class Writer:
    def __init__(self, out):
        self.out, self.tmp = out, out + ".new"
        os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
        if os.path.exists(self.tmp):
            os.remove(self.tmp)
        self.db = sqlite3.connect(self.tmp)
        self.db.executescript(DDL)
        self.seen = set()
        self.cur = self.db.cursor()
        self.sql = f"INSERT INTO venue ({', '.join(COLUMNS)}) VALUES ({', '.join('?' for _ in COLUMNS)})"

    def add(self, r):
        if r["uid"] in self.seen:
            return  # overlapping extracts
        self.seen.add(r["uid"])
        g = r.get("geom")
        r["outline"] = shapely.to_wkb(g) if g is not None else None
        x0, y0, x1, y1 = g.bounds if g is not None else (r["lon"], r["lat"], r["lon"], r["lat"])
        vals = [json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v
                for v in (r.get(k) for k in COLUMNS)]
        self.cur.execute(self.sql, vals)
        self.cur.execute("INSERT INTO venue_rtree VALUES (?, ?, ?, ?, ?)", (self.cur.lastrowid, x0, x1, y0, y1))

    def close(self, meta):
        db = self.db
        closed = db.execute("SELECT count(*) FROM venue WHERE status IS NOT NULL").fetchone()[0]
        meta = {**meta, "closed": closed}
        db.execute("INSERT INTO venue_fts (rowid, name, alt_names) SELECT id, name, coalesce(alt_names, '') FROM venue")
        db.executemany("INSERT INTO meta VALUES (?, ?)",
                       [(k, v if isinstance(v, str) else json.dumps(v)) for k, v in
                        {"schema_version": 2 if closed else SCHEMA_VERSION, **meta, "count": len(self.seen)}.items()])
        db.commit()
        db.execute("VACUUM")
        db.close()
        os.replace(self.tmp, self.out)
        return len(self.seen)


def overture_rows(c, s, langs, parent_of):
    """The Overture places left in ovt, as venue dicts, in batches."""
    cur = c.execute("SELECT * FROM ovt ORDER BY n")
    cols = [d[0] for d in cur.description]
    while True:
        batch = cur.fetchmany(50000)
        if not batch:
            break
        for vals in batch:
            v = dict(zip(cols, vals))
            key, value = OVERTURE_TO_OSM.get(v["basic"] or "", ("overture", v["basic"] or v["leaf"] or "place"))
            r = {"uid": v["uid"], "source": "overture", "name": v["name"], "category_key": key, "category": value,
                 "overture_category": v["basic"], "lon": v["lon"], "lat": v["lat"], "street": v["street"],
                 "locality": v["locality"], "region": v["region"], "postcode": v["postcode"],
                 "country_code": v["country_code"] or None, "url": v["url"], "phone": v["phone"],
                 "parent": parent_of.get(v["n"]), "status": v["status"]}
            if s["venue_ranking"]:
                r["confidence"] = v["confidence"]
            if s["venue_details"]:
                socials = json.loads(v["socials"]) if v["socials"] else None
                r.update({"email": v["email"], "brand": v["brand"],
                          "names": keep_names(json.loads(v["names"]) if v["names"] else None, langs),
                          "socials": {f"link{i}": u for i, u in enumerate(socials)} if socials else None,
                          "extra": {"brand:wikidata": v["brand_wikidata"]} if v["brand_wikidata"] else None})
            if s["venue_ranking"]:
                r["prominence"] = prominence(r)
            yield r


def make_venues(extracts, out, settings, pipeline_version=None):
    """extracts: [(raw_path, url)]. Writes out (via out.new); returns the venue count."""
    s = settings_defaults(settings)
    t0 = time.time()
    log(f"    venues ({os.path.basename(out)}):")
    release = overture_release() if "overture" in s["venue_sources"] else None
    c = duck()
    c.execute(NORM_SQL)
    c.execute("""CREATE OR REPLACE TEMP TABLE ovt (n BIGINT, uid VARCHAR, name VARCHAR, kn VARCHAR, basic VARCHAR,
                 leaf VARCHAR, confidence DOUBLE, url VARCHAR, phone VARCHAR, email VARCHAR, socials VARCHAR,
                 brand VARCHAR, brand_wikidata VARCHAR, names VARCHAR, street VARCHAR, locality VARCHAR,
                 region VARCHAR, postcode VARCHAR, country_code VARCHAR, lon DOUBLE, lat DOUBLE, status VARCHAR)""")
    osm, n0 = [], 0
    tmproot = os.path.join(WORK, "tmp")
    os.makedirs(tmproot, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=tmproot) as tmp:
        for raw, url in extracts:
            name = os.path.basename(url).replace("-latest.osm.pbf", "")
            wkt, bounds = poly_wkt(url)
            rows = osm_venues(raw, s) if "osm" in s["venue_sources"] else []
            n1 = n0 + (overture_table(c, n0, name, wkt, bounds, release, s) if release else 0)
            merge(c, rows, n0, n1, tmp)
            osm += rows
            n0 = n1
    langs = languages(c, osm, s["venue_languages"]) if s["venue_details"] else None

    t = time.time()
    parent_of = {}
    if s["venue_outlines"]:
        for r in osm:
            if r.get("geom") is not None:
                r["area"] = area_m2(r["geom"], r["lat"])
        own = list(range(len(osm)))
        for k, uid in parents(osm, [r["lon"] for r in osm], [r["lat"] for r in osm], own).items():
            osm[k]["parent"] = uid
        pts = c.execute("SELECT n, lon, lat FROM ovt ORDER BY n").fetchnumpy()
        for k, uid in parents(osm, pts["lon"], pts["lat"]).items():
            parent_of[int(pts["n"][k])] = uid
        log(f"      hierarchy: {sum(1 for r in osm if r.get('parent')) + len(parent_of):,} venues inside another"
            f" venue ({time.time() - t:.0f}s)")
    else:
        for r in osm:
            r["geom"] = None

    w = Writer(out)
    for r in osm:
        r["names"] = keep_names(r.get("names"), langs)
        if s["venue_ranking"]:
            r["prominence"] = prominence(r)
        else:
            r.pop("confidence", None)
        w.add(r)
    del osm
    for r in overture_rows(c, s, langs, parent_of):
        w.add(r)
    meta = {"built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "generator": "geogrist",
            "generator_version": pipeline_version or "", "overture_release": release or "",
            "regions": [u for _, u in extracts],
            "features": {k: s[k] for k in ("venue_sources", "venue_outlines", "venue_hours", "venue_extra_kinds",
                                           "venue_ranking", "venue_details", "venue_closed")},
            "attribution": "© OpenStreetMap contributors (ODbL)" + ("; Overture Maps Foundation (CDLA-Permissive-2.0)"
                                                                  if release else "")}
    n = w.close(meta)
    c.execute("DROP TABLE IF EXISTS ovt")
    log(f"      wrote {n:,} venues to {out} ({os.path.getsize(out) / 2**20:.0f} MB) in {time.time() - t0:.0f}s")
    return n


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("out")
    ap.add_argument("--extract", action="append", required=True, help="unfiltered .osm.pbf")
    ap.add_argument("--url", action="append", required=True, help="its Geofabrik URL, in the same order")
    ap.add_argument("--sources", default="osm,overture")
    for f in ("outlines", "hours", "extra-kinds", "ranking", "details"):
        ap.add_argument(f"--no-{f}", action="store_true")
    ap.add_argument("--closed", action="store_true", help="also closed venues (venue_closed)")
    args = ap.parse_args()
    settings = {"venue_sources": args.sources.split(","), "venue_closed": args.closed}
    for f in ("outlines", "hours", "extra-kinds", "ranking", "details"):
        settings["venue_" + f.replace("-", "_")] = not getattr(args, "no_" + f.replace("-", "_"))
    make_venues(list(zip(args.extract, args.url)), args.out, settings)


if __name__ == "__main__":
    main()
