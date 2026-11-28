# traccar-geocoder data pipeline.
#
#   docker build -t traccar-geocoder-pipeline .   # --build-arg GEOCODER_VERSION=1.1.3
#   docker run --rm -v "$PWD/work:/work" -v /path/to/pbf:/pbf:ro \
#       traccar-geocoder-pipeline measure --overture /pbf/berlin-latest.osm.pbf
ARG GEOCODER_VERSION=1.1.3

# The index builder from the traccar-geocoder image (Debian trixie, like this image), so
# the pipeline can build indexes itself and swap them in.
FROM traccar/traccar-geocoder:${GEOCODER_VERSION} AS geocoder

FROM python:3.13-slim-trixie
ARG GEOCODER_VERSION

RUN apt-get update \
    && apt-get install -y --no-install-recommends osmium-tool curl unzip ca-certificates \
       zlib1g libbz2-1.0 libexpat1 liblz4-1 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=geocoder /usr/local/bin/build-index /usr/local/bin/
# Recorded in each index's manifest: a new version rebuilds the indexes.
ENV GEOCODER_VERSION=${GEOCODER_VERSION}

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# DuckDB extensions used to read Overture (S3) and spatial data, installed at build time
# into a directory any user can read, so containers don't download them on each run.
ENV PIPELINE_DUCKDB_EXTENSIONS=/opt/duckdb-extensions
RUN python -c "import duckdb, os; c = duckdb.connect(); \
c.execute(\"SET extension_directory = '/opt/duckdb-extensions'\"); \
[c.install_extension(e) for e in ('httpfs', 'spatial')]" \
    && chmod -R a+rX /opt/duckdb-extensions

COPY tools/ tools/
COPY tests/ tests/
COPY data/ data/
COPY docker-entrypoint.sh /usr/local/bin/
ENV PIPELINE_WORK=/work
VOLUME /work
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["help"]
