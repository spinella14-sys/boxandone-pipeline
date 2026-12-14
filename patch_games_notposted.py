#!/usr/bin/env python3
"""patch_games_notposted.py — run once: a game whose box score isn't posted yet
no longer fails the night.

The fetch marked a run failed whenever every pending game failed to download.
After a late West Coast game, the 2-4 AM runs often find Basketball
Reference's box score not up yet (HTTP 404); one such game made the whole
night red, though a later run fetched it fine. Now the run is marked failed
only if a game that couldn't be fetched is more than a day and a half old —
a game that should be there by now. A newer one is reported as not posted
yet and tried again by the next run, as before.
"""
import os
import sys

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
PATH = os.path.join(HOME, "ingest_games.py")
src = open(PATH).read()
if "_FAILED_IDS" in src:
    print("  ingest_games.py already patched")
    sys.exit()
EDITS = [
    ('''                    pending_err.append((game_id, why))
                    fail += 1''',
     '''                    pending_err.append((game_id, why))
                    _FAILED_IDS.append(game_id)
                    fail += 1'''),
    ('''    if rows and done == 0 and fail == len(rows):
        print("  every pending game failed to download — the run is marked failed")
        sys.exit(2)''',
     '''    if rows and done == 0 and fail == len(rows):
        from datetime import datetime as _dt, timedelta as _td

        def _overdue(gid):
            try:
                return _dt.strptime(str(gid)[:8], "%Y%m%d") < _dt.utcnow() - _td(hours=36)
            except ValueError:
                return True
        late = [g for g in _FAILED_IDS if _overdue(g)]
        if late:
            print("  every pending game failed to download, %d of them over a day and a half old "
                  "— the run is marked failed" % len(late))
            sys.exit(2)
        print("  every pending game failed, but all are from the last day and a half — box scores "
              "not posted yet; the next run tries again")'''),
    ('''def mp_to_seconds(txt):''', '''_FAILED_IDS = []      # games this run couldn't fetch (patch_games_notposted.py)


def mp_to_seconds(txt):'''),
]
for old, new in EDITS:
    if src.count(old) != 1:
        sys.exit("  ingest_games.py not as expected near: %r — nothing written" % old[:60])
    src = src.replace(old, new)
compile(src, PATH, "exec")
open(PATH, "w").write(src)
print("  ingest_games.py patched: a box score not posted yet no longer fails the night")
