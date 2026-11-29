#!/usr/bin/env python3
"""Names in one language for the index (name_language, off by default).

traccar-geocoder reads only the name tag, so answers come in the local language and
script: София-град, ירושלים. With name_language = "en" (any OSM language code), this
writes a copy of the extract where countries, regions, counties, cities, suburbs and
other places (boundary=administrative and boundary=place areas, place=* nodes and areas)
use name:<language> as their name where the object has one. Everything else keeps its
local name; with name_language_streets = true, named highways are translated too
(off by default: street signs and postal addresses use the local names).

Only the objects that change are rewritten: they are extracted, given the new name and a
higher version, and applied to the extract with osmium apply-changes. The copy is cached
in work/names/<language>[-streets]/ and rebuilt when its source is newer. The boundaries
stage runs after this, so the boundaries it completes take the translated names too.

  names.py EXTRACT.osm.pbf LANGUAGE [--streets]
"""

import argparse
import os
import subprocess
import tempfile
import time

import osmium

from common import WORK, log


def wanted(tags, streets):
    if tags.get("boundary") in ("administrative", "place") or "place" in tags:
        return True
    return streets and "highway" in tags


def localize(src, language, streets=False):
    """Path of a copy of src with names in the language (see the module docstring)."""
    language = language.strip()
    folder = os.path.join(WORK, "names", language + ("-streets" if streets else ""))
    os.makedirs(folder, exist_ok=True)
    dest = os.path.join(folder, os.path.basename(src))
    if os.path.exists(dest) and os.path.getmtime(dest) >= os.path.getmtime(src):
        log(f"  names in {language} up to date: {dest}")
        return dest
    t = time.time()
    key = f"name:{language}"
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        small = os.path.join(tmp, "named.osm.pbf")
        changes = os.path.join(tmp, "names.osc")
        # -R: only the matching objects themselves, not the nodes and ways they reference.
        subprocess.run(["osmium", "tags-filter", "--overwrite", "-R", "-o", small, src, f"nwr/{key}"],
                       check=True, stdout=subprocess.DEVNULL)
        n = 0
        writer = osmium.SimpleWriter(changes)
        try:
            for o in osmium.FileProcessor(small):
                tags = dict(o.tags)
                new = tags.get(key, "").strip()
                if not new or new == tags.get("name") or "name" not in tags or not wanted(tags, streets):
                    continue
                tags["name"] = new
                writer.add(o.replace(tags=tags, version=(o.version or 0) + 1))
                n += 1
        finally:
            writer.close()
        part = dest + ".part.osm.pbf"
        subprocess.run(["osmium", "apply-changes", "--overwrite", "-o", part, src, changes],
                       check=True, stdout=subprocess.DEVNULL)
        os.replace(part, dest)
    log(f"  names in {language}: {n:,} renamed in {time.time() - t:.0f}s -> {dest}")
    return dest


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("extract")
    ap.add_argument("language")
    ap.add_argument("--streets", action="store_true")
    args = ap.parse_args()
    print(localize(args.extract, args.language, args.streets))


if __name__ == "__main__":
    main()
