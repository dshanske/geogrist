"""Shared helpers for the pipeline tools: working folder, downloads, Geofabrik polygons,
DuckDB with Overture access, Census TIGER/Line files, the NAD and place-name matching."""

import json
import os
import re
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))


# Downloads, filtered extracts and converted sources. Large; never committed.
WORK = os.environ.get("PIPELINE_WORK") or os.path.join(os.path.dirname(HERE), "work")


# What build_index.cpp (v1.1.3) reads. tags-filter keeps the nodes of matching ways
# and the members of matching relations.
FILTER_EXPRESSIONS = [
    "nw/addr:housenumber",
    "w/addr:interpolation",
    "w/highway",
    "n/place",
    "wr/boundary=administrative,place,postal_code",
]


# Files scanned for Geofabrik URLs, to find each extract's .poly: PIPELINE_URL_SOURCES
# (colon-separated) plus any --urls.
URL_SOURCES = [p for p in os.environ.get("PIPELINE_URL_SOURCES", "").split(":") if p]


def log(*args):
    print(*args, file=sys.stderr, flush=True)


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024


def filtered_path(src):
    os.makedirs(os.path.join(WORK, "filtered"), exist_ok=True)
    return os.path.join(WORK, "filtered", os.path.basename(src))


def filter_extract(src):
    dest = filtered_path(src)
    if os.path.exists(dest) and os.path.getmtime(dest) >= os.path.getmtime(src):
        log(f"  filtered copy up to date: {dest}")
    else:
        log(f"  filtering into {dest} ...")
        t = time.time()
        subprocess.run(
            ["osmium", "tags-filter", "--overwrite", "-o", dest, src] + FILTER_EXPRESSIONS,
            check=True,
        )
        log(f"  filtered in {time.time() - t:.0f}s")
    return dest


def known_urls(extra):
    urls = {}
    for f in URL_SOURCES + (extra or []):
        try:
            text = open(f).read()
        except OSError:
            continue
        for line in text.splitlines():
            line = line.split("#", 1)[0]
            for u in re.findall(r"https://\S+?\.osm\.pbf", line):
                urls[os.path.basename(u)] = u
    return urls


def poly_wkt(url):
    """Geofabrik .poly for an extract URL, as WKT (outer rings only, holes subtracted)."""
    from shapely.geometry import Polygon
    from shapely.ops import unary_union

    cache = os.path.join(WORK, "poly", os.path.basename(url).replace("-latest.osm.pbf", ".poly"))
    os.makedirs(os.path.dirname(cache), exist_ok=True)
    if not os.path.exists(cache):
        poly_url = re.sub(r"-latest\.osm\.pbf$", ".poly", url)
        req = urllib.request.Request(poly_url, headers={"User-Agent": "geogrist"})
        with urllib.request.urlopen(req, timeout=60) as r, open(cache, "wb") as out:
            out.write(r.read())
    lines = [l.strip() for l in open(cache)][1:]
    outers, holes, ring, hole = [], [], None, False
    for l in lines:
        if ring is None:
            if l == "END":
                break
            hole, ring = l.startswith("!"), []
        elif l == "END":
            (holes if hole else outers).append(Polygon(ring))
            ring = None
        else:
            x, y = l.split()[:2]
            ring.append((float(x), float(y)))
    geom = unary_union(outers)
    if holes:
        geom = geom.difference(unary_union(holes))
    return geom.wkt, geom.bounds


_duck = None


def duck():
    global _duck
    if _duck is None:
        import duckdb
        _duck = duckdb.connect()
        if os.environ.get("PIPELINE_DUCKDB_EXTENSIONS"):  # preinstalled in the Docker image
            _duck.execute(f"SET extension_directory = '{os.environ['PIPELINE_DUCKDB_EXTENSIONS']}'")
        for e in ("httpfs", "spatial"):
            _duck.install_extension(e)
            _duck.load_extension(e)
        _duck.execute("SET s3_region='us-west-2'")
        # Large sorts (the NAD conversion) spill to disk instead of exhausting RAM.
        tmp = os.path.join(WORK, "duckdb-tmp")
        os.makedirs(tmp, exist_ok=True)
        _duck.execute(f"SET temp_directory = '{tmp}'")
        _duck.execute(f"SET memory_limit = '{os.environ.get('PIPELINE_DUCKDB_MEMORY', '6GB')}'")
        _duck.execute("SET preserve_insertion_order = false")
    return _duck


