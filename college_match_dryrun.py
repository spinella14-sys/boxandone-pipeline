#!/usr/bin/env python3
"""
college_match_dryrun.py — read-only. Which college players are the same people
as players we already had (NBA, G League, everyone else on file), judged on
evidence rather than names, with every decision written out for review.

Nothing is changed: the database is a temporary read-only copy from R2, and the
output is a folder of CSVs and a summary on your Desktop.

The two sides
  player on file   players not created by the college ingest (7,356): NBA from
                   Basketball Reference, G League, enrichment
  college player   an ESPN athlete id: everyone the college ingest has seen,
                   including the ones it parked in the Review tool

The evidence, for each possible pairing
  birthdate  Barttorvik's (per ESPN id) against ours (players, then NBA.com's
             bio, then the registry). Equal is near-proof; different is a
             contradiction, except a swapped day/month or a one-year slip,
             which go to review
  era        his last college season must start before his first pro season
             (NBA, G League or NBA.com's from-year)
  draft      a draft year before his last college season ended is impossible
  height     Barttorvik's against ours: 5+ inches apart is a contradiction
  school     ESPN's teams against ours, compared on the school, so Kansas
             State is not Kansas
  name       exact; a variant (Jr./III, punctuation, Nic/Nicolas); same first
             initial and last name; last name only; or close spelling

Tiers
  AUTO-DOB     birthdates equal, names compatible, nothing contradicts. A
               looser name (initial, last name only, close spelling) also needs
               the era to fit and no doubts at all; twins (same birthdate and
               last name) need the first name to agree
  AUTO-SCHOOL  no birthdate to compare on one side; exact or variant name, same
               school, era fits, height fits — and the only such pairing for
               both players
  REVIEW       plausible, not proven
  CONTRADICTED a hard contradiction (for existing links: should be undone)

Output: ~/Desktop/college_match/
  summary.txt          the counts, and what each file holds
  existing_links.csv   the 1,470 links already made, each graded
  staged.csv           the players parked in the Review tool, each with a proposal
  duplicates.csv       college-only players who are really a player on file
  auto_sample.csv      60 random AUTO decisions, for you to spot-check by hand
  conflicts.csv        anything ambiguous: a player claimed twice, twins, two ESPN ids
  onfile_duplicates.csv  players on file entered twice (Basketball Reference and the
                       G League feed), which have to be merged before the college step

    python3 college_match_dryrun.py
"""
import csv
import difflib
import os
import random
import re
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import date

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
sys.path.insert(0, HOME)
import ingest_college as IC   # noqa: E402

OUT = os.environ.get("MATCH_OUT", os.path.expanduser("~/Desktop/college_match"))

# ---------------------------------------------------------------------------
# names
# ---------------------------------------------------------------------------

SUFFIX = {"jr", "sr", "ii", "iii", "iv", "v"}
NICK = {}
for group in ["nicholas nicolas nick nic nico", "michael mike mikey", "christopher chris", "matthew matt",
              "alexander alex", "anthony tony", "jonathan jon john johnny", "william will willie bill billy",
              "robert rob bob bobby robbie", "james jim jimmy jamie", "joseph joe joey", "daniel dan danny",
              "david dave", "thomas tom tommy", "edward ed eddie", "zachary zach zack zachery",
              "samuel sam sammy", "benjamin ben", "joshua josh", "nathan nate nathaniel", "andrew drew andy",
              "gregory greg", "jacob jake", "cameron cam", "kenneth ken kenny", "ronald ron ronnie",
              "donald don donnie", "timothy tim timmy", "patrick pat", "frederick fred freddie",
              "lawrence larry", "terrence terry terrance", "dominic dom", "maximilian max", "theodore teddy ted",
              "jeffrey jeff", "stephen steve steven", "phillip phil philip", "raymond ray", "charles charlie chuck",
              "douglas doug", "gerald jerry", "jerome rome", "isaiah zay", "trey tre", "deandre dre"]:
    names = group.split()
    for nm in names:
        NICK.setdefault(nm, names[0])


def norm(s):
    return IC.norm(s or "")


def parts(name):
    """(first, last, canonical key, initial key) after suffixes and punctuation are taken out."""
    n = re.sub(r"[.'`’\-]", " ", norm(name))
    n = re.sub(r"\b([a-z]) (?=[a-z]\b)", r"\1", n)          # "r j" -> "rj"
    toks = [t for t in n.split() if t]
    while len(toks) > 1 and toks[-1] in SUFFIX:
        toks.pop()
    if not toks:
        return "", "", "", ""
    first, last = toks[0], toks[-1]
    canon = NICK.get(first, first)
    return first, last, "%s %s" % (canon, " ".join(toks[1:])), "%s %s" % (first[:1], last)


def name_level(a, b):
    if norm(a) == norm(b):
        return "exact"
    fa, la, ka, ia = parts(a)
    fb, lb, kb, ib = parts(b)
    if ka and ka == kb:
        return "variant"
    if la and la == lb and (fa.startswith(fb) or fb.startswith(fa)):
        return "variant"
    if ia and ia == ib:
        return "initial"
    if la and la == lb:
        return "lastonly"
    if difflib.SequenceMatcher(None, norm(a), norm(b)).ratio() >= 0.85:
        return "fuzzy"
    return None


