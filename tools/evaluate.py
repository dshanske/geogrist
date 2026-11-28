#!/usr/bin/env python3
"""Score a traccar-geocoder server against test points, and compare two runs.

  evaluate.py init-key DATA_DIR
      Write DATA_DIR/geocoder.json for a throwaway test server: one user with no rate
      limits and a random API key, printed. Refuses to overwrite an existing file.

  evaluate.py run --server URL --key KEY [--out RESULTS.json] [--cases tests/cases.csv] TESTS.jsonl...
      Query /reverse for every test point (from testpoints.py) and every curated case,
      and score each field:
        correct   the answer is one of the expected names;
        other     a real area the point lies in, but another level or kind than
                  expected: a borough for a city, "Galway Municipal District" for
                  Galway, or the expected name given in another field;
        postal    (city) not the municipality, but the postal city or town the address
                  itself uses, as US addresses often do;
        disputed  (country) in a territory listed in data/territories.csv, another code
                  that file allows there; reported separately, neither right nor wrong;
        wrong     an area the point is not in;
        missing   no answer for a field that has an expected value;
        no_truth  nothing to check against.
      Address fields (road, house number) are checked against the point's own address,
      the address that is exactly at the queried point.

  evaluate.py compare OLD.json NEW.json
      What changed between two runs: fields fixed, broken and changed, with examples.

Names are compared case- and accent-insensitively, with common prefixes and suffixes
("City of", "Township", "County") and street abbreviations normalised.
"""

import argparse
import csv
import json
import os
import secrets
import sys
import unicodedata
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

from common import norm_place

FIELDS = ["country_code", "state", "county", "city", "road", "house_number"]
EXTRA = ["postcode"]  # recorded and reported as answered or not; test points carry no truth
VERDICTS = ["correct", "other", "postal", "disputed", "wrong", "missing", "no_truth"]

# Names of administrative units that wrap a place's name: "Galway Municipal District",
# "The Municipal District of Athy". Such an answer is the right place at another level.
UNIT_PREFIXES = ("the municipal district of ", "municipal district of ", "the borough of ",
                 "metropolitan borough of ", "london borough of ", "royal borough of ")
UNIT_SUFFIXES = (" municipal district", " metropolitan district", " local electoral area", " electoral division")


def strip_unit(name):
    n = name.lower().strip()
    for p in UNIT_PREFIXES:
        if n.startswith(p):
            return n[len(p):]
    for suf in UNIT_SUFFIXES:
        if n.endswith(suf):
            return n[: -len(suf)]
    return None

STREET_WORDS = {
    "street": "st", "avenue": "ave", "av": "ave", "road": "rd", "drive": "dr", "boulevard": "blvd",
    "lane": "ln", "court": "ct", "place": "pl", "highway": "hwy", "parkway": "pkwy",
    "terrace": "ter", "circle": "cir", "square": "sq", "trail": "trl", "turnpike": "tpke",
    "expressway": "expy", "freeway": "fwy", "mount": "mt", "saint": "st", "fort": "ft",
    "north": "n", "south": "s", "east": "e", "west": "w",
    "northeast": "ne", "northwest": "nw", "southeast": "se", "southwest": "sw",
    "straße": "str", "strasse": "str",
}


def fold(s):
    s = unicodedata.normalize("NFKD", s.lower())
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return " ".join("".join(ch if ch.isalnum() else " " for ch in s).split())


def norm_area(s):
    n = fold(norm_place(s))
    for suf in (" county", " parish", " borough", " district", " municipality"):
        if n.endswith(suf):
            n = n[: -len(suf)]
    return n


def norm_street(s):
    s = s.lower().replace("straße", " straße").replace("strasse", " strasse")
    return " ".join(STREET_WORDS.get(w, w) for w in fold(s).split())


def norm_number(s):
    return fold(s).replace(" ", "")


