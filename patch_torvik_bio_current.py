#!/usr/bin/env python3
"""patch_torvik_bio_current.py — run once: the nightly's Barttorvik bio step
reads only this season's file (about 10 seconds) instead of all nineteen
(about 95). Past seasons never change and are already in player_bio; to redo
them all, run it by hand with --all:

    python3 ingest_torvik.py bio --all
"""
import os
import sys

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
PATH = os.path.join(HOME, "ingest_torvik.py")
src = open(PATH).read()
if "def cmd_bio(every=False)" in src:
    print("  ingest_torvik.py already patched")
    sys.exit()
EDITS = [
    ("def cmd_bio():", "def cmd_bio(every=False):"),
    ('''        keys += [o["Key"] for o in page.get("Contents", []) if o["Key"].endswith(".parquet")]
    latest, dobs = {}, {}''',
     '''        keys += [o["Key"] for o in page.get("Contents", []) if o["Key"].endswith(".parquet")]
    if not every:
        keys = [k for k in keys if k.endswith("/%s.parquet" % C.current_season())]
    latest, dobs = {}, {}'''),
    ('''        return cmd_bio()''', '''        return cmd_bio(a.all)'''),
    ('''    ap.add_argument("--dir", default="~/Downloads/torvik")''',
     '''    ap.add_argument("--dir", default="~/Downloads/torvik")
    ap.add_argument("--all", action="store_true", help="bio: every season, not just this one")'''),
]
for old, new in EDITS:
    if src.count(old) != 1:
        sys.exit("  ingest_torvik.py not as expected near: %r — nothing written" % old[:60])
    src = src.replace(old, new)
compile(src, PATH, "exec")
open(PATH, "w").write(src)
print("  ingest_torvik.py patched: bio reads this season only (--all for every season)")
