#!/usr/bin/env python3
"""patch_college_conferences3.py — run once: ESPN's conference entries don't use
"groupId". A conference is now any entry that holds teams (or sub-groups) and
isn't itself a team; its id comes from "groupId", else the "g:" part of its
uid, else "id". If nothing still comes back, the command prints the shape of
what ESPN sent, so the next fix is exact. Then run:
python3 ingest_college.py conferences"""
import os
import sys

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
PATH = os.path.join(HOME, "ingest_college.py")
src = open(PATH).read()
if "def conf_id(node)" in src:
    print("  ingest_college.py already patched")
    sys.exit()
EDITS = [
    ('''    def walk(node):
        if isinstance(node, dict):
            gid = node.get("groupId")          # conferences only; teams carry "id"
            name = node.get("name")''',
     '''    def conf_id(node):
        if "location" in node or not (node.get("teams") or node.get("children") or node.get("groups")):
            return None                        # a team, or a leaf that holds nothing
        if node.get("groupId"):
            return node["groupId"]
        uid = str(node.get("uid") or "")
        if "g:" in uid:
            return uid.split("g:")[-1].split("~")[0]
        return node.get("id")

    raw = get_json("%s/groups" % ESPN) or {}

    def walk(node):
        if isinstance(node, dict):
            gid = conf_id(node)
            name = node.get("name")'''),
    ('''    walk(get_json("%s/groups" % ESPN) or {})
    if not out:
        print("  no conference list came back — nothing written")
        return''',
     '''    walk(raw)
    if not out:
        def shape(n, depth=0):
            if depth > 4:
                return
            if isinstance(n, dict):
                print("  %s{%s}" % ("  " * depth, ", ".join("%s=%s" % (k, repr(v)[:40]) for k, v in n.items()
                                                       if not isinstance(v, (dict, list)))[:300]))
                for k, v in n.items():
                    if isinstance(v, (dict, list)):
                        print("  %s%s:" % ("  " * depth, k))
                        shape(v, depth + 1)
            elif isinstance(n, list) and n:
                print("  %s[%d items]" % ("  " * depth, len(n)))
                shape(n[0], depth + 1)
        print("  no conference list came back — nothing written. What ESPN sent:")
        shape(raw)
        return'''),
]
for old, new in EDITS:
    if src.count(old) != 1:
        sys.exit("  ingest_college.py not as expected near: %r" % old[:60])
    src = src.replace(old, new)
open(PATH, "w").write(src)
print("  ingest_college.py patched: conferences found by what they hold")
