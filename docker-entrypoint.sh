#!/bin/sh
# Subcommands of the pipeline image. Anything else is run as a command.
set -eu
case "${1:-help}" in
	measure)
		shift
		exec python /app/tools/measure.py "$@"
		;;
	help | -h | --help)
		echo "Usage: docker run ... IMAGE measure [options] EXTRACT.osm.pbf..."
		echo
		python /app/tools/measure.py --help
		;;
	*)
		exec "$@"
		;;
esac
