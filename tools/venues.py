#!/usr/bin/env python3
"""The "venues" output: a database of named places for a venue server (Thereabouts).

Unlike the stages, this doesn't feed traccar-geocoder's index. For a server with
venues = true, prepare writes <data_dir>/venues/venues.sqlite from all its extracts,
in the layout Thereabouts reads (its docs/schema.md, schema version 1).

Sources (venue_sources):
  osm       named objects with one of the keys Simple Location's Overpass provider asks
            for (amenity, shop, tourism, leisure, craft, office, historic), and with
            venue_extra_kinds also airports, stations, peaks, beaches, squares (place=square,
            pedestrian areas), national parks, rides and animal enclosures (attraction=*),
            trailheads, cemeteries and named buildings. Street furniture (benches, ATMs,
            information boards, plaques) is left out. venue_tags adds kinds ("healthcare",
            "highway=rest_area") and venue_skip_tags removes them ("craft", "shop=kiosk"). Points, and outlines for areas. Read from the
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

SCHEMA_VERSION = 1  # unchanged until a first release; then bump on incompatible changes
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
    "attraction": None,       # rides and animal enclosures, often with no tourism tag
    "highway": {"pedestrian", "trailhead"},   # pedestrian: areas only (squares, plazas)
    "landuse": {"cemetery"},
    "building": None,
}
# Extra kinds kept only when the object is an area.
AREA_ONLY = {("highway", "pedestrian")}
# historic=memorial is mostly plaques and Stolpersteine; kept for these kinds of memorial,
# or when it has Wikidata or is an area, but never these (Stolpersteine have Wikidata).
MEMORIALS = {"war_memorial", "statue", "monument", "sculpture", "obelisk"}
SMALL_MEMORIALS = {"stolperstein", "plaque", "blue_plaque", "ghost_bike", "bench", "tree"}
# Values of the base keys that are street furniture, not places anyone goes to.
SKIP_VALUES = {
    "amenity": {"bench", "waste_basket", "waste_disposal", "parking_space", "parking_entrance",
                "bicycle_parking", "motorcycle_parking", "vending_machine", "post_box", "recycling",
                "drinking_water", "telephone", "clock", "atm", "toilets", "shelter", "fire_hydrant",
                "grit_bin", "letter_box", "water_point", "bbq", "hunting_stand", "loading_dock"},
    "leisure": {"picnic_table", "firepit", "slipway", "track", "outdoor_seating", "swimming_pool"},
    "historic": {"boundary_stone", "milestone", "memorial"},
}
# A value kept only with a second tag: tourism=information only for offices and visitor
# centres, not boards, maps and guideposts.
REQUIRES = {("tourism", "information"): ("information", {"office", "visitor_centre"})}
SKIP_BUILDINGS = {"house", "garage", "shed", "roof", "detached", "residential"}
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
# Broader Overture categories (the most common ones left unmapped in a US build: 99% of them).
OVERTURE_TO_OSM.update({
    "personal_or_beauty_service": ("shop", "beauty"), "automotive_service": ("shop", "car_repair"),
    "vehicle_service": ("shop", "car_repair"), "hardware_home_and_garden_store": ("shop", "doityourself"),
    "wellness_service": ("shop", "massage"), "food_and_beverage_store": ("shop", "convenience"),
    "social_or_community_service": ("amenity", "social_facility"), "food_bank": ("amenity", "social_facility"),
    "sport_or_fitness_facility": ("leisure", "sports_centre"), "sports_and_recreation": ("leisure", "sports_centre"),
    "sport_or_recreation_club": ("leisure", "sports_centre"), "fitness_studio": ("leisure", "fitness_centre"),
    "animal_or_pet_service": ("shop", "pet_grooming"), "animal_and_pet_store": ("shop", "pet"),
    "auto_dealer": ("shop", "car"), "vehicle_dealer": ("shop", "car"), "vehicle_parts_store": ("shop", "car_parts"),
    "electronics_store": ("shop", "electronics"), "flowers_and_gifts_store": ("shop", "gift"),
    "specialty_store": ("shop", "yes"), "shopping": ("shop", "yes"), "discount_store": ("shop", "variety_store"),
    "second_hand_store": ("shop", "second_hand"), "sporting_goods_store": ("shop", "sports"),
    "arts_crafts_and_hobby_store": ("shop", "craft"), "books_music_and_video_store": ("shop", "books"),
    "personal_care_and_beauty_store": ("shop", "cosmetics"), "warehouse_club_store": ("shop", "wholesale"),
    "office_supply_store": ("shop", "stationery"), "department_store": ("shop", "department_store"),
    "musical_instrument_and_pro_audio_store": ("shop", "musical_instrument"), "toys_and_games_store": ("shop", "toys"),
    "recreational_equipment_rental": ("shop", "rental"), "psychic_advising": ("shop", "psychic"),
    "travel_service": ("shop", "travel_agency"), "pharmacy_and_drug_store": ("amenity", "pharmacy"),
    "government_office": ("office", "government"), "government_department": ("office", "government"),
    "community_and_government": ("office", "government"), "civic_organization": ("office", "association"),
    "youth_organization": ("office", "association"), "sport_league": ("office", "association"),
    "labor_union": ("office", "union"), "political_organization": ("office", "political_party"),
    "research_institute": ("office", "research"), "public_utility": ("office", "energy_supplier"),
    "electric_utility_provider": ("office", "energy_supplier"), "water_utility_provider": ("office", "water_utility"),
    "tutoring_service": ("office", "educational_institution"),
    "specialty_school": ("amenity", "school"), "place_of_learning": ("amenity", "school"),
    "education": ("amenity", "school"), "educational_service": ("amenity", "school"),
    "educational_facility": ("amenity", "school"), "elementary_school": ("amenity", "school"),
    "middle_school": ("amenity", "school"), "high_school": ("amenity", "school"),
    "preschool": ("amenity", "kindergarten"), "campus_building": ("amenity", "university"),
    "religious_organization": ("amenity", "place_of_worship"), "jewish_place_of_worship": ("amenity", "place_of_worship"),
    "muslim_place_of_worship": ("amenity", "place_of_worship"),
    "lodging": ("tourism", "hotel"), "private_lodging": ("tourism", "guest_house"), "resort": ("leisure", "resort"),
    "rv_park": ("tourism", "caravan_site"), "fire_station": ("amenity", "fire_station"),
    "police_station": ("amenity", "police"), "courthouse": ("amenity", "courthouse"),
    "arts_and_entertainment": ("amenity", "arts_centre"), "arts_and_crafts_space": ("amenity", "arts_centre"),
    "farmers_market": ("amenity", "marketplace"), "smoothie_juice_bar": ("amenity", "cafe"),
    "non_alcoholic_beverage_venue": ("amenity", "cafe"), "food_truck_stand": ("amenity", "fast_food"),
    "music_venue": ("amenity", "music_venue"), "event_venue": ("amenity", "events_venue"),
    "fairgrounds": ("amenity", "events_venue"), "performing_arts_venue": ("amenity", "theatre"),
    "theatre_venue": ("amenity", "theatre"), "taxi_or_ride_share_service": ("amenity", "taxi"),
    "fueling_station": ("amenity", "fuel"), "community_center": ("amenity", "community_centre"),
    "social_club": ("amenity", "social_centre"), "lounge": ("amenity", "bar"), "dance_club": ("amenity", "nightclub"),
    "emergency_or_urgent_care_facility": ("amenity", "clinic"), "urgent_care_clinic": ("amenity", "clinic"),
    "emergency_department": ("amenity", "hospital"), "swimming_pool": ("leisure", "swimming_pool"),
    "marina": ("leisure", "marina"), "sport_field": ("leisure", "pitch"), "sport_court": ("leisure", "pitch"),
    "stadium_arena": ("leisure", "stadium"), "skate_park": ("leisure", "pitch"), "dog_park": ("leisure", "dog_park"),
    "nature_reserve": ("leisure", "nature_reserve"), "arcade": ("leisure", "amusement_arcade"),
    "gaming_venue": ("leisure", "amusement_arcade"), "amusement_park": ("tourism", "theme_park"),
    "brewery": ("craft", "brewery"), "winery": ("craft", "winery"), "lake": ("natural", "water"),
    "bridge": ("man_made", "bridge"), "military_site": ("landuse", "military"),
    "recreational_trail_or_path": ("highway", "path"),
})
SOCIAL_KEYS = ("contact:facebook", "contact:instagram", "contact:twitter", "contact:mastodon",
               "contact:youtube", "contact:tiktok", "facebook", "instagram", "twitter")
OUTLINE_SIMPLIFY = 0.00002  # degrees (~2 m)
# Large venues of which an outline holds one: a place of the same kind inside is the venue.
BIG_KINDS = {("aeroway", "aerodrome"), ("tourism", "theme_park"), ("tourism", "zoo"), ("leisure", "stadium"),
             ("amenity", "university"), ("leisure", "golf_course"), ("tourism", "aquarium")}
MATCH_M = 100           # an Overture place within this distance with a similar name is the same venue
CELL = 0.001            # degrees, for near lookups


def settings_defaults(settings):
    d = {"venue_sources": ["osm", "overture"], "venue_outlines": True, "venue_hours": True,
         "venue_extra_kinds": True, "venue_ranking": True, "venue_details": True,
         "venue_min_confidence": 0.7, "venue_overture_require_contact": True, "venue_overture_categories": DEFAULT_OVERTURE_CATEGORIES,
         "venue_languages": ["en"], "venue_closed": False, "venue_addresses": True, "venue_tags": [], "venue_skip_tags": []}
    d.update({k: v for k, v in settings.items() if k.startswith("venue_") and v is not None})
    return d


# --- OSM -------------------------------------------------------------------------------

def parse_tags(items):
    """["attraction", "healthcare=hospital", ...] -> {key: set of values, or None for any}."""
    out = {}
    for item in items or []:
        k, _, v = str(item).partition("=")
        k, v = k.strip(), v.strip()
        if not k:
            continue
        if not v or v == "*":
            out[k] = None
        elif out.get(k, set()) is not None:
            out.setdefault(k, set()).add(v)
    return out


class Kinds:
    """Which OSM objects are venues: the base keys, the extra kinds (venue_extra_kinds),
    venue_tags added and venue_skip_tags taken away (lists of "key" or "key=value")."""

    def __init__(self, s):
        self.extra = dict(EXTRA_KINDS) if s.get("venue_extra_kinds", True) else {}
        self.added = parse_tags(s.get("venue_tags"))
        self.skipped = parse_tags(s.get("venue_skip_tags"))

    def keys(self):
        """osmium tags-filter expressions (key, or key=v1,v2) for the candidates."""
        exprs = {k: None for k in BASE_KEYS}
        for source in (self.extra, self.added):
            for k, values in source.items():
                if k in exprs and exprs[k] is None:
                    continue
                exprs[k] = None if values is None else (exprs.get(k) or set()) | values
        return [k if v is None else f"{k}={','.join(sorted(v))}" for k, v in exprs.items()]

    def _skipped(self, k, v):
        vals = self.skipped.get(k, set())
        return vals is None or v in vals

    def of(self, tags, area=False):
        """(key, value) of the tag that makes the object a venue, or None."""
        boundary = tags.get("boundary")
        if boundary and boundary not in EXTRA_KINDS["boundary"] and "boundary" not in self.added:
            return None  # historic wards, parishes, registration districts: areas, not places to go
        for k in BASE_KEYS:
            v = tags.get(k)
            if not v or v in ("no", "vacant", "disused") or self._skipped(k, v):
                continue
            added = self.added.get(k, set())
            if ((k, v) == ("historic", "memorial") and tags.get("memorial") not in SMALL_MEMORIALS
                    and (tags.get("memorial") in MEMORIALS or tags.get("wikidata") or area)):
                return k, v
            if v in SKIP_VALUES.get(k, ()) and not (added is None or v in added):
                continue
            need = REQUIRES.get((k, v))
            if need and tags.get(need[0]) not in need[1] and not (added is not None and v in added):
                continue
            return k, v
        for source in (self.extra, self.added):
            for k, values in source.items():
                v = tags.get(k)
                if not v or v == "no" or (values is not None and v not in values) or self._skipped(k, v):
                    continue
                if k == "building" and v in SKIP_BUILDINGS and source is self.extra:
                    continue
                if (k, v) in AREA_ONLY and not area and source is self.extra:
                    continue
                if k == "man_made" and v == "tower" and tags.get("tower:type") in ("communication", "cooling", "lighting"):
                    continue  # transmitters named after radio stations, not places to go
                return k, v
        return None


def osm_filter(raw, kinds, tmpdir, closed=False):
    """A small file of named venue candidates (and the nodes and ways they need)."""
    keys = kinds.keys()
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


def kind_of(tags, extra_kinds=True, area=False):
    """The kind of a venue with the default settings (for tests and tools)."""
    return Kinds({"venue_extra_kinds": extra_kinds}).of(tags, area)


def closed_kind(tags, kinds, area=False):
    """(kind, name) of a venue that closed: its kind only behind a lifecycle prefix
    (disused:shop=bakery), its name as name or with the same prefix (was:name)."""
    for p in LIFECYCLE:
        bare = {k[len(p):]: v for k, v in tags.items() if k.startswith(p)}
        if not bare:
            continue
        kind = kinds.of(bare, area)  # from the prefixed keys only: a live building=yes stays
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
        kinds = Kinds(s)
        small = osm_filter(raw, kinds, tmp, s["venue_closed"])
        for o in osmium.FileProcessor(small).with_areas():
            if o.is_way() or o.is_relation():
                continue  # closed ways and multipolygons come back as areas
            tags = {t.k: t.v for t in o.tags}
            status = None
            kind = kinds.of(tags, o.is_area()) if "name" in tags else None
            if not kind and s["venue_closed"]:
                kind, name = closed_kind(tags, kinds, o.is_area())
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


GENERIC_WORDS = {"airport", "international", "intl", "regional", "terminal", "gate", "park", "theme",
                 "stadium", "arena", "university", "college", "campus", "zoo", "aquarium", "golf", "club",
                 "course", "the", "and", "airways", "airlines", "aeropuerto", "aeroporto", "flughafen"}


def shares_words(kn, o):
    """Whether a distinctive word of the Overture name (kn, normalized; at least 4 letters,
    not a word like "airport" or "gate") appears in one of the OSM venue's names, compared
    without spaces: "Flughafen Orlando" and "Orlando International Airport", "Aeropuerto
    de Fortlauderdale" and "Fort Lauderdale-Hollywood International Airport". Not "Gate
    C34", "Air Canada" or "Galaxy's Edge"."""
    import re
    words = {w for w in re.findall(r"\w+", (kn or "").lower()) if len(w) >= 4 and w not in GENERIC_WORDS}
    if not words:
        return False
    for v in {o["name"], *(o.get("names") or {}).values(), *(o.get("alt_names") or [])}:
        flat = re.sub(r"\W+", "", (v or "").lower())
        if any(w in flat for w in words):
            return True
    return False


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
    # Places inside OSM outlines: distance 0, however large the outline. Places near an
    # outline: their distance to its edge, not to its point (an airport's point can be 1 km
    # from the Overture copy at its terminal).
    c.execute("CREATE OR REPLACE TEMP TABLE within_pairs (n BIGINT, i BIGINT, d DOUBLE, inside BOOLEAN)")
    outlined = [i for i, r in enumerate(osm) if r.get("geom") is not None]
    if outlined:
        pts = c.execute(f"SELECT n, lon, lat FROM ovt WHERE n > {n0} AND n <= {n1}").fetchnumpy()
        if len(pts["n"]):
            geoms = [osm[i]["geom"] for i in outlined]
            tree = shapely.STRtree(geoms)
            points = shapely.points(pts["lon"], pts["lat"])
            src, dst = tree.query(points, predicate="dwithin", distance=MATCH_M / 111320)
            # Degrees to metres at the latitude scale: overstates east-west distances, so it errs
            # towards not matching.
            dist = shapely.distance(points[src], np.asarray(geoms, dtype=object)[dst]) * 111320
            pairs = np.column_stack([pts["n"][src], np.asarray(outlined)[dst], dist, dist == 0])
            pfile = os.path.join(tmpdir, "within.csv")
            np.savetxt(pfile, pairs, fmt=["%d", "%d", "%.1f", "%d"], delimiter=",")
            c.execute(f"INSERT INTO within_pairs SELECT n, i, d, inside::BOOLEAN FROM read_csv('{pfile}', header = false, "
                      "columns = {'n': 'BIGINT', 'i': 'BIGINT', 'd': 'DOUBLE', 'inside': 'INTEGER'})")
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
            SELECT w.n, w.i, k.ko, v.kn, w.d, w.inside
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
    # Inside a large venue of one kind (an airport, a theme park), a place of the same kind
    # sharing a distinctive word with one of the venue's names is that venue: "Sofia Vasil
    # Levski Airport (SOF)" in the outline of "Летище „Васил Левски“ - София" (name:en
    # "Sofia Airport"). Not "Gate C34" or "Galaxy's Edge", which Overture also files as an
    # airport or a theme park.
    # Only the smallest such venue around the place: a park inside a resort mapped as a
    # theme park too (Hollywood Studios in Walt Disney World) is compared with the park.
    smallest = {}
    for n, i, basic, kn in c.execute(f"""SELECT w.n, w.i, v.basic, v.kn FROM within_pairs w JOIN ovt v ON v.n = w.n
                                         WHERE w.inside AND v.n > {n0} AND v.n <= {n1}""").fetchall():
        o = osm[i]
        if (n not in best and (o["category_key"], o["category"]) in BIG_KINDS
                and OVERTURE_TO_OSM.get(basic or "") == (o["category_key"], o["category"])):
            a = area_m2(o["geom"], o["lat"])
            if n not in smallest or a < smallest[n][0]:
                smallest[n] = (a, i, kn)
    for n, (_, i, kn) in smallest.items():
        if (n in closed_n) == bool(osm[i].get("status")) and shares_words(kn, osm[i]):
            best[n] = (0.0, i)
    if best:
        c.execute("CREATE OR REPLACE TEMP TABLE matched (n BIGINT, i BIGINT)")
        c.executemany("INSERT INTO matched VALUES (?, ?)", [(n, i) for n, (_, i) in best.items()])
        fields = ("url", "phone", "email", "brand", "postcode", "locality", "region", "country_code", "confidence")
        for row in c.execute(f"SELECT m.i, {', '.join('v.' + f for f in fields)}, v.basic, v.uid "
                             "FROM matched m JOIN ovt v USING (n)").fetchall():
            o = osm[row[0]]
            o["source"] = "osm+overture"
            for f, v in zip(fields, row[1:-2]):
                if v and not o.get(f):
                    o[f] = v
            o.setdefault("overture_category", row[-2])
            # The Overture id still finds the venue (Overture ids are meant to outlive edits).
            o.setdefault("aliases", []).append(row[-1])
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