# ---------------------------------------------------------------------------
# schools
# ---------------------------------------------------------------------------

SCHOOL_ALIAS = {"unc": "north carolina", "uconn": "connecticut", "lsu": "louisiana state",
                "ucla": "california los angeles", "usc": "southern california", "unlv": "nevada las vegas",
                "vcu": "virginia commonwealth", "smu": "southern methodist", "tcu": "texas christian",
                "byu": "brigham young", "ucf": "central florida", "utep": "texas el paso", "uab": "alabama birmingham",
                "ole miss": "mississippi", "pitt": "pittsburgh", "umass": "massachusetts", "uic": "illinois chicago",
                "utsa": "texas san antonio", "fiu": "florida international", "fau": "florida atlantic",
                "siu": "southern illinois", "siue": "southern illinois edwardsville", "liu": "long island",
                "uncw": "north carolina wilmington", "unc wilmington": "north carolina wilmington",
                "unc greensboro": "north carolina greensboro", "unc asheville": "north carolina asheville",
                "uc irvine": "california irvine", "uc santa barbara": "california santa barbara",
                "uc davis": "california davis", "uc riverside": "california riverside", "uc san diego": "california san diego",
                "cal": "california", "miami fl": "miami", "miami florida": "miami", "miami oh": "miami ohio",
                "miami (oh)": "miami ohio", "texas a m": "texas am", "texas a&m": "texas am", "st marys": "saint marys",
                "nc state": "north carolina state", "etsu": "east tennessee state", "mtsu": "middle tennessee",
                "middle tennessee state": "middle tennessee", "app state": "appalachian state", "ul lafayette": "louisiana",
                "louisiana lafayette": "louisiana", "ut martin": "tennessee martin", "ut arlington": "texas arlington",
                "utrgv": "texas rio grande valley", "fgcu": "florida gulf coast", "csun": "cal state northridge",
                "long beach state": "cal state long beach", "penn": "pennsylvania", "iupui": "iu indianapolis"}
SCHOOL_DROP = {"university", "of", "the", "college", "at"}


def school_key(s):
    n = re.sub(r"[.'’()\-&]", " ", norm(s))
    n = re.sub(r"\s+", " ", n).strip()
    n = SCHOOL_ALIAS.get(n, n)
    toks = [t for t in n.split() if t not in SCHOOL_DROP]
    if toks and toks[0] == "st":
        toks[0] = "saint"
    if len(toks) > 1 and toks[-1] == "st":           # Barttorvik's "Florida St."
        toks[-1] = "state"
    k = " ".join(toks)
    return SCHOOL_ALIAS.get(k, k)


# Barttorvik birthdates that are stand-ins (a day it uses when the real one is
# unknown): found at load time as month-days far more common than chance
PLACEHOLDER_MD = set()


def tv_date(v):
    d = to_date(v)
    return None if d is None or d.strftime("%m-%d") in PLACEHOLDER_MD else d


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def to_date(v):
    if v is None or v == "":
        return None
    if isinstance(v, date):
        return v if v.year >= 1930 else None      # 1900-01-01 is a stand-in, not a birthday
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(v))
    if not m:
        from datetime import datetime
        for fmt in ("%b %d, %Y", "%B %d, %Y", "%m/%d/%Y"):           # NBA.com's "MAR 16, 1998"
            try:
                return datetime.strptime(str(v).strip().title(), fmt).date()
            except ValueError:
                pass
        return None
    try:
        d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        return d if d.year >= 1930 else None
    except ValueError:
        return None


def start_year(season):
    try:
        return int(str(season)[:4])
    except (TypeError, ValueError):
        return None


def dob_level(a, b):
    if not a or not b:
        return None
    if a == b:
        return "equal"
    if (a.year == b.year and a.month == b.day and a.day == b.month) or \
       (a.month == b.month and a.day == b.day and abs(a.year - b.year) == 1) or abs((a - b).days) <= 2:
        return "near"
    return "different"


# ---------------------------------------------------------------------------
# evidence for one pairing
# ---------------------------------------------------------------------------

