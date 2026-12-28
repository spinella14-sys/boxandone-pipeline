#!/usr/bin/env python3
"""
ingest_draft.py — every NBA draft since 1996, for the Draft → History tab.

Sources
  Basketball Reference   /draft/NBA_{year}.html: pick, team, player, college,
                         and the player's NBA career line (seasons, games,
                         minutes, points, rebounds, assists, win shares, BPM,
                         VORP)
  Spotrac                /nba/draft/contracts/_/year/{year} (2011 on): each
                         pick's rookie-scale slot. Its layout is read by the
                         column headings; the build prints them, and if no slot
                         column is recognised the site falls back to the
                         player's actual first-year salary.

Players are tied to our registry through their Basketball Reference id
(player_identifiers), then by name. Pages are cached with the salary pages
(data/salary_cache/), so a re-run fetches nothing it already has.

    python3 ingest_draft.py fetch [--years 1996:2026] [--refresh]
    python3 ingest_draft.py build [--no-upload]

Writes v2/draft/history.parquet.
"""
import argparse
import os
import re
import sys
import tempfile

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
sys.path.insert(0, HOME)
os.chdir(HOME)

import ingest_salary as S   # noqa: E402  (fetch, cache, tables, money, matching)

BR, SP = S.BR, S.SP


def years(spec):
    a, b = (spec.split(":") + [None])[:2]
    return list(range(int(a), int(b or a) + 1))


def cmd_fetch(a):
    for y in years(a.years):
        h = S.fetch("bbref", "%s/draft/NBA_%d.html" % (BR, y), "bbref_draft", str(y), a.refresh)
        n = len(parse_bbref(h or "", y))
        sp = ""
        if y >= 2011:
            s = S.fetch("spotrac", "%s/nba/draft/contracts/_/year/%d" % (SP, y), "spotrac_draft", str(y), a.refresh)
            sp = " · Spotrac %s" % ("ok" if s else "missing")
        print("  %d: %d picks%s" % (y, n, sp))
    S.fetch("spotrac", SP + "/nba/cba/rookie-scale", "spotrac_draft", "rookie_scale", a.refresh)


def cells(row):
    """{data-stat: text} for one Basketball Reference row, plus the player's id and team code"""
    out = {}
    for attrs, inner in re.findall(r"<t[dh]\b([^>]*)>(.*?)</t[dh]>", row, re.S):
        st = re.search(r'data-stat="([^"]+)"', attrs)
        if not st:
            continue
        stat = st.group(1)
        out[stat] = S.htmllib.unescape(re.sub(r"<[^>]+>", "", inner)).strip()
        m = re.search(r'data-append-csv="([^"]+)"', attrs)
        if m:
            out[stat + "_id"] = m.group(1)
        t = re.search(r'href="/teams/([A-Z]{3})/', inner)
        if t:
            out[stat + "_team"] = t.group(1)
    return out


def num(v):
    try:
        return float(str(v).replace(",", ""))
    except Exception:
        return None


def parse_bbref(html, year):
    i = (html or "").find('id="stats"')
    if i < 0:
        return []
    block = html[i: html.find("</table>", i)]
    out = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", block, re.S):
        c = cells(row)
        pick = num(c.get("pick_overall"))
        if not pick or not c.get("player"):
            continue
        team = c.get("team_id_team") or c.get("team_id") or ""
        out.append({
            "year": year, "pick": int(pick), "round": 1 if pick <= (29 if year < 2004 else 30) else 2,
            "team": S.BREF.get(team, team), "team_code": team, "name": c.get("player"), "bbref_id": c.get("player_id"),
            "college": c.get("college_name") or None,
            "seasons": num(c.get("seasons")), "g": num(c.get("g")), "mpg": num(c.get("mp_per_g")),
            "ppg": num(c.get("pts_per_g")), "rpg": num(c.get("trb_per_g")), "apg": num(c.get("ast_per_g")),
            "fg_pct": num(c.get("fg_pct")), "fg3_pct": num(c.get("fg3_pct")), "ws": num(c.get("ws")),
            "ws48": num(c.get("ws_per_48")), "bpm": num(c.get("bpm")), "vorp": num(c.get("vorp")),
        })
    return out


SLOT_WORDS = ("rookie scale", "scale", "1st year", "year 1", "first year", "salary", "value")


def parse_spotrac_slots(html, year):
    """(pick -> first-year slot), and the headings seen, from a Spotrac draft-contracts page"""
    slots, heads = {}, []
    for t in S.tables(html or ""):
        rows = t["rows"]
        if len(rows) < 5:
            continue
        head = [c["t"].lower() for c in rows[0]]
        heads.append(" | ".join(c["t"] for c in rows[0]))
        pc = next((i for i, h in enumerate(head) if h in ("pick", "pk", "#", "overall") or h.startswith("pick")), None)
        mc = next((i for w in SLOT_WORDS for i, h in enumerate(head) if w in h), None)
        if pc is None or mc is None:
            continue
        for r in rows[1:]:
            if len(r) > max(pc, mc):
                p = re.search(r"\d+", r[pc]["t"])
                v = S.money(r[mc]["t"])
                if p and v:
                    slots.setdefault(int(p.group(0)), v)
    return slots, heads


def cmd_build(a):
    import parse_assists as PA
    con = PA.connect()
    names, bref, played = S.registry(con)
    rows, shown = [], 0
    ddir = os.path.join(S.CACHE, "bbref_draft")
    for f in sorted(os.listdir(ddir)) if os.path.isdir(ddir) else []:
        y = int(f[:-8])
        picks = parse_bbref(S.cached("bbref_draft", f[:-8]) or "", y)
        slots, heads = parse_spotrac_slots(S.cached("spotrac_draft", str(y)) or "", y) if y >= 2011 else ({}, [])
        if heads and shown < 2:
            print("  Spotrac %d headings: %s" % (y, " || ".join(heads[:3])))
            shown += 1
        for p in picks:
            pid = bref.get(p["bbref_id"])
            how = "bbref" if pid else None
            if not pid:
                pid, how = S.resolve(names, played, p["name"], p["team"], ["%d-%s" % (y, str(y + 1)[2:])], S.BY_SURNAME)
            p.update(player_id=pid, match=how, slot=slots.get(p["pick"]))
            rows.append(p)
    n = len(rows)
    m = sum(1 for r in rows if r["player_id"])
    sl = sum(1 for r in rows if r["slot"])
    print("  %d drafts · %d picks · %d tied to the registry (%.1f%%) · %d with a Spotrac slot"
          % (len({r["year"] for r in rows}), n, m, 100.0 * m / max(1, n), sl))
    with tempfile.TemporaryDirectory() as tmp:
        p = os.path.join(tmp, "history.parquet")
        S.write(con, rows, p)
        if a.no_upload:
            for r in [r for r in rows if not r["player_id"]][:15]:
                print("    unmatched: %d #%d %s (%s)" % (r["year"], r["pick"], r["name"], r["bbref_id"]))
            return
        env = PA.load_env()
        PA.s3c(env).upload_file(p, env["R2_BUCKET_NAME"], "v2/draft/history.parquet")
        print("  uploaded v2/draft/history.parquet")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["fetch", "build"])
    ap.add_argument("--years", default="1996:2026")
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--no-upload", action="store_true")
    a = ap.parse_args()
    cmd_fetch(a) if a.cmd == "fetch" else cmd_build(a)


if __name__ == "__main__":
    main()
