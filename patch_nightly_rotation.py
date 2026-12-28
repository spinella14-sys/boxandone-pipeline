"""Run once from ~/boxandone. The nightly builds the rotation report right after availability.

Finds the nightly's export_availability.py step and adds the same step for
build_rotation.py beneath it, with the same arguments, so the two always cover
the same seasons. A failure is logged and the night carries on.

Safe to run twice: a second run sees the step and changes nothing.
"""
import os
import re
import sys

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nightly2.py")
src = open(PATH).read()
if "build_rotation.py" in src:
    print("  nightly2.py already builds the rotation report — nothing to do")
    sys.exit(0)

lines = src.split("\n")
hits = [i for i, l in enumerate(lines) if "export_availability.py" in l and "run(" in l]
if len(hits) != 1:
    sys.exit("  expected one export_availability.py step in nightly2.py, found %d — nothing changed.\n"
             "  Send me: grep -n \"build_onoff\" -B3 -A3 nightly2.py" % len(hits))
i = hits[0]
depth, j = 0, i
while True:
    depth += lines[j].count("(") + lines[j].count("[") - lines[j].count(")") - lines[j].count("]")
    if depth <= 0:
        break
    j += 1
if lines[j].rstrip().endswith(":"):
    sys.exit("  the export_availability.py step opens a block (line %d) — send me lines %d-%d" % (j + 1, max(1, i - 3), j + 6))
indent = re.match(r"\s*", lines[i]).group(0)
call = " ".join(l.strip() for l in lines[i:j + 1])
m = re.search(r"run\(\s*log\s*,\s*(\[[^\]]*\])", call)
if not m:
    sys.exit("  couldn't read the export_availability.py step's arguments (line %d) — nothing changed" % (i + 1))
args = m.group(1).replace("export_availability.py", "build_rotation.py")
add = [indent + "# rotation watch: healthy-game minutes, injury fill-ins, leapfrogs (Monday report)",
       indent + "if not run(log, %s):" % args,
       indent + '    log("rotation build failed — the rest of the night carries on")']
lines[j + 1:j + 1] = add
out = "\n".join(lines)
compile(out, PATH, "exec")
open(PATH, "w").write(out)
print("  nightly2.py patched: rotation report after availability (line %d)" % (j + 2))