def evaluate(r, c, twins=False):
    e = {"name": name_level(r["name"], c["name"]), "dob": dob_level(r["dob"], c["dob"])}
    hard, soft = [], []
    dob_conflict = e["dob"] == "different"
    if e["dob"] == "near":
        soft.append("birthdates nearly agree (%s vs %s)" % (r["dob"], c["dob"]))
    if e["dob"] is None and r.get("dob_approx") and c["dob"]:
        gap = abs((r["dob_approx"] - c["dob"]).days)
        if gap <= 10:
            e["dob"] = "approx"
        elif gap > 400:
            soft.append("age on the G League roster puts his birthday near %s, Barttorvik says %s" % (r["dob_approx"], c["dob"]))
    first = start_year(c["first_season"])
    if r["dob"] and first is not None:
        age = first - r["dob"].year
        if age < 15 or age > 32:
            hard.append("born %d, so %d in his first college season (%s)" % (r["dob"].year, age, c["first_season"]))
    last = start_year(c["last_season"])
    if r["pro_start"] is not None and last is not None:
        if last >= r["pro_start"]:
            hard.append("college season %s is not before his first pro season (%d)" % (c["last_season"], r["pro_start"]))
            e["era"] = "impossible"
        elif r["pro_start"] - last > 7:
            soft.append("%d-year gap between college and pro" % (r["pro_start"] - last - 1))
            e["era"] = "long gap"
        else:
            e["era"] = "fits"
    else:
        e["era"] = None
    draft_clash = bool(r["draft_year"] and last is not None and r["draft_year"] < last + 1)
    height_clash = False
    if r["height"] and c["height"]:
        d = abs(r["height"] - c["height"])
        e["height"] = d
        height_clash = d >= 5
        if 3 <= d < 5:
            soft.append("heights %d in apart" % d)
    else:
        e["height"] = None
    if r["schools"] and c["schools"]:
        e["school"] = "same" if r["schools"] & c["schools"] else "different"
        if e["school"] == "different":
            soft.append("school differs (%s vs %s)" % ("/".join(sorted(r["schools"])), "/".join(sorted(c["schools"]))))
    else:
        e["school"] = None
    if e["name"] is None:
        hard.append("names don't match")
    # Barttorvik attaches its rows to ESPN players by name, now and then to the wrong
    # one, and our own draft years carry the odd namesake's: a clash on one of these
    # with name, school and era all agreeing is a doubt, not a contradiction
    clashes = []
    if dob_conflict:
        clashes.append("birthdates differ (%s vs %s)" % (r["dob"], c["dob"]))
    if height_clash:
        clashes.append("heights %d in apart" % e["height"])
    if draft_clash:
        clashes.append("drafted %d, before his last college season ended" % r["draft_year"])
    if clashes:
        if not hard and e["name"] in ("exact", "variant") and e["school"] == "same" and e["era"] in ("fits", None):
            soft.append("; ".join(clashes) + " — all else agrees; one source may hold another player's data")
        else:
            hard.extend(clashes)

    if hard:
        tier = "CONTRADICTED"
    elif e["dob"] == "equal" and e["name"] in ("exact", "variant") \
            or e["dob"] == "equal" and e["name"] in ("initial", "lastonly", "fuzzy") and not twins and not soft \
            and e["era"] == "fits":
        # a looser name needs everything else clean: a stranger can share a surname and a birthday
        tier = "AUTO-DOB"
    elif e["dob"] == "approx" and e["name"] in ("exact", "variant") and e["era"] in ("fits", None) and not soft:
        tier = "AUTO-AGE"          # his age on a dated NBA.com roster lands within 10 days of Barttorvik's birthday
    elif e["dob"] is None and e["name"] in ("exact", "variant") and e["school"] == "same" \
            and e["era"] in ("fits", None) and not soft:
        tier = "AUTO-SCHOOL"       # uniqueness is checked by the caller
    else:
        tier = "REVIEW"
    e.update(tier=tier, hard="; ".join(hard), soft="; ".join(soft))
    return e


# ---------------------------------------------------------------------------
# loading
# ---------------------------------------------------------------------------

