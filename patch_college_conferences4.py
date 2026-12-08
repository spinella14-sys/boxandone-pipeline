#!/usr/bin/env python3
"""patch_college_conferences4.py — run once: ESPN's conference list has names but
no ids — each conference just lists its teams. Our team rows carry the
conference id, so the two meet through the teams: a conference's id is the
one its member teams carry in our season files. Conferences that no longer
exist (the old Pac-12, the Great West) aren't on ESPN's list and keep their
number. Replaces the conferences command. Then run:
python3 ingest_college.py conferences"""
import os
import sys

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
PATH = os.path.join(HOME, "ingest_college.py")
src = open(PATH).read()
if "conferences by membership" in src:
    print("  ingest_college.py already patched")
    sys.exit()
start = src.find("def cmd_conferences():")
end = src.find("# ---------------------------------------------------------------------------\n\ndef cmd_sample")
if start < 0 or end < start:
    sys.exit("  ingest_college.py not as expected — run patch_college_conferences.py first")

NEW = '''SHORT = {"Atlantic Coast Conference": "ACC", "Southeastern Conference": "SEC", "Big Ten Conference": "Big Ten",
         "Big 12 Conference": "Big 12", "Big East Conference": "Big East", "Atlantic 10 Conference": "A-10",
         "West Coast Conference": "WCC", "Mountain West Conference": "Mountain West",
         "American Athletic Conference": "American", "Missouri Valley Conference": "MVC",
         "Mid-American Conference": "MAC", "Southwestern Athletic Conference": "SWAC",
         "Mid-Eastern Athletic Conference": "MEAC", "Coastal Athletic Association": "CAA",
         "Colonial Athletic Association": "CAA", "Conference USA": "C-USA", "Western Athletic Conference": "WAC",
         "Northeast Conference": "NEC", "Ohio Valley Conference": "OVC", "Metro Atlantic Athletic Conference": "MAAC",
         "ASUN Conference": "ASUN", "Atlantic Sun Conference": "ASUN", "Pac-12 Conference": "Pac-12",
         "Big West Conference": "Big West", "Big Sky Conference": "Big Sky", "Big South Conference": "Big South",
         "Horizon League": "Horizon", "Ivy League": "Ivy", "Patriot League": "Patriot", "Southern Conference": "SoCon",
         "Southland Conference": "Southland", "Summit League": "Summit", "Sun Belt Conference": "Sun Belt",
         "America East Conference": "America East"}


def cmd_conferences():
    """Every Division I conference's name, by the id its teams carry (conferences by membership)."""
    s3, bucket = s3c()
    raw = get_json("%s/groups" % ESPN) or {}
    member = {}                                   # ESPN team id -> conference name

    def walk(node):
        if isinstance(node, dict):
            if isinstance(node.get("teams"), list) and node.get("name"):
                for t in node["teams"]:
                    if isinstance(t, dict) and t.get("id"):
                        member[str(t["id"])] = node["name"]
            for k, v in node.items():
                if k != "teams":
                    walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(raw)
    if not member:
        print("  ESPN's conference list held no teams — nothing written")
        return
    votes = {}
    with tempfile.TemporaryDirectory() as tmp:
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="%s/seasons/" % PREFIX):
            for o in page.get("Contents", []):
                if not o["Key"].endswith("/teams.parquet"):
                    continue
                for t in r2_rows(s3, bucket, o["Key"], tmp):
                    name = member.get(str(t.get("team_id")))
                    if name and t.get("conference_id") not in (None, ""):
                        v = votes.setdefault(str(t["conference_id"]), {})
                        v[name] = v.get(name, 0) + 1
        out = []
        for cid, v in votes.items():
            name = max(v, key=v.get)
            out.append({"conference_id": cid, "name": name,
                        "short_name": SHORT.get(name) or name.replace(" Conference", "").replace(" League", "")})
        r2_put_rows(s3, bucket, "%s/conferences.parquet" % PREFIX, out,
                    [("conference_id", "VARCHAR"), ("name", "VARCHAR"), ("short_name", "VARCHAR")], tmp)
    print("  %d teams in %d conferences on ESPN's list; %d conference ids named:"
          % (len(member), len(set(member.values())), len(out)))
    print("    " + ", ".join("%s %s" % (r["conference_id"], r["short_name"])
                             for r in sorted(out, key=lambda r: int(r["conference_id"]) if r["conference_id"].isdigit() else 0)))


'''
src = src[:start] + NEW + src[end:]
open(PATH, "w").write(src)
print("  ingest_college.py patched: conferences named through their teams")
