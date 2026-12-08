#!/usr/bin/env python3
"""patch_college_conferences5.py — run once: naming a conference by where its
teams play today mislabels every conference that lost members to realignment
(the Pac-12's id came out "Big Ten", Conference USA's "American"). ESPN's
conference ids are fixed, so the 33 we see are written down here by id; only
an id not on this list falls back to the member-team vote. Then run:
python3 ingest_college.py conferences"""
import os
import sys

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
PATH = os.path.join(HOME, "ingest_college.py")
src = open(PATH).read()
if "KNOWN_CONF" in src:
    print("  ingest_college.py already patched")
    sys.exit()
OLD = '''        out = []
        for cid, v in votes.items():
            name = max(v, key=v.get)
            out.append({"conference_id": cid, "name": name,
                        "short_name": SHORT.get(name) or name.replace(" Conference", "").replace(" League", "")})'''
NEW = '''        out = []
        for cid in sorted(set(votes) | set(KNOWN_CONF)):
            if cid in KNOWN_CONF:
                name, short = KNOWN_CONF[cid]
            else:
                v = votes[cid]
                name = max(v, key=v.get)
                short = SHORT.get(name) or name.replace(" Conference", "").replace(" League", "")
            out.append({"conference_id": cid, "name": name, "short_name": short})'''
TABLE = '''# ESPN's conference ids are fixed; a conference keeps its id through realignment
KNOWN_CONF = {
    "1": ("America East Conference", "America East"), "2": ("Atlantic Coast Conference", "ACC"),
    "3": ("Atlantic 10 Conference", "A-10"), "4": ("Big East Conference", "Big East"),
    "5": ("Big Sky Conference", "Big Sky"), "6": ("Big South Conference", "Big South"),
    "7": ("Big Ten Conference", "Big Ten"), "8": ("Big 12 Conference", "Big 12"),
    "9": ("Big West Conference", "Big West"), "10": ("Coastal Athletic Association", "CAA"),
    "11": ("Conference USA", "C-USA"), "12": ("Ivy League", "Ivy"),
    "13": ("Metro Atlantic Athletic Conference", "MAAC"), "14": ("Mid-American Conference", "MAC"),
    "16": ("Mid-Eastern Athletic Conference", "MEAC"), "18": ("Missouri Valley Conference", "MVC"),
    "19": ("Northeast Conference", "NEC"), "20": ("Ohio Valley Conference", "OVC"),
    "21": ("Pac-12 Conference", "Pac-12"), "22": ("Patriot League", "Patriot"),
    "23": ("Southeastern Conference", "SEC"), "24": ("Southern Conference", "SoCon"),
    "25": ("Southland Conference", "Southland"), "26": ("Southwestern Athletic Conference", "SWAC"),
    "27": ("Sun Belt Conference", "Sun Belt"), "29": ("West Coast Conference", "WCC"),
    "30": ("Western Athletic Conference", "WAC"), "43": ("Great West Conference", "Great West"),
    "44": ("Mountain West Conference", "Mountain West"), "45": ("Horizon League", "Horizon"),
    "46": ("ASUN Conference", "ASUN"), "49": ("Summit League", "Summit"),
    "62": ("American Athletic Conference", "American"),
}


def cmd_conferences():'''
if src.count(OLD) != 1 or src.count("\ndef cmd_conferences():") != 1:
    sys.exit("  ingest_college.py not as expected — run patch_college_conferences4.py first")
src = src.replace(OLD, NEW).replace("\ndef cmd_conferences():", "\n" + TABLE, 1)
open(PATH, "w").write(src)
print("  ingest_college.py patched: conferences by ESPN's fixed ids")
