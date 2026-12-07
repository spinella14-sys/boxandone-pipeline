#!/usr/bin/env python3
"""patch_nightly_college.py — run once: the nightly also brings in the last four
days of Division I games, resolves any new players, and refreshes the college
files (ingest_college.py nightly), right after the G League. A failure there
is logged but doesn't fail the night."""
import os
import sys

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
PATH = os.path.join(HOME, "nightly2.py")
src = open(PATH).read()
if "ingest_college.py" in src:
    print("  nightly2.py already patched")
    sys.exit()
OLD = '''        ok &= run(log, ["ingest_gleague.py", "run", "--season", season])
'''
NEW = OLD + '''        # men's Division I college basketball, from ESPN
        log("college")
        if not run(log, ["ingest_college.py", "nightly"]):
            log("college step failed — the rest of the night carries on")
'''
if src.count(OLD) != 1:
    sys.exit("  nightly2.py not as expected — nothing written")
open(PATH, "w").write(src.replace(OLD, NEW))
print("  nightly2.py patched: college games nightly, after the G League")
