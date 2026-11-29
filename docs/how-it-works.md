# How Geogrist works

This walks through one `prepare` run, from the decision to rebuild to the files a server reads, with the rules and numbers each step uses. The README covers installing and configuring Geogrist; this explains what it does with the data. File and setting names refer to `tools/` and the `pipeline.toml` settings in the README.

Geogrist never changes what traccar-geocoder's builder does. It decides what goes into it. The builder (`build-index`, version 1.1.3) only reads certain OpenStreetMap objects, so every enhancement is written as OSM objects in those terms:

| The builder reads | Notes |
|---|---|
| Addresses: nodes and closed ways with `addr:housenumber` and `addr:street` (plus `addr:city`, `addr:suburb`, `addr:postcode`), and `addr:interpolation` ways | A house number without `addr:street` is dropped |
| Streets: named `highway` ways | |
| Places: nodes with `place` and `name` | A fallback for the city when no boundary answers |
| Boundaries: areas with `boundary=administrative` (`admin_level` 2–12 and `name`), `boundary=place`, `boundary=postal_code` | Only outer rings. The smallest containing area wins. Level 2 needs `ISO3166-1:alpha2`, and that country picks the per-country table of admin levels |
| Only `name` | Not `name:en` or other languages |

Each input file is indexed separately, and nothing is merged across files. That is why Geogrist's additions go in files of their own rather than into the extract, and why it removes duplicates itself.

## 1. Deciding whether to rebuild

`prepare` reads `pipeline.toml` and handles each server in turn. A server is rebuilt when any of these is true, and otherwise skipped in seconds:

- it has no index yet;
- **its fingerprint changed.** The fingerprint is a hash of everything the index depends on apart from the source data: the regions, stages and their settings, `name_language`, the venue settings, the pipeline version (`PIPELINE_VERSION`, raised whenever the output changes) and the builder version. Editing `pipeline.toml` or `regions.txt`, or installing a new Geogrist image, therefore rebuilds on the next run;
- `--force` was given, or a file named `rebuild` exists in the data folder (deleted after a successful build);
- `max_age` has passed since the last build. With `check_sources` (the default), Geogrist then asks each download server for the extract's size and `Last-Modified` and rebuilds only if one changed. If not, it records the check and waits another `max_age`.

What each index was built from is recorded in `<data_dir>/pipeline.json`: the fingerprint, build time, pipeline and builder versions, regions, stages, each source's size and date, and the venue database's result. `status` prints it.

## 2. Downloading

Everything large is downloaded once into the work folder (`work/`, or `PIPELINE_WORK`) through a `.part` file, then reused:

| Source | Where | When it's fetched again |
|---|---|---|
| OSM extracts (Geofabrik, or any `.osm.pbf` URL) | `work/raw/` | When its size on the server differs from the copy's. Up to 5 attempts, with a pause after each download to be gentle with Geofabrik |
| The extract's polygon (Geofabrik `.poly`) | `work/poly/` | Once. Used to clip every other source to the extract's area |
| Overture Maps divisions, places and addresses | read from Overture's public S3 bucket; per-extract results cached in `work/cache/` by release | When a new Overture release is out (the newest release is used) |
| US Census TIGER/Line (counties, places, ZIP areas, address ranges) | `work/tiger/` | Once per TIGER year |
| US National Address Database | `work/nad/nad.parquet`, converted from the 8.5 GB download, which is then deleted | Once, when absent |
| Unicode CLDR territory data (official languages) | `work/cldr/` | Once |

## 3. Stages

A server's `stages` run in order on each extract (`["filter", "boundaries", "addresses"]` is the full set). Each stage's output is cached and reused while its inputs are unchanged.

### filter

`osmium tags-filter` keeps only what the builder reads: house numbers, interpolation ways, highways, place nodes, and administrative, place and postal-code boundaries (with the nodes and ways they need). The copy is about half the size of the extract, and the following stages and the builder are faster on it. Nothing is changed, only left out. Output: `work/filtered/<extract>`.

### names (only with `name_language`)

