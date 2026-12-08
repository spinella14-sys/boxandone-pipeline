#!/usr/bin/env python3
"""patch_college_conferences2.py — run once: the conference list read ESPN's
teams as well as its conferences, and team ids (Auburn is 2) overwrote
conference ids (the ACC is 2). Only entries ESPN marks as groups count now.
Then run: python3 ingest_college.py conferences"""
import os
import sys

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
PATH = os.path.join(HOME, "ingest_college.py")
src = open(PATH).read()
OLD = '''            gid = node.get("groupId") or node.get("id")
            name = node.get("name")'''
NEW = '''            gid = node.get("groupId")          # conferences only; teams carry "id"
            name = node.get("name")'''
if NEW in src:
    print("  ingest_college.py already patched")
    sys.exit()
if src.count(OLD) != 1:
    sys.exit("  ingest_college.py not as expected — run patch_college_conferences.py first")
src = src.replace(OLD, NEW)
OLD2 = '''    print("  %d conferences: %s" % (len(out), ", ".join(sorted(v["short_name"] for v in out.values()))))'''
NEW2 = '''    print("  %d conferences: %s" % (len(out), ", ".join("%s %s" % (k, v["short_name"])
                                                          for k, v in sorted(out.items(), key=lambda x: int(x[0])))))'''
if src.count(OLD2) == 1:
    src = src.replace(OLD2, NEW2)
open(PATH, "w").write(src)
print("  ingest_college.py patched: conferences only")
