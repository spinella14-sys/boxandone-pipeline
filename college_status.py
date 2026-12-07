#!/usr/bin/env python3
"""
college_status.py — read-only: what the college backfill and nightly have put
on R2, season by season.

  games      listed / final / with a box score / with shot locations
  rows       player lines, play-by-play rows
  resolved   whether the nightly has matched that season's players yet
and the size of it all, against R2's free 10 GB.

    python3 college_status.py
"""
import json
import os
import sys
import tempfile

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
sys.path.insert(0, HOME)
os.chdir(HOME)
import ingest_college as C  # noqa: E402


def main():
    import duckdb
    s3, bucket = C.s3c()
    size, files = {}, {}
    total = 0
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="v2/college/"):
        for o in page.get("Contents", []):
            parts = o["Key"].split("/")
            s = parts[3] if len(parts) > 4 and parts[2] == "seasons" else "-"
            size[s] = size.get(s, 0) + o["Size"]
            files.setdefault(s, set()).add(o["Key"])
            total += o["Size"]
    try:
        done = set(json.loads(s3.get_object(Bucket=bucket, Key="v2/college/resolved.json")["Body"].read()))
    except Exception:
        done = set()
    c = duckdb.connect()
    print("  %-8s %6s %6s %6s %7s  %9s %10s  %7s %8s" % ("season", "games", "final", "box", "located",
                                                          "lines", "pbp rows", "MB", "resolved"))
    with tempfile.TemporaryDirectory() as tmp:
        for s in sorted(k for k in files if k != "-"):
            g = os.path.join(tmp, "g.parquet")
            row = [s]
            if "v2/college/seasons/%s/games.parquet" % s in files[s]:
                s3.download_file(bucket, "v2/college/seasons/%s/games.parquet" % s, g)
                row += list(c.execute("SELECT COUNT(*), COUNT(*) FILTER (WHERE final), COUNT(*) FILTER (WHERE has_box), "
                                      "COUNT(*) FILTER (WHERE shots_located > 0), SUM(plays) FROM read_parquet(?)",
                                      [g]).fetchone())
            else:
                row += [0, 0, 0, 0, 0]
            lines = 0
            if "v2/college/seasons/%s/player_game.parquet" % s in files[s]:
                p = os.path.join(tmp, "pg.parquet")
                s3.download_file(bucket, "v2/college/seasons/%s/player_game.parquet" % s, p)
                lines = c.execute("SELECT COUNT(*) FROM read_parquet(?)", [p]).fetchone()[0]
            print("  %-8s %6d %6d %6d %7d  %9d %10d  %7.0f %8s" % (s, row[1], row[2], row[3], row[4], lines,
                                                                  row[5] or 0, size[s] / 1e6, "yes" if s in done else "—"))
        pl = os.path.join(tmp, "players.parquet")
        try:
            s3.download_file(bucket, "v2/college/players.parquet", pl)
            print("\n  college players with a record: %d" % c.execute("SELECT COUNT(*) FROM read_parquet(?)", [pl]).fetchone()[0])
        except Exception:
            print("\n  no college player list yet (the nightly makes it)")
    print("  v2/college/ holds %.2f GB" % (total / 1e9))


if __name__ == "__main__":
    main()