Runs right after the filter, so the boundaries stage copies the translated names. For every boundary (`boundary=administrative` or `place`) and place (`place=*`) with a `name:<language>` tag, `name` is replaced by it. Streets are included only with `name_language_streets`. Objects without a translation keep their local name.

Only the objects that change are rewritten. They are extracted, given the new name and a higher version, and applied with `osmium apply-changes`, which takes seconds (Bulgaria: 8,596 objects in 3 s). Output: `work/names/<language>[-streets]/<extract>`. See `names.py`.

### boundaries

Adds boundaries the extract lacks, in a separate file, `work/boundaries/boundaries-<extract>.osm.pbf`. The builder pools boundaries from all its input files, so deleting the file undoes the stage. See `boundaries.py`.

1. **Cut-off country and state boundaries.** A sub-country extract (a US state, Berlin, Greater London) holds its country's and often its state's boundary relation, but cut off at the extract's edge, so the builder can't assemble it. Without a country, answers have no country, and the builder falls back to the default table of admin levels.
   - **What gets added:** for each such relation at the levels in `boundary_levels` (default 2 and 4), the area Overture Maps has under the same code (`ISO3166-1:alpha2`, `ISO3166-2`). It uses Overture's maritime area, which includes the territorial sea and so covers piers, beaches and small islands, or its land area where there is no maritime one. The OSM relation's own name and codes go on it.
   - **It never invents a boundary** the extract doesn't already have.
   - **Trimming:** each added area is cut back to stay 30 m clear of boundaries OSM has at that level, so slivers along a border can't answer the wrong country.
   - **Simplification:** to about 20 m.
   - **Skipped** when it would hold under 1% of the extract's place nodes.
2. **Disputed borders.** Countries with a border Overture marks disputed, and their states, are not completed unless `disputed = "include"`. Points there keep whatever the extract says, possibly no country. Geogrist takes no side.
3. **City-states.** A state-level boundary that is also a city (tagged `linked_place=city`, or whose label or admin centre is a city of the same name: Berlin, Hamburg, Vienna, Washington DC) is added again as `boundary=place`, `place=city`. Without it, its points get the nearest town node as their city, even across the state line.
4. **US census-designated places** (`census_places`). These are unincorporated communities from TIGER/Line, added as `boundary=place`, `place=village`, so points in them get a city.
   - **Skipped** when the extract already has a place of the same name.
   - **Trimmed** to stay clear of city and town boundaries OSM has.
   - **Dropped** when less than 30% is left after trimming.
5. **US ZIP code areas** (`postal_codes`). Census ZIP Code Tabulation Areas, as `boundary=postal_code`, simplified to about 10 m. The server answers a matched address's `addr:postcode`, and otherwise the postcode area the point is in. A ZCTA agrees with the ZIP code of the addresses inside it about 98% of the time.

### addresses

Adds addresses the extract lacks, in `work/addresses/addresses-<extract>.osm.pbf`. See `addresses.py` and `interpolation.py`.

