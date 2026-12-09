#!/usr/bin/env python3
"""patch_torvik_columns.py — run once: names Barttorvik's columns 34 to 66, read
off a real row (Rahmir Moore, 2026-27: his rim and mid-range makes add up to
his two-point makes, his per-game lines to his totals). Among them his date of
birth — the birthday college box scores never carry. Columns 67 on stay raw
until they're identified. Then: python3 ingest_torvik.py run"""
import os
import sys

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
PATH = os.path.join(HOME, "ingest_torvik.py")
src = open(PATH).read()
if '("dob", "VARCHAR")' in src:
    print("  ingest_torvik.py already patched")
    sys.exit()
OLD = '''         ("pfr", "DOUBLE"), ("year", "INTEGER"), ("torvik_id", "VARCHAR"), ("hometown", "VARCHAR")]'''
NEW = '''         ("pfr", "DOUBLE"), ("year", "INTEGER"), ("torvik_id", "VARCHAR"), ("hometown", "VARCHAR"),
         ("rec_rank", "DOUBLE"), ("ast_tov", "DOUBLE"), ("rim_m", "INTEGER"), ("rim_a", "INTEGER"),
         ("mid_m", "INTEGER"), ("mid_a", "INTEGER"), ("rim_pct", "DOUBLE"), ("mid_pct", "DOUBLE"),
         ("dunk_m", "INTEGER"), ("dunk_a", "INTEGER"), ("dunk_pct", "DOUBLE"), ("pick", "INTEGER"),
         ("drtg", "DOUBLE"), ("adj_drtg", "DOUBLE"), ("dporpag", "DOUBLE"), ("stops", "DOUBLE"),
         ("bpm", "DOUBLE"), ("obpm", "DOUBLE"), ("dbpm", "DOUBLE"), ("gbpm", "DOUBLE"), ("mpg", "DOUBLE"),
         ("ogbpm", "DOUBLE"), ("dgbpm", "DOUBLE"), ("orb_pg", "DOUBLE"), ("drb_pg", "DOUBLE"),
         ("trb_pg", "DOUBLE"), ("ast_pg", "DOUBLE"), ("stl_pg", "DOUBLE"), ("blk_pg", "DOUBLE"),
         ("pts_pg", "DOUBLE"), ("role", "VARCHAR"), ("c65", "VARCHAR"), ("dob", "VARCHAR")]'''
if src.count(OLD) != 1:
    sys.exit("  ingest_torvik.py not as expected — nothing written")
open(PATH, "w").write(src.replace(OLD, NEW))
print("  ingest_torvik.py patched: columns 34-66 named (date of birth among them)")
