#!/usr/bin/env python3
"""patch_nightly_torvik.py — run once: after the college step, the nightly also
refreshes this season's Barttorvik stats (ingest_torvik.py run). On the Mac it
fetches; on GitHub, which Barttorvik refuses, it just re-matches what's held.
A failure is logged and the night carries on."""
import os
import sys

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
PATH = os.path.join(HOME, "nightly2.py")
src = open(PATH).read()
if "ingest_torvik.py" in src:
    print("  nightly2.py already patched")
    sys.exit()
OLD = '''            log("college step failed — the rest of the night carries on")
'''
NEW = OLD + '''        if not run(log, ["ingest_torvik.py", "run"]):
            log("Barttorvik step failed — the rest of the night carries on")
'''
if src.count(OLD) != 1:
    sys.exit("  nightly2.py not as expected — run patch_nightly_college.py first")
open(PATH, "w").write(src.replace(OLD, NEW))
print("  nightly2.py patched: Barttorvik after the college step")
