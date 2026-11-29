# Changelog

Geogrist is in beta: settings and outputs may change before 1.0.0. The
version is `PIPELINE_VERSION` in `tools/pipeline.py`, and a new one rebuilds every server.

## 1.0.0-beta.1 (2026-11-29)

First public beta. Settings and outputs may still change before 1.0.0.


- **Overture address records marked `LicenseRef-Proprietary` are left out by default** (`address_exclude_licenses = ["LicenseRef-Proprietary"]`): a database offered under the ODbL can't carry them. `[]` keeps them.
- Attribution: each build writes `<data_dir>/ATTRIBUTION.txt` with every source and address dataset, its licence and count, marked where credit is required; the venue database's attribution names the address datasets that require credit. The addresses stage logs new records by licence and keeps per-dataset counts in `addresses-<extract>.osm.pbf.json`. The Overture address cache now includes each record's dataset (`-v2`), so it is fetched again once.

- `check` validates `pipeline.toml` and reports every problem at once: types, allowed values, URLs, language codes, tags, unknown settings and sections, with "did you mean" suggestions.
- `prepare --dry-run` reports which servers would be rebuilt, and why, without changing anything.
- Offline unit tests (`tests/test_rules.py`) and a GitHub Actions workflow.

## 0.5.6

- Merging an Overture place into a large OSM venue of the same kind (an airport, a theme park) now needs a distinctive word of its name in the venue's name, and considers only the smallest such venue. 0.5.4 had merged gates, airline counters, lounges and attractions into their airport or park.

## 0.5.5

- The venue database has an index on `parent`, for listing a venue's children.

## 0.5.4

- `name_language`: countries, regions, cities and other places indexed with `name:<language>` (traccar-geocoder reads only `name`). `name_language_streets` translates streets too.
- Venues without a street get the nearest address point within 30 m (`venue_addresses`). Venues without a country take their area's.
- About 110 more Overture categories mapped to OSM ones.
- An Overture place inside a large OSM venue of the same kind merges into it.

## 0.5.3

- More kinds of venue: rides and animal enclosures, pedestrian squares, trailheads, cemeteries, visitor centres, notable memorials.
- `venue_tags` and `venue_skip_tags` add and remove kinds.
- Overture places within 100 m of an OSM venue's outline can match it. Matched Overture IDs are kept as aliases.

## 0.5.2

- `venue_closed` (off by default): closed OSM and Overture venues, with a `status`.

## 0.5.1

- Cut-off countries and states use Overture's maritime areas, so piers, beaches and small islands get a country.
- Historic boundaries (wards, parishes) are no longer venues.

## 0.5.0

- Venue databases for the Thereabouts venue server (`venues = true`).

## 0.4.0

- TIGER address ranges as interpolation (address source `tiger`, opt-in).
- US ZIP code areas as postcode boundaries (`postal_codes`).
- Better street matching (USPS abbreviations, ordinals, apostrophes).

## 0.3.0

- The addresses stage: NAD and Overture addresses, deduplicated against OSM; `addr:place` addresses.

## 0.2.0

- The boundaries stage: cut-off countries and states from Overture, city-states, US census-designated places.

## 0.1.0

- Cached server preparation (`prepare`, `status`), the filter stage, extract measurement, test points and an index scoring harness.
- Renamed from traccar-geocoder-pipeline to Geogrist (2026-11-28).