def overture_release():
    rows = duck().execute(
        "SELECT file FROM glob('s3://overturemaps-us-west-2/release/*/theme=divisions/type=division_area/*')"
    ).fetchall()
    return sorted({r[0].split("/")[4] for r in rows})[-1]


TIGER_YEAR = 2026


TIGER_BASE = f"https://www2.census.gov/geo/tiger/TIGER{TIGER_YEAR}"


NAD_URL = "https://data.transportation.gov/download/fc2s-wawr/application%2Fx-zip-compressed"


NAD_PARQUET = os.path.join(WORK, "nad", "nad.parquet")


# Keep source archives (the 8.5 GB NAD zip) after converting them; by default they are
# deleted, and a new release is downloaded again.
KEEP_DOWNLOADS = os.environ.get("PIPELINE_KEEP_DOWNLOADS", "").lower() in ("1", "true", "yes")


def fetch(url, dest):
    """Download url to dest once, through a .part file. Returns dest."""
    if os.path.exists(dest):
        return dest
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    log(f"    downloading {url}")
    subprocess.run(["curl", "-fsSL", "--retry", "3", "-o", dest + ".part", url], check=True)
    os.replace(dest + ".part", dest)
    time.sleep(0.5)  # gentle with census.gov
    return dest


def tiger(layer, key):
    """Local path of a TIGER zip, e.g. tiger('PLACE', '44') -> tl_2026_44_place.zip."""
    name = f"tl_{TIGER_YEAR}_{key}_{layer.lower()}.zip"
    return "/vsizip/" + fetch(f"{TIGER_BASE}/{layer}/{name}", os.path.join(WORK, "tiger", layer.lower(), name))


def us_counties(wkt):
    """US counties intersecting the polygon: [(GEOID, STATEFP, STUSPS)]."""
    c = duck()
    return c.execute(f"""
        SELECT co.GEOID, co.STATEFP, st.STUSPS
        FROM ST_Read('{tiger("COUNTY", "us")}') co
        JOIN ST_Read('{tiger("STATE", "us")}') st USING (STATEFP)
        WHERE ST_Intersects(co.geom, ST_GeomFromText('{wkt}'))
        ORDER BY 1
    """).fetchall()


SUFFIXES = (" charter township", " township", " town", " city", " village", " borough", " plantation", " cdp")


PREFIXES = ("city of ", "town of ", "village of ", "borough of ", "township of ", "charter township of ")


def norm_place(name):
    n = name.lower().strip()
    for p in PREFIXES:
        if n.startswith(p):
            n = n[len(p):]
    for suf in SUFFIXES:
        if n.endswith(suf):
            n = n[: -len(suf)]
    return n.replace("saint ", "st ").replace("st. ", "st ").strip()


def place_keys(name):
    """Normalised forms of a TIGER name: 'San Buenaventura (Ventura)' gives both names."""
    m = re.match(r"^(.*?)\s*\((.*)\)\s*$", name)
    return {norm_place(x) for x in (m.groups() if m else (name,))}