def load(tmp):
    import duckdb
    s3, bucket = IC.s3c()
    db = os.path.join(tmp, "db.duckdb")
    print("  copying the database from R2 (read-only)…")
    s3.download_file(bucket, "v2/db/boxandone.duckdb", db)
    con = duckdb.connect(db, read_only=True)

    mem = duckdb.connect()          # for Parquet files: the database copy is closed once read

    def fetch(sql, args=None, on=None):
        cur = (on or con).execute(sql, args or [])
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    def r2_parquet(key):
        p = os.path.join(tmp, key.replace("/", "_"))
        if not IC.r2_get(s3, bucket, key, p):
            return []
        return fetch("SELECT * FROM read_parquet(?)", [p], on=mem)

    def r2_many(prefix, suffix):
        paths = []
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
            for o in page.get("Contents", []):
                if o["Key"].endswith(suffix):
                    p = os.path.join(tmp, o["Key"].replace("/", "_"))
                    s3.download_file(bucket, o["Key"], p)
                    paths.append(p)
        return paths

    print("  reading players, identifiers, bios and the Review queue…")
    players = {p["player_id"]: p for p in fetch("SELECT * FROM players")}
    ids = fetch("SELECT source, source_id, player_id FROM player_identifiers")
    bio = defaultdict(dict)
    for b in fetch("SELECT * FROM player_bio"):
        bio[b["player_id"]][b["source"]] = b
    staged = fetch("SELECT * FROM staging_players WHERE source = 'espn' AND match_status = 'pending'")
    try:
        glr = fetch("SELECT r.*, i.player_id AS pid FROM gl_rosters r LEFT JOIN player_identifiers i "
                    "ON i.source = 'nba' AND i.source_id = CAST(r.person_id AS VARCHAR)")
    except Exception as e:
        print("  (G League rosters unreadable: %s)" % str(e).split("\n")[0])
        glr = []
    con.close()

    registry = {r["player_id"]: r for r in r2_parquet("v2/registry/players.parquet")}
    cplayers = r2_parquet("%s/players.parquet" % IC.PREFIX)
    loc = {}   # ESPN display name -> school (location)
    for t in r2_parquet("%s/teams.parquet" % IC.PREFIX):
        if t.get("display_name") and t.get("location"):
            loc[t["display_name"]] = t["location"]

    print("  reading Barttorvik (19 seasons) and G League seasons…")
    tv, tv_free = defaultdict(list), []
    paths = r2_many("%s/torvik/" % IC.PREFIX, ".parquet")
    if paths:
        c2 = duckdb.connect()
        rows = c2.execute("SELECT espn_id, player_id, season, team, dob, height_in, name, torvik_id "
                          "FROM read_parquet(%s, union_by_name=true)" % repr(paths)).fetchall()
        md = Counter(d.strftime("%m-%d") for d in (to_date(r[4]) for r in rows) if d)
        expect = sum(md.values()) / 366.0
        PLACEHOLDER_MD.update(k for k, v in md.items() if v > 5 * expect)
        print("  Barttorvik birthdates: %d; stand-in days ignored: %s" % (
            sum(md.values()), ", ".join("%s (%d rows, ~%d expected)" % (k, md[k], expect) for k in sorted(PLACEHOLDER_MD)) or "none"))
        for eid, pid, season, team, dob, h, name, tid in rows:
            rec = {"season": season, "team": team, "dob": tv_date(dob), "height": h, "name": name, "torvik_id": tid}
            if eid:
                tv[str(eid)].append(rec)
            else:
                tv_free.append(rec)
    gl_start = {}
    gpaths = r2_many("v2/gleague/seasons/", "/player_season.parquet")
    if gpaths:
        c3 = duckdb.connect()
        try:
            for pid, s in c3.execute("SELECT player_id, MIN(season) FROM read_parquet(%s, union_by_name=true) "
                                     "WHERE player_id IS NOT NULL GROUP BY 1" % repr(gpaths)).fetchall():
                gl_start[pid] = start_year(s)
        except Exception as e:
            print("  (G League seasons unreadable: %s)" % str(e).split("\n")[0])
    nbabio = {r["player_id"]: r for r in r2_parquet("v2/review/nba_bio.parquet")}
    print("  NBA.com bios fetched for players on file: %d" % len(nbabio))
    for pid, b in nbabio.items():
        bio[pid].setdefault("nba_fetch", b)
    return players, ids, bio, staged, registry, cplayers, loc, tv, gl_start, tv_free, glr


def mode(vals):
    vals = [v for v in vals if v is not None]
    return Counter(vals).most_common(1)[0][0] if vals else None