# --- Addresses for venues without one --------------------------------------------------

ADDRESS_M = 30          # the nearest address point within this distance is the venue's
ADDRESS_CELL = 0.0005   # degrees, for the lookup grid
ADDRESS_MAX_AREA = 5000  # m²: larger venues don't get a neighbour's address
NO_ADDRESS_KEYS = {"natural", "waterway", "highway", "landuse", "boundary", "place", "man_made", "attraction"}


def address_points(files, cells, tmpdir):
    """{cell: [(lon, lat, number, street, city, postcode)]} of the address points in the
    files (nodes, and ways at the mean of their nodes) that fall in the wanted cells."""
    found = {}
    for i, path in enumerate(files):
        small = os.path.join(tmpdir, f"addr{i}.osm.pbf")
        subprocess.run(["osmium", "tags-filter", "--overwrite", "-o", small, path, "nw/addr:housenumber"],
                       check=True, stdout=subprocess.DEVNULL)
        for o in osmium.FileProcessor(small).with_locations():
            if o.is_relation():
                continue
            tags = o.tags
            if "addr:housenumber" not in tags or "addr:street" not in tags:
                continue
            if o.is_node():
                if not o.location.valid():
                    continue
                lon, lat = o.location.lon, o.location.lat
            else:
                pts = [(n.lon, n.lat) for n in o.nodes if n.location.valid()]
                if not pts:
                    continue
                lon, lat = sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)
            cell = (math.floor(lon / ADDRESS_CELL), math.floor(lat / ADDRESS_CELL))
            if cell in cells:
                found.setdefault(cell, []).append((lon, lat, tags["addr:housenumber"], tags["addr:street"],
                                                   tags.get("addr:city"), tags.get("addr:postcode")))
        os.remove(small)
    return found