def prepare_nad():
    """Download the NAD text release and convert it once to a Parquet file of the columns we use."""
    if os.path.exists(NAD_PARQUET):
        return NAD_PARQUET
    nad_dir = os.path.dirname(NAD_PARQUET)
    zip_path = os.path.join(nad_dir, "TXT.zip")
    if not os.path.exists(zip_path):
        log(f"  downloading the National Address Database (about 8.5 GB) from {NAD_URL}")
        fetch(NAD_URL, zip_path)
    txts = [n for n in subprocess.run(["unzip", "-Z1", zip_path], capture_output=True, text=True,
                                      check=True).stdout.split() if n.lower().endswith(".txt")]
    if not txts:
        raise RuntimeError(f"no .txt inside {zip_path}")
    txt = os.path.join(nad_dir, os.path.basename(txts[0]))
    if not os.path.exists(txt):
        log(f"  unzipping {txts[0]} (large) ...")
        subprocess.run(["unzip", "-o", "-j", zip_path, txts[0], "-d", nad_dir], check=True)
    log("  converting NAD to Parquet ...")
    c = duck()
    c.execute(f"""
        COPY (
            SELECT AddNo_Full AS number, StNam_Full AS street, Unit AS unit,
                   Inc_Muni AS municipality, Post_City AS postal_city, Uninc_Comm AS community,
                   County AS county, State AS state, Zip_Code AS postcode,
                   TRY_CAST(Longitude AS DOUBLE) AS lon, TRY_CAST(Latitude AS DOUBLE) AS lat,
                   Placement AS placement, Addr_Type AS addr_type, NAD_Source AS source
            FROM read_csv('{txt}', header = true, all_varchar = true, quote = '"')
            WHERE TRY_CAST(Longitude AS DOUBLE) IS NOT NULL
            ORDER BY state, lat
        ) TO '{NAD_PARQUET}.part' (FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 100000)
    """)
    os.replace(NAD_PARQUET + ".part", NAD_PARQUET)
    os.remove(txt)
    if not KEEP_DOWNLOADS:
        log(f"  removing {zip_path} (set PIPELINE_KEEP_DOWNLOADS=1 to keep it)")
        os.remove(zip_path)
    return NAD_PARQUET


CLDR_TERRITORIES = ("https://raw.githubusercontent.com/unicode-org/cldr-json/main/cldr-json/"
                    "cldr-core/supplemental/territoryInfo.json")


def official_languages():
    """{country code (upper case): {language codes}} with official status, national or
    regional, from Unicode CLDR (downloaded once into work/cldr/)."""
    path = fetch(CLDR_TERRITORIES, os.path.join(WORK, "cldr", "territoryInfo.json"))
    with open(path) as fh:
        info = json.load(fh)["supplemental"]["territoryInfo"]
    return {cc: {lang for lang, v in t.get("languagePopulation", {}).items() if v.get("_officialStatus")}
            for cc, t in info.items()}


# --- Attribution ---------------------------------------------------------------------------

NO_ATTRIBUTION = {"CC0-1.0", "PDDL-1.0", "DL-DE-ZERO-2.0"}


def needs_credit(license):
    """Whether data under this licence must be credited where it is shown."""
    return not (license.startswith("LicenseRef-Public-Domain") or license in NO_ATTRIBUTION)


def attribution(credits, stages, us, venues):
    """(full text for ATTRIBUTION.txt, short line for answers) from the address credits
    (addresses-*.json) and what the build used."""
    full = ["OpenStreetMap: © OpenStreetMap contributors, ODbL 1.0 (https://www.openstreetmap.org/copyright)"]
    if "boundaries" in stages:
        full.append("Overture Maps Foundation divisions (country and state areas): ODbL 1.0 / CDLA-Permissive-2.0")
        if us:
            full.append("US Census Bureau TIGER/Line (places, ZIP code areas): public domain")
    if venues:
        full.append("Overture Maps Foundation places: CDLA-Permissive-2.0")
    by = {}
    for c in credits:
        key = (c["dataset"], c["license"])
        by[key] = by.get(key, 0) + c["count"]
    credited = sorted(k for k in by if needs_credit(k[1]))
    if by:
        full.append("Addresses (via Overture Maps Foundation unless noted), by source dataset and licence:")
        for (dataset, lic), n in sorted(by.items(), key=lambda kv: -kv[1]):
            full.append(f"  {dataset}: {lic}, {n:,} addresses" + ("  [credit required]" if needs_credit(lic) else ""))
    short = "© OpenStreetMap contributors (ODbL)" + ("; Overture Maps Foundation (CDLA-Permissive-2.0)" if venues else "")
    if credited:
        short += "; addresses: " + ", ".join(f"{d} ({lic})" for d, lic in credited)
    return "\n".join(full) + "\n", short
