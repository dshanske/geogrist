#!/bin/sh
# Subcommands of the pipeline image. Anything else is run as a command.
set -eu
case "${1:-help}" in
	prepare | status)
		exec python /app/tools/pipeline.py "$@"
		;;
	measure)
		shift
		exec python /app/tools/measure.py "$@"
		;;
	testpoints)
		shift
		exec python /app/tools/testpoints.py "$@"
		;;
	evaluate)
		shift
		exec python /app/tools/evaluate.py "$@"
		;;
	venues)
		shift
		exec python /app/tools/venues.py "$@"
		;;
	names)
		shift
		exec python /app/tools/names.py "$@"
		;;
	help | -h | --help)
		echo "Usage: docker run ... IMAGE COMMAND [options]"
		echo
		echo "Commands (each takes --help):"
		echo "  prepare      download, enhance and index each configured server, when needed"
		echo "  status       what each server's index was built from, and when"
		echo "  measure      what extracts give the indexer, compared with other sources"
		echo "  testpoints   build test points with known answers"
		echo "  evaluate     score a geocoder server against test points; compare runs"
		echo "  venues       build a venue database for Thereabouts by hand (prepare does it with venues = true)"
		echo "  names        copy an extract with place names in one language (prepare does it with name_language)"
		;;
	*)
		exec "$@"
		;;
esac
