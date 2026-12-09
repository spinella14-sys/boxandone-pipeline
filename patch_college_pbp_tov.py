#!/usr/bin/env python3
"""patch_college_pbp_tov.py — run once: two fixes to college turnovers, from
the check.

  - A turnover is a play whose description says "turnover". Older feeds type
    personal fouls "Foul Turnover" ("Foul on Chris Johnson"), which the first
    version counted as turnovers — over 130,000 of them in 2008-09.
  - Older feeds mostly write just "X Turnover." with no kind. When most of a
    season's turnovers are like that, the kinds (live, dead-ball, offensive
    foul, violation, bad pass) are left empty for that season instead of
    implying every turnover was "other". The box score's turnover count is
    untouched either way.
"""
import os
import sys

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
PATH = os.path.join(HOME, "compute_college_pbp.py")
src = open(PATH).read()
if "generic share" in src:
    print("  compute_college_pbp.py already patched")
    sys.exit()
EDITS = [
    ('''WHERE (o.t LIKE '%turnover%' OR o.ty LIKE '%turnover%') AND o.p1 IS NOT NULL''',
     '''WHERE o.t LIKE '%turnover%' AND o.p1 IS NOT NULL'''),
    ('''                FROM p WHERE (t LIKE '%turnover%' OR ty LIKE '%turnover%') GROUP BY 1 ORDER BY 2 DESC LIMIT 15""").fetchall():''',
     '''                FROM p WHERE t LIKE '%turnover%' GROUP BY 1 ORDER BY 2 DESC LIMIT 15""").fetchall():'''),
    ('''            out = os.path.join(tmp, "pbp_player.parquet")
            con.execute("COPY (%s) TO '%s' (FORMAT PARQUET)" % (PLAYER, out), [season])''',
     '''            out = os.path.join(tmp, "pbp_player.parquet")
            # generic share: turnovers whose description names no kind
            generic = con.execute("SELECT AVG(CASE WHEN NOT (stolen OR pass OR lost OR ofoul OR viol) "
                                  "THEN 1.0 ELSE 0 END) FROM tov").fetchone()[0] or 0
            sel = PLAYER
            if generic > 0.5:
                sel = "SELECT * REPLACE (%s) FROM (%s)" % (", ".join(
                    "NULL::BIGINT AS %s" % k for k in ("to_live", "to_oob", "to_ofoul", "to_viol", "to_other", "to_pass")), PLAYER)
                print("      %.0f%% of turnovers name no kind — kinds left empty this season" % (100 * generic))
            con.execute("COPY (%s) TO '%s' (FORMAT PARQUET)" % (sel, out), [season])'''),
]
for old, new in EDITS:
    if src.count(old) != 1:
        sys.exit("  compute_college_pbp.py not as expected near: %r" % old[:60])
    src = src.replace(old, new)
open(PATH, "w").write(src)
print("  compute_college_pbp.py patched: turnovers by description; kinds only where the feed names them")
