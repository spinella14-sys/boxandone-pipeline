#!/usr/bin/env python3
"""patch_nightly_college_pbp.py — run once: after the college step, the nightly
also re-reads this season's college play-by-play into shot zones, assisted
makes and turnover kinds (compute_college_pbp.py build). A failure is logged
and the night carries on."""
import os
import re
import sys

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
PATH = os.path.join(HOME, "nightly2.py")
src = open(PATH).read()
if "compute_college_pbp.py" in src:
    print("  nightly2.py already patched")
    sys.exit()
lines = src.split("\n")
at = [i for i, l in enumerate(lines) if "college step failed" in l]
if len(at) != 1:
    sys.exit("  nightly2.py: can't find the college step — nothing written")
i = at[0]
ind = re.match(r"\s*", lines[i - 1]).group(0)
lines[i + 1:i + 1] = ['%sif not run(log, ["compute_college_pbp.py", "build"], timeout=1200):' % ind,
                      '%s    log("college play-by-play step failed — the rest of the night carries on")' % ind]
open(PATH, "w").write("\n".join(lines))
print("  nightly2.py patched: college play-by-play after the college step")
for n in range(max(0, i - 2), min(len(lines), i + 5)):
    print("    %4d  %s" % (n + 1, lines[n]))
