#!/usr/bin/env python3
"""
nightly_failures.py — read-only: every nightly run of the last few days, from
the logs on R2 (Mac and GitHub runs alike), and for each failed run the
lines that matter: the step that failed, any traceback, and the last lines.

    python3 nightly_failures.py          # the last 5 days
    python3 nightly_failures.py 8
"""
import os
import re
import sys
from datetime import datetime, timedelta, timezone

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
sys.path.insert(0, HOME)
os.chdir(HOME)
import nightly2 as N  # noqa: E402

days = int(sys.argv[1]) if len(sys.argv) > 1 else 5
since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y%m%d")
env = N.load_env()
s3, bucket = N.s3c(env), env["R2_BUCKET_NAME"]
keys = []
for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="v2/logs/nightly/"):
    keys += [o["Key"] for o in page.get("Contents", []) if os.path.basename(o["Key"]) >= since]
keys.sort()
print("  %d nightly runs since %s (UTC)\n" % (len(keys), since))
fails = []
for k in keys:
    name = os.path.basename(k)
    text = s3.get_object(Bucket=bucket, Key=k)["Body"].read().decode(errors="replace")
    lines = text.splitlines()
    where = next((l.strip() for l in lines[:8] if re.search(r"GitHub|Mac|host|runner", l, re.I)), "")
    last = lines[-1].strip() if lines else ""
    took = re.match(r"\s*([\d.]+)s", last)
    college = next((l.strip() for l in lines if "first time for" in l), "")
    print("  %-34s %6s  %s%s" % (name, ("%.0fm" % (float(took.group(1)) / 60)) if took else "?",
                                where[:40], ("  · " + college[:60]) if college else ""))
    if "FAIL" in name.upper():
        fails.append((name, lines))
for name, lines in fails[-4:]:
    print("\n  ===== %s =====" % name)
    hits = [i for i, l in enumerate(lines) if re.search(r"Traceback|Error|EXCEPTION|failed|timed out|timeout|"
                                                        r"Killed|locked|lock|exit code|returned", l)]
    shown = set()
    for i in hits[:12]:
        for j in range(max(0, i - 2), min(len(lines), i + 3)):
            if j not in shown:
                print("    %s" % lines[j][:200])
                shown.add(j)
        print("    ...")
    print("    --- last 15 lines ---")
    for l in lines[-15:]:
        print("    %s" % l[:200])
