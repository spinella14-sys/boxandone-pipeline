#!/usr/bin/env python3
"""patch_hourly_torvik.py — run once: this season's Barttorvik stats refresh once
a day from the Mac, inside the hourly's daily stats block (beside tracking and
play types). Barttorvik refuses GitHub, and the nightly now runs only there,
so without this this season's Barttorvik numbers stop moving. It writes only
to R2, so a failure costs nothing but that day's refresh."""
import os
import sys

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
PATH = os.path.join(HOME, "hourly.py")
src = open(PATH).read()
if "ingest_torvik.py" in src:
    print("  hourly.py already patched")
    sys.exit()
OLD = '''            good &= N.run(log, ["ingest_playtypes.py", "build", "--season", season])
'''
NEW = OLD + '''            # Barttorvik answers the Mac, not GitHub: this season's college stats, once a day
            if not N.run(log, ["ingest_torvik.py", "run"], timeout=600):
                log("Barttorvik refresh failed — the rest of the hour carries on")
'''
if src.count(OLD) != 1:
    sys.exit("  hourly.py not as expected — nothing written")
src = src.replace(OLD, NEW)
compile(src, PATH, "exec")
open(PATH, "w").write(src)
print("  hourly.py patched: Barttorvik once a day from the Mac")
