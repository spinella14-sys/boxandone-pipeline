"""Run once from ~/boxandone. Adds the college team export to the nightly.

Right after the nightly's ingest_college.py step (inside the once-every-six-
hours college block), export_college_teams.py rebuilds this season's team
records and box-score files, then the all-seasons team history: about a
minute. A failure is logged and the night carries on.

Safe to run twice: a second run sees the step and changes nothing.
"""
import os
import re
import sys

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nightly2.py")
src = open(PATH).read()
if "export_college_teams.py" in src:
    print("  nightly2.py already runs the college team export — nothing to do")
    sys.exit(0)

lines = src.split("\n")
hits = [i for i, l in enumerate(lines) if re.search(r"""["']ingest_college\.py["']\s*,\s*["']nightly["']""", l)]
if len(hits) != 1:
    sys.exit("  expected one ingest_college.py nightly step in nightly2.py, found %d — nothing changed" % len(hits))
i = hits[0]
# the statement may run over several lines: end where its brackets close
depth, j = 0, i
while True:
    depth += lines[j].count("(") + lines[j].count("[") - lines[j].count(")") - lines[j].count("]")
    if depth <= 0:
        break
    j += 1
    if j >= len(lines):
        sys.exit("  couldn't find the end of the ingest_college.py step — nothing changed")
if lines[j].rstrip().endswith(":"):
    # "if run(... ingest_college.py nightly ...):" — the export goes first inside
    # that block, so it runs only when the college ingest succeeded
    k = j + 1
    while k < len(lines) and not lines[k].strip():
        k += 1
    indent = re.match(r"\s*", lines[k]).group(0)
    if len(indent) <= len(re.match(r"\s*", lines[i]).group(0)):
        sys.exit("  couldn't read the block after line %d — nothing changed" % (j + 1))
else:
    indent = re.match(r"\s*", lines[i]).group(0)
add = [
    indent + "# team pages, scoreboard and box scores: this season's Division I teams",
    indent + 'if not run(log, ["export_college_teams.py", "nightly"], timeout=900):',
    indent + '    log("college team export failed — the rest of the night carries on")',
]
lines[j + 1:j + 1] = add
out = "\n".join(lines)
compile(out, PATH, "exec")
open(PATH, "w").write(out)
print("  nightly2.py patched: college team export after ingest_college.py (line %d)" % (j + 2))