def build(players, ids, bio, staged, registry, cplayers, loc, tv, gl_start, tv_free=(), glr=()):
    gl = defaultdict(list)
    for g in glr:
        if g.get("pid"):
            gl[g["pid"]].append(g)
    espn_of = defaultdict(list)
    for i in ids:
        if i["source"] == "espn":
            espn_of[i["player_id"]].append(str(i["source_id"]))

    # players on file
    onfile = {}
    for pid, p in players.items():
        if (p.get("created_by") or "") == "ingest_college":
            continue
        reg = registry.get(pid, {})
        nb = bio[pid].get("nba", {})
        nf = bio[pid].get("nba_fetch", {})
        starts = [start_year(reg.get("first_season")), gl_start.get(pid)]
        try:
            starts.append(int(str(nb.get("from_year"))[:4]))
        except (TypeError, ValueError):
            pass
        schools = set()
        for s in (str(p.get("college") or reg.get("college") or nb.get("college") or "").split(",")
                  + [str(nf.get("school") or "")]):
            if s.strip() and s.strip().lower() not in ("none", "nan"):
                schools.add(school_key(s))
        # G League rosters (NBA.com): school, height, and a birthdate or an age on a dated roster
        gdob, gapprox, gheight = None, None, None
        for g in gl.get(pid, []):
            sch = g.get("school") or g.get("college")
            if sch and str(sch).strip().lower() not in ("none", "nan", ""):
                schools.add(school_key(sch))
            gheight = gheight or g.get("height_in")
            gdob = gdob or to_date(g.get("birthdate") or g.get("birth_date"))
            try:
                if not gapprox and g.get("age") is not None and g.get("as_of"):
                    a = float(g["age"])
                    if a != int(a):          # a whole number only says which birthday has passed
                        asof = to_date(g["as_of"])
                        gapprox = date.fromordinal(asof.toordinal() - int(round(a * 365.2425)))
            except (TypeError, ValueError):
                pass
        onfile[pid] = {
            "pid": pid, "name": p.get("full_name") or reg.get("full_name") or "",
            "dob": to_date(p.get("birthdate")) or to_date(nb.get("birthdate")) or to_date(reg.get("birthdate")) or gdob
                   or to_date(nf.get("birthdate")),
            "dob_approx": gapprox,
            "height": p.get("height_in") or reg.get("height_in") or nb.get("height_in") or gheight or nf.get("height_in"),
            "draft_year": p.get("draft_year") or reg.get("draft_year") or nb.get("draft_year") or nf.get("draft_year"),
            "pro_start": min([s for s in starts if s]) if any(starts) else None,
            "schools": schools, "college_raw": p.get("college") or reg.get("college") or "",
            "nba_id": reg.get("nba_id"), "bbref_id": reg.get("bbref_id"),
            "first_season": reg.get("first_season"), "espn": espn_of.get(pid, []),
            "created_by": p.get("created_by"),
        }

    # Barttorvik rows no ESPN id was attached to, by name: how a player parked in
    # the Review tool gets his birthdate and height
    free = defaultdict(list)
    for t in tv_free:
        free[norm(t.get("name"))].append(t)

    def free_rows(name, schools, first, last):
        lo, hi = start_year(first), start_year(last)
        rows = [t for t in free.get(norm(name), [])
                if lo is not None and hi is not None and lo <= (start_year(t["season"]) or 0) <= hi]
        if schools:
            rows = [t for t in rows if school_key(t.get("team")) in schools] or []
        return rows if len({t.get("torvik_id") or t.get("team") for t in rows}) == 1 else []

    # college players, by ESPN id
    college = {}

    def add(eid, name, pid, teams, first, last, status):
        rows = tv.get(eid, []) or free_rows(name, {school_key(loc.get(t, t)) for t in teams if t}, first, last)
        seasons = sorted({s for s in [first, last] + [r["season"] for r in rows] if s})
        team_names = [t for t in teams if t] + [r["team"] for r in rows if r.get("team")]
        college[eid] = {
            "espn_id": eid, "name": name, "pid": pid, "status": status,
            "dob": mode([r["dob"] for r in rows]), "height": mode([r["height"] for r in rows]),
            "first_season": seasons[0] if seasons else None, "last_season": seasons[-1] if seasons else None,
            "schools": {school_key(loc.get(t, t)) for t in team_names},
            "teams": " | ".join(dict.fromkeys(t for t in teams if t)),
        }
    for c in cplayers:
        p = players.get(c.get("player_id"), {})
        add(str(c["espn_id"]), c.get("name"), c.get("player_id"), (c.get("teams") or "").split("|"),
            c.get("first_season"), c.get("last_season"),
            "college-only" if p.get("created_by") == "ingest_college" else "linked")
    for s in staged:
        eid = str(s["source_id"])
        if eid in college:
            continue
        m = re.search(r";\s*(.*),\s*(\d{4}-\d{2})-(\d{2})\s*$", s.get("match_reasons") or "")
        teams, first, last = ([s.get("raw_team")], None, None)
        if m:
            teams = [t.strip() for t in m.group(1).split(",")] + [s.get("raw_team")]
            first = m.group(2)
            y = start_year(first) // 100 * 100 + int(m.group(3)) - 1
            last = "%d-%02d" % (y if y >= start_year(first) else y + 100, (y + 1) % 100)
        add(eid, s.get("raw_name"), None, teams, first, last, "staged")
        college[eid]["proposed"] = s.get("proposed_player_id")
    return onfile, college


# ---------------------------------------------------------------------------
# matching
# ---------------------------------------------------------------------------

def index(onfile):
    by = defaultdict(set)
    for pid, r in onfile.items():
        f, l, k, i = parts(r["name"])
        for key in (("k", k), ("i", i), ("l", l)):
            if key[1]:
                by[key].add(pid)
        if r["dob"]:
            by[("d", r["dob"])].add(pid)
    return by


def candidates(c, by):
    f, l, k, i = parts(c["name"])
    out = set(by.get(("k", k), ())) | set(by.get(("i", i), ()))
    if c["dob"]:
        out |= set(by.get(("d", c["dob"]), ()))
    return out


