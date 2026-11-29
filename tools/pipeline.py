#!/usr/bin/env python3
"""Prepare traccar-geocoder data folders: download, enhance and index, only when needed.

  pipeline.py prepare [--config pipeline.toml] [--server NAME]... [--force] [--dry-run] [--rebuilt-exit-code N]
  pipeline.py status  [--config pipeline.toml]
  pipeline.py check   [--config pipeline.toml]   # validate the config, report every problem

The config (TOML) names one or more servers, each a traccar-geocoder data folder:

  [defaults]                  # optional; any server setting
  max_age = "30d"

  [servers.geocoder]
  data_dir = "/data/geocoder" # the folder the geocoder container mounts at /data
  regions = ["https://download.geofabrik.de/europe/monaco-latest.osm.pbf"]
  # regions_file = "regions.txt"  # instead: one URL per line, # comments

Server settings (default):
  data_dir        required. The pipeline writes pbf/ (what the index is built from),
                  index/ and pipeline.json (what it was built from) there.
  regions         list of Geofabrik (or other) .osm.pbf URLs, or
  regions_file    a file listing them; relative paths are relative to the config file.
  max_age         rebuild after this long: "30d", "12h", or "off" (30d).
  check_sources   after max_age, rebuild only if a source changed (true).
  stages          enhancements, in order (["filter"]). "filter" keeps only what the indexer
                  reads; "boundaries" adds cut-off country and state boundaries and US
                  census-designated places in a separate file (see boundaries.py);
                  "addresses" adds OSM addresses with addr:place but no street, and
                  addresses from other sources not already in the extract (addresses.py).
  boundary_levels admin levels the boundaries stage completes ([2, 4]).
  census_places   add US census-designated places (true).
  postal_codes    add US ZIP code areas (Census ZCTAs) as postcode boundaries (true).
  disputed        "skip" (default): don't complete countries with a border Overture marks
                  disputed, or their states; "include" completes them too.
  address_sources sources in priority order (["nad", "overture"]); nad is used only for
                  US extracts and downloads the NAD once (8.5 GB) into work/nad/; "tiger"
                  (US, give it last) adds TIGER address ranges as interpolation where no
                  source has addresses (interpolation.py).
  address_exclude_licenses
                  leave out source records with these licences
                  (["LicenseRef-Proprietary"]); [] keeps every record.
  addr_place      write addr:place-only addresses with the place as street (true).
  address_city    "none" (default): imported addresses carry no addr:city, so the city
                  comes from boundaries; "source": the source's postal city.
  name_language   an OSM language code ("en"): countries, regions, cities and other places
                  are indexed with their name in it (name:en) where they have one, so
                  answers don't come in the local script (unset: local names; names.py).
  name_language_streets
                  translate street names too (false).
  venues          also write a venue database for Thereabouts to <data_dir>/venues/
                  venues.sqlite (false); venue_* settings choose its sources and contents
                  (see venues.py).
  street_level, admin_level, all_roads
                  passed to build-index, as the image's STREET_LEVEL, ADMIN_LEVEL and
                  INDEX_ALL_ROADS do. Give the server the same levels.

prepare rebuilds a server when there is no index, when the config, the pipeline or the
index builder changed since the last build, when --force is given or a file named
"rebuild" exists in data_dir, or when max_age has passed (and, with check_sources, a
source changed). Otherwise it leaves the index alone and exits in seconds.

The index is built into index.new and renamed into place. A running server keeps
serving the old index (it maps the files at startup) until it is restarted, so the
only downtime is the restart. Without build-index on the PATH, prepare deletes the
index instead, and the geocoder image builds it when it starts.

If a rebuild fails (a download, say), the old index stays in place and is still served;
prepare then fails only for a server left without any index, or with --strict, so a
geocoder that waits for it still starts. With --rebuilt-exit-code N, prepare exits with
N when it rebuilt anything, so a scheduled job can restart only the servers that need it.
"""

import argparse
import datetime as dt
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib

from common import WORK, filter_extract, log
from names import localize

PIPELINE_VERSION = "1.0.0-beta.1"  # bump when output changes, so indexes get rebuilt
MANIFEST = "pipeline.json"
DEFAULTS = {"max_age": "30d", "check_sources": True, "stages": ["filter"],
            "address_exclude_licenses": ["LicenseRef-Proprietary"]}
