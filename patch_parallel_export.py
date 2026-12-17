"""Run once from ~/boxandone. Makes the nightly's player-file export parallel.

Every changed player's three career files (gamelog, shots, assists) used to be
downloaded, merged and uploaded one at a time: about 1,000 round trips to R2
on a game night, roughly ten minutes of a GitHub run. The DuckDB work stays on
one connection, in order; only the R2 transfers, which are nearly all of the
time, run ten at a time. Ten matches boto3's default connection pool.

Safe to run twice: a second run sees the marker and changes nothing.
"""
import os
import re
import sys

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nightly2.py")
MARK = "# R2 transfers run in parallel"

src = open(PATH).read()
if MARK in src:
    print("  nightly2.py already exports in parallel — nothing to do")
    sys.exit(0)

fn = src.find("def export_changed_players(")
if fn < 0:
    sys.exit("  export_changed_players not found in nightly2.py — nothing changed")
nxt = src.find("\ndef ", fn + 10)
body = src[fn:nxt]

m = re.search(r"\n    done = 0\n    with tempfile\.TemporaryDirectory\(\) as tmp:\n", body)
c = body.find("\n    con.close()\n")
if not m or c < 0 or "s3.upload_file(out, bucket, key)" not in body[m.start():c]:
    sys.exit("  export loop not where expected in nightly2.py — nothing changed")

NEW = '''
    # R2 transfers run in parallel: DuckDB work stays on one connection, in
    # order; downloads and uploads, nearly all of the time, go ten at a time
    from concurrent.futures import ThreadPoolExecutor
    WORKERS = 10

    def fetch(job):
        key, old = job[1], job[3]
        try:
            s3.download_file(bucket, key, old)
            return True
        except Exception:
            return False          # a player's first career file

    def push(item):
        s3.upload_file(item[0], bucket, item[1])

    with tempfile.TemporaryDirectory() as tmp:
        for kind, sql in (("gamelog", X.GAMELOG_SQL), ("shots", X.SHOTS_SQL),
                          ("assists", X.ASSISTS_SQL)):
            jobs = []
            for pid in player_ids:
                key = "%s/players/%s/%s.parquet" % (PREFIX, pid, kind)
                stem = os.path.join(tmp, "%s_%s" % (kind, pid))
                new, old, out = stem + "_new.parquet", stem + "_old.parquet", stem + "_out.parquet"
                con.execute("COPY (%s) TO '%s' (FORMAT PARQUET, COMPRESSION ZSTD)"
                            % (sql % pid, new))
                jobs.append((pid, key, new, old, out))

            with ThreadPoolExecutor(max_workers=WORKERS) as pool:
                have = list(pool.map(fetch, jobs))

            uploads = []
            for (pid, key, new, old, out), have_old in zip(jobs, have):
                if have_old:
                    # the career file keeps every season; the hot database only
                    # has the current one, so rows are merged rather than replaced.
                    # Every season the new rows cover is replaced, not only the
                    # current one: the hot database can hold more than one season
                    con.execute("""
                        COPY (SELECT * FROM read_parquet('%s')
                              WHERE season NOT IN (SELECT DISTINCT season FROM read_parquet('%s'))
                              UNION ALL BY NAME
                              SELECT * FROM read_parquet('%s'))
                        TO '%s' (FORMAT PARQUET, COMPRESSION ZSTD)"""
                        % (old, new, new, out))
                    uploads.append((out, key))
                else:
                    uploads.append((new, key))

            with ThreadPoolExecutor(max_workers=WORKERS) as pool:
                list(pool.map(push, uploads))     # an upload error fails the step, as before

            for job in jobs:
                for f in job[2:]:
                    if os.path.exists(f):
                        os.remove(f)
            log("  %s updated for %d players" % (kind, len(player_ids)))'''

body = body[:m.start()] + NEW + body[c:]
src = src[:fn] + body + src[nxt:]
compile(src, PATH, "exec")
open(PATH, "w").write(src)
print("  nightly2.py patched: player files export ten at a time")
