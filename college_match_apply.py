#!/usr/bin/env python3
"""
college_match_apply.py — carries out the college matching, in two stages, each
previewed first, backed up, logged and undoable.

  onfile    merge players on file who were entered twice (same birthdate, or
            your Y in review.csv). Run this first: until each pair is one
            player, a college player can't tell which to join.
  college   undo the wrong links, merge college-only duplicates, link the
            players waiting in the Review tool, and create college-only
            players for the rest — automatic decisions plus your Y/N rows in
            review.csv. Then the college files rebuild under the right ids.

Every decision is recomputed from the database as it stands at the moment of
running (by college_match_dryrun.py's rules); your review.csv decisions are
matched to those rows by ESPN id and player id.

PREVIEW (the default) changes nothing anywhere. It works on a temporary copy of
the database: it runs every change for real inside a transaction, counts what
moved table by table, then throws the copy away. That proves the changes work
on your DuckDB before anything real is touched. The full list of actions goes
to ~/Desktop/college_match/apply_preview_<stage>.txt.

--go does it for real:
  1. takes the nightly's lock on R2 (no nightly can run until it's released)
  2. pulls the database, and copies it to v2/review/apply/<run>/boxandone.duckdb
  3. applies every change in one transaction: all of it, or none of it
  4. pushes the database back, releases the lock
  5. saves, then removes, R2 files and Supabase player rows of retired ids
  6. rebuilds the affected files (G League logs; or the college files)
  7. writes the log: v2/review/apply/<run>/log.json and ~/Desktop/college_match/

restore --run <run> puts the database, the R2 files and the Supabase rows back
exactly as they were before that run. It refuses if a nightly has pushed the
database since (that night's work would be lost); --force overrides.

    python3 college_match_apply.py onfile            # preview
    python3 college_match_apply.py onfile --go
    python3 college_match_dryrun.py                  # recompute after the merges
    python3 college_match_apply.py college           # preview
    python3 college_match_apply.py college --go
    python3 college_match_apply.py restore --run 20261225-153000-onfile
"""
import argparse
import csv
import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timezone

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
sys.path.insert(0, HOME)
import college_match_dryrun as D   # noqa: E402
import ingest_college as IC        # noqa: E402

DESK = os.environ.get("MATCH_OUT", os.path.expanduser("~/Desktop/college_match"))
RUNS = "v2/review/apply"
DB_KEY = "v2/db/boxandone.duckdb"
ACTOR = "college_match"
ID_COLS = ("player_id", "proposed_player_id", "linked_player", "primary_player", "assist_player_id")
SKIP_TABLES = {"players", "player_merges"}


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def say(*a):
    print("  " + " ".join(str(x) for x in a))


def real_nba(x):
    try:
        return 0 < int(x["nba_id"]) < 10000000
    except (TypeError, ValueError, KeyError):
        return False


def read_review():
    path = os.path.join(DESK, D.REVIEW_FILE)
    out = {}
    if not os.path.exists(path):
        return out
    for r in csv.DictReader(open(path, encoding="utf-8-sig")):
        d = (r.get("decision") or "").strip().upper()[:1]
        if d in ("Y", "N"):
            out[D.review_key(r)] = d
    return out


def rkey(kind, espn_id="", player_id="", other_id=""):
    return D.review_key({"kind": kind, "espn_id": espn_id or "", "player_id": player_id or "", "other_id": other_id or ""})


