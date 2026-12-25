"""Run once from ~/boxandone. The nightly stops linking college players by name.

Until now, ingest_college.py linked a college player to a player on file when
the names matched and the school loosely matched — the rule that tied Chris
Corchiani to his son and Michael Porter Jr. to a Missouri State namesake. From
here on, a college player whose name is shared with anyone on file always goes
to the Review tool; college_match_dryrun.py / college_match_apply.py decide on
evidence (birthdate, era, school, height). A player with no namesake on file is
still created as a college-only player, as before.

The apply tool checks for this patch and won't run without it.

Safe to run twice: a second run sees the marker and changes nothing.
"""
import os
import sys

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ingest_college.py")
MARK = "# STRICT: a shared name is never linked here"

OLD = '''                school = [p for p in cands
                          if school_match((reg.get(p) or {}).get("college") or (reg.get(p) or {}).get("school"), a["team"])]
                if len(school) == 1:
                    link.append((a, school[0]))
                    if waiting:
                        unstage.append(eid)
                elif not waiting:
                    stage.append((a, (school or cands)[0]))'''

NEW = '''                # STRICT: a shared name is never linked here; college_match_apply.py
                # decides on evidence (birthdate, era, school, height), not on a name
                if not waiting:
                    school = [p for p in cands
                              if school_match((reg.get(p) or {}).get("college") or (reg.get(p) or {}).get("school"), a["team"])]
                    stage.append((a, (school or cands)[0]))'''

src = open(PATH).read()
if MARK in src:
    print("  ingest_college.py already strict — nothing to do")
    sys.exit(0)
if src.count(OLD) != 1:
    sys.exit("  the name-and-school linking block isn't where expected in ingest_college.py — nothing changed.\n"
             "  Send me: grep -n \"school_match\" -B4 -A10 ingest_college.py")
src = src.replace(OLD, NEW)
compile(src, PATH, "exec")
open(PATH, "w").write(src)
print("  ingest_college.py patched: a shared name now always goes to the Review tool")