KNOWN = {"data_dir", "regions", "regions_file", "max_age", "check_sources", "stages",
         "street_level", "admin_level", "all_roads",
         "boundary_levels", "census_places", "postal_codes", "disputed",
         "address_sources", "address_exclude_licenses", "addr_place", "address_city",
         "venues", "venue_sources", "venue_outlines", "venue_hours", "venue_extra_kinds", "venue_ranking",
         "venue_details", "venue_min_confidence", "venue_overture_categories",
         "venue_overture_require_contact", "venue_languages", "venue_closed",
         "venue_tags", "venue_skip_tags", "venue_addresses",
         "name_language", "name_language_streets"}
VENUE_KEYS = sorted(k for k in KNOWN if k == "venues" or k.startswith("venue_"))
STAGES = {"filter", "boundaries", "addresses"}


# --- Config ------------------------------------------------------------------------

def parse_age(value):
    if value in (None, False, "off", "never", 0):
        return None
    m = re.fullmatch(r"\s*(\d+)\s*([dhm])\s*", str(value))
    if not m:
        raise SystemExit(f"bad max_age {value!r}: use e.g. 30d, 12h or off")
    return int(m.group(1)) * {"d": 86400, "h": 3600, "m": 60}[m.group(2)]


# Value rules for the settings, checked by load_config: (kind, detail).
RULES = {
    "max_age": ("age", None), "check_sources": ("bool", None), "stages": ("list_of", STAGES),
    "street_level": ("int", (1, 12)), "admin_level": ("int", (1, 12)), "all_roads": ("bool", None),
    "boundary_levels": ("int_list", (2, 12)), "census_places": ("bool", None), "postal_codes": ("bool", None),
    "disputed": ("one_of", {"skip", "include"}),
    "address_sources": ("list_of", {"nad", "overture", "tiger"}), "address_exclude_licenses": ("str_list", None),
    "addr_place": ("bool", None), "address_city": ("one_of", {"none", "source"}),
    "name_language": ("language", None), "name_language_streets": ("bool", None),
    "venues": ("bool", None), "venue_sources": ("list_of", {"osm", "overture"}),
    "venue_outlines": ("bool", None), "venue_hours": ("bool", None), "venue_extra_kinds": ("bool", None),
    "venue_ranking": ("bool", None), "venue_details": ("bool", None), "venue_closed": ("bool", None),
    "venue_addresses": ("bool", None), "venue_overture_require_contact": ("bool", None),
    "venue_min_confidence": ("number", (0, 1)), "venue_overture_categories": ("str_list", None),
    "venue_languages": ("str_list", None), "venue_tags": ("tags", None), "venue_skip_tags": ("tags", None),
    "regions": ("urls", None), "regions_file": ("str", None), "data_dir": ("str", None),
}


def check_value(key, value):
    """An error message for a setting's value, or None."""
    kind, detail = RULES.get(key, (None, None))
    if kind == "bool" and not isinstance(value, bool):
        return f"{key} must be true or false, not {value!r}"
    if kind == "str" and not isinstance(value, str):
        return f"{key} must be a string"
    if kind in ("int", "number"):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or (kind == "int" and not isinstance(value, int)):
            return f"{key} must be a {'whole ' if kind == 'int' else ''}number, not {value!r}"
        lo, hi = detail
        if not lo <= value <= hi:
            return f"{key} must be between {lo} and {hi}, not {value}"
    if kind == "one_of" and value not in detail:
        hint = difflib.get_close_matches(str(value), detail, 1)
        return f"{key} must be one of {sorted(detail)}, not {value!r}" + (f" (did you mean {hint[0]!r}?)" if hint else "")
    if kind in ("list_of", "str_list", "int_list", "tags", "urls"):
        if not isinstance(value, list):
            return f"{key} must be a list, e.g. {key} = [...]"
        if kind == "int_list":
            bad = [v for v in value if isinstance(v, bool) or not isinstance(v, int) or not detail[0] <= v <= detail[1]]
            if bad:
                return f"{key}: {bad} must be whole numbers from {detail[0]} to {detail[1]}"
        elif not all(isinstance(v, str) for v in value):
            return f"{key} must be a list of strings"
        if kind == "list_of":
            bad = [v for v in value if v not in detail]
            if bad:
                hints = [difflib.get_close_matches(v, detail, 1) for v in bad]
                hint = "; did you mean " + ", ".join(repr(h[0]) for h in hints if h) + "?" if any(hints) else ""
                return f"{key}: unknown {bad}; known: {sorted(detail)}{hint}"
            if key == "address_sources" and "tiger" in value and value[-1] != "tiger":
                return "address_sources: give \"tiger\" last (it fills only what the other sources leave)"
        if kind == "tags":
            bad = [v for v in value if not re.fullmatch(r"[A-Za-z0-9_:]+(=[^=]+)?", v.strip())]
            if bad:
                return f"{key}: {bad} should be \"key\" or \"key=value\""
        if kind == "urls":
            bad = [v for v in value if not re.match(r"https?://", v) or not v.endswith(".osm.pbf")]
            if bad:
                return f"{key}: {bad} should be http(s) URLs of .osm.pbf files"
    if kind == "language" and not (isinstance(value, str) and re.fullmatch(r"[a-z]{2,3}(-[A-Za-z0-9]{2,8})?", value)):
        return f"name_language must be an OSM language code such as \"en\" or \"pt-BR\", not {value!r}"
    if kind == "age":
        try:
            parse_age(value)
        except SystemExit as e:
            return str(e)
    return None