def env():
    e = dict(os.environ)
    p = os.path.join(HOME, ".env")
    if os.path.exists(p):
        for line in open(p):
            m = re.match(r"\s*([A-Z0-9_]+)\s*=\s*(.*)\s*$", line)
            if m and m.group(1) not in e:
                e[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    return e


# ---------------------------------------------------------------------------
# planning: what to do, from the dry run's rules and your review.csv
# ---------------------------------------------------------------------------

def survivor_of(a, b):
    """The record that stays: a real NBA.com id, then Basketball Reference's seed, then a birthdate."""
    score = lambda x: (real_nba(x) * 4 + (x.get("created_by") == "seed_bbref") * 2 + bool(x.get("dob")))
    sa, sb = score(a), score(b)
    if sa != sb:
        return (a, b) if sa > sb else (b, a)
    return (a, b) if a["pid"] < b["pid"] else (b, a)


NBA_SAFE_FILES = ("college.parquet", "injuries.parquet")
BOOKKEEPING = {"player_aliases", "player_identifiers", "player_bio", "staging_players", "staging_queue"}


def anchors(db_path, s3, bucket, pids):
    """What each record carries that a merge can't move: NBA box-score rows (the 29
    archived seasons on R2 hold the id too), NBA files on R2, or scouting rows in
    Supabase. A record with any of these must be the one that stays."""
    import duckdb
    out = {p: {"anchor": [], "rows": 0} for p in pids}
    if not pids:
        return out
    con = duckdb.connect(db_path, read_only=True)
    cols = con.execute("""
        SELECT c.table_name, c.column_name FROM information_schema.columns c
        JOIN information_schema.tables t ON t.table_name = c.table_name AND t.table_schema = c.table_schema
        WHERE c.table_schema = 'main' AND t.table_type = 'BASE TABLE' AND c.data_type = 'VARCHAR'
          AND c.column_name IN %s""" % (ID_COLS,)).fetchall()
    for t, c in cols:
        if t in SKIP_TABLES or t in BOOKKEEPING:
            continue
        for pid, n in con.execute('SELECT "%s", COUNT(*) FROM "%s" WHERE "%s" IN (SELECT unnest(?::VARCHAR[])) GROUP BY 1'
                                  % (c, t, c), [sorted(pids)]).fetchall():
            out[pid]["rows"] += n
            if t == "player_game_box":
                out[pid]["anchor"].append("%d NBA box-score rows" % n)
    con.close()
    for pid in pids:
        files = [k.rsplit("/", 1)[-1] for k in r2_keys_for(s3, bucket, pid) if k.startswith("v2/players/")]
        nba = [f for f in files if f not in NBA_SAFE_FILES]
        if nba:
            out[pid]["anchor"].append("NBA files on R2 (%s)" % ", ".join(sorted(nba)))
    try:
        spec = supabase("GET", "")
        if spec:
            for t, d in (spec.get("definitions") or {}).items():
                if t in ("players", "position_unset") or "player_id" not in (d.get("properties") or {}):
                    continue
                try:
                    rows = supabase("GET", "%s?select=player_id&player_id=in.(%s)" % (t, ",".join(sorted(pids)))) or []
                except Exception:
                    continue
                for pid, n in Counter(r["player_id"] for r in rows).items():
                    out[pid]["anchor"].append("%d Supabase %s rows" % (n, t))
    except Exception as e:
        for pid in pids:
            out[pid]["anchor"].append("Supabase unreadable (%s) — treated as held" % str(e)[:40])
    return out


def plan_onfile(onfile, review, weight=None):
    merges, notes = [], []
    taken = set()
    for p in D.onfile_duplicates(onfile):
        a, b = onfile[p["player_a"]], onfile[p["player_b"]]
        dec = review.get(rkey("entered twice", "", a["pid"], b["pid"]))
        auto = p["evidence"] in ("same NBA.com id", "same birthdate")
        if dec == "N" or not (auto or dec == "Y"):
            continue
        wa = (weight or {}).get(a["pid"], {"anchor": [], "rows": 0})
        wb = (weight or {}).get(b["pid"], {"anchor": [], "rows": 0})
        if wa["anchor"] and wb["anchor"]:
            notes.append("%s / %s %s: both records carry history (%s | %s) — left for a hand merge"
                         % (a["pid"], b["pid"], a["name"], "; ".join(wa["anchor"]), "; ".join(wb["anchor"])))
            continue
        if wa["anchor"] or wb["anchor"]:
            keep, drop = (a, b) if wa["anchor"] else (b, a)
            why_keep = "; ".join((wa if wa["anchor"] else wb)["anchor"])
        elif wa["rows"] != wb["rows"]:
            keep, drop = (a, b) if wa["rows"] > wb["rows"] else (b, a)
            why_keep = "%d data rows vs %d" % (max(wa["rows"], wb["rows"]), min(wa["rows"], wb["rows"]))
        else:
            keep, drop = survivor_of(a, b)
            why_keep = "NBA.com id" if real_nba(keep) else "older record"
        if keep["pid"] in taken or drop["pid"] in taken:
            notes.append("skipped %s / %s: one of them is already in another merge this run" % (keep["pid"], drop["pid"]))
            continue
        taken |= {keep["pid"], drop["pid"]}
        merges.append({"merged": drop["pid"], "survivor": keep["pid"], "name": keep["name"],
                       "why": p["evidence"] if auto else "reviewed: Y", "keep_because": why_keep})
    return {"merges": merges, "notes": notes}


def plan_college(onfile, college, review):
    existing, staged, dups, conflicts = D.run(onfile, college)
    unlinks, merges, links, creates, notes = [], [], [], [], []

    for r in existing:
        if r["decision"] == "CONTRADICTED":
            if review.get(rkey("contradicted link", r["espn_id"], r["player_id"])) != "Y":
                unlinks.append(r)
        elif r["decision"] == "DOUBTFUL":
            if review.get(rkey("doubtful link", r["espn_id"], r["player_id"])) == "N":
                unlinks.append(r)

    by = defaultdict(list)
    for r in staged:
        by[r["espn_id"]].append(r)
    for eid, rows in by.items():
        autos = [r for r in rows if r["decision"].startswith("AUTO")]
        new = [r for r in rows if r["decision"] == "NEW"]
        rev = [r for r in rows if r["decision"] == "REVIEW"]
        yes = [r for r in rev if review.get(rkey("waiting", eid, r["player_id"])) == "Y"]
        no = [r for r in rev if review.get(rkey("waiting", eid, r["player_id"])) == "N"]
        if autos and not rev and len(autos) == 1:
            links.append(autos[0])
        elif new and not autos and not rev:
            creates.append(new[0])
        elif rev and not autos:
            if len(yes) == 1:
                links.append(yes[0])
            elif len(yes) > 1:
                notes.append("ESPN %s %s: Y on %d players — left in the Review tool" % (eid, rows[0]["espn_name"], len(yes)))
            elif len(no) == len(rev):
                creates.append(dict(rev[0], player_id=""))
        elif autos and rev:
            notes.append("ESPN %s %s: an automatic match and a review row at once — left for review" % (eid, rows[0]["espn_name"]))

    byc = defaultdict(list)
    for r in dups:
        byc[r["espn_id"]].append(r)
    for eid, rows in byc.items():
        autos = [r for r in rows if r["decision"].startswith("AUTO")]
        yes = [r for r in rows if r["decision"] == "REVIEW" and review.get(rkey("duplicate", eid, r["player_id"])) == "Y"]
        pick = autos if autos else yes
        if len(pick) == 1:
            merges.append(pick[0])
        elif len(pick) > 1:
            notes.append("college player %s (ESPN %s): fits %d players on file — skipped" % (rows[0]["espn_name"], eid, len(pick)))

    # one player on file takes at most one new college career per run; anything else waits
    gain = Counter(r["player_id"] for r in links + merges)
    keep = lambda r: gain[r["player_id"]] == 1
    for r in links + merges:
        if not keep(r):
            notes.append("%s %s: would receive %d college careers at once — skipped" % (r["player_id"], r["name_on_file"], gain[r["player_id"]]))
    links = [r for r in links if keep(r)]
    merges = [r for r in merges if keep(r)]
    return {"unlinks": unlinks, "merges": merges, "links": links, "creates": creates, "notes": notes}


# ---------------------------------------------------------------------------
# doing it: every change inside one transaction on a DuckDB connection
# ---------------------------------------------------------------------------

class Writer:
    def __init__(self, con, next_ids):
        self.con, self.next_ids = con, next_ids
        self.actions, self.moved = [], Counter()
        self.cols = con.execute("""
            SELECT c.table_name, c.column_name FROM information_schema.columns c
            JOIN information_schema.tables t ON t.table_name = c.table_name AND t.table_schema = c.table_schema
            WHERE c.table_schema = 'main' AND t.table_type = 'BASE TABLE' AND c.data_type = 'VARCHAR'
              AND c.column_name IN %s""" % (ID_COLS,)).fetchall()
        self.cols = [(t, c) for t, c in self.cols if t not in SKIP_TABLES]
        self.keys = defaultdict(list)    # table -> [key column lists]
        for t, cols in con.execute("SELECT table_name, constraint_column_names FROM duckdb_constraints() "
                                   "WHERE constraint_type IN ('PRIMARY KEY', 'UNIQUE')").fetchall():
            self.keys[t].append(list(cols or []))

    def q(self, sql, args=None):
        return self.con.execute(sql, args or [])

    def move_refs(self, old, new):
        """Every row that points at old points at new instead. Where new already has
        the same row (a key that would collide), old's copy is dropped."""
        for t, c in self.cols:
            n = self.q('SELECT COUNT(*) FROM "%s" WHERE "%s" = ?' % (t, c), [old]).fetchone()[0]
            if not n:
                continue
            for kc in self.keys.get(t, []):
                if c in kc:
                    other = [k for k in kc if k != c]
                    if other:
                        match = " AND ".join('x."%s" IS NOT DISTINCT FROM "%s"."%s"' % (k, t, k) for k in other)
                        self.q('DELETE FROM "%s" WHERE "%s" = ? AND EXISTS (SELECT 1 FROM "%s" x WHERE x."%s" = ? AND %s)'
                               % (t, c, t, c, match), [old, new])
                    else:
                        self.q('DELETE FROM "%s" WHERE "%s" = ? AND EXISTS (SELECT 1 FROM "%s" x WHERE x."%s" = ?)'
                               % (t, c, t, c), [old, new])
            self.q('UPDATE "%s" SET "%s" = ? WHERE "%s" = ?' % (t, c, c), [new, old])
            self.moved["%s.%s" % (t, c)] += n

    def retire(self, old, new, reason):
        # the player row itself goes in a second transaction: DuckDB won't delete a
        # row whose references were moved earlier in the same transaction
        self.move_refs(old, new)
        self.q("INSERT INTO player_merges (merged_id, survivor_id, actor, reason) VALUES (?, ?, ?, ?)",
               [old, new, ACTOR, reason])
        self.actions.append({"do": "merge", "merged": old, "survivor": new, "reason": reason})

    def espn_owner(self, eid):
        r = self.q("SELECT player_id FROM player_identifiers WHERE source = 'espn' AND source_id = ?", [eid]).fetchone()
        return r[0] if r else None

    def link(self, eid, pid, why):
        owner = self.espn_owner(eid)
        if owner:
            return "ESPN %s already belongs to %s" % (eid, owner)
        if not self.q("SELECT 1 FROM players WHERE player_id = ?", [pid]).fetchone():
            return "%s is no longer on file" % pid
        self.q("INSERT INTO player_identifiers (source, source_id, player_id, linked_by, provenance) "
               "VALUES ('espn', ?, ?, ?, 'derived')", [eid, pid, ACTOR])
        self.q("UPDATE staging_players SET match_status = 'approved', proposed_player_id = ?, "
               "resolved_at = current_timestamp, resolved_by = ? "
               "WHERE source = 'espn' AND source_id = ? AND match_status = 'pending'", [pid, ACTOR, eid])
        self.actions.append({"do": "link", "espn_id": eid, "player_id": pid, "why": why})

    def create(self, eid, name, why):
        owner = self.espn_owner(eid)
        if owner:
            return "ESPN %s already belongs to %s" % (eid, owner)
        pid = self.next_ids(self.con, 1)[0]
        n = IC.norm(name)
        self.q("""INSERT INTO players (player_id, full_name, display_name, name_normalized, birthdate, birthdate_status,
                      status, provenance, created_at, updated_at, created_by)
                  VALUES (?, ?, ?, ?, NULL, 'missing', 'active', 'scraped', current_timestamp, current_timestamp,
                          'ingest_college')""", [pid, name, name, n])
        self.q("INSERT INTO player_identifiers (source, source_id, player_id, linked_by, provenance) "
               "VALUES ('espn', ?, ?, ?, 'derived')", [eid, pid, ACTOR])
        self.q("INSERT INTO player_aliases (player_id, alias, alias_normalized, source, first_seen) "
               "VALUES (?, ?, ?, 'espn', current_timestamp) ON CONFLICT DO NOTHING", [pid, name, n])
        self.q("UPDATE staging_players SET match_status = 'rejected', resolved_at = current_timestamp, resolved_by = ? "
               "WHERE source = 'espn' AND source_id = ? AND match_status = 'pending'", [ACTOR, eid])
        self.actions.append({"do": "create", "espn_id": eid, "player_id": pid, "name": name, "why": why})
        return None

    def unlink(self, eid, pid, name, why):
        if self.espn_owner(eid) != pid:
            return "ESPN %s is no longer linked to %s" % (eid, pid)
        self.q("DELETE FROM player_identifiers WHERE source = 'espn' AND source_id = ? AND player_id = ?", [eid, pid])
        left = self.q("SELECT COUNT(*) FROM player_identifiers WHERE source = 'espn' AND player_id = ?", [pid]).fetchone()[0]
        if not left:   # his Barttorvik bio came from the wrong college player
            self.q("DELETE FROM player_bio WHERE player_id = ? AND source = 'barttorvik'", [pid])
        self.actions.append({"do": "unlink", "espn_id": eid, "player_id": pid, "why": why, "espn_left": left})
        return self.create(eid, name, "his own college player after the wrong link to %s was undone" % pid)


def execute(con, next_ids, stage, plan):
    w = Writer(con, next_ids)
    skipped = []
    con.execute("BEGIN TRANSACTION")
    try:
        if stage == "onfile":
            for m in plan["merges"]:
                w.retire(m["merged"], m["survivor"], "entered twice (%s)" % m["why"])
        else:
            for r in plan["unlinks"]:
                err = w.unlink(r["espn_id"], r["player_id"], r["espn_name"],
                               r["contradictions"] or r["doubts"] or "reviewed: N")
                if err:
                    skipped.append(err)
            for r in plan["merges"]:
                if w.q("SELECT 1 FROM players WHERE player_id = ?", [r["college_player_id"]]).fetchone():
                    w.retire(r["college_player_id"], r["player_id"],
                             "college-only duplicate of %s (%s)" % (r["player_id"], r["decision"]))
                else:
                    skipped.append("%s no longer on file" % r["college_player_id"])
            for r in plan["links"]:
                err = w.link(r["espn_id"], r["player_id"], r["decision"])
                if err:
                    skipped.append(err)
            for r in plan["creates"]:
                err = w.create(r["espn_id"], r["espn_name"], "no one on file is him (%s)" % (
                    r["contradictions"] or "no namesake fits" if r["decision"] == "NEW" else "reviewed: N"))
                if err:
                    skipped.append(err)
        # nothing may be left pointing at a retired player
        retired = [a["merged"] for a in w.actions if a["do"] == "merge"]
        for t, c in w.cols:
            for pid in retired:
                n = con.execute('SELECT COUNT(*) FROM "%s" WHERE "%s" = ?' % (t, c), [pid]).fetchone()[0]
                if n:
                    raise RuntimeError("%s.%s still holds %d rows for retired %s" % (t, c, n, pid))
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    # second transaction: the retired player rows themselves, now that nothing points at them
    if retired:
        con.execute("BEGIN TRANSACTION")
        try:
            con.execute("DELETE FROM players WHERE player_id IN (SELECT unnest(?::VARCHAR[]))", [retired])
            con.execute("COMMIT")
        except Exception as e:
            con.execute("ROLLBACK")
            raise RuntimeError("every reference moved, but the retired player rows couldn't be deleted (%s). "
                               "Nothing is broken — they're orphans with nothing pointing at them. Send me this." % e)
    return w, skipped


# ---------------------------------------------------------------------------
# R2 files and Supabase rows of retired ids: saved, then removed
# ---------------------------------------------------------------------------

def r2_keys_for(s3, bucket, pid):
    out = []
    for prefix in ("v2/players/%s/" % pid, "v2/gleague/players/%s/" % pid):
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
            out += [o["Key"] for o in page.get("Contents", [])]
    return out


def stash_and_remove(s3, bucket, run, keys):
    for k in keys:
        s3.copy_object(Bucket=bucket, CopySource={"Bucket": bucket, "Key": k}, Key="%s/%s/files/%s" % (RUNS, run, k))
        s3.delete_object(Bucket=bucket, Key=k)


def supabase(method, path, body=None):
    e = env()
    url = e.get("SUPABASE_URL") or e.get("VITE_SUPABASE_URL")
    key = e.get("SUPABASE_SERVICE_ROLE_KEY") or e.get("SUPABASE_SERVICE_KEY") or e.get("SUPABASE_KEY")
    if not (url and key):
        return None
    req = urllib.request.Request(url.rstrip("/") + "/rest/v1/" + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"apikey": key, "Authorization": "Bearer " + key,
                                          "Content-Type": "application/json",
                                          "Prefer": "return=representation,resolution=merge-duplicates"})
    with urllib.request.urlopen(req, timeout=60) as r:
        raw = r.read()
        return json.loads(raw) if raw else []