def nearest_addresses(targets, files, tmpdir):
    """{key: address dict} for targets {key: (lon, lat)}: the nearest address point within
    ADDRESS_M."""
    t = time.time()
    cells = set()
    for lon, lat in targets.values():
        cx, cy = math.floor(lon / ADDRESS_CELL), math.floor(lat / ADDRESS_CELL)
        cells.update((cx + dx, cy + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1))
    points = address_points(files, cells, tmpdir)
    out = {}
    for key, (lon, lat) in targets.items():
        cx, cy = math.floor(lon / ADDRESS_CELL), math.floor(lat / ADDRESS_CELL)
        k = math.cos(math.radians(lat))
        best, best_d = None, ADDRESS_M
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for p in points.get((cx + dx, cy + dy), ()):
                    d = 111320 * math.hypot((p[0] - lon) * k, p[1] - lat)
                    if d <= best_d:
                        best, best_d = p, d
        if best:
            out[key] = {"street_number": best[2], "street": best[3], "locality": best[4], "postcode": best[5]}
    log(f"      addresses: {len(out):,} of {len(targets):,} venues without a street got the nearest address"
        f" ({time.time() - t:.0f}s)")
    return out


COUNTRY_CELL = 0.02     # degrees (~2 km): venues without a country take their area's


def country_cells(c, osm):
    """{cell: country code} of cells of COUNTRY_CELL where at least 90% of the venues that
    have a country have the same one. Border towns (Lifford and Strabane) are left out."""
    from collections import Counter
    counts = {}
    for r in osm:
        if r.get("country_code"):
            key = (math.floor(r["lon"] / COUNTRY_CELL), math.floor(r["lat"] / COUNTRY_CELL))
            counts.setdefault(key, Counter())[r["country_code"]] += 1
    for x, y, cc, n in c.execute(f"""SELECT floor(lon / {COUNTRY_CELL})::BIGINT, floor(lat / {COUNTRY_CELL})::BIGINT,
                                     country_code, count(*) FROM ovt WHERE country_code IS NOT NULL
                                     AND length(country_code) = 2 GROUP BY 1, 2, 3""").fetchall():
        counts.setdefault((x, y), Counter())[cc] += n
    out = {}
    for k, v in counts.items():
        cc, n = v.most_common(1)[0]
        out[k] = cc if n >= 0.9 * sum(v.values()) else None
    return out


