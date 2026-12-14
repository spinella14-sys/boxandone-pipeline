#!/usr/bin/env python3
"""patch_nightly_college_once.py — run once: the college steps (ESPN games,
play-by-play, Barttorvik, its bio) run once per six hours, however many times
the nightly fires.

The nightly fires four or five times a night (the Mac, GitHub's schedule and
its backups). Every run redid the college steps in full — 10 to 25 minutes
each — which is why nights take 15-40 minutes per run, and why GitHub's free
2,000 minutes a month are at risk. The NBA steps already skip when there's
nothing new; now the college block does too: a run within six hours of the
last good college run logs "already done" and moves on. A run after late
West Coast games (the 4-5 AM one) still picks them up.

The block is marked done only when all of its steps succeed, so a failed
college night is retried by the next run.
"""
import os
import re
import sys

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
PATH = os.path.join(HOME, "nightly2.py")
src = open(PATH).read()
if "_college_due" in src:
    print("  nightly2.py already patched")
    sys.exit()

HELPERS = '''

# ---- the college block runs once per six hours (patch_nightly_college_once.py)
_COLLEGE_MARK = "v2/college/last_nightly.txt"


def _college_due(log):
    import time as _t
    try:
        env = load_env()
        last = float(s3c(env).get_object(Bucket=env["R2_BUCKET_NAME"], Key=_COLLEGE_MARK)["Body"].read().decode())
    except Exception:
        return True
    hours = (_t.time() - last) / 3600
    if hours < 6:
        log("college: done %.1f hours ago — skipped this run" % hours)
        return False
    return True


def _college_done():
    import time as _t
    try:
        env = load_env()
        s3c(env).put_object(Bucket=env["R2_BUCKET_NAME"], Key=_COLLEGE_MARK, Body=str(_t.time()).encode())
    except Exception:
        pass
'''

lines = src.split("\n")
start = [i for i, l in enumerate(lines) if l.strip() == 'log("college")']
end = [i for i, l in enumerate(lines) if "Barttorvik bio step failed" in l]
if len(start) != 1 or len(end) != 1 or end[0] < start[0]:
    sys.exit("  nightly2.py: can't find the college block (log(\"college\") ... Barttorvik bio) — nothing written")
s, e = start[0], end[0]
if lines[s - 1].strip().startswith("#"):
    s -= 1                                              # keep the comment inside the block
ind = re.match(r"\s*", lines[s]).group(0)
block = lines[s:e + 1]
fail_lines = [b for b in block if b.strip().startswith("if not run(")]
# each step's failure flips college_ok; the block is marked done only if none failed
new = [ind + "if _college_due(log):", ind + "    college_ok = True"]
for b in block:
    if b.strip().startswith("log(") and "failed" in b:
        new.append("    " + b)
        new.append("    " + re.match(r"\s*", b).group(0) + "college_ok = False")
    else:
        new.append("    " + b)
new += [ind + "    if college_ok:", ind + "        _college_done()"]
lines[s:e + 1] = new
src = "\n".join(lines)

# helpers after the imports: before the first top-level def
m = re.search(r"\ndef ", src)
if not m:
    sys.exit("  nightly2.py: no top-level def found — nothing written")
src = src[:m.start()] + HELPERS + src[m.start():]
compile(src, PATH, "exec")
open(PATH, "w").write(src)
print("  nightly2.py patched: the college block runs once per six hours (%d steps inside)" % len(fail_lines))
for n, l in enumerate(src.split("\n")):
    if "if _college_due(log):" in l:
        for k in range(n, n + len(new) + 1):
            print("    %s" % src.split("\n")[k])
        break
