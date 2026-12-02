#!/usr/bin/env python3
"""patch_dpm_history.py — run once, after compute_dpm_history.py: compute_dpm.py
starts each veteran from his decayed pre-2019 box score, and folds the
1996-97 to 2018-19 history into dpm.parquet, the season summary and every
player's file, so the career arc covers whole careers."""
import os
import sys

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
PATH = os.path.join(HOME, "compute_dpm.py")
src = open(PATH).read()
if "dpm_box_state" in src:
    print("  compute_dpm.py already patched")
    sys.exit()

EDITS = [
    # 1. seed the decayed box totals from the history run
    ("""        bmin = np.zeros(n_p)
        box_by_day = {}""",
     """        bmin = np.zeros(n_p)
        # veterans start from their decayed box score before 2019-20 (compute_dpm_history.py)
        try:
            sp = os.path.join(tmp, "dpm_box_state.parquet")
            s3.download_file(bucket, "v2/models/dpm_box_state.parquet", sp)
            seeded = 0
            for row in duckdb.connect().execute(
                    "SELECT player_id, as_of, box_minutes, %s FROM read_parquet(?)" % ", ".join(BOX), [sp]).fetchall():
                j = index.get(row[0])
                if j is None:
                    continue
                f = (0.5 ** (1.0 / HALF_LIFE_BOX)) ** max(0, (days[0] - row[1]).days)
                bsum[j] = np.array(row[3:], dtype=float) * f
                bmin[j] = row[2] * f
                seeded += 1
            print("  %d players start from their pre-2019 box score" % seeded)
        except Exception as e:
            print("  no pre-2019 box state (%s) — run compute_dpm_history.py for whole careers" % str(e).split("\\n")[0])
        box_by_day = {}"""),
    # 2. fold the history into dpm.parquet (and so the season summary and player files)
    ("""            duckdb.connect().execute("COPY (SELECT * FROM read_csv_auto('%s', header=true)) TO '%s' "
                                     "(FORMAT PARQUET, COMPRESSION ZSTD)" % (jl, path))""",
     """            hist = ""
            try:
                hp = os.path.join(tmp, "dpm_history.parquet")
                s3.download_file(bucket, "v2/models/dpm_history.parquet", hp)
                hist = " UNION ALL BY NAME SELECT * FROM read_parquet('%s')" % hp
            except Exception:
                print("  no dpm_history.parquet — lineup seasons only")
            duckdb.connect().execute("COPY (SELECT player_id, CAST(date AS DATE) AS date, season, dpm, o_dpm, d_dpm, "
                                     "box, box_minutes FROM read_csv_auto('%s', header=true)%s) TO '%s' "
                                     "(FORMAT PARQUET, COMPRESSION ZSTD)" % (jl, hist, path))"""),
    # 3. a full build writes every player's file, retired players included
    ("""            who = sorted({r[0] for r in out if not a.recent or (latest - r[1]).days <= 4})""",
     """            who = (sorted({r[0] for r in out if (latest - r[1]).days <= 4}) if a.recent
                   else [p for (p,) in c.execute("SELECT DISTINCT player_id FROM d ORDER BY 1").fetchall()])"""),
]
for old, new in EDITS:
    if src.count(old) != 1:
        sys.exit("  compute_dpm.py not as expected near: %r" % old[:60])
    src = src.replace(old, new)
open(PATH, "w").write(src)
print("  compute_dpm.py patched: whole careers, seeded from the pre-2019 box score")