def score_field(field, answer, point, answers=None):
    truth = point.get("truth", {})
    if field in ("road", "house_number"):
        addr = point.get("address") or {}
        want = addr.get("street" if field == "road" else "number")
        if not want:
            return "no_truth"
        if not answer:
            return "missing"
        norm = norm_street if field == "road" else norm_number
        return "correct" if norm(answer) == norm(want) else "wrong"
    want = truth.get(field) or []
    if field == "country_code":
        if not want:
            return "no_truth"
        if not answer:
            return "missing"
        if answer.lower() in want:
            return "correct"
        return "disputed" if answer.lower() in truth.get("country_disputed", []) else "wrong"
    if not answer:
        # The expected name answered in another field: a different level, not missing
        # (Ireland's counties are Overture regions, but the indexer's counties).
        others = [v for k, v in (answers or {}).items() if k != field and k in ("state", "county", "city") and v]
        if want and any(norm_area(o) == norm_area(w) for o in others for w in want):
            return "other"
        return "missing" if want else "no_truth"
    a = norm_area(answer)
    if any(a == norm_area(w) for w in want):
        return "correct"
    if any(a == norm_area(w) for w in truth.get("within", [])):
        return "other"
    core = strip_unit(answer)
    if core and any(norm_area(core) == norm_area(w) for w in want + truth.get("within", [])):
        return "other"
    postal = (point.get("address") or {}).get("city")
    if field == "city" and postal and a == norm_area(postal):
        return "postal"
    # Without an expected value (e.g. an unincorporated area outside any census place)
    # an answer can't be shown wrong.
    return "wrong" if want else "no_truth"


def query(server, key, lat, lon):
    url = f"{server.rstrip('/')}/reverse?" + urllib.parse.urlencode({"lat": lat, "lon": lon, "key": key})
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            return json.load(r).get("address") or {}
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {}
        return {"_error": f"HTTP {e.code}"}
    except Exception as e:
        return {"_error": f"{type(e).__name__}: {e}"}


def load_cases(path):
    """Curated cases: id, set (the test set / extract it belongs to), lat, lon, field,
    expected (several names separated by |), note.
    An expected value starting with ! means the answer must not be any of those names."""
    cases = []
    with open(path, newline="") as fh:
        for row in csv.DictReader(fh):
            if not row.get("id") or row["id"].startswith("#"):
                continue
            cases.append(row)
    return cases


def score_case(case, answer):
    got = answer.get(case["field"])
    exp = case["expected"]
    negate = exp.startswith("!")
    names = [x.strip() for x in exp.lstrip("!").split("|")]
    norm = norm_street if case["field"] == "road" else norm_area
    hit = bool(got) and any(norm(got) == norm(n) for n in names)
    if negate:
        return "correct" if not hit else "wrong"
    return "correct" if hit else ("missing" if not got else "wrong")


def cmd_init_key(args):
    path = os.path.join(args.data_dir, "geocoder.json")
    if os.path.exists(path):
        sys.exit(f"{path} exists; not overwriting it")
    key = secrets.token_hex(16)
    os.makedirs(args.data_dir, exist_ok=True)
    with open(path, "w") as fh:
        json.dump({
            # No usable password: this user only exists for its API key.
            "users": {"evaluate": {"password_hash": "!", "admin": False,
                                   "rate_per_second": 0, "rate_per_day": 0, "rate_by_ip": False}},
            "tokens": {key: "evaluate"},
        }, fh, indent=2)
    print(key)


def cmd_run(args):
    points = []
    for path in args.tests:
        name = os.path.basename(path).removesuffix(".jsonl")
        with open(path) as fh:
            points += [dict(json.loads(line), set=name) for line in fh if line.strip()]
    cases = load_cases(args.cases) if args.cases and os.path.exists(args.cases) else []
    # Only the cases in the extracts being tested, which this server should hold.
    sets = {p["set"] for p in points}
    cases = [c for c in cases if not c.get("set") or c["set"] in sets]

    def ask(p):
        return query(args.server, args.key, p["lat"], p["lon"])

    with ThreadPoolExecutor(args.threads) as pool:
        answers = list(pool.map(ask, points + [{"lat": float(c["lat"]), "lon": float(c["lon"])} for c in cases]))

    errors = Counter(a["_error"] for a in answers if "_error" in a)
    if errors and len(errors) == 1 and sum(errors.values()) == len(answers):
        sys.exit(f"every query failed: {next(iter(errors))}")

    results = {"server": args.server, "points": {}, "cases": {}}
    summary = defaultdict(lambda: defaultdict(Counter))  # set -> source -> "field:verdict"
    for p, a in zip(points, answers[: len(points)]):
        verdicts = {f: ("error" if "_error" in a else score_field(f, a.get(f), p, a)) for f in FIELDS}
        results["points"][f"{p['set']}/{p['id']}"] = {
            "set": p["set"], "source": p["source"], "lat": p["lat"], "lon": p["lon"],
            "answer": {f: a.get(f) for f in FIELDS + EXTRA}, "verdicts": verdicts,
            "expected": {**{f: p["truth"].get(f) for f in ("country_code", "state", "county", "city")},
                         "road": p["address"]["street"], "house_number": p["address"]["number"]},
        }
        for f, v in verdicts.items():
            summary[p["set"]][p["source"]][f"{f}:{v}"] += 1
        summary[p["set"]][p["source"]]["postcode:answered" if a.get("postcode") else "postcode:none"] += 1
    for c, a in zip(cases, answers[len(points):]):
        v = "error" if "_error" in a else score_case(c, a)
        results["cases"][c["id"]] = {**c, "answer": a.get(c["field"]), "verdict": v}

    print_summary(summary)
    if cases:
        print("\ncurated cases:")
        for cid, r in results["cases"].items():
            mark = "ok  " if r["verdict"] == "correct" else "FAIL"
            print(f"  {mark} {cid}: {r['field']} = {r['answer']!r}, expected {r['expected']!r}"
                  + (f"  ({r['note']})" if r.get("note") else ""))
    if errors:
        print(f"\nerrors: {dict(errors)}")
    if args.out:
        with open(args.out, "w") as fh:
            json.dump(results, fh, indent=1, ensure_ascii=False)
        print(f"\nwrote {args.out}")


