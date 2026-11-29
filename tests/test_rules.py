"""Offline tests of Geogrist's rules: no downloads, no extracts.

  python -m unittest discover -s tests -v      (from the repository root)
"""

import os
import sys
import tempfile
import textwrap
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))

import addresses  # noqa: E402
import names  # noqa: E402
import pipeline  # noqa: E402
import venues  # noqa: E402


class VenueKinds(unittest.TestCase):
    def test_base_and_skipped(self):
        k = venues.kind_of
        self.assertEqual(k({"amenity": "cafe"}), ("amenity", "cafe"))
        self.assertIsNone(k({"amenity": "bench"}))
        self.assertIsNone(k({"shop": "vacant"}))
        self.assertIsNone(k({"tourism": "information", "information": "board"}))
        self.assertEqual(k({"tourism": "information", "information": "office"}), ("tourism", "information"))

    def test_memorials(self):
        k = venues.kind_of
        self.assertIsNone(k({"historic": "memorial", "memorial": "plaque"}))
        self.assertIsNone(k({"historic": "memorial", "memorial": "stolperstein", "wikidata": "Q1"}))
        self.assertEqual(k({"historic": "memorial", "memorial": "war_memorial"}), ("historic", "memorial"))
        self.assertEqual(k({"historic": "memorial", "wikidata": "Q1"}), ("historic", "memorial"))
        self.assertEqual(k({"historic": "memorial"}, area=True), ("historic", "memorial"))

    def test_extra_kinds(self):
        k = venues.kind_of
        self.assertEqual(k({"attraction": "dark_ride"}), ("attraction", "dark_ride"))
        self.assertIsNone(k({"highway": "pedestrian"}))
        self.assertEqual(k({"highway": "pedestrian"}, area=True), ("highway", "pedestrian"))
        self.assertIsNone(k({"highway": "residential"}, area=True))
        self.assertIsNone(k({"building": "house"}))
        self.assertIsNone(k({"man_made": "tower", "tower:type": "communication"}))
        self.assertIsNone(k({"boundary": "city_ward", "historic": "yes"}))
        self.assertEqual(k({"boundary": "national_park"}), ("boundary", "national_park"))
        self.assertIsNone(k({"attraction": "animal"}, extra_kinds=False))

    def test_configured_tags(self):
        kinds = venues.Kinds({"venue_tags": ["healthcare", "amenity=atm", "highway=rest_area"],
                              "venue_skip_tags": ["craft", "shop=kiosk"]})
        self.assertEqual(kinds.of({"healthcare": "clinic"}), ("healthcare", "clinic"))
        self.assertEqual(kinds.of({"amenity": "atm"}), ("amenity", "atm"))
        self.assertEqual(kinds.of({"highway": "rest_area"}), ("highway", "rest_area"))
        self.assertIsNone(kinds.of({"craft": "brewery"}))
        self.assertIsNone(kinds.of({"shop": "kiosk"}))
        self.assertIn("highway=pedestrian,rest_area,trailhead", kinds.keys())  # value-specific filter

    def test_closed_kind(self):
        kinds = venues.Kinds({})
        self.assertEqual(venues.closed_kind({"disused:shop": "bakery", "name": "Old Bakery"}, kinds),
                         (("shop", "bakery"), "Old Bakery"))
        self.assertEqual(venues.closed_kind({"was:amenity": "cafe", "was:name": "Cafe X", "building": "yes"}, kinds),
                         (("amenity", "cafe"), "Cafe X"))
        self.assertEqual(venues.closed_kind({"was:name": "Y", "building": "yes"}, kinds), (None, None))


class VenueMerging(unittest.TestCase):
    def test_similarity(self):
        from difflib import SequenceMatcher
        self.assertEqual(venues.similarity("primark", "primark berlin", SequenceMatcher), 1.0)
        self.assertLess(venues.similarity("alexanderplatz", "jd sports alexanderplatz", SequenceMatcher), 0.8)

    def test_shares_words(self):
        fll = {"name": "Fort Lauderdale-Hollywood International Airport"}
        self.assertTrue(venues.shares_words("flughafen orlando", {"name": "Orlando International Airport"}))
        self.assertTrue(venues.shares_words("aereopuerto de fortlauderdale fll", fll))
        self.assertTrue(venues.shares_words("sofia vasil levski airport sof", {"name": "Летище", "names": {"en": "Sofia Airport"}}))
        self.assertFalse(venues.shares_words("gate c34", fll))
        self.assertFalse(venues.shares_words("air canada", fll))
        self.assertFalse(venues.shares_words("star wars galaxy s edge", {"name": "Disney's Hollywood Studios"}))

    def test_country_cells(self):
        cells = {(0, 0): "DE", (1, 0): "DE", (5, 5): None}
        self.assertEqual(venues.country_of(cells, 0.001, 0.001), "DE")
        self.assertEqual(venues.country_of(cells, 0.001, 0.025), "DE")       # empty cell, neighbours agree
        self.assertIsNone(venues.country_of(cells, 5 * 0.02 + 0.001, 5 * 0.02 + 0.001))  # mixed border cell

    def test_prominence(self):
        self.assertEqual(venues.prominence({}), 0.2)
        self.assertEqual(venues.prominence({"wikidata": "Q1", "url": "x", "area": 1_000_000, "confidence": 1.0}), 1.0)