def run(onfile, college):
    by = index(onfile)
    twin_key = Counter((c["dob"], parts(c["name"])[1]) for c in college.values() if c["dob"])
    is_twin = lambda c: c["dob"] is not None and twin_key[(c["dob"], parts(c["name"])[1])] > 1

    existing, staged_rows, dup_rows, conflicts = [], [], [], []

    # 1. links already made
    for eid, c in college.items():
        if c["status"] != "linked":
            continue
        r = onfile.get(c["pid"])
        if not r:
            continue
        e = evaluate(r, c, is_twin(c))
        grade = ("CONFIRMED" if e["dob"] == "equal" and e["tier"] != "CONTRADICTED" else
                 "CONTRADICTED" if e["tier"] == "CONTRADICTED" else
                 "DOUBTFUL" if e["soft"] else "CONSISTENT")
        existing.append(row(r, c, e, grade, "keep" if grade in ("CONFIRMED", "CONSISTENT") else
                            "undo" if grade == "CONTRADICTED" else "review"))
    for pid, r in onfile.items():
        if len(r["espn"]) > 1:
            conflicts.append({"kind": "player on file holds %d ESPN ids" % len(r["espn"]), "player_id": pid,
                              "name": r["name"], "detail": ", ".join(r["espn"])})

    # 2 and 3. staged and college-only players: who on file, if anyone, are they?
    linked_pids = {c["pid"] for c in college.values() if c["status"] == "linked"}
    proposals = defaultdict(list)          # player on file -> [(college, evidence)]
    for eid, c in college.items():
        if c["status"] not in ("staged", "college-only"):
            continue
        best = []
        for pid in candidates(c, by):
            r = onfile[pid]
            if c["status"] == "college-only" and pid in linked_pids:
                continue                    # already has his college player
            e = evaluate(r, c, is_twin(c))
            if e["tier"] == "CONTRADICTED" and e["name"] not in ("exact", "variant"):
                continue                    # a stranger who happens to share a birthday or initial
            if e["tier"] == "REVIEW" and e["dob"] is None and e["name"] in ("initial", "lastonly", "fuzzy"):
                continue                    # too thin to put in front of anyone
            if e["tier"] == "REVIEW" and e["dob"] is None and e["school"] != "same" and e["era"] != "fits":
                continue
            best.append((r, e))
        if c["status"] == "staged":
            if not best:
                staged_rows.append(row(None, c, {"tier": "NEW", "name": None, "dob": None, "era": None,
                                                 "height": None, "school": None, "hard": "", "soft": ""},
                                       "NEW", "create a college-only player (no one on file fits)"))
                continue
        good = [(r, e) for r, e in best if e["tier"] != "CONTRADICTED"]
        if c["status"] == "staged" and not good:
            r, e = best[0]
            staged_rows.append(row(r, c, e, "NEW", "create a college-only player (the name match is contradicted)"))
            continue
        for r, e in good:
            proposals[r["pid"]].append((c, e))
        if len(good) > 1:
            conflicts.append({"kind": "college player fits %d players on file" % len(good), "player_id": "",
                              "name": c["name"], "detail": "ESPN %s: %s" % (eid, ", ".join(
                                  "%s %s (%s)" % (r["pid"], r["name"], e["tier"]) for r, e in good))})

    # a strong pairing (same birthdate, same name) beats weaker ones on either side:
    # twins, or a brother with the same initial, drop away from the one who is clearly him
    strong = lambda e: e["dob"] == "equal" and e["name"] in ("exact", "variant")
    strong_c = Counter(c["espn_id"] for lst in proposals.values() for c, e in lst if strong(e))
    for pid in list(proposals):
        lst = proposals[pid]
        if sum(strong(e) for c, e in lst) == 1:
            lst = [(c, e) for c, e in lst if strong(e)]
        lst = [(c, e) for c, e in lst if strong(e) or not strong_c[c["espn_id"]]]
        if lst:
            proposals[pid] = lst
        else:
            del proposals[pid]

    # decide: AUTO only when the pairing is unique in both directions
    claimed = Counter()
    for pid, lst in proposals.items():
        for c, e in lst:
            claimed[c["espn_id"]] += 1
    for pid, lst in proposals.items():
        r = onfile[pid]
        for c, e in lst:
            unique = len(lst) == 1 and claimed[c["espn_id"]] == 1
            tier = e["tier"]
            if tier.startswith("AUTO") and not unique:
                tier = "REVIEW"
                e = dict(e, soft=(e["soft"] + "; " if e["soft"] else "") + "not unique")
            e = dict(e, tier=tier)
            action = ("link" if c["status"] == "staged" else "merge college-only player into player on file") \
                if tier.startswith("AUTO") else "review"
            rec = row(r, c, e, tier, action)
            (staged_rows if c["status"] == "staged" else dup_rows).append(rec)
        if len(lst) > 1:
            conflicts.append({"kind": "player on file fits %d college players" % len(lst), "player_id": pid,
                              "name": r["name"], "detail": ", ".join("ESPN %s %s %s-%s" % (
                                  c["espn_id"], c["name"], c["first_season"], c["last_season"]) for c, e in lst)})
    staged_done = {x["espn_id"] for x in staged_rows}
    for eid, c in college.items():
        if c["status"] == "staged" and eid not in staged_done:
            staged_rows.append(row(None, c, {"tier": "NEW", "name": None, "dob": None, "era": None, "height": None,
                                             "school": None, "hard": "", "soft": ""}, "NEW",
                                   "create a college-only player (no one on file fits)"))
    return existing, staged_rows, dup_rows, conflicts


COLS = ["decision", "action", "player_id", "name_on_file", "college_on_file", "dob_on_file", "height_on_file",
        "pro_start", "draft_year", "nba_id", "espn_id", "college_player_id", "espn_name", "espn_teams",
        "college_seasons", "dob_torvik", "height_torvik", "name_match", "dob_match", "era", "height_diff",
        "school_match", "contradictions", "doubts"]


def row(r, c, e, decision, action):
    r = r or {}
    return {
        "decision": decision, "action": action, "player_id": r.get("pid", ""), "name_on_file": r.get("name", ""),
        "college_on_file": r.get("college_raw", ""), "dob_on_file": r.get("dob") or "",
        "height_on_file": r.get("height") or "", "pro_start": r.get("pro_start") or "",
        "draft_year": r.get("draft_year") or "", "nba_id": r.get("nba_id") or "",
        "espn_id": c["espn_id"], "college_player_id": c.get("pid") or "", "espn_name": c["name"],
        "espn_teams": c["teams"], "college_seasons": "%s to %s" % (c["first_season"], c["last_season"]),
        "dob_torvik": c["dob"] or "", "height_torvik": c["height"] or "", "name_match": e.get("name") or "",
        "dob_match": e.get("dob") or "", "era": e.get("era") or "", "height_diff": "" if e.get("height") is None else e["height"],
        "school_match": e.get("school") or "", "contradictions": e.get("hard", ""), "doubts": e.get("soft", ""),
    }