def supabase_retire(s3, bucket, run, ids):
    """Supabase's copy of the player list keeps rows for retired ids: save them, then
    delete them, but only where no scouting row points at them."""
    if not ids:
        return 0, []
    spec = supabase("GET", "")
    if spec is None:
        return 0, ["no Supabase URL/service key — Supabase rows left as they are"]
    tables = {t: [c for c in (d.get("properties") or {}) if c == "player_id"]
              for t, d in (spec.get("definitions") or {}).items()}
    busy = set()
    for t, cs in tables.items():
        if t in ("players", "position_unset") or not cs:
            continue
        for i in range(0, len(ids), 100):
            try:
                for r in supabase("GET", "%s?select=player_id&player_id=in.(%s)" % (t, ",".join(ids[i:i + 100]))) or []:
                    busy.add(r["player_id"])
            except Exception:
                pass          # a view that can't be filtered: nothing written lives there
    free = [p for p in ids if p not in busy]
    saved = []
    for i in range(0, len(free), 100):
        saved += supabase("GET", "players?player_id=in.(%s)" % ",".join(free[i:i + 100])) or []
    s3.put_object(Bucket=bucket, Key="%s/%s/supabase_players.json" % (RUNS, run), Body=json.dumps(saved, default=str).encode())
    for i in range(0, len(free), 100):
        supabase("DELETE", "players?player_id=in.(%s)" % ",".join(free[i:i + 100]))
    return len(saved), ["%s kept in Supabase: a scouting row points at it" % p for p in sorted(busy)]


