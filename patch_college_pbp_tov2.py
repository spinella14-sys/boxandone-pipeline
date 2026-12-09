#!/usr/bin/env python3
"""patch_college_pbp_tov2.py — run once: turnover kinds by what each season's
feed actually records. The build showed three eras:

  2008-09 to 2018-19   mostly "X Turnover.", few steals logged at the same
                       moment (9-26% "stolen") — no kinds at all
  2019-20 to 2024-25   steals logged reliably (44-60%) but no bad passes or
                       violations named — the live share only; everything
                       not stolen is "other"
  2025-26 on           bad passes and violations named — every kind

Rule: bad passes named on 5%+ of turnovers -> every kind; otherwise steals on
40%+ -> live and other only; otherwise none. Then rebuild every season:
    python3 compute_college_pbp.py build --seasons 2008-09:2026-27
"""
import os
import sys

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
PATH = os.path.join(HOME, "compute_college_pbp.py")
src = open(PATH).read()
if "kinds by era" in src:
    print("  compute_college_pbp.py already patched")
    sys.exit()
OLD = '''            # generic share: turnovers whose description names no kind
            generic = con.execute("SELECT AVG(CASE WHEN NOT (stolen OR pass OR lost OR ofoul OR viol) "
                                  "THEN 1.0 ELSE 0 END) FROM tov").fetchone()[0] or 0
            sel = PLAYER
            if generic > 0.5:
                sel = "SELECT * REPLACE (%s) FROM (%s)" % (", ".join(
                    "NULL::BIGINT AS %s" % k for k in ("to_live", "to_oob", "to_ofoul", "to_viol", "to_other", "to_pass")), PLAYER)
                print("      %.0f%% of turnovers name no kind — kinds left empty this season" % (100 * generic))'''
NEW = '''            # turnover kinds by era: only what this season's feed records
            stolen, passes = con.execute("SELECT AVG(stolen::INT), AVG(pass::INT) FROM tov").fetchone()
            stolen, passes = stolen or 0, passes or 0
            sel = PLAYER
            if passes < 0.05:
                drop = ["to_oob", "to_ofoul", "to_viol", "to_pass"]
                keep = ""
                if stolen >= 0.4:
                    # live, and everything else as other
                    keep = ", to_other + COALESCE(to_oob, 0) + COALESCE(to_ofoul, 0) + COALESCE(to_viol, 0) AS to_other"
                    print("      kinds not named: live (stolen) and other only")
                else:
                    drop += ["to_live", "to_other"]
                    print("      kinds not named and steals too sparse (%.0f%%) — kinds left empty" % (100 * stolen))
                sel = "SELECT * REPLACE (%s%s) FROM (%s)" % (
                    ", ".join("NULL::BIGINT AS %s" % k for k in drop), keep, PLAYER)'''
if src.count(OLD) != 1:
    sys.exit("  compute_college_pbp.py not as expected — run patch_college_pbp_tov.py first")
open(PATH, "w").write(src.replace(OLD, NEW))
print("  compute_college_pbp.py patched: turnover kinds by era")
