"""Run once from ~/boxandone. A brief clutch stretch is described as brief.

When the winner led all of clutch time and it lasted under two minutes, the
recap says how briefly the loser got within five instead of quoting a
near-empty clutch score ("outscoring MIA 2-0").

Safe to run twice.
"""
import os
import sys

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "build_final5.py")
s = open(PATH).read()
if "got within five for only" in s:
    print("  build_final5.py already has this — nothing to do")
    sys.exit(0)
A = '''    if not ga:
        bits.append("%s led all of clutch time, outscoring %s %d-%d over it." % (W, Lz, wp_, lp_))'''
B = '''    if not ga and r["clutch_sec"] < 120:
        bits.append("%s got within five for only %s of the final five minutes." % (Lz, clock(r["clutch_sec"])))
    elif not ga:
        bits.append("%s led all of clutch time, outscoring %s %d-%d over it." % (W, Lz, wp_, lp_))'''
if s.count(A) != 1:
    sys.exit("  build_final5.py isn't the version I expect (run patch_final5_recap.py first) — nothing changed")
s = s.replace(A, B)
compile(s, PATH, "exec")
open(PATH, "w").write(s)
print("  build_final5.py patched: brief clutch stretches")