def read_urls(path):
    urls = []
    with open(path) as fh:
        for line in fh:
            line = line.split("#", 1)[0].strip()
            if line:
                urls.append(line)
    return urls


def load_config(path):
    """{server name: settings}. Every problem in the file is reported at once."""
    try:
        with open(path, "rb") as fh:
            cfg = tomllib.load(fh)
    except FileNotFoundError:
        raise SystemExit(f"{path}: no such config file")
    except tomllib.TOMLDecodeError as e:
        raise SystemExit(f"{path}: not valid TOML: {e}")
    base = os.path.dirname(os.path.abspath(path))
    errors = []
    for section in set(cfg) - {"defaults", "servers"}:
        errors.append(f"unknown section [{section}]; use [defaults] and [servers.NAME]")
    defaults = {**DEFAULTS, **cfg.get("defaults", {})}
    servers = {}
    for name, raw in (cfg.get("servers") or {}).items():
        where = f"server {name}"
        if not isinstance(raw, dict):
            errors.append(f"{where}: expected a [servers.{name}] section")
            continue
        s = {**defaults, **raw}
        for key in sorted(set(s) - KNOWN):
            hint = difflib.get_close_matches(key, KNOWN, 1)
            errors.append(f"{where}: unknown setting {key!r}" + (f" (did you mean {hint[0]!r}?)" if hint else ""))
        for key in sorted(set(s) & KNOWN):
            problem = check_value(key, s[key])
            if problem:
                errors.append(f"{where}: {problem}")
        if "data_dir" not in s:
            errors.append(f"{where}: data_dir is required")
            continue
        s["data_dir"] = os.path.join(base, s["data_dir"])
        if "regions_file" in s and isinstance(s["regions_file"], str):
            s["regions_file"] = os.path.join(base, s["regions_file"])
            try:
                s["regions"] = read_urls(s["regions_file"])
            except OSError as e:
                errors.append(f"{where}: can't read regions_file {s['regions_file']}: {e.strerror}")
                continue
            problem = check_value("regions", s["regions"])
            if problem:
                errors.append(f"{where}: {s['regions_file']}: {problem}")
        if not s.get("regions"):
            errors.append(f"{where}: no regions (regions or regions_file)")
            continue
        names = [os.path.basename(u) for u in s["regions"] if isinstance(u, str)]
        if len(set(names)) != len(names):
            errors.append(f"{where}: two regions share a file name")
        if not check_value("max_age", s["max_age"]):
            s["max_age_seconds"] = parse_age(s["max_age"])
        servers[name] = s
    dirs = [s["data_dir"] for s in servers.values()]
    if len(set(dirs)) != len(dirs):
        errors.append("two servers share a data_dir")
    if not cfg.get("servers"):
        errors.append("no [servers.NAME] sections")
    if errors:
        raise SystemExit(f"{path}: {len(errors)} problem(s):\n  " + "\n  ".join(errors))
    return servers


# --- Builder -----------------------------------------------------------------------

def builder_version():
    """Identifies the index builder, so a new traccar-geocoder version triggers a rebuild."""
    exe = shutil.which("build-index")
    if not exe:
        return None
    if os.environ.get("GEOCODER_VERSION"):  # set in the Docker image
        return os.environ["GEOCODER_VERSION"]
    with open(exe, "rb") as fh:
        return "sha256:" + hashlib.sha256(fh.read()).hexdigest()[:16]


