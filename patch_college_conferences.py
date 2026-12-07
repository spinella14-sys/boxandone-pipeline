#!/usr/bin/env python3
"""patch_college_conferences.py — run once: ingest_college.py learns conference
names. ESPN's team rows carry only a conference id; its groups list names them.
Adds a `conferences` command that writes v2/college/conferences.parquet
(conference_id, name, short_name), and the nightly refreshes it first."""
import os
import sys

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
PATH = os.path.join(HOME, "ingest_college.py")
src = open(PATH).read()
if "def cmd_conferences" in src:
    print("  ingest_college.py already patched")
    sys.exit()

FUNC = '''
def cmd_conferences():
    """Every Division I conference's name, by the id ESPN puts on each team."""
    s3, bucket = s3c()
    out = {}

    def walk(node):
        if isinstance(node, dict):
            gid = node.get("groupId") or node.get("id")
            name = node.get("name")
            if gid and name and str(gid) not in ("50", "51") and "Division" not in name:
                out[str(gid)] = {"conference_id": str(gid), "name": name,
                                 "short_name": node.get("shortName") or node.get("abbreviation") or name}
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(get_json("%s/groups" % ESPN) or {})
    if not out:
        print("  no conference list came back — nothing written")
        return
    with tempfile.TemporaryDirectory() as tmp:
        r2_put_rows(s3, bucket, "%s/conferences.parquet" % PREFIX, list(out.values()),
                    [("conference_id", "VARCHAR"), ("name", "VARCHAR"), ("short_name", "VARCHAR")], tmp)
    print("  %d conferences: %s" % (len(out), ", ".join(sorted(v["short_name"] for v in out.values()))))


# ---------------------------------------------------------------------------

def cmd_sample(game):'''

EDITS = [
    ('''
# ---------------------------------------------------------------------------

def cmd_sample(game):''', FUNC),
    ('''ap.add_argument("cmd", choices=["fetch", "resolve", "export", "nightly", "sample"])''',
     '''ap.add_argument("cmd", choices=["fetch", "resolve", "export", "nightly", "sample", "conferences"])'''),
    ('''    if a.cmd == "sample":
        return cmd_sample(a.game)''',
     '''    if a.cmd == "sample":
        return cmd_sample(a.game)
    if a.cmd == "conferences":
        return cmd_conferences()'''),
    ('''    elif a.cmd == "nightly":
        cmd_fetch(cur, recent=True)''',
     '''    elif a.cmd == "nightly":
        try:
            cmd_conferences()
        except Exception as e:
            print("  conferences skipped: %s" % e)
        cmd_fetch(cur, recent=True)'''),
]
for old, new in EDITS:
    if src.count(old) != 1:
        sys.exit("  ingest_college.py not as expected near: %r" % old[:60])
    src = src.replace(old, new)
open(PATH, "w").write(src)
print("  ingest_college.py patched: conference names (run: python3 ingest_college.py conferences)")
