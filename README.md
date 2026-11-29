# Geogrist

Geogrist turns open map data into ready-to-serve data for self-hosted geo servers: the grist for their mill. It prepares [traccar-geocoder](https://github.com/traccar/traccar-geocoder), a reverse geocoder, before it builds its index, and writes venue databases for [Thereabouts](https://github.com/dshanske/thereabouts). The indexer only reads OpenStreetMap extracts. Geogrist completes those extracts with other open data, in terms the indexer reads, and rebuilds each server only when something changed:

- **Boundaries:** countries and states cut off at an extract's edge, completed from Overture Maps divisions (never across a disputed border, by default); city-states as cities; US census-designated places; US ZIP code areas.
- **Addresses:** from the US National Address Database and Overture, deduplicated against OSM; OSM addresses the indexer would drop; optionally TIGER address ranges as interpolation where no source has points.
- **Names in one language** (optional): places indexed under `name:en` (or another language) instead of the local script.
- **Venues** (optional): OSM places merged with Overture places, with outlines, the venue hierarchy, opening hours, addresses, aliases and, optionally, closed venues, for the Thereabouts venue server.
- **Filtering** extracts down to what the indexer reads, plus tools to measure extracts and score a running server.

[docs/how-it-works.md](docs/how-it-works.md) walks through a whole build, with the rules and numbers each step uses. Formerly traccar-geocoder-pipeline.

Licensed under the Apache License 2.0, like traccar-geocoder.

## Trying it

Geogrist is in beta. Install it (below) and point it at a small extract first: `examples/pipeline.toml` builds Monaco in a minute. To try the results without building anything, ask for a key to the [Thereabouts](https://github.com/dshanske/thereabouts) test instance (see its README).

## Installation

### Docker

```sh
docker build -t geogrist .
docker run --rm geogrist help
```

The image holds the tools and their DuckDB extensions; data stays on the host. Mount a working folder at `/work` (downloads, filtered extracts and converted sources are kept there and reused, so give it room: converting the NAD needs about 52 GB at its peak and leaves 1.7 GB) and the extracts wherever you like:

```sh
docker run --rm -v "$PWD/work:/work" -v /srv/geocoder/pbf:/pbf:ro -v "$PWD/regions.txt:/regions.txt:ro" \
    geogrist measure --overture --tiger --urls /regions.txt /pbf/florida-latest.osm.pbf
```

Add `--user "$(id -u):$(id -g)"` to keep the files in `work/` owned by you.

### Without Docker

Needs Python 3.10 or later, [osmium-tool](https://osmcode.org/osmium-tool/), curl and unzip. On Debian or Ubuntu:

```sh
sudo apt install osmium-tool curl unzip python3-venv
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

DuckDB downloads its `httpfs` and `spatial` extensions on first use.

### Settings

| Variable | Default | |
|---|---|---|
| `PIPELINE_WORK` | `work/` beside `tools/` (`/work` in Docker) | working files |
| `PIPELINE_URL_SOURCES` | none | colon-separated files to search for Geofabrik URLs, as well as `--urls` |
| `PIPELINE_DUCKDB_MEMORY` | `6GB` | DuckDB memory limit; larger jobs spill to `work/duckdb-tmp` |
| `PIPELINE_NAME_LANGUAGES` | `en` | languages whose area names test points accept besides the local name: comma-separated codes, or `all` |
| `PIPELINE_LOCAL_NAMES` | `1` | also accept area names in the country's official languages (from Unicode CLDR); `0` turns it off |
| `PIPELINE_TERRITORIES` | `data/territories.csv` | how test points in territories with Overture-only codes are scored |
| `PIPELINE_KEEP_DOWNLOADS` | off | `1` keeps source archives after conversion (the NAD zip, 8.5 GB); otherwise they are deleted and a new release is downloaded again |

## Preparing servers

`prepare` downloads each server's extracts, runs the enhancement stages and builds its index, but only when needed. A restart with an up-to-date index finishes in seconds. Describe your servers in a TOML file. One server is the usual case (`examples/pipeline.toml`):

```toml
[defaults]
max_age = "30d"          # rebuild monthly...
check_sources = true     # ...but only if an extract changed

[servers.geocoder]
data_dir = "/data/geocoder"
regions = ["https://download.geofabrik.de/north-america/us/florida-latest.osm.pbf"]
```

Several servers work too. `examples/home-and-travel.toml` has a "home" server for the areas you are usually in, and a "travel" server rebuilt from a list you edit whenever you travel. A client that asks servers in order, such as Simple Location, uses both. The split keeps the everyday index small, and a trip's rebuild never touches it.

| Server setting | Default | |
|---|---|---|
| `data_dir` | required | the geocoder's data folder: `pbf/`, `index/` and `pipeline.json` (what the index was built from) go there |
| `regions` / `regions_file` | required | `.osm.pbf` URLs, or a file listing them one per line |
| `max_age` | `30d` | rebuild after this long (`12h`, `30d`, ...), or `off` |
| `check_sources` | `true` | after `max_age`, rebuild only if an extract changed on its server |
| `stages` | `["filter"]` | enhancements, in order: `filter` keeps only what the indexer reads; `boundaries` completes boundaries; `addresses` merges addresses (both below) |
| `boundary_levels` | `[2, 4]` | admin levels the boundaries stage completes |
| `census_places` | `true` | add US census-designated places |
| `postal_codes` | `true` | add US ZIP code areas (Census ZCTAs) as postcode boundaries |
| `disputed` | `"skip"` | `"include"` also completes countries with a border Overture marks disputed |
| `address_sources` | `["nad", "overture"]` | address sources, in priority order; add `"tiger"` last for US address-range interpolation (below) |
| `address_exclude_licenses` | `["LicenseRef-Proprietary"]` | leave out source records with these licences; `[]` keeps all (see Data licenses) |
| `addr_place` | `true` | index OSM addresses that have `addr:place` but no street |
| `address_city` | `"none"` | `"source"` gives imported addresses the source's postal city |
| `name_language` | unset | an OSM language code (`"en"`): countries, regions, cities and other places are indexed with `name:<language>` where they have it, so answers don't come in the local script (below) |
| `name_language_streets` | `false` | translate street names too |
| `venues` | `false` | also write a venue database for [Thereabouts](https://github.com/dshanske/thereabouts) (below) |
| `street_level`, `admin_level`, `all_roads` | | passed to build-index; give the server the same levels |

A server is rebuilt when:
- it has no index;
- its settings, the pipeline version or the traccar-geocoder version changed;
- `max_age` has passed and a source changed (or `check_sources = false`);
- it is forced, with `prepare --force` or a file named `rebuild` in its data folder.

The index is built into `index.new` and renamed into place. A running server keeps answering from the old index until it restarts, because it maps the index files when it starts, so the only downtime is the restart.

With Docker, run the pipeline before the geocoder and let the geocoder only serve (`examples/docker-compose.yml`):

```yaml
services:
  pipeline:
    image: geogrist
    command: ["prepare", "--config", "/config/pipeline.toml"]
    volumes: ["./pipeline.toml:/config/pipeline.toml:ro", "./work:/work", "./data:/data"]
  geocoder:
    image: traccar/traccar-geocoder:1.1.3
    command: ["serve"]
    depends_on: {pipeline: {condition: service_completed_successfully}}
    volumes: ["./data/geocoder:/data"]
```

For scheduled refreshes, `prepare --rebuilt-exit-code 3` exits with 3 when it rebuilt something, so a scheduled job (a systemd timer or cron) can restart the geocoder only then. `status` shows what each index was built from, and whether the config changed since. The pipeline image includes traccar-geocoder's `build-index` (`--build-arg GEOCODER_VERSION=...`, matching the server image). Without Docker or `build-index`, `prepare` writes `pbf/` and removes the index, and the geocoder image builds it on start.

## Running it unattended

**When.** Geofabrik publishes the day's extracts between about 00:30 and 03:00 UTC (19:30–22:00 US Eastern). A nightly run a few hours later picks them up and finishes before morning. `prepare` exits in seconds when nothing needs rebuilding, so it is safe to run every night. A server is rebuilt when its config, regions, the pipeline version or the builder changed, or when `max_age` passed. So most changes need no manual run: edit the config or build a new image during the day, and the next nightly run does the rest. To rebuild a server that night with nothing changed, create a file named `rebuild` in its data folder.

A systemd timer, for example (or a cron line):

```ini
# /etc/systemd/system/geocoder-refresh.timer
[Timer]
OnCalendar=*-*-* 02:30:00
RandomizedDelaySec=15min
Persistent=true            # catch up after the machine was off
[Install]
WantedBy=timers.target

# /etc/systemd/system/geocoder-refresh.service
[Service]
Type=oneshot
ExecStart=/path/to/refresh.sh   # prepare --rebuilt-exit-code 3, then restart the rebuilt servers
TimeoutStartSec=4h
```

With several servers, `prepare` prints `rebuilt: NAME` for each one it rebuilt, so the script can restart only those. Logs go to the journal (`journalctl -u geocoder-refresh`).

**CPU and memory.** A build uses every core it can get, and peaks at a few GB per server, more with venues (see the benchmark below). On a machine that also runs other services, let the build yield instead of capping it. A hard memory limit (`mem_limit`) stops a build that needed one more GB. Lower its CPU weight, and make it the first process the kernel stops when memory runs out:

```yaml
  pipeline:
    cpu_shares: 256        # default 1024: yields to busy services, uses idle cores fully
    oom_score_adj: 500     # if memory runs out, the build is stopped, not your other services
```

A build that is stopped fails cleanly: the old index and venue database stay in use, and the next run tries again. DuckDB's share is capped by `PIPELINE_DUCKDB_MEMORY` (default 6GB); it spills the rest to `work/duckdb-tmp`.

**Disk.** Keep `work/` and the data folders on an SSD if you can: the builds read and write tens of GB in many small pieces, which is slow on a spinning disk. See the benchmark below for sizes. A rebuild needs room for a second index while the first is still served.

**Backups.** Back up each data folder's `geocoder.json` (traccar-geocoder's users and API keys) and your config (`pipeline.toml`, regions files). Everything else can be rebuilt: indexes, venue databases, `pbf/` and `work/`. Optionally keep `work/nad/nad.parquet` (US, 1.7 GB): rebuilding it means downloading the 8.5 GB NAD again.

## Names in one language

traccar-geocoder indexes only the `name` tag, so it answers in the local language and script: in Sofia, `София` and `София-град`. It can't choose a language per request, so the language is chosen per server, when the index is built. With `name_language = "en"`, the filtered extract is copied with `name:en` as the name of every boundary (`boundary=administrative`, `boundary=place`) and place (`place=*`) that has one. Run before the boundaries stage, so the country and state boundaries it completes take those names too. Sofia then answers `Sofia`, `Sofia-City`. Places without a translation (often small villages) keep their local name. Street names stay local, as on signs and in postal addresses, unless `name_language_streets = true`. Only the objects that change are rewritten (with `osmium apply-changes`), so it takes seconds; the copy is cached in `work/names/`. By hand: `tools/names.py EXTRACT.osm.pbf en`.

## The boundaries stage

A sub-country extract (a US state, Berlin, Greater London) cuts its country's boundary, and often its state's, at the extract edge, so the indexer can't assemble them. Answers then lack a country and state. The indexer also uses the default admin-level table instead of the country's, and it skips its fallback to the nearest town, which only runs inside a country. The `boundaries` stage writes `boundaries-<extract>.osm.pbf` beside each extract. The indexer pools boundaries from all its input files, so the extract stays untouched and deleting the file undoes the stage. It adds:

- **Cut-off country and state boundaries** the extract already has: the geometry of the Overture Maps area with the same code (the maritime area, which includes the territorial sea, so piers, beaches and small islands are covered; the land area where there is no maritime one) (`ISO3166-1:alpha2`, `ISO3166-2`), with the OSM relation's own name and codes. It never adds a boundary the extract doesn't have. Each added area is trimmed 30 m clear of boundaries OSM has at that level, so border slivers can't answer the wrong country, and it is skipped when it holds under 1% of the extract's places.
- **Cities for city-states:** a state-level boundary tagged `linked_place=city`, or whose label or admin centre is a city of the same name (Berlin, Hamburg, Vienna, Washington DC), is added again as a city. Otherwise its points get no city, or the nearest town across the state line.
- **US census-designated places** (unincorporated communities, from Census TIGER/Line) that the extract has no boundary for, as `boundary=place` areas, trimmed clear of OSM city and town boundaries.
- **US postcodes:** Census ZIP Code Tabulation Areas as `boundary=postal_code` areas (`postal_codes = false` turns this off). The server answers the postcode of the matched address point, and otherwise the postcode area the point is in; US extracts have almost no postcode areas, so without these an answer has a postcode only next to an address that carries one. A ZCTA agrees with the ZIP code of the addresses inside it about 98% of the time.

**Disputed borders.** Countries with a border Overture marks disputed, and their states, are not completed unless `disputed = "include"`. Points there keep the extract's own answer, possibly no country, rather than one side's border. Boundaries OSM already has are never replaced.

Scored on 12,000 test points in eight extracts against the same data without the stage: country 0% → 99–100% in the five sub-country extracts, state in southern California 0% → 99% and Greater London 0% → 100%, city in Florida 80% → 94%. About 0.5% of points newly answer a wrong city, from the indexer's town fallback once a country is present.

## The addresses stage

The indexer only reads addresses with both `addr:housenumber` and `addr:street`, and OSM's US address coverage is patchy. The `addresses` stage writes `addresses-<extract>.osm.pbf` beside each extract, as nodes, leaving the extract untouched:

- **OSM addresses with `addr:place` but no street** (common in villages in much of Europe), with the place as the street, since the indexer otherwise drops them.
- **Addresses from other sources**, inside the extract's Geofabrik polygon, in `address_sources` order: `nad`, the US National Address Database (public domain; US extracts only), and `overture`, the Overture Maps addresses theme (per-record licenses, mostly open). An address is skipped when OSM, or a source earlier in the list, already has the same house number on the same street within 50 m. Street names are compared after normalizing case, punctuation, apostrophes, ordinals (`Fourth`/`4th`) and USPS street types (`Street`/`St`, `Landing`/`Lndg`); where the street matches an OSM street, OSM's spelling is written. Records whose street is only a type word ("St") are dropped.

**TIGER interpolation (`"tiger"`, off by default).** Census TIGER/Line street segments carry a house-number range on each side. For a segment with no address on the same street within 65 m (nor any address within 30 m), each side's range becomes `addr:interpolation` ways, and the server estimates a number from the position along them. The ways are straight, ascending, offset 12 m to their side of the street and stop 20 m short of intersections, which works around two interpolation bugs in traccar-geocoder 1.1.3 and keeps corner houses on their own street. Ranges are potential numbers ("100–198"), not houses, so answers are estimates. On 400 New Hampshire streets whose OSM addresses were withheld (no NAD or Overture there), answers with a house number went from 10% to 59%: exact 10%, within 10 on the right street 19%, within 50 another 13%, and 17% wrong (another street or further off), against 8% wrong without it. Where other sources cover streets it changes little; on the regular test points it fixed 3 answers and broke 17 of 12,000. It helps most where neither the NAD nor Overture has data: New Hampshire, most of Pennsylvania, rural areas elsewhere. It adds about 2.3 million ways for US Northeast (index 1.7 → 2.0 GB).

Imported addresses carry no `addr:city` by default. The server answers the city from the nearest address's `addr:city` when it has one, and sources give postal cities ("Miami" for unincorporated Miami-Dade, or the NAD's "Unincorporated"), which would override the boundaries. With `address_city = "source"` they keep the source's city, minus placeholders like "Unincorporated" or "Not stated".

The NAD is downloaded once (8.5 GB), converted to `work/nad/nad.parquet` (1.7 GB; the conversion needs about 50 GB of temporary space) and the zip deleted unless `PIPELINE_KEEP_DOWNLOADS=1`. Overture addresses are read from its public S3 bucket per extract and cached in `work/`. The stage takes minutes per extract and makes US indexes noticeably larger: about 5 to 8 million addresses for a large US state.

Scored on 12,000 test points against the same data with boundaries only, with each test point's own record held out of the merge: house numbers found at the exact address went from 3% to 96% for NAD points in Florida, 12% to 94% in southern California and 63% to 91% in the US Northeast, and roads improved similarly. Points from OSM were unchanged. Where Overture is the only source the holdout understates the gain, since the withheld record is often the only copy.

## Venue databases

With `venues = true`, `prepare` also writes `venues/venues.sqlite` in the server's data folder: the named places of all its extracts, for the [Thereabouts](https://github.com/dshanske/thereabouts) venue server, in its [schema](https://github.com/dshanske/thereabouts/blob/main/docs/schema.md). It doesn't change the geocoder's index. The file is written under a temporary name and renamed, and Thereabouts switches to the new one without a restart. If building it fails, the previous database stays and the manifest notes the failure. `venues` without `prepare`: `docker run ... geogrist venues OUT.sqlite --extract RAW.osm.pbf --url URL`.

Sources:

- **OpenStreetMap:** named objects with `amenity`, `shop`, `tourism`, `leisure`, `craft`, `office` or `historic` (the keys Simple Location's Overpass provider asks for), minus street furniture (benches, ATMs, post boxes, toilets, information boards, plaques and Stolpersteine). Memorials are kept when they are war memorials, statues, monuments, sculptures or obelisks, or have Wikidata, or are areas; tourist information only for offices and visitor centres. Areas keep their outlines. Read from the unfiltered extract.
- **Overture Maps places:** only in the categories people visit (food and drink, shopping, lodging, travel, sports, culture, entertainment, education, community, geographic features, personal services, hospitals), not business services or outpatient medical care, with confidence of at least 0.7, not marked closed, and with a website or phone number (places with neither are mostly pages users made: an artwork, or a museum again under a visitor's name for it). A place with a similar name to an OSM venue within 100 m of its point or outline, or inside its outline, isn't added; it fills that venue's missing website, phone, address and so on, and its Overture id is kept as an alias of the venue. Places named in a script the extract's OSM names barely use (Japanese names in Berlin) are left out.

| Setting | Default | |
|---|---|---|
| `venue_sources` | `["osm", "overture"]` | |
| `venue_outlines` | `true` | area outlines, and each venue's parent: the smallest venue containing it (a shop in a mall, the mall in a park) |
| `venue_hours` | `true` | opening hours, so Thereabouts can rank venues closed at a post's time lower |
| `venue_extra_kinds` | `true` | also airports, stations, peaks, beaches, waterfalls, squares (`place=square`, pedestrian areas), national parks, lighthouses, rides and animal enclosures (`attraction=*`), trailheads, cemeteries and named buildings |
| `venue_tags` | `[]` | more kinds of OSM venue: `"key"` or `"key=value"`, e.g. `["healthcare", "highway=rest_area", "amenity=atm"]` (this also brings back street furniture that is left out by default) |
| `venue_skip_tags` | `[]` | kinds to leave out: `["craft", "shop=kiosk", "building"]` |
| `venue_ranking` | `true` | a prominence score (Wikidata, website, size, Overture confidence) |
| `venue_details` | `true` | Wikidata, brand, operator, cuisine, socials, email, names in `venue_languages` and the country's official languages, alternate names |
| `venue_languages` | `["en"]` | name languages to keep besides the local ones; `["all"]` keeps every language |
| `venue_min_confidence` | `0.7` | Overture confidence threshold |
| `venue_overture_categories` | the list above | top levels of Overture's taxonomy to take places from |
| `venue_overture_require_contact` | `true` | only Overture places with a website or phone number |
| `venue_closed` | `false` | also closed venues, for looking up places from the past (see below) |
| `venue_addresses` | `true` | give a venue without a street the address of the nearest address point within 30 m (from the files the index is built from: OSM, NAD and Overture addresses), except areas over 5,000 m² and parks, peaks, squares and the like. In Berlin this cut venues without a street from 26% to 8%. |

Venues without a country code (most OSM venues) take the country of the venues around them (within about 2 km, when 90% of them agree; border towns are left without), so clients can format their addresses. Overture's categories are mapped to OSM-style ones (`amenity=pharmacy`, `shop=car_repair`); in Berlin 2% of venues are left with an Overture-only category, from 26%. An Overture place inside a large OSM venue of the same kind (an airport, theme park, zoo, stadium, university, golf course or aquarium) is merged into it whatever its name.

**Kinds left out by default**, from counting the named objects the filter doesn't take in Berlin, Greater London, Florida and SoCal: bus and tram stops (`public_transport=platform`, tens of thousands), place nodes and islands (the geocoder's business), residential and industrial land use, water, woods and wetlands, `healthcare=*` without an amenity tag (mostly physiotherapists and therapists' practices, as in Overture's default), climbing crags (`sport=climbing`), plaques and Stolpersteine, information boards, guideposts and maps, ATMs and vending machines. Add any of them with `venue_tags`.

**Closed venues** (`venue_closed = true`): OSM venues whose kind is only behind a lifecycle prefix (`disused:shop=bakery`, `was:amenity=cafe`, `abandoned:*`), named by `name` or the prefixed name, and Overture places marked permanently or temporarily closed (in the same categories and with a website or phone, but without the confidence threshold, since closing lowers it). They are stored with `status` `closed` or `temporarily_closed`, and Thereabouts leaves them out unless a request asks for them (`closed=1`). A closed place only merges with a closed one: an open café with the same name is a successor, not the same venue. In Berlin it adds about 4,900 venues (4%). The data only knows what OSM and Overture still record: a place deleted from OSM, or dropped by Overture, is gone.

## Measuring extracts

```sh
.venv/bin/python tools/measure.py [--overture] [--tiger] [--nad] [--urls FILE] [--json OUT] EXTRACT.osm.pbf...
```

For each extract, it reports how much `osmium tags-filter` shrinks it, which boundaries assemble or are cut off at the extract edge, whether the indexer gets a country, and the addresses, streets and place nodes it indexes or drops. Options compare the extract, inside its Geofabrik polygon, with:

- `--overture`: Overture addresses (with source and license) and division areas;
- `--tiger` (US only): incorporated places, census-designated places and governing towns/townships, and how many have a same-name OSM boundary; street segments with address ranges;
- `--nad` (US only): National Address Database points by state, placement and source. Download the text release to `work/nad/TXT.zip` first (about 8.5 GB, from https://data.transportation.gov/d/fc2s-wawr); it is converted once to `work/nad/nad.parquet` (about 1.7 GB), and the zip is deleted unless `PIPELINE_KEEP_DOWNLOADS` is set.

`--urls` names any text file containing the extracts' Geofabrik URLs (a regions list, a compose file); they locate each extract's `.poly`. Working files go to `work/` (or `PIPELINE_WORK`) and are reused.

## Testing an index

Score a traccar-geocoder server before and after a change, on real addresses with known answers.

1. Build test points for each extract, sampled from OSM, Overture and (US) NAD addresses. Each point records its own address and the areas it lies in: Census TIGER/Line state, county and place in the US, Overture divisions everywhere. Area names are kept in their local form, in the country's official languages and in `PIPELINE_NAME_LANGUAGES`.

   ```sh
   .venv/bin/python tools/testpoints.py --urls regions.txt --n 1500 EXTRACT.osm.pbf...   # -> work/tests/*.jsonl
   ```

2. Run a test server on the index to score, with its own data folder and key:

   ```sh
   .venv/bin/python tools/evaluate.py init-key /srv/geocoder-test      # prints the key
   docker run -d --name geocoder-test -p 3020:3000 -v /srv/geocoder-test:/data traccar/traccar-geocoder:1.1.3
   ```

   (copy the extracts, or the pipeline's output, into `/srv/geocoder-test/pbf/` first; the image builds the index, then serves). An existing server works too, with a key from its dashboard.

3. Score it, then compare runs:

   ```sh
   .venv/bin/python tools/evaluate.py run --server http://localhost:3020 --key KEY --out work/before.json work/tests/*.jsonl
   .venv/bin/python tools/evaluate.py compare work/before.json work/after.json
   ```

Each field (country code, state, county, city, road, house number) is scored as correct, another valid level (a borough for a city), wrong, or missing, per extract and per address source. Points from a source the pipeline merges measure coverage gained; hold them out of the merge to keep the score honest. The harness does not decide disputed borders. Expected countries follow the test data's source (Overture divisions), and `data/territories.csv` says how to score the territories Overture gives codes of its own, such as the West Bank: which ISO code to expect, if any, and which other answers to report as "disputed", counted apart from correct and wrong. Edit it, or empty it to turn the mapping off; the file explains its columns. Regenerate the test points afterwards.

`tests/cases.csv` lists known problem points (border cells, enclaves, New York boroughs, Berlin), reported pass or fail on every run.

## Storage and memory (benchmark)

Rough figures for planning, scaled from a deployment measured in November 2026, so expect ±30%. That deployment had two servers: US Northeast plus Florida (2.5 GB of extracts, with NAD, TIGER and ZIP areas), and six European, Middle Eastern and Californian extracts (1.6 GB). Extract sizes are Geofabrik's and the planet's at the time. Overture counts are from release 2026-11-18, with the default venue filter. Measured ratios, per GB of extract:

| | Per GB of extract | |
|---|---|---|
| Downloaded extract | 1 GB | `work/raw/` |
| Filtered copy | 0.5 GB | `work/filtered/` |
| Overture caches (places, addresses) and stage caches | 1.2 GB | `work/cache/` |
| Copy the index is built from | 0.45–0.55 GB | `<data_dir>/pbf/` |
| Geocoder index | 0.4 GB (0.7 GB for US extracts, with NAD and TIGER) | `<data_dir>/index/`, twice while a new one is built |
| Venue database (`venues = true`) | 0.4 GB, about 0.5 KB per venue | `<data_dir>/venues/` |

US-only data, once: NAD 1.7 GB (the 8.5 GB download is deleted after conversion) and TIGER 1.4 GB.

| | Extract | Work folder | Data folder (index, pbf, venues) | Peak while rebuilding | Venues |
|---|---|---|---|---|---|
| United States | 12.3 GB | ~36 GB (+8.5 GB once, for the NAD download) | ~20 GB | ~65 GB | ~9.5 million |
| Europe | 35.6 GB | ~96 GB | ~40 GB | ~150 GB | ~18 million |
| Planet | 96.1 GB | ~260 GB | ~115 GB | ~420 GB | ~50 million |

How the venue counts are estimated: OSM venues at about 320,000 per GB of extract (measured: 0.32 million in the US Northeast and in Ireland), plus the Overture places the filter keeps (US 7.1 million, Europe 9.9 million, world 28.5 million), less the 20–30% that merge into OSM venues. With `venue_closed`, add about 3%.

**Memory:** the venue build holds a server's OSM venues in memory: about 4 GB peak for US Northeast plus Florida (0.8 million OSM venues), roughly 5 GB per million. That is about 20 GB for the whole US. Europe or the planet as one server needs a large machine; split them across servers, or set `venues = false`. Address and boundary stages stay within a few GB. For the index builder's own needs, see traccar-geocoder.

## Data licenses

This repository contains no data. What Geogrist downloads keeps its own licence, and what it builds inherits them. Running servers for yourself is one thing. Giving others the files (indexes, venue databases), or answers from a public server, brings each licence's conditions with it.

| Source | Licence | What it asks |
|---|---|---|
| OpenStreetMap | ODbL 1.0 | Attribution ("© OpenStreetMap contributors"). An index or venue database built from it is a derived database: if you distribute it, offer it under the ODbL. Answers from a server you run need only the attribution. |
| Overture Maps places and divisions | CDLA-Permissive-2.0 (places); ODbL for divisions derived from OSM | Keep the licence notice with the data |
| US Census TIGER/Line, ZCTAs | Public domain | Nothing |
| US National Address Database | Public domain | Nothing |
| Overture Maps addresses | Per record, from each source | Some ask for attribution, and some are marked `LicenseRef-Proprietary` (below) |

**Overture addresses vary by record.** Each carries its source's licence. The addresses stage logs how many it adds under each licence (`new by license`). Measured in November 2026 (release 2026-11-18):

| Extract | Overture addresses | Public domain | `LicenseRef-Proprietary` | CC-BY-4.0 (attribution) |
|---|---|---|---|---|
| Florida (added to the index) | 7.84 million | 77% | 15% | 8% |
| US Northeast (all records in the area) | 17.7 million | 74% | 26% | under 0.1% |
| SoCal (all records in the area) | 7.5 million | 64% | 36% | none |
| Berlin (all records in the area) | 0.42 million | 94.5% (DL-DE-ZERO-2.0) | none | 5.5% DL-DE-BY-2.0 (attribution) |

Records marked `LicenseRef-Proprietary` come from sources whose terms Overture doesn't relicense openly, and a database offered under the ODbL can't carry them. **Geogrist leaves them out by default** (`address_exclude_licenses = ["LicenseRef-Proprietary"]`). For a server only you (and people you invite) use, whose files you don't hand out, `address_exclude_licenses = []` keeps them; that's your call under their sources' terms.

**Attribution.** Each build writes `<data_dir>/ATTRIBUTION.txt`: OpenStreetMap, the Overture and Census data it used, and the address datasets added, each with its licence and count, marked where credit is required (CC-BY-4.0, DL-DE-BY-2.0 and the like; proprietary records too, when kept). The venue database's `attribution`, which Thereabouts returns with every answer, names those datasets as well. traccar-geocoder's answers carry no attribution, so show `ATTRIBUTION.txt`'s credits wherever its addresses appear. The addresses stage keeps the counts per dataset in `addresses-<extract>.osm.pbf.json`.