def fingerprint(s):
    """What the index depends on, apart from source data."""
    wanted = {k: s.get(k) for k in ("regions", "stages", "street_level", "admin_level", "all_roads",
                                    "boundary_levels", "census_places", "postal_codes", "disputed",
                                    "address_sources", "address_exclude_licenses", "addr_place",
                                    "address_city", "name_language", "name_language_streets", *VENUE_KEYS)}
    wanted["pipeline"] = PIPELINE_VERSION
    wanted["builder"] = builder_version() or "geocoder-image"
    return hashlib.sha256(json.dumps(wanted, sort_keys=True).encode()).hexdigest()[:16]


# --- Sources -----------------------------------------------------------------------

def remote_info(url):
    """Size and Last-Modified the server reports, following redirects; {} if unknown."""
    try:
        out = subprocess.run(["curl", "-sIL", "--connect-timeout", "30", url],
                             capture_output=True, text=True, timeout=120).stdout
    except subprocess.TimeoutExpired:
        return {}
    info = {}
    for line in out.replace("\r", "").splitlines():
        k, _, v = line.partition(":")
        k = k.strip().lower()
        if k == "content-length":
            info["size"] = int(v.strip())
        elif k == "last-modified":
            info["last_modified"] = v.strip()
    return info


def download(url, attempts=5):
    """Download url into work/raw/ unless a complete copy is there; returns the path."""
    dest = os.path.join(WORK, "raw", os.path.basename(url))
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    info = remote_info(url)
    expected = info.get("size")
    if os.path.exists(dest) and (expected is None or os.path.getsize(dest) == expected):
        log(f"    have {os.path.basename(dest)}")
        return dest, info
    for attempt in range(1, attempts + 1):
        log(f"    downloading {url} (attempt {attempt} of {attempts})")
        r = subprocess.run(["curl", "-fsSL", "--connect-timeout", "30", "--retry", "3",
                            "--retry-delay", "30", "-o", dest + ".part", url])
        if r.returncode == 0:
            have = os.path.getsize(dest + ".part")
            if have > 0 and (expected is None or have == expected):
                os.replace(dest + ".part", dest)
                time.sleep(10)  # gentle with Geofabrik between extracts
                return dest, info
            log(f"    got {have} bytes, expected {expected}")
        if os.path.exists(dest + ".part"):
            os.remove(dest + ".part")
        time.sleep(60 * attempt)
    raise RuntimeError(f"could not download {url}")


def sources_changed(s, manifest):
    old = manifest.get("sources", {})
    for url in s["regions"]:
        now = remote_info(url)
        was = old.get(url, {})
        if not now:
            log(f"    can't reach {url}; assuming unchanged")
            continue
        if now.get("last_modified") != was.get("last_modified") or now.get("size") != was.get("size"):
            return f"{os.path.basename(url)} changed"
    return None


# --- Decide, build -----------------------------------------------------------------

def read_manifest(data_dir):
    try:
        with open(os.path.join(data_dir, MANIFEST)) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def write_manifest(data_dir, manifest):
    path = os.path.join(data_dir, MANIFEST)
    with open(path + ".tmp", "w") as fh:
        json.dump(manifest, fh, indent=1)
    os.replace(path + ".tmp", path)


def now_iso():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def age_seconds(iso):
    try:
        return (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(iso)).total_seconds()
    except (TypeError, ValueError):
        return float("inf")


def decide(s, manifest, force, record=True):
    """Why to rebuild, or None to keep the index. With record, a source check that found
    nothing new is noted in the manifest, so the next one waits another max_age."""
    data_dir = s["data_dir"]
    if force:
        return "forced"
    if os.path.exists(os.path.join(data_dir, "rebuild")):
        return "rebuild file present"
    if not os.path.exists(os.path.join(data_dir, "index", "geo_cells.bin")):
        return "no index"
    if manifest.get("fingerprint") != fingerprint(s):
        return "config, pipeline or builder changed" if manifest else "index not built by the pipeline"
    max_age = s["max_age_seconds"]
    if max_age is None or age_seconds(manifest.get("built_at")) < max_age:
        return None
    if not s["check_sources"]:
        return "max_age passed"
    if age_seconds(manifest.get("checked_at")) < max_age:
        return None
    log("  max_age passed; checking sources ...")
    reason = sources_changed(s, manifest)
    if not reason:
        manifest["checked_at"] = now_iso()
        if record:
            write_manifest(data_dir, manifest)
    return reason


