#!/usr/bin/env python3
"""
compute_dpm_history.py — DPM before lineups: 1996-97 to 2018-19.

DPM (compute_dpm.py) has two halves: a time-decayed box-score estimate, and a
time-decayed plus-minus regression pulled toward it. Plus-minus needs stints,
which begin in 2019-20. Before that, DPM is the box-score half alone — the
same per-36 rates, the same 200-day half-life, the same shrink toward
replacement over a player's first 250 decayed minutes, and the same weights
(fitted on plain RAPM), so the line runs unbroken into the lineup era. With no
stints, the plus-minus regression returns its prior exactly, so in 2019-20 the
line picks up plus-minus gradually rather than jumping.

Era. Per-36 rates drift with pace and the three-point era. Each season's
box estimate is re-centred so that season's average player (minutes-weighted,
250+ minutes) sits where the average player sits in the lineup seasons. Career
arcs from different decades then share one scale, which the similarity scores
need.

Run once (and again only if the box weights should be refitted):

    python3 compute_dpm_history.py

Writes
  v2/models/dpm_history.parquet    every player-game rating, 1996-97 to 2018-19,
                                   same columns as dpm.parquet
  v2/models/dpm_box_state.parquet  each player's decayed box totals as of the
                                   last day before 2019-20 — compute_dpm.py
                                   starts from these, so a veteran enters the
                                   lineup era with his history, not as a rookie
Then run compute_dpm.py build, which folds the history into dpm.parquet, the
season summary and every player's file.
"""
import os
import sys
import tempfile

import numpy as np

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
sys.path.insert(0, HOME)
os.chdir(HOME)
import compute_dpm as D   # noqa: E402
import compute_rapm as R  # noqa: E402

START = "1996-97"
MIN_ERA = 250.0


def main():
    import duckdb
    s3, bucket = R.r2()
    names = R.names_map()
    hist = [s for s in R.seasons_from("%s:%s" % (START, R.prev(R.FIRST)))]
    lineup = D.seasons_all()
    with tempfile.TemporaryDirectory() as tmp:
        box = D.load_box(s3, bucket, tmp, hist + lineup)
        print("  %d player-games, %s to %s" % (len(box), hist[0], lineup[-1]))
        co, cd = D.spm_fit(s3, bucket, tmp, box)

        # era centring: each season's average player against the lineup seasons'
        tot = {}
        for r in box:
            a = tot.setdefault((r[0], r[3]), np.zeros(1 + len(D.BOX)))
            a[0] += r[4]
            a[1:] += np.array(r[5:], dtype=float)
        mean = {}
        for s in hist + lineup:
            rows = [a for (pid, ss), a in tot.items() if ss == s and a[0] >= MIN_ERA]
            if not rows:
                continue
            X = np.hstack([np.ones((len(rows), 1)), np.array([D.rates(a[1:], a[0]) for a in rows])])
            w = np.array([a[0] for a in rows])
            mean[s] = (float(np.average(X @ co, weights=w)), float(np.average(X @ cd, weights=w)))
        ref = [mean[s] for s in lineup if s in mean]
        ref_o, ref_d = float(np.mean([m[0] for m in ref])), float(np.mean([m[1] for m in ref]))
        off = {s: (mean[s][0] - ref_o, mean[s][1] - ref_d) for s in hist if s in mean}
        print("  era centring (points per 100 taken off the box estimate):")
        print("    " + "  ".join("%s %+.1f" % (s[:4], sum(off[s])) for s in hist if s in off))

        # the box half of DPM, a day at a time
        hrows = [r for r in box if r[3] in set(hist)]
        players = sorted({r[0] for r in hrows})
        index = {p: i for i, p in enumerate(players)}
        n = len(players)
        bsum = np.zeros((n, len(D.BOX)))
        bmin = np.zeros(n)
        last = [None] * n
        dbox = 0.5 ** (1.0 / D.HALF_LIFE_BOX)
        by_day = {}
        for r in hrows:
            by_day.setdefault(r[2], []).append(r)
        out, prev = [], None
        days = sorted(by_day)
        for i, d in enumerate(days):
            gap = (d - prev).days if prev else 0
            prev = d
            if gap:
                bsum *= dbox ** gap
                bmin *= dbox ** gap
            for r in by_day[d]:
                j = index[r[0]]
                bsum[j] += np.array(r[5:], dtype=float)
                bmin[j] += r[4]
                last[j] = d
            for r in by_day[d]:
                j = index[r[0]]
                x = np.concatenate([[1.0], D.rates(bsum[j], bmin[j])])
                oo, dd = off.get(r[3], (0.0, 0.0))
                so, sd = float(x @ co) - oo, float(x @ cd) - dd
                wt = bmin[j] / (bmin[j] + D.SHRINK_MIN)
                po = wt * so + (1 - wt) * D.REPL_O
                pd = wt * sd + (1 - wt) * D.REPL_D
                out.append((r[0], d, r[3], round(po + pd, 3), round(po, 3), round(pd, 3),
                            round(po + pd, 3), round(float(bmin[j]), 1)))
            if (i + 1) % 250 == 0:
                print("    %s  %d/%d days" % (d, i + 1, len(days)), end="\r")
        print("    done: %d player-game ratings                 " % len(out))

        end = {}
        for r in out:
            end[(r[0], r[2])] = r
        for s in (hist[0], "2002-03", "2008-09", "2015-16", hist[-1]):
            top = sorted([r for (p, ss), r in end.items() if ss == s and r[7] >= 400], key=lambda r: -r[3])[:5]
            print("  %s, end of season: %s" % (s, "; ".join("%s %+.1f" % (names.get(r[0]) or r[0], r[3]) for r in top)))

        c = duckdb.connect()
        csv = os.path.join(tmp, "h.csv")
        with open(csv, "w") as f:
            f.write("player_id,date,season,dpm,o_dpm,d_dpm,box,box_minutes\n")
            for r in out:
                f.write("%s,%s,%s,%s,%s,%s,%s,%s\n" % r)
        p = os.path.join(tmp, "dpm_history.parquet")
        c.execute("COPY (SELECT player_id, CAST(date AS DATE) AS date, season, dpm, o_dpm, d_dpm, box, box_minutes "
                  "FROM read_csv_auto('%s', header=true)) TO '%s' (FORMAT PARQUET, COMPRESSION ZSTD)" % (csv, p))
        s3.upload_file(p, bucket, "v2/models/dpm_history.parquet")
        print("  v2/models/dpm_history.parquet: %d rows" % len(out))

        c.execute("CREATE TABLE st (player_id VARCHAR, as_of DATE, box_minutes DOUBLE, %s)"
                  % ", ".join("%s DOUBLE" % k for k in D.BOX))
        c.executemany("INSERT INTO st VALUES (%s)" % ", ".join(["?"] * (3 + len(D.BOX))),
                      [[players[j], days[-1], float(bmin[j])] + [float(v) for v in bsum[j]]
                       for j in range(n) if last[j] is not None])
        sp = os.path.join(tmp, "state.parquet")
        c.execute("COPY st TO '%s' (FORMAT PARQUET)" % sp)
        s3.upload_file(sp, bucket, "v2/models/dpm_box_state.parquet")
        print("  v2/models/dpm_box_state.parquet: %d players, decayed to %s" % (sum(1 for x in last if x), days[-1]))


if __name__ == "__main__":
    main()
