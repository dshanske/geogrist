# traccar-geocoder data pipeline

Prepares data for [traccar-geocoder](https://github.com/traccar/traccar-geocoder) before it builds its index. The indexer only reads OpenStreetMap extracts; this project measures what those extracts give it and, in time, enhances them with other open data:

- administrative boundaries normalized and completed (countries missing from sub-country extracts, mis-tagged boundaries), from Census TIGER/Line in the US and Overture Maps divisions elsewhere;
- addresses from the US National Address Database and Overture, deduplicated against OSM;
- extracts filtered down to what the indexer reads.

Work in progress. So far there is a measurement tool.

Licensed under the Apache License 2.0, like traccar-geocoder.

## Installation

### Docker

```sh
docker build -t traccar-geocoder-pipeline .
docker run --rm traccar-geocoder-pipeline help
```

The image holds the tools and their DuckDB extensions; data stays on the host. Mount a working folder at `/work` (downloads, filtered extracts and converted sources are kept there and reused, so give it room: converting the NAD needs about 52 GB at its peak and leaves 1.7 GB) and the extracts wherever you like:

```sh
docker run --rm -v "$PWD/work:/work" -v /srv/geocoder/pbf:/pbf:ro -v "$PWD/regions.txt:/regions.txt:ro" \
    traccar-geocoder-pipeline measure --overture --tiger --urls /regions.txt /pbf/florida-latest.osm.pbf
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
| `PIPELINE_KEEP_DOWNLOADS` | off | `1` keeps source archives after conversion (the NAD zip, 8.5 GB); otherwise they are deleted and a new release is downloaded again |

## Measuring extracts

```sh
.venv/bin/python tools/measure.py [--overture] [--tiger] [--nad] [--urls FILE] [--json OUT] EXTRACT.osm.pbf...
```

For each extract, it reports how much `osmium tags-filter` shrinks it, which boundaries assemble or are cut off at the extract edge, whether the indexer gets a country, and the addresses, streets and place nodes it indexes or drops. Options compare the extract, inside its Geofabrik polygon, with:

- `--overture`: Overture addresses (with source and license) and division areas;
- `--tiger` (US only): incorporated places, census-designated places and governing towns/townships, and how many have a same-name OSM boundary; street segments with address ranges;
- `--nad` (US only): National Address Database points by state, placement and source. Download the text release to `work/nad/TXT.zip` first (about 8.5 GB, from https://data.transportation.gov/d/fc2s-wawr); it is converted once to `work/nad/nad.parquet` (about 1.7 GB), and the zip is deleted unless `PIPELINE_KEEP_DOWNLOADS` is set.

`--urls` names any text file containing the extracts' Geofabrik URLs (a regions list, a compose file); they locate each extract's `.poly`. Working files go to `work/` (or `PIPELINE_WORK`) and are reused.

## Data licenses

This repository contains no data. What it downloads keeps its own license: OpenStreetMap is ODbL (an index built from OSM mixed with other data is a derived database), TIGER/Line and the NAD are US public domain, and Overture's address sources vary, some marked proprietary.