def print_summary(summary):
    for set_name in sorted(summary):
        for source in sorted(summary[set_name]):
            c = summary[set_name][source]
            n = sum(v for k, v in c.items() if k.startswith("city:"))
            print(f"\n{set_name} / {source} ({n} points)")
            print(f"  {'':14}" + "".join(f"{v:>10}" for v in VERDICTS + ["error"]))
            for f in FIELDS:
                row = [c[f"{f}:{v}"] for v in VERDICTS + ["error"]]
                checked = sum(row[:6])
                pct = f"{100 * row[0] / checked:5.1f}% correct" if checked else ""
                print(f"  {f:14}" + "".join(f"{x:>10}" for x in row) + f"   {pct}")
            if c["postcode:answered"] or c["postcode:none"]:
                print(f"  {'postcode':14}{100 * c['postcode:answered'] / n:9.1f}% answered")


def cmd_compare(args):
    old = json.load(open(args.old))
    new = json.load(open(args.new))
    rank = {"correct": 0, "other": 1, "postal": 1, "disputed": 1, "no_truth": 2, "missing": 3, "wrong": 3,
            "error": 4}
    changes = defaultdict(lambda: defaultdict(list))  # field -> kind -> examples
    for pid, n in new["points"].items():
        o = old["points"].get(pid)
        if not o:
            continue
        for f in FIELDS:
            ov, nv = o["verdicts"][f], n["verdicts"][f]
            oa, na = o["answer"][f], n["answer"][f]
            if ov == nv and oa == na:
                continue
            if rank[nv] < rank[ov]:
                kind = "fixed"
            elif rank[nv] > rank[ov]:
                kind = "broken"
            else:
                kind = "changed"
            changes[f][kind].append((pid, oa, na, n["expected"].get(f)))
    print(f"{args.old} -> {args.new}")
    for f in FIELDS:
        if not changes[f]:
            continue
        print(f"\n{f}: " + ", ".join(f"{k} {len(v)}" for k, v in sorted(changes[f].items())))
        for kind in ("broken", "fixed", "changed"):
            for pid, oa, na, exp in changes[f][kind][: args.examples]:
                print(f"  {kind:7} {pid}: {oa!r} -> {na!r} (expected {exp!r})")
    for cid, n in new.get("cases", {}).items():
        o = old.get("cases", {}).get(cid)
        if o and o["verdict"] != n["verdict"]:
            print(f"\ncase {cid}: {o['verdict']} ({o['answer']!r}) -> {n['verdict']} ({n['answer']!r})")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init-key", help="write geocoder.json with a test API key")
    p.add_argument("data_dir")
    p.set_defaults(fn=cmd_init_key)
    p = sub.add_parser("run", help="score a server")
    p.add_argument("tests", nargs="+")
    p.add_argument("--server", required=True, help="e.g. http://localhost:3020")
    p.add_argument("--key", default=os.environ.get("GEOCODER_KEY"), help="API key (or GEOCODER_KEY)")
    p.add_argument("--cases", default=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                                   "tests", "cases.csv"))
    p.add_argument("--threads", type=int, default=8)
    p.add_argument("--out")
    p.set_defaults(fn=cmd_run)
    p = sub.add_parser("compare", help="compare two runs")
    p.add_argument("old")
    p.add_argument("new")
    p.add_argument("--examples", type=int, default=5)
    p.set_defaults(fn=cmd_compare)
    args = ap.parse_args()
    if args.cmd == "run" and not args.key:
        ap.error("--key or GEOCODER_KEY is required")
    args.fn(args)


if __name__ == "__main__":
    main()