def country_of(cells, lon, lat):
    """The cell's country; for a cell without venues that have one, the neighbours' when
    they all agree."""
    x, y = math.floor(lon / COUNTRY_CELL), math.floor(lat / COUNTRY_CELL)
    if (x, y) in cells:
        return cells[(x, y)]
    near = {cells[(x + dx, y + dy)] for dx in (-1, 0, 1) for dy in (-1, 0, 1) if (x + dx, y + dy) in cells}
    return near.pop() if len(near) == 1 else None


def fill_address(r, a):
    if a and not r.get("street"):
        for k, v in a.items():
            if v and not r.get(k):
                r[k] = v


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
    CREATE TABLE venue_alias (uid TEXT PRIMARY KEY, id INTEGER NOT NULL) WITHOUT ROWID;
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
        vid = self.cur.lastrowid
        self.cur.execute("INSERT INTO venue_rtree VALUES (?, ?, ?, ?, ?)", (vid, x0, x1, y0, y1))
        for alias in r.get("aliases") or ():
            if alias not in self.seen:
                self.cur.execute("INSERT OR IGNORE INTO venue_alias VALUES (?, ?)", (alias, vid))

    def close(self, meta):
        db = self.db
        closed = db.execute("SELECT count(*) FROM venue WHERE status IS NOT NULL").fetchone()[0]
        meta = {**meta, "closed": closed}
        db.execute("INSERT INTO venue_fts (rowid, name, alt_names) SELECT id, name, coalesce(alt_names, '') FROM venue")
        # For finding a venue's children (Thereabouts' /v1/venue/{uid}/children).
        db.execute("CREATE INDEX venue_parent ON venue (parent) WHERE parent IS NOT NULL")
        db.executemany("INSERT INTO meta VALUES (?, ?)",
                       [(k, v if isinstance(v, str) else json.dumps(v)) for k, v in
                        {"schema_version": SCHEMA_VERSION, **meta, "count": len(self.seen)}.items()])
        db.commit()
        db.execute("VACUUM")
        db.close()
        os.replace(self.tmp, self.out)
        return len(self.seen)