class Streets(unittest.TestCase):
    def norm(self, street):
        import duckdb
        c = duckdb.connect()
        addresses.sql_macros(c)
        return c.execute("SELECT norm_street(?)", [street]).fetchone()[0]

    def test_normalized_streets(self):
        self.assertEqual(self.norm("N MAIN ST"), self.norm("North Main Street"))
        self.assertEqual(self.norm("O'Connor Avenue"), self.norm("OCONNOR AVE"))
        self.assertNotEqual(self.norm("Main Street"), self.norm("Maine Street"))

    def test_tidy_street(self):
        self.assertEqual(addresses.tidy_street("N MAIN ST"), "N Main St")


class Names(unittest.TestCase):
    def test_what_is_translated(self):
        self.assertTrue(names.wanted({"boundary": "administrative"}, False))
        self.assertTrue(names.wanted({"place": "city"}, False))
        self.assertFalse(names.wanted({"highway": "primary"}, False))
        self.assertTrue(names.wanted({"highway": "primary"}, True))
        self.assertFalse(names.wanted({"amenity": "cafe"}, True))


class Attribution(unittest.TestCase):
    def test_needs_credit(self):
        from common import needs_credit
        self.assertFalse(needs_credit("LicenseRef-Public-Domain-US-FL-Law"))
        self.assertFalse(needs_credit("DL-DE-ZERO-2.0"))
        self.assertTrue(needs_credit("CC-BY-4.0"))
        self.assertTrue(needs_credit("DL-DE-BY-2.0"))
        self.assertTrue(needs_credit("LicenseRef-Proprietary"))

    def test_text(self):
        from common import attribution
        credits = [{"source": "overture", "dataset": "de/bb/statewide", "license": "DL-DE-BY-2.0", "count": 1050},
                   {"source": "overture", "dataset": "de/berlin", "license": "DL-DE-ZERO-2.0", "count": 20648}]
        full, short = attribution(credits, ["filter", "boundaries", "addresses"], False, True)
        self.assertIn("de/bb/statewide: DL-DE-BY-2.0, 1,050 addresses  [credit required]", full)
        self.assertNotIn("TIGER", full)
        self.assertTrue(short.endswith("; addresses: de/bb/statewide (DL-DE-BY-2.0)"))
        self.assertNotIn("de/berlin", short)


class Config(unittest.TestCase):
    def load(self, text):
        with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as fh:
            fh.write(textwrap.dedent(text))
        try:
            return pipeline.load_config(fh.name)
        finally:
            os.remove(fh.name)

    def test_good(self):
        servers = self.load("""
            [defaults]
            max_age = "30d"
            [servers.a]
            data_dir = "/data/a"
            regions = ["https://download.geofabrik.de/europe/monaco-latest.osm.pbf"]
            venues = true
            name_language = "en"
            address_sources = ["nad", "overture", "tiger"]
            venue_tags = ["healthcare", "highway=rest_area"]
        """)
        self.assertEqual(servers["a"]["max_age_seconds"], 30 * 86400)
        self.assertEqual(servers["a"]["address_exclude_licenses"], ["LicenseRef-Proprietary"])  # the default

    def test_every_problem_reported(self):
        with self.assertRaises(SystemExit) as e:
            self.load("""
                [defaults]
                venues = "yes"
                disputed = "skp"
                venu_closed = true
                [servers.a]
                data_dir = "/data/a"
                regions = ["monaco.zip"]
                address_sources = ["tiger", "nad"]
                max_age = "monthly"
                [server.b]
            """)
        message = str(e.exception)
        for part in ("venues must be true or false", "did you mean 'skip'", "did you mean 'venue_closed'",
                     "should be http(s) URLs", "give \"tiger\" last", "bad max_age", "unknown section [server]"):
            self.assertIn(part, message)

    def test_fingerprint_follows_settings(self):
        base = {"regions": ["u"], "stages": ["filter"]}
        self.assertNotEqual(pipeline.fingerprint(base), pipeline.fingerprint({**base, "name_language": "en"}))
        self.assertNotEqual(pipeline.fingerprint(base), pipeline.fingerprint({**base, "venue_closed": True}))

    def test_parse_age(self):
        self.assertEqual(pipeline.parse_age("12h"), 12 * 3600)
        self.assertIsNone(pipeline.parse_age("off"))


if __name__ == "__main__":
    unittest.main()