1. **`addr:place` addresses.** A house number with `addr:place` but no `addr:street` (common in villages) is dropped by the builder. It is written again with the place as its street (`addr_place`).
2. **Other sources, in the order of `address_sources`,** clipped to the extract's polygon:
   - `nad`: the US National Address Database (US extracts only);
   - `overture`: Overture Maps addresses;
   - `tiger`: TIGER/Line address ranges (opt-in, US, give it last; see below).

   **Deduplication:** OSM addresses are accepted first, then each source in turn. A record is added only if no accepted address has the same house number and street within about 50 m. Streets are compared in a normalized form, so "N MAIN ST" matches "North Main Street": USPS suffix abbreviations, directions, ordinals and apostrophes are folded.

   **Street spelling:** an added address takes the spelling of a nearby OSM street with the same normalized name. Otherwise an all-capitals name is put in title case.

   **City:** imported addresses carry no `addr:city` unless `address_city = "source"`, because the server answers an address's `addr:city` instead of the boundaries. With `"source"`, placeholders such as "Unincorporated" are dropped.

   **Licences:** `address_exclude_licenses` drops records by licence (Overture's per-record licence; the NAD is public domain). By default it leaves out `LicenseRef-Proprietary` records, which a database offered under the ODbL can't carry; `[]` keeps them. What was added is counted per source dataset and licence in `addresses-<extract>.osm.pbf.json`.
3. **TIGER interpolation** (`tiger` in `address_sources`). It covers streets where no source has address points. A TIGER segment (a street between two intersections, with a house-number range on each side) is used only when no accepted address on the same street lies within about 65 m, and no address of any kind within 30 m. Each side's range becomes `addr:interpolation` ways in the form the 1.1.3 server reads correctly:
   - straight two-node ways (curved segments are split);
   - ascending numbers;
   - offset 12 m to their side of the street;
   - trimmed 20 m short of the corners, so corner houses answer their own street;
   - ending in address nodes carrying the side's ZIP code.

   TIGER ranges are potential numbers, so a number may not exist. In tests on held-out streets it answered 59% of points with a number (against 10% without it), with a median error of 6.

Synthetic objects get positive IDs from 10^15 (boundaries) and 2×10^15 (addresses), in their own files. The builder ignores node locations with negative IDs, and each file is indexed separately.

## 4. Building and swapping the index

The files the index is built from are copied into `<data_dir>/pbf/`, through a temporary name: the filtered (or translated) extract, plus the boundaries and addresses files. Files no longer used are removed.

`build-index` writes `<data_dir>/index.new`. When it succeeds, `index` is renamed to `index.old`, `index.new` to `index`, and `index.old` is deleted. A running server keeps the old files mapped in memory until it restarts, so it answers throughout, and the only downtime is the restart.

`prepare` prints `rebuilt: NAME …` for the servers it rebuilt, and with `--rebuilt-exit-code N` exits with N. A scheduled job can then restart only those servers.

Each build also writes `<data_dir>/ATTRIBUTION.txt`: OpenStreetMap, the Overture divisions and places and Census data it used, and every address dataset added, with its licence and count, marked where credit is required. The same credits go into the venue database's `attribution`.

`<data_dir>/geocoder.json` (traccar-geocoder's users and API keys) is never touched.

## 5. The venue database (`venues = true`)

After the index, Geogrist writes `<data_dir>/venues/venues.sqlite` for the [Thereabouts](https://github.com/dshanske/thereabouts) venue server: the named places of all the server's extracts, in Thereabouts' [schema](https://github.com/dshanske/thereabouts/blob/main/docs/schema.md). It doesn't affect the index. It is written as `venues.sqlite.new` and renamed, and Thereabouts switches to it on its next request. If it fails, the previous database stays and `pipeline.json` records the failure. See `venues.py`.

**From OSM** (the unfiltered extract), named objects of these kinds:

- **Base keys:** `amenity`, `shop`, `tourism`, `leisure`, `craft`, `office`, `historic`, the keys Simple Location's Overpass provider asks for.
- **Left out:** street furniture (benches, ATMs, post boxes, toilets, vending machines, bicycle parking), information boards, maps and guideposts. Tourist information is kept only for offices and visitor centres.
- **Memorials** are kept only when they are war memorials, statues, monuments, sculptures or obelisks, have Wikidata, or are areas. Never plaques or Stolpersteine.
- **With `venue_extra_kinds`:**
  - airports, terminals and heliports; railway stations and halts;
  - peaks, volcanoes, beaches, caves, springs, glaciers, arches, bays and capes; waterfalls;
  - squares (`place=square` and pedestrian areas); national parks and protected areas;
  - lighthouses, piers, observatories, windmills, towers (not transmitters) and bridges;
  - rides and animal enclosures (`attraction=*`), trailheads, cemeteries;
  - named buildings (not houses, garages or sheds).
- **Boundaries** other than national parks and protected areas are never venues: historic wards, parishes and registration districts.
- **Your own changes:** `venue_tags` adds kinds and `venue_skip_tags` removes them (`"key"` or `"key=value"`).
- **Outlines:** areas keep their outline, simplified to about 2 m.

**From Overture Maps places,** places kept only when all of these hold:

- in the categories people visit (food and drink, shopping, lodging, travel, sports, culture, entertainment, education, community, geographic features, personal services, hospitals and urgent care), not business services or outpatient medical care;
- confidence of at least 0.7 (`venue_min_confidence`);
- not marked closed;
- with a website or phone number (`venue_overture_require_contact`), since places with neither are mostly user-made pages.

Places named in a script that under 1% of the extract's OSM names use (Japanese names in Berlin) are dropped, as copies under a visitor's name.

**Merging.** An Overture place is the same venue as an OSM one, and isn't added, when one of these holds:

- **a similar name within 100 m** of the OSM venue's point or outline. "Similar" means the shorter name (at least 4 characters) starts the longer, or difflib's ratio is at least 0.8 over any of the OSM venue's names (all languages and alternate names);
- **inside the OSM outline with a closer name** (ratio 0.9);
- **the same kind inside a large OSM venue** (an airport, theme park, zoo, stadium, university, golf course or aquarium; the smallest one around it), when a distinctive word of its name appears in one of the venue's names. That merges "Flughafen Orlando" into Orlando International Airport and "Sofia Vasil Levski Airport" into the airport named in Bulgarian, but not "Gate C34" or "Galaxy's Edge", which Overture also files as an airport or a theme park.

An open place only merges with an open one, and a closed one with a closed one. The match fills the OSM venue's missing website, phone, email, brand, address parts and confidence, and the Overture ID is kept as an alias (`venue_alias`).

**Hierarchy** (`venue_outlines`). Each venue's `parent` is the smallest larger OSM outline that contains it: a shop in a terminal, the terminal in an airport. A `venue_parent` index makes a venue's children quick to list.

**Filling gaps:**

- **Addresses** (`venue_addresses`). A venue without a street gets the address of the nearest address point within 30 m, from the files the index is built from (OSM, NAD and Overture addresses). This doesn't apply to areas over 5,000 m², or to parks, peaks, squares, rides and other kinds of place without a street address.
- **Country.** A venue without a country code (most OSM venues) gets the country that at least 90% of the venues within about 2 km share, so clients can format its address. Border towns where the two countries mix stay without one.
- **Categories.** Overture categories are mapped to OSM-style ones (`amenity=pharmacy`, `shop=car_repair`), so clients can choose icons. About 2% of venues are left with an Overture-only category.

**What each venue holds** (each part can be turned off):

- name, kind (OSM-style key and value), point, and address;
- website, phone, image and Wikipedia;
- opening hours (`venue_hours`);
- Wikidata, brand, cuisine, socials, email, alternate names, and names in `venue_languages` plus the country's official languages (`venue_details`);
- a prominence score (`venue_ranking`): 0.2, plus 0.35 for Wikidata or Wikipedia, 0.1 for a website, up to 0.25 for size (1 km² gives the full 0.25), and 0.1 × Overture's confidence.

**Closed venues** (`venue_closed`, off by default) are added too:

- OSM venues whose kind survives only behind a lifecycle prefix (`disused:shop=*`, `was:amenity=*`, `abandoned:*`);
- Overture places marked permanently or temporarily closed. These need the same categories and contact, but not the confidence threshold, since closing lowers it.

They get `status` `closed` or `temporarily_closed`, and Thereabouts shows them only when asked.

## 6. What Geogrist does not do

- **Take sides on disputed borders.** Disputed countries are not completed by default, and test scoring treats either answer as disputed, not wrong (`data/territories.csv`).
- **Change the extracts.** Additions go in separate files, and the copies it rewrites (filtered, translated) live in the work folder. The original downloads are never modified.
- **Invent data.** Every added boundary, address and venue comes from a named open source (OSM, Overture, Census TIGER/Line, the NAD) and carries a `source` tag where the format allows.
- **Go beyond what the builder reads.** Inner rings of boundaries, per-request languages and per-request radius units are up to traccar-geocoder.
- **Serve anything.** traccar-geocoder and Thereabouts serve. Geogrist only prepares their files.

## Tools besides prepare

- `measure.py`: what an extract gives the builder, and how it compares with Overture, TIGER and the NAD inside the extract's polygon.
- `testpoints.py`: test points with known answers, from TIGER and Overture.
- `evaluate.py`: scores a running server against test points and curated cases, and compares runs.
- `venues.py`, `names.py`, `boundaries.py`, `addresses.py`: each stage by hand, for testing.