def build(s):
    data_dir = s["data_dir"]
    pbf_dir = os.path.join(data_dir, "pbf")
    os.makedirs(pbf_dir, exist_ok=True)

    sources, outputs, raws = {}, [], []
    for url in s["regions"]:
        raw, info = download(url)
        sources[url] = info
        raws.append((raw, url))
        path = raw
        language = s.get("name_language")
        if language and "filter" not in s["stages"]:
            path = localize(path, language, bool(s.get("name_language_streets")))
        for stage in s["stages"]:
            if stage == "filter":
                path = filter_extract(path)
                if language:  # before the boundaries stage, which copies names
                    path = localize(path, language, bool(s.get("name_language_streets")))
            elif stage == "boundaries":
                from boundaries import make_boundaries
                extra = make_boundaries(path, url, {
                    "boundary_levels": s.get("boundary_levels", [2, 4]),
                    "census_places": s.get("census_places", True),
                    "postal_codes": s.get("postal_codes", True),
                    "disputed": s.get("disputed", "skip"),
                })
                if extra:
                    outputs.append(extra)
            elif stage == "addresses":
                from addresses import make_addresses
                extra = make_addresses(path, url, {
                    "address_sources": s.get("address_sources", ["nad", "overture"]),
                    "address_exclude_licenses": s.get("address_exclude_licenses"),
                    "addr_place": s.get("addr_place", True),
                    "address_city": s.get("address_city", "none"),
                    "nad_download": True,
                })
                if extra:
                    outputs.append(extra)
        outputs.append(path)

    # pbf/ holds exactly what the index is built from (the geocoder image builds from it
    # when the pipeline has no build-index). Copy through a temporary name.
    keep = set()
    for path in outputs:
        dest = os.path.join(pbf_dir, os.path.basename(path))
        keep.add(os.path.basename(dest))
        if not (os.path.exists(dest) and os.path.getsize(dest) == os.path.getsize(path)
                and os.path.getmtime(dest) >= os.path.getmtime(path)):
            shutil.copyfile(path, dest + ".part")
            os.replace(dest + ".part", dest)
    for name in os.listdir(pbf_dir):
        if name not in keep:
            log(f"    removing pbf/{name}, no longer used")
            os.remove(os.path.join(pbf_dir, name))

    index, new, old = (os.path.join(data_dir, d) for d in ("index", "index.new", "index.old"))
    if shutil.which("build-index"):
        shutil.rmtree(new, ignore_errors=True)
        os.makedirs(new)
        cmd = ["build-index", new] + [os.path.join(pbf_dir, n) for n in sorted(keep)]
        if s.get("street_level"):
            cmd += ["--street-level", str(s["street_level"])]
        if s.get("admin_level"):
            cmd += ["--admin-level", str(s["admin_level"])]
        if s.get("all_roads"):
            cmd += ["--all-roads"]
        log(f"  building the index: {' '.join(cmd)}")
        t = time.time()
        subprocess.run(cmd, check=True)
        log(f"  built in {time.time() - t:.0f}s")
        # Swap in. A running server keeps the old files mapped until it restarts.
        shutil.rmtree(old, ignore_errors=True)
        if os.path.exists(index):
            os.rename(index, old)
        os.rename(new, index)
        shutil.rmtree(old, ignore_errors=True)
    else:
        log("  no build-index here: removing the index so the geocoder image builds it on start")
        shutil.rmtree(index, ignore_errors=True)

    # Attribution: what the build used, with the address sources that require credit.
    credits = []
    for path in outputs:
        if os.path.exists(path + ".json"):
            with open(path + ".json") as fh:
                credits += json.load(fh).get("credits", [])
    from common import attribution, poly_wkt, us_counties
    us = any(us_counties(poly_wkt(u)[0]) for u in s["regions"]) if "boundaries" in s["stages"] else False
    full, short = attribution(credits, s["stages"], us, bool(s.get("venues")))
    with open(os.path.join(data_dir, "ATTRIBUTION.txt"), "w") as fh:
        fh.write(full)
    venues_note = build_venues(s, raws, [os.path.join(pbf_dir, n) for n in sorted(keep)], short)

    stamp = now_iso()
    write_manifest(data_dir, {
        "fingerprint": fingerprint(s), "built_at": stamp, "checked_at": stamp,
        "pipeline": PIPELINE_VERSION, "builder": builder_version(),
        "regions": s["regions"], "stages": s["stages"], "sources": sources,
        **({"venues": venues_note} if venues_note else {}),
    })
    flag = os.path.join(data_dir, "rebuild")
    if os.path.exists(flag):
        os.remove(flag)


