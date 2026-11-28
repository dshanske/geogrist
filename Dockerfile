# traccar-geocoder data pipeline.
#
#   docker build -t traccar-geocoder-pipeline .
#   docker run --rm -v "$PWD/work:/work" -v /path/to/pbf:/pbf:ro \
#       traccar-geocoder-pipeline measure --overture /pbf/berlin-latest.osm.pbf
FROM python:3.13-slim-trixie

RUN apt-get update \
    && apt-get install -y --no-install-recommends osmium-tool curl unzip ca-certificates \
    && rm -rf /var/lib/apt/lists/*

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
COPY docker-entrypoint.sh /usr/local/bin/
ENV PIPELINE_WORK=/work
VOLUME /work
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["help"]
