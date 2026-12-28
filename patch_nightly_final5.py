"""Run once from ~/boxandone. The nightly builds the Final 5 report right after clutch minutes.

Finds the nightly's build_clutch.py step and adds the same step for
build_final5.py beneath it, with the same arguments, so the two always cover
the same seasons. A failure is logged and the night carries on.

Safe to run twice: a second run sees the step and changes nothing.
"""
import os
import re
import sys

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nightly2.py")
src = open(PATH).read()
if "build_final5.py" in src:
    print("  nightly2.py already builds the Final 5 report — nothing to do")
    sys.exit(0)

lines = src.split("\n")
hits = [i for i, l in enumerate(lines) if "build_clutch.py" in l and "run(" in l]
if len(hits) != 1:
    sys.exit("  expected one build_clutch.py step in nightly2.py, found %d — nothing changed.\n"
             "  Send me: grep -n \"build_clutch\" -B3 -A3 nightly2.py" % len(hits))
i = hits[0]
depth, j = 0, i
while True:
    depth += lines[j].count("(") + lines[j].count("[") - lines[j].count(")") - lines[j].count("]")
    if depth <= 0:
        break
    j += 1
indent = re.match(r"\s*", lines[i]).group(0)
if lines[j].rstrip().endswith(":"):        # "if not run(...):" — step past its body
    while j + 1 < len(lines) and (not lines[j + 1].strip() or
                                  len(re.match(r"\s*", lines[j + 1]).group(0)) > len(indent)):
        j += 1
    while not lines[j].strip():
        j -= 1
call = " ".join(l.strip() for l in lines[i:j + 1])
m = re.search(r"run\(\s*log\s*,\s*(\[[^\]]*\])", call)
if not m:
    sys.exit("  couldn't read the build_clutch.py step's arguments (line %d) — nothing changed" % (i + 1))
args = m.group(1).replace("build_clutch.py", "build_final5.py")
add = [indent + "# Final 5: last night's clutch games, recapped (dashboard + League Studies)",
       indent + "if not run(log, %s):" % args,
       indent + '    log("Final 5 build failed — the rest of the night carries on")']
lines[j + 1:j + 1] = add
out = "\n".join(lines)
compile(out, PATH, "exec")
open(PATH, "w").write(out)
print("  nightly2.py patched: Final 5 report after clutch (line %d)" % (j + 2))