# ---------------------------------------------------------------------------
# preview, go, restore
# ---------------------------------------------------------------------------

def strict_resolve_in_place():
    return "STRICT: a shared name is never linked here" in open(os.path.join(HOME, "ingest_college.py")).read()


def evaluate(tmp):
    data = D.load(tmp)
    return D.build(*data)


def make_plan(stage, tmp, review, s3, bucket):
    onfile, college = evaluate(tmp)
    if stage == "college":
        return plan_college(onfile, college, review)
    pairs = D.onfile_duplicates(onfile)
    ids = {p["player_a"] for p in pairs} | {p["player_b"] for p in pairs}
    return plan_onfile(onfile, review, anchors(os.path.join(tmp, "db.duckdb"), s3, bucket, ids))


def report(stage, plan, w, skipped, path, extra=()):
    lines = ["COLLEGE MATCHING — %s, %s" % (stage.upper(), datetime.now().strftime("%Y-%m-%d %H:%M")), ""]
    if stage == "onfile":
        lines.append("Players entered twice, merged: %d" % len(plan["merges"]))
        for m in plan["merges"]:
            lines.append("   %s  ->  %s  %s   (%s; keeps %s: %s)" % (m["merged"], m["survivor"], m["name"], m["why"],
                                                                    m["survivor"], m.get("keep_because", "")))
    else:
        lines += ["Wrong links undone:        %d" % len(plan["unlinks"]),
                  "College-only merged:       %d" % len(plan["merges"]),
                  "Linked to a player on file:%d" % len(plan["links"]),
                  "New college-only players:  %d" % len(plan["creates"]), ""]
        for title, lst, f in (("UNDONE", plan["unlinks"], lambda r: "%s %s  x  ESPN %s %s (%s) — %s" % (
                                  r["player_id"], r["name_on_file"], r["espn_id"], r["espn_name"], r["espn_teams"],
                                  r["contradictions"] or r["doubts"] or "reviewed")),
                              ("MERGED", plan["merges"], lambda r: "%s %s  <-  %s %s (%s) [%s]" % (
                                  r["player_id"], r["name_on_file"], r["college_player_id"], r["espn_name"], r["espn_teams"], r["decision"])),
                              ("LINKED", plan["links"], lambda r: "%s %s  <-  ESPN %s %s (%s %s) [%s]" % (
                                  r["player_id"], r["name_on_file"], r["espn_id"], r["espn_name"], r["espn_teams"],
                                  r["college_seasons"], r["decision"])),
                              ("CREATED", plan["creates"], lambda r: "ESPN %s %s (%s %s)" % (
                                  r["espn_id"], r["espn_name"], r["espn_teams"], r["college_seasons"]))):
            lines.append("%s (%d)" % (title, len(lst)))
            lines += ["   " + f(r) for r in lst]
            lines.append("")
    if w:
        lines += ["", "Rows moved, table by table:"] + ["   %-40s %d" % kv for kv in sorted(w.moved.items())]
    lines += ["", "Skipped (%d):" % (len(skipped) + len(plan["notes"]))] + ["   " + x for x in plan["notes"] + skipped]
    lines += list(extra)
    open(path, "w").write("\n".join(lines) + "\n")
    return lines


