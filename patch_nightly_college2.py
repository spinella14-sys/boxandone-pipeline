#!/usr/bin/env python3
"""patch_nightly_college2.py — run once: puts the college step (and Barttorvik
after it) into nightly2.py. patch_nightly_college.py looked for the G League
line written exactly one way; this finds it however it is written now, and
adds whichever of the two steps is missing. Prints the lines around the
result so you can see where they went."""
import os
import re
import sys

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
PATH = os.path.join(HOME, "nightly2.py")
src = open(PATH).read()
has_college, has_torvik = "ingest_college.py" in src, "ingest_torvik.py" in src
if has_college and has_torvik:
    print("  nightly2.py already has both steps")
    sys.exit()


def block(ind, college, torvik):
    out = ""
    if college:
        out += ('%s# men\'s Division I college basketball, from ESPN\n%slog("college")\n'
                '%sif not run(log, ["ingest_college.py", "nightly"], timeout=2400):\n'
                '%s    log("college step failed — the rest of the night carries on")\n') % (ind, ind, ind, ind)
    if torvik:
        out += ('%sif not run(log, ["ingest_torvik.py", "run"]):\n'
                '%s    log("Barttorvik step failed — the rest of the night carries on")\n') % (ind, ind)
    return out


lines = src.split("\n")
if has_college:
    # Barttorvik goes after the college step's failure line
    at = [i for i, l in enumerate(lines) if "college step failed" in l]
    if len(at) != 1:
        sys.exit("  found the college step but not its failure line — nothing written")
    i = at[0]
    ind = re.match(r"\s*", lines[i - 1]).group(0)
else:
    at = [i for i, l in enumerate(lines) if '"ingest_gleague.py", "run"' in l]
    if len(at) != 1:
        sys.exit("  can't find the G League step in nightly2.py — nothing written. Lines mentioning ingest_:\n"
                 + "\n".join("    %d: %s" % (n + 1, l) for n, l in enumerate(lines) if "ingest_" in l))
    i = at[0]
    ind = re.match(r"\s*", lines[i]).group(0)
new = block(ind, not has_college, not has_torvik).rstrip("\n").split("\n")
lines[i + 1:i + 1] = new
open(PATH, "w").write("\n".join(lines))
print("  nightly2.py patched: %s" % " and ".join(x for x, need in (("college", not has_college),
                                                                     ("Barttorvik", not has_torvik)) if need))
for n in range(max(0, i - 2), min(len(lines), i + len(new) + 3)):
    print("    %4d  %s" % (n + 1, lines[n]))