def onfile_duplicates(onfile):
    """Pairs of players on file who look like one person: same name (or variant),
    nothing contradicting, typically one from Basketball Reference and one from
    the G League feed."""
    by = defaultdict(list)
    for r in onfile.values():
        by[parts(r["name"])[2]].append(r)
    out = []
    for key, lst in by.items():
        if not key or len(lst) < 2:
            continue
        for i in range(len(lst)):
            for j in range(i + 1, len(lst)):
                a, b = lst[i], lst[j]
                if a["nba_id"] and b["nba_id"] and a["nba_id"] != b["nba_id"]:
                    continue                    # NBA.com says two people
                d = dob_level(a["dob"], b["dob"])
                if d == "different":
                    continue
                if a["schools"] and b["schools"] and not a["schools"] & b["schools"]:
                    continue
                if any(x["dob"] and y["pro_start"] and y["pro_start"] - x["dob"].year > 38 for x, y in ((a, b), (b, a))):
                    continue                    # a father and a son, or two eras
                ev = ("same NBA.com id" if a["nba_id"] and a["nba_id"] == b["nba_id"] else
                      "same birthdate" if d == "equal" else
                      "same school" if a["schools"] & b["schools"] else "same name only")
                out.append({"evidence": ev, **{"%s_%s" % (k, t): v for t, x in (("a", a), ("b", b)) for k, v in (
                    ("player", x["pid"]), ("name", x["name"]), ("created_by", x["created_by"]), ("nba_id", x["nba_id"] or ""),
                    ("dob", x["dob"] or ""), ("college", x["college_raw"]))}})
    rank = {"same NBA.com id": 0, "same birthdate": 1, "same school": 2, "same name only": 3}
    return sorted(out, key=lambda x: (rank[x["evidence"]], x["name_a"]))


REVIEW_FILE = "review.csv"
REVIEW_COLS = ["decision", "kind", "if_you_put_Y", "espn_name", "name_on_file"] + \
              [c for c in COLS if c not in ("decision", "action", "espn_name", "name_on_file")] + ["other_id"]
MEANS = {
    "waiting": "link this ESPN player to the player on file (N = he isn't; he becomes a college-only player)",
    "duplicate": "merge the college-only player into the player on file (N = two different people)",
    "doubtful link": "keep this link (N = undo it; the college career becomes its own player)",
    "contradicted link": "keep this link after all (blank or N = undo it, as proposed)",
    "entered twice": "the two players on file are one person: merge them (N = two people)",
}


def review_key(r):
    return "|".join([r.get("kind", ""), r.get("espn_id", ""), r.get("player_id", ""), r.get("other_id", "")])


def review_rows(existing, staged, dups, ofd):
    """Everything that needs a person, one row each, with a blank decision column."""
    out = []
    for kind, lst, pick in (("contradicted link", existing, "CONTRADICTED"), ("doubtful link", existing, "DOUBTFUL"),
                            ("waiting", staged, "REVIEW"), ("duplicate", dups, "REVIEW")):
        for r in lst:
            if r["decision"] == pick:
                out.append(dict(r, decision="", kind=kind, if_you_put_Y=MEANS[kind], other_id=""))
    for p in ofd:
        if p["evidence"] in ("same name only", "same school"):
            out.append({"decision": "", "kind": "entered twice", "if_you_put_Y": MEANS["entered twice"],
                        "player_id": p["player_a"], "name_on_file": "%s (%s)" % (p["name_a"], p["created_by_a"]),
                        "college_on_file": p["college_a"], "dob_on_file": p["dob_a"], "nba_id": p["nba_id_a"],
                        "other_id": p["player_b"], "espn_name": "%s (%s)" % (p["name_b"], p["created_by_b"]),
                        "espn_teams": p["college_b"], "dob_torvik": p["dob_b"], "college_player_id": p["nba_id_b"],
                        "doubts": "second record: %s, NBA.com id %s, born %s" % (p["player_b"], p["nba_id_b"] or "-", p["dob_b"] or "-")})
    return out


def write_review(rows):
    """review.csv, keeping any decisions already typed into an earlier copy."""
    path = os.path.join(OUT, REVIEW_FILE)
    kept, lost = {}, 0
    if os.path.exists(path):
        for r in csv.DictReader(open(path, encoding="utf-8-sig")):
            if (r.get("decision") or "").strip():
                kept[review_key(r)] = r["decision"].strip()
    for r in rows:
        r["decision"] = kept.pop(review_key(r), "")
    lost = len(kept)
    with open(path, "w", newline="", encoding="utf-8-sig") as f:   # the BOM keeps accents right in Excel
        w = csv.DictWriter(f, fieldnames=REVIEW_COLS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)
    return len(rows), sum(bool(r["decision"]) for r in rows), lost