def cmd_stage(stage, go):
    import duckdb
    if stage == "college" and not strict_resolve_in_place():
        sys.exit("  ingest_college.py still links by name — run patch_college_resolve_strict.py first")
    os.makedirs(DESK, exist_ok=True)
    review = read_review()
    say("review.csv: %d decisions read" % len(review))
    import ingest_rosters as R
    s3, bucket = IC.s3c()

    if not go:
        with tempfile.TemporaryDirectory() as tmp:
            plan = make_plan(stage, tmp, review, s3, bucket)
            scratch = os.path.join(tmp, "rehearsal.duckdb")
            shutil.copy(os.path.join(tmp, "db.duckdb"), scratch)      # the copy the plan was made from
            con = duckdb.connect(scratch)
            w, skipped = execute(con, R.next_ids, stage, plan)       # for real, on a throwaway copy
            con.close()
        path = os.path.join(DESK, "apply_preview_%s.txt" % stage)
        lines = report(stage, plan, w, skipped, path, ["", "PREVIEW: rehearsed on a throwaway copy (DuckDB %s) — "
                                                       "nothing was changed." % duckdb.__version__])
        print("\n".join(lines[:16]))
        say("…full list in %s" % path)
        say("to do it for real:  python3 college_match_apply.py %s --go" % stage)
        return

    import nightly2 as N
    log = N.Log()
    run = "%s-%s" % (datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S"), stage)
    if not N.acquire_lock(s3, bucket, log):
        sys.exit("  another run holds the database lock — try again when it finishes")
    retired, survivors, extra = [], set(), []
    try:
        if not N.pull_db(s3, bucket, log):
            sys.exit("  could not pull the database")
        s3.copy_object(Bucket=bucket, CopySource={"Bucket": bucket, "Key": DB_KEY}, Key="%s/%s/boxandone.duckdb" % (RUNS, run))
        say("backup: %s/%s/boxandone.duckdb" % (RUNS, run))
        with tempfile.TemporaryDirectory() as tmp:
            plan = make_plan(stage, tmp, review, s3, bucket)
        con = duckdb.connect(N.DB_PATH)
        w, skipped = execute(con, R.next_ids, stage, plan)
        retired = [a["merged"] for a in w.actions if a["do"] == "merge"]
        survivors = {a["survivor"] for a in w.actions if a["do"] == "merge"}
        unlinked = [a["player_id"] for a in w.actions if a["do"] == "unlink" and not a["espn_left"]]
        if stage == "onfile":
            import ingest_gleague as G
            seasons = [r[0] for r in con.execute(
                "SELECT DISTINCT season FROM gl_player_game WHERE player_id IN (SELECT unnest(?::VARCHAR[])) ORDER BY 1",
                [sorted(survivors)]).fetchall()] if survivors else []
            for s in seasons:
                G.cmd_export(con, s, s3, bucket, players=[])
            if survivors:
                G.export_players(con, sorted(survivors), s3, bucket)
            extra.append("G League files rebuilt: %d seasons, %d players" % (len(seasons), len(survivors)))
        con.close()
        if stage == "college":
            # the college player list (ESPN id -> player id) and anyone new, under the strict rule
            IC.cmd_resolve(IC.seasons_from("2008-09:%s" % IC.current_season()))
        N.push_db(s3, bucket, log)
        pushed = s3.head_object(Bucket=bucket, Key=DB_KEY)["LastModified"].isoformat()
    finally:
        N.release_lock(s3, bucket)
    say("database pushed, lock released")

    def save_meta(keys_removed):
        meta = {"run": run, "stage": stage, "db_pushed_at": pushed, "actions": w.actions, "moved": dict(w.moved),
                "skipped": skipped + plan["notes"], "retired": retired, "r2_removed": keys_removed}
        body = json.dumps(meta, indent=1, default=str)
        s3.put_object(Bucket=bucket, Key="%s/%s/log.json" % (RUNS, run), Body=body.encode())
        open(os.path.join(DESK, "apply_%s.json" % run), "w").write(body)

    save_meta([])            # written at once, so a restore works even if a later step fails
    keys = []
    for pid in retired + (unlinked if stage == "college" else []):
        keys += [k for k in r2_keys_for(s3, bucket, pid)
                 if (k.startswith("v2/gleague/") and pid in retired) or k.rsplit("/", 1)[-1] in
                 (NBA_SAFE_FILES if pid in retired else ("college.parquet",))]
    save_meta(keys)          # before removing anything: the restore knows what to put back
    stash_and_remove(s3, bucket, run, keys)
    n_sb, sb_notes = supabase_retire(s3, bucket, run, retired)
    extra += ["R2 files saved then removed: %d" % len(keys), "Supabase player rows saved then removed: %d" % n_sb] + sb_notes

    if stage == "college":
        say("rebuilding the college files (a few minutes)…")
        seasons = IC.seasons_from("2008-09:%s" % IC.current_season())
        IC.cmd_export(seasons)
        import subprocess
        for cmd in (["export_college_teams.py", "build", "--seasons", "2008-09:%s" % IC.current_season()],
                    ["ingest_torvik.py", "rematch"]):
            r = subprocess.run([sys.executable] + cmd, cwd=HOME)
            extra.append("%s: %s" % (" ".join(cmd), "ok" if r.returncode == 0 else "FAILED (exit %d) — run it by hand" % r.returncode))

    lines = report(stage, plan, w, skipped, os.path.join(DESK, "apply_%s.txt" % run),
                   [""] + extra + ["", "Run %s. To undo: python3 college_match_apply.py restore --run %s" % (run, run)])
    head = lines[:2] + ([l for l in lines if l.startswith(("Wrong", "College-only", "Linked", "New college"))]
                        if stage == "college" else [])
    print("\n".join(head + [""] + extra))
    say("full log: %s" % os.path.join(DESK, "apply_%s.txt" % run))
    say("to undo:  python3 college_match_apply.py restore --run %s" % run)


def cmd_restore(run, force):
    import nightly2 as N
    s3, bucket = IC.s3c()
    try:
        meta = json.loads(s3.get_object(Bucket=bucket, Key="%s/%s/log.json" % (RUNS, run))["Body"].read())
    except Exception:
        sys.exit("  no run %s on R2" % run)
    now = s3.head_object(Bucket=bucket, Key=DB_KEY)["LastModified"].isoformat()
    if now != meta["db_pushed_at"] and not force:
        sys.exit("  the database has been pushed since this run (%s, run pushed %s) — restoring would lose that work.\n"
                 "  Add --force to restore anyway." % (now, meta["db_pushed_at"]))
    log = N.Log()
    if not N.acquire_lock(s3, bucket, log):
        sys.exit("  another run holds the database lock — try again when it finishes")
    try:
        s3.copy_object(Bucket=bucket, CopySource={"Bucket": bucket, "Key": "%s/%s/boxandone.duckdb" % (RUNS, run)}, Key=DB_KEY)
        for k in meta.get("r2_removed", []):
            s3.copy_object(Bucket=bucket, CopySource={"Bucket": bucket, "Key": "%s/%s/files/%s" % (RUNS, run, k)}, Key=k)
        try:
            rows = json.loads(s3.get_object(Bucket=bucket, Key="%s/%s/supabase_players.json" % (RUNS, run))["Body"].read())
        except Exception:
            rows = []
        for i in range(0, len(rows), 200):
            supabase("POST", "players", rows[i:i + 200])
        if os.path.exists(N.DB_PATH):
            os.remove(N.DB_PATH)          # the next run pulls the restored copy
    finally:
        N.release_lock(s3, bucket)
    say("restored run %s: database, %d R2 files, %d Supabase rows" % (run, len(meta.get("r2_removed", [])), len(rows)))
    if meta["stage"] == "college":
        say("rebuild the college files:  python3 ingest_college.py export --seasons 2008-09:%s" % IC.current_season())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["onfile", "college", "restore"])
    ap.add_argument("--go", action="store_true")
    ap.add_argument("--run")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    if a.cmd == "restore":
        if not a.run:
            sys.exit("  restore needs --run <run id> (it's in the log's file name)")
        return cmd_restore(a.run, a.force)
    cmd_stage(a.cmd, a.go)


if __name__ == "__main__":
    main()
