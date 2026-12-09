#!/usr/bin/env python3
"""patch_college_school.py — run once: the first college resolve linked nobody by
school. It read the registry's "school" column; the registry calls it
"college". So every college player who shares a name with someone on file
(mostly real matches: he later played in the G League or the NBA) went to the
Review tool — 1,273 of them.

Three changes to ingest_college.py:
  - schools are read from "college" (or "school", whichever the registry has)
  - a player still waiting in the Review tool is checked again on each resolve;
    if his school now settles it, he is linked and leaves the queue
  - the next nightly re-checks every season already resolved, once, and
    re-exports those seasons so the newly linked players' files carry their ids
"""
import os
import sys

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
PATH = os.path.join(HOME, "ingest_college.py")
src = open(PATH).read()
if "recheck_school" in src:
    print("  ingest_college.py already patched")
    sys.exit()

EDITS = [
    ('''            staged = {sid for (sid,) in con.execute(
                "SELECT source_id FROM staging_players WHERE source = 'espn'").fetchall()}''',
     '''            staged = {sid for (sid,) in con.execute(
                "SELECT source_id FROM staging_players WHERE source = 'espn'").fetchall()}
            pending = {sid for (sid,) in con.execute(
                "SELECT source_id FROM staging_players WHERE source = 'espn' AND match_status = 'pending'").fetchall()}'''),
    ('''            create, link, stage = [], [], []
            for eid, a in ath.items():
                if eid in espn or eid in staged:
                    continue
                cands = [p for p in by_name.get(norm(a["name"]), ()) if p not in has_espn]
                if not cands:
                    create.append(a)
                    continue
                school = [p for p in cands if school_match((reg.get(p) or {}).get("school"), a["team"])]
                if len(school) == 1:
                    link.append((a, school[0]))
                else:
                    stage.append((a, (school or cands)[0]))''',
     '''            create, link, stage, unstage = [], [], [], []
            for eid, a in ath.items():
                if eid in espn or (eid in staged and eid not in pending):
                    continue
                waiting = eid in pending          # in the Review tool: link if his school now settles it
                cands = [p for p in by_name.get(norm(a["name"]), ()) if p not in has_espn]
                if not cands:
                    if not waiting:
                        create.append(a)
                    continue
                school = [p for p in cands
                          if school_match((reg.get(p) or {}).get("college") or (reg.get(p) or {}).get("school"), a["team"])]
                if len(school) == 1:
                    link.append((a, school[0]))
                    if waiting:
                        unstage.append(eid)
                elif not waiting:
                    stage.append((a, (school or cands)[0]))'''),
    ('''            for a, pid in link:
                con.execute("INSERT INTO player_identifiers (player_id, source, source_id) VALUES (?, 'espn', ?) "
                            "ON CONFLICT DO NOTHING", [pid, a["espn_id"]])
                has_espn.add(pid)''',
     '''            for a, pid in link:
                con.execute("INSERT INTO player_identifiers (player_id, source, source_id) VALUES (?, 'espn', ?) "
                            "ON CONFLICT DO NOTHING", [pid, a["espn_id"]])
                has_espn.add(pid)
            for eid in unstage:
                con.execute("DELETE FROM staging_players WHERE source = 'espn' AND source_id = ? "
                            "AND match_status = 'pending'", [eid])
            if unstage:
                print("  %d players waiting in the Review tool linked by school and taken out of it" % len(unstage))'''),
    ('''        new = sorted(held - done - {cur})[:3]
        if new:
            print("  first time for %s (%d more to come)" % (", ".join(new), len(held - done - {cur}) - len(new)))
            cmd_resolve(new)
            cmd_export(new, merge=True)''',
     '''        new = sorted(held - done - {cur})[:3]
        # once: seasons resolved before schools were read correctly are checked again
        recheck = []
        try:
            s3.head_object(Bucket=bucket, Key="%s/recheck_school.done" % PREFIX)
        except Exception:
            recheck = sorted(done - {cur} - set(new))
        if new or recheck:
            if new:
                print("  first time for %s (%d more to come)" % (", ".join(new), len(held - done - {cur}) - len(new)))
            if recheck:
                print("  checking %s again, now with schools" % ", ".join(recheck))
            cmd_resolve(sorted(set(new) | set(recheck)))
            cmd_export(sorted(set(new) | set(recheck)), merge=True)
        s3.put_object(Bucket=bucket, Key="%s/recheck_school.done" % PREFIX, Body=b"1")'''),
]
for old, new in EDITS:
    if src.count(old) != 1:
        sys.exit("  ingest_college.py not as expected near: %r" % old[:70])
    src = src.replace(old, new)
open(PATH, "w").write(src)
print("  ingest_college.py patched: schools read from the registry's college column; waiting players re-checked")