def write(name, rows, cols=COLS):
    path = os.path.join(OUT, name)
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)


def main():
    os.makedirs(OUT, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        data = load(tmp)
    onfile, college = build(*data)
    print("  %d players on file, %d college players (%d linked, %d college-only, %d waiting in the Review tool)"
          % (len(onfile), len(college), sum(c["status"] == "linked" for c in college.values()),
             sum(c["status"] == "college-only" for c in college.values()),
             sum(c["status"] == "staged" for c in college.values())))
    existing, staged, dups, conflicts = run(onfile, college)

    order = {"CONTRADICTED": 0, "DOUBTFUL": 1, "REVIEW": 2, "AUTO-SCHOOL": 3, "AUTO-AGE": 4, "AUTO-DOB": 5, "NEW": 6,
             "CONSISTENT": 6, "CONFIRMED": 7}
    for lst in (existing, staged, dups):
        lst.sort(key=lambda x: (order.get(x["decision"], 9), x["name_on_file"] or x["espn_name"]))
    write("existing_links.csv", existing)
    write("staged.csv", staged)
    write("duplicates.csv", dups)
    write("conflicts.csv", conflicts, ["kind", "player_id", "name", "detail"])
    ofd = onfile_duplicates(onfile)
    write("onfile_duplicates.csv", ofd, ["evidence", "player_a", "name_a", "created_by_a", "nba_id_a", "dob_a",
                                         "college_a", "player_b", "name_b", "created_by_b", "nba_id_b", "dob_b", "college_b"])
    n_review, n_kept, n_lost = write_review(review_rows(existing, staged, dups, ofd))
    autos = [x for x in staged + dups if x["decision"].startswith("AUTO")]
    random.Random(17).shuffle(autos)
    write("auto_sample.csv", autos[:60])

    count = lambda lst: Counter(x["decision"] for x in lst)
    lines = ["COLLEGE MATCHING — DRY RUN (nothing changed)", "",
             "Players on file: %d.  College players: %d." % (len(onfile), len(college)), "",
             "1. Links already made (%d) — existing_links.csv" % len(existing)]
    for k in ("CONFIRMED", "CONSISTENT", "DOUBTFUL", "CONTRADICTED"):
        lines.append("   %-13s %5d" % (k, count(existing)[k]))
    lines += ["   CONFIRMED = birthdates agree. CONSISTENT = nothing to compare on birthdate, nothing contradicts.",
              "   DOUBTFUL = a soft doubt (school, height, near-birthdate). CONTRADICTED = proposed to undo.", "",
              "2. Waiting in the Review tool (%d) — staged.csv" % len(staged)]
    for k in ("AUTO-DOB", "AUTO-AGE", "AUTO-SCHOOL", "REVIEW", "NEW"):
        lines.append("   %-13s %5d" % (k, count(staged)[k]))
    lines += ["   AUTO = link to the player on file. NEW = no one on file is him: a college-only player.", "",
              "3. College-only players who are really a player on file — duplicates.csv"]
    for k in ("AUTO-DOB", "AUTO-AGE", "AUTO-SCHOOL", "REVIEW"):
        lines.append("   %-13s %5d" % (k, count(dups)[k]))
    lines += ["", "4. Players on file entered twice (before any college data) — onfile_duplicates.csv: %d pairs" % len(ofd),
              "   " + ", ".join("%s %d" % (k, v) for k, v in Counter(x["evidence"] for x in ofd).items()),
              "   These come first: until each pair is one player, a college player can't tell which to join.",
              "", "5. Conflicts — conflicts.csv: %d" % len(conflicts)]
    for k, v in Counter(c["kind"].split(" holds")[0].split(" fits")[0] + (" holds" if "holds" in c["kind"] else " fits")
                        for c in conflicts).items():
        lines.append("   %-36s %5d" % (k, v))
    if existing:
        both = [x for x in existing if x["dob_match"]]
        lines += ["", "Birthdate check on existing links where both sides have one: %d agree, %d nearly, %d differ (of %d)"
                  % (sum(x["dob_match"] == "equal" for x in both), sum(x["dob_match"] == "near" for x in both),
                     sum(x["dob_match"] == "different" for x in both), len(both)),
                  "(that agreement rate is how far Barttorvik's birthdates can be trusted)"]
    lines += ["", "review.csv: %d rows that need you (%d decisions carried over from your last copy%s)." % (
                  n_review, n_kept, "; %d earlier decisions no longer match a row" % n_lost if n_lost else ""),
              "Put Y or N in the decision column; the if_you_put_Y column says what Y does. Blank = leave it for now.",
              "", "auto_sample.csv: 60 random AUTO decisions. Check them against Basketball Reference or",
              "ESPN; if all 60 are right, the AUTO error rate is very likely under 5%.", "",
              "Read-only: nothing was written to the database or R2."]
    open(os.path.join(OUT, "summary.txt"), "w").write("\n".join(lines) + "\n")
    print("\n".join(lines))
    print("\n  files in %s" % OUT)


if __name__ == "__main__":
    main()
