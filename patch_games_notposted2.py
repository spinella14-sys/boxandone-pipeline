#!/usr/bin/env python3
"""patch_games_notposted2.py — run once: fixes patch_games_notposted.py. It read
a failed game's date from its internal id, which isn't the date-stamped one
Basketball Reference uses (202612150POR), so every unfetched game looked
overdue. It now keeps the Basketball Reference id, whose first eight digits
are the game's date."""
import os
import sys

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
PATH = os.path.join(HOME, "ingest_games.py")
src = open(PATH).read()
OLD, NEW = "_FAILED_IDS.append(game_id)", "_FAILED_IDS.append(slug)"
if NEW in src:
    print("  ingest_games.py already patched")
    sys.exit()
if src.count(OLD) != 1:
    sys.exit("  ingest_games.py not as expected — run patch_games_notposted.py first")
src = src.replace(OLD, NEW)
compile(src, PATH, "exec")
open(PATH, "w").write(src)
print("  ingest_games.py patched: unfetched games dated by their Basketball Reference id")