def build_venues(s, raws, address_files=None, attribution_line=None):
    """The venue database for Thereabouts, <data_dir>/venues/venues.sqlite, when venues = true.
    Written as venues.sqlite.new and renamed, so a server reading it switches over cleanly.
    A failure keeps the previous database and is noted in the manifest."""
    out = os.path.join(s["data_dir"], "venues", "venues.sqlite")
    if not s.get("venues"):
        if os.path.exists(out):
            log("  venues are off: removing venues/venues.sqlite")
            os.remove(out)
        return None
    from venues import make_venues
    try:
        n = make_venues(raws, out, {k: v for k, v in s.items() if k.startswith("venue_")}, PIPELINE_VERSION,
                        address_files, attribution_line if s.get("venue_addresses", True) else None)
        return f"{n} venues"
    except Exception as e:  # the index is built; keep the old venue database
        log(f"  venues FAILED ({e}); keeping the previous venue database")
        return f"failed: {e}"


def cmd_prepare(args):
    servers = load_config(args.config)
    chosen = args.server or list(servers)
    missing = [n for n in chosen if n not in servers]
    if missing:
        raise SystemExit(f"unknown servers {missing}; the config has {list(servers)}")
    rebuilt, failed = [], []
    for name in chosen:
        s = servers[name]
        log(f"{name}:")
        os.makedirs(s["data_dir"], exist_ok=True)
        reason = decide(s, read_manifest(s["data_dir"]), args.force, record=not args.dry_run)
        if not reason:
            log("  index is current; nothing to do")
            continue
        if args.dry_run:
            log(f"  would rebuild: {reason}")
            print(f"would rebuild: {name} ({reason})")
            continue
        log(f"  rebuilding: {reason}")
        try:
            build(s)
            rebuilt.append(name)
        except Exception as e:  # keep the old index and carry on with other servers
            usable = os.path.exists(os.path.join(s["data_dir"], "index", "geo_cells.bin"))
            log(f"  FAILED: {type(e).__name__}: {e}; "
                + ("the old index is unchanged and still served" if usable else "there is no index to serve"))
            if not usable or args.strict:
                failed.append(name)
    if rebuilt:
        print("rebuilt: " + " ".join(rebuilt))
    if failed:
        sys.exit(1)
    if rebuilt and args.rebuilt_exit_code:
        sys.exit(args.rebuilt_exit_code)


def cmd_check(args):
    servers = load_config(args.config)
    print(f"{args.config}: OK, {len(servers)} server(s)")
    for name, s in servers.items():
        extras = [x for x in ("venues", "venue_closed") if s.get(x)]
        if s.get("name_language"):
            extras.append(f"names in {s['name_language']}")
        print(f"  {name}: {len(s['regions'])} region(s), stages {s['stages']}, max_age {s['max_age']}"
              + (f", {', '.join(extras)}" if extras else ""))


def cmd_status(args):
    for name, s in load_config(args.config).items():
        m = read_manifest(s["data_dir"])
        has_index = os.path.exists(os.path.join(s["data_dir"], "index", "geo_cells.bin"))
        print(f"{name}: {s['data_dir']}")
        print(f"  index: {'yes' if has_index else 'no'}; built {m.get('built_at', 'never by the pipeline')}"
              f"; sources checked {m.get('checked_at', '-')}")
        print(f"  max_age {s['max_age']}, check_sources {s['check_sources']}, stages {s['stages']}")
        current = m.get("fingerprint") == fingerprint(s)
        print(f"  config {'unchanged' if current else 'CHANGED since the last build'}; "
              f"{len(s['regions'])} regions")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn in (("prepare", cmd_prepare), ("status", cmd_status), ("check", cmd_check)):
        p = sub.add_parser(name)
        p.add_argument("--config", default=os.environ.get("PIPELINE_CONFIG", "pipeline.toml"))
        p.set_defaults(fn=fn)
        if name == "prepare":
            p.add_argument("--server", action="append", help="only this server (repeatable)")
            p.add_argument("--force", action="store_true", help="rebuild even if current")
            p.add_argument("--dry-run", action="store_true",
                           help="only report which servers would be rebuilt, and why; change nothing")
            p.add_argument("--strict", action="store_true",
                           help="fail when a rebuild fails, even if the old index is still there")
            p.add_argument("--rebuilt-exit-code", type=int, default=0,
                           help="exit with this code when anything was rebuilt (for scheduled jobs)")
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