def overture_rows(c, s, langs, parent_of, address_of=None, countries=None):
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
            if address_of:
                fill_address(r, address_of.get(v["n"]))
            if countries and not r["country_code"]:
                r["country_code"] = country_of(countries, r["lon"], r["lat"])
            if s["venue_ranking"]:
                r["prominence"] = prominence(r)
            yield r


def make_venues(extracts, out, settings, pipeline_version=None, address_files=None, attribution=None):
    """extracts: [(raw_path, url)]. address_files: .osm.pbf files with address points (the
    index's inputs), for venues without an address. Writes out (via out.new); returns the
    venue count."""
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

    address_of = {}
    if s["venue_addresses"] and address_files:
        # Not for large areas or kinds of place without a street address: a park or a peak
        # beside a house isn't at the house's address.
        targets = {("o", i): (r["lon"], r["lat"]) for i, r in enumerate(osm)
                   if not r.get("street") and (r.get("area") or 0) <= ADDRESS_MAX_AREA
                   and r["category_key"] not in NO_ADDRESS_KEYS}
        pts = c.execute("SELECT n, lon, lat, basic FROM ovt WHERE street IS NULL").fetchall()
        targets.update({("v", n): (lon, lat) for n, lon, lat, basic in pts
                        if OVERTURE_TO_OSM.get(basic or "", ("",))[0] not in NO_ADDRESS_KEYS | {"leisure"}
                        or basic in ("gym", "fitness_studio", "sport_or_fitness_facility")})
        with tempfile.TemporaryDirectory(dir=tmproot) as tmp:
            found = nearest_addresses(targets, address_files, tmp)
        for (kind, k), a in found.items():
            if kind == "o":
                fill_address(osm[k], a)
            else:
                address_of[k] = a

    # A country for venues without one (most OSM venues), so clients can format addresses:
    # the most common one among the venues within about 2 km.
    countries = country_cells(c, osm)
    for r in osm:
        if not r.get("country_code"):
            r["country_code"] = country_of(countries, r["lon"], r["lat"])

    w = Writer(out)
    for r in osm:
        r["names"] = keep_names(r.get("names"), langs)
        if s["venue_ranking"]:
            r["prominence"] = prominence(r)
        else:
            r.pop("confidence", None)
        w.add(r)
    del osm
    for r in overture_rows(c, s, langs, parent_of, address_of, countries):
        w.add(r)
    meta = {"built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "generator": "geogrist",
            "generator_version": pipeline_version or "", "overture_release": release or "",
            "regions": [u for _, u in extracts],
            "features": {k: s[k] for k in ("venue_sources", "venue_outlines", "venue_hours", "venue_extra_kinds",
                                           "venue_ranking", "venue_details", "venue_closed", "venue_addresses", "venue_tags",
                                           "venue_skip_tags")},
            "attribution": attribution or ("© OpenStreetMap contributors (ODbL)"
                                           + ("; Overture Maps Foundation (CDLA-Permissive-2.0)" if release else ""))}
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
    ap.add_argument("--addresses", action="append", default=[],
                    help=".osm.pbf with address points for venues without one (e.g. the index's inputs)")
    ap.add_argument("--tag", action="append", default=[], help="also venues with this key or key=value (venue_tags)")
    ap.add_argument("--skip-tag", action="append", default=[], help="not venues with this key or key=value (venue_skip_tags)")
    args = ap.parse_args()
    settings = {"venue_sources": args.sources.split(","), "venue_closed": args.closed,
                "venue_tags": args.tag, "venue_skip_tags": args.skip_tag}
    for f in ("outlines", "hours", "extra-kinds", "ranking", "details"):
        settings["venue_" + f.replace("-", "_")] = not getattr(args, "no_" + f.replace("-", "_"))
    make_venues(list(zip(args.extract, args.url)), args.out, settings, address_files=args.addresses)


if __name__ == "__main__":
    main()
