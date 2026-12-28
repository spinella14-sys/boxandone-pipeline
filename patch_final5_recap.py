"""Run once from ~/boxandone. Fuller Final 5 recaps.

- A winner who led all of clutch time says so, with the clutch score.
- An early go-ahead shot adds "and never trailed again".
- The top-scorer line needs 3 clutch points, not 4.

Safe to run twice.
"""
import os
import sys

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "build_final5.py")
s = open(PATH).read()
if "led all of clutch time" in s:
    print("  build_final5.py already has the fuller recaps — nothing to do")
    sys.exit(0)
A = '''        bits.append("%s's go-ahead %s with %s left%s." % (short_name(x["name"]), kind, x["clock"],
                                                       "" if x["p"] == r["periods"] else " in " + per_label(x["p"])))
    wside = r["winner"]'''
B = '''        early = x["p"] < r["periods"] or int(x["clock"].split(":")[0]) >= 1
        bits.append("%s's go-ahead %s with %s left%s%s." % (short_name(x["name"]), kind, x["clock"],
                                                         "" if x["p"] == r["periods"] else " in " + per_label(x["p"]),
                                                         ", and %s never trailed again" % W if early else ""))
    wside = r["winner"]
    wp_, lp_ = (r["c_home_pts"], r["c_away_pts"]) if wside == "home" else (r["c_away_pts"], r["c_home_pts"])
    if not ga:
        bits.append("%s led all of clutch time, outscoring %s %d-%d over it." % (W, Lz, wp_, lp_))'''
C = '''    if top and top[0]["pts"] >= 4:'''
D = '''    if top and top[0]["pts"] >= 3:'''
for a in (A, C):
    if s.count(a) != 1:
        sys.exit("  build_final5.py isn't the version I expect — nothing changed")
s = s.replace(A, B).replace(C, D)
compile(s, PATH, "exec")
open(PATH, "w").write(s)
print("  build_final5.py patched: fuller recaps")
