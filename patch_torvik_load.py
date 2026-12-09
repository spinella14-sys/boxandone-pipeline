#!/usr/bin/env python3
"""patch_torvik_load.py — run once: ingest_torvik.py learns to load season files
saved from a browser. Barttorvik's bot check blocks scripts from past seasons,
so they come in once, by hand:

    python3 ingest_torvik.py load --dir ~/Downloads/torvik

Every file in the folder is read; the season comes from the rows themselves
(Barttorvik's year column), so file names don't matter. A file that isn't a
Barttorvik player CSV is skipped and named. Each season is matched to our
players and written to v2/college/torvik/{season}.parquet like a fetched one.
"""
import os
import sys

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
PATH = os.path.join(HOME, "ingest_torvik.py")
src = open(PATH).read()
if "def cmd_load" in src:
    print("  ingest_torvik.py already patched")
    sys.exit()

FUNC = '''def cmd_load(folder):
    """Season CSVs saved from a browser: the season is read from the rows, not the name."""
    folder = os.path.expanduser(folder)
    if not os.path.isdir(folder):
        sys.exit("  no folder %s" % folder)
    by_season = {}
    for name in sorted(os.listdir(folder)):
        path = os.path.join(folder, name)
        if not os.path.isfile(path) or name.startswith("."):
            continue
        try:
            text = open(path, encoding="utf-8", errors="replace").read()
        except Exception as e:
            print("  %s: unreadable (%s) — skipped" % (name, e))
            continue
        if "<html" in text[:500].lower():
            print("  %s: a web page, not the CSV (the bot check?) — skipped" % name)
            continue
        raw = [r for r in csv.reader(io.StringIO(text)) if len(r) >= len(NAMED)]
        years = {C.num(r[31]) for r in raw if C.num(r[31])}
        if len(years) != 1:
            print("  %s: not one Barttorvik season (%s) — skipped" % (name, sorted(years)[:4] or "no rows"))
            continue
        y = int(years.pop())
        season = C.season_label(y - 1)
        if season in by_season:
            print("  %s: %s again — the later file wins" % (name, season))
        by_season[season] = raw
        print("  %s: %s, %d players" % (name, season, len(raw)))
    if not by_season:
        sys.exit("  nothing to load")
    s3, bucket = C.s3c()
    with tempfile.TemporaryDirectory() as tmp:
        for season in sorted(by_season):
            rows = to_rows(by_season[season], season)
            n = match(rows, season, s3, bucket, tmp)
            C.r2_put_rows(s3, bucket, "%s/torvik/%s.parquet" % (C.PREFIX, season), rows, COLS, tmp)
            print("  %s: %d players stored, %d matched to ours%s" % (season, len(rows), n,
                  "" if n else " (matches once the college nightly reaches this season)"))


def main():'''

EDITS = [
    ("def main():", FUNC),
    ('''    ap.add_argument("cmd", choices=["run", "columns"])''',
     '''    ap.add_argument("cmd", choices=["run", "columns", "load"])
    ap.add_argument("--dir", default="~/Downloads/torvik")'''),
    ('''    if a.cmd == "columns":''', '''    if a.cmd == "load":
        return cmd_load(a.dir)
    if a.cmd == "columns":'''),
]
for old, new in EDITS:
    if src.count(old) != 1:
        sys.exit("  ingest_torvik.py not as expected near: %r" % old[:60])
    src = src.replace(old, new)

# the nightly (no seasons given) also re-matches past seasons held with few matches,
# so browser-loaded seasons link up as the college nightly resolves them
OLD_MAIN = """    cmd_run(C.seasons_from(a.seasons or a.season or C.current_season()))"""
NEW_MAIN = """    if a.seasons or a.season:
        return cmd_run(C.seasons_from(a.seasons or a.season))
    cmd_run([C.current_season()])
    cmd_rematch()"""
REMATCH = '''def cmd_rematch():
    """Past seasons held with under 80% matched: match again (cheap — no fetching)."""
    s3, bucket = C.s3c()
    keys = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="%s/torvik/" % C.PREFIX):
        keys += [o["Key"] for o in page.get("Contents", []) if o["Key"].endswith(".parquet")]
    cur = C.current_season()
    with tempfile.TemporaryDirectory() as tmp:
        for key in sorted(keys):
            season = key.rsplit("/", 1)[-1][:-8]
            if season == cur:
                continue
            rows = C.r2_rows(s3, bucket, key, tmp)
            if not rows or sum(1 for r in rows if r.get("player_id")) >= 0.8 * len(rows):
                continue
            before = sum(1 for r in rows if r.get("player_id"))
            n = match(rows, season, s3, bucket, tmp)
            if n > before:
                C.r2_put_rows(s3, bucket, key, rows, COLS, tmp)
                print("  %s: %d matched to ours (was %d)" % (season, n, before))


def cmd_load(folder):'''
for old, new in ((OLD_MAIN, NEW_MAIN), ("def cmd_load(folder):", REMATCH)):
    if src.count(old) != 1:
        sys.exit("  ingest_torvik.py not as expected near: %r" % old[:60])
    src = src.replace(old, new)
open(PATH, "w").write(src)
print("  ingest_torvik.py patched: load --dir <folder>")
