#!/usr/bin/env python3
"""
ingest_salary.py — contracts, cap sheets and draft assets.

Sources
  Spotrac (2011-12 on)   team cap pages, one per team and season: the roster's
                         cap hits and contract types, cap holds (with Bird
                         status), exceptions (used on, expiry, remaining), the
                         league's cap, tax line and aprons, apron room, the
                         estimated tax bill. Player pages: every contract's
                         type, how it was signed (Bird rights, MLE, cap space,
                         rookie scale ...), value, guarantees, and for the
                         current one each season's cap hit, base, likely and
                         unlikely incentives, trade bonus, options and
                         deadlines; career cash by year.
  Basketball Reference   the salary cap back to 1984-85; team payrolls for
                         1996-97 to 2010-11, before Spotrac.
  RealGM                 every team's future draft picks, incoming and
                         outgoing, with protections and the trades behind them.

Spotrac answers only a Safari fingerprint (curl_cffi impersonate). Every page
is cached under data/salary_cache/, so a backfill can be re-parsed without
fetching again; --refresh fetches again.

    python3 ingest_salary.py fetch --seasons 2026-27            # team pages + their players
    python3 ingest_salary.py fetch --seasons 2011-12:2030-31    # backfill (long)
    python3 ingest_salary.py fetch-bbref                        # cap history + 1996-97..2010-11 payrolls
    python3 ingest_salary.py fetch-picks                        # RealGM future picks
    python3 ingest_salary.py build [--no-upload]                # parse the cache, write v2/salary/*

Writes v2/salary/{league, team_season, player_season, holds, exceptions,
contracts, contract_years, deadlines, earnings, picks}.parquet, and
v2/review/salary_unmatched.parquet for names it couldn't tie to a player.
"""
import argparse
import gzip
import html as htmllib
import json
import os
import re
import sys
import tempfile
import time
import unicodedata
from html.parser import HTMLParser

HOME = os.environ.get("BOXANDONE_HOME", os.path.expanduser("~/boxandone"))
sys.path.insert(0, HOME)
os.chdir(HOME)

CACHE = os.path.join(HOME, "data", "salary_cache")
SP = "https://www.spotrac.com"
BR = "https://www.basketball-reference.com"
RG = "https://basketball.realgm.com"
FINGERPRINTS = ("safari18_0", "safari17_0", "safari15_5")
SLEEP = {"spotrac": 3.0, "bbref": 3.6, "realgm": 3.0}

# Spotrac slug -> our abbreviation (NBA.com style)
SLUGS = {
    "atlanta-hawks": "ATL", "boston-celtics": "BOS", "brooklyn-nets": "BKN", "charlotte-hornets": "CHA",
    "chicago-bulls": "CHI", "cleveland-cavaliers": "CLE", "dallas-mavericks": "DAL", "denver-nuggets": "DEN",
    "detroit-pistons": "DET", "golden-state-warriors": "GSW", "houston-rockets": "HOU", "indiana-pacers": "IND",
    "la-clippers": "LAC", "los-angeles-lakers": "LAL", "memphis-grizzlies": "MEM", "miami-heat": "MIA",
    "milwaukee-bucks": "MIL", "minnesota-timberwolves": "MIN", "new-orleans-pelicans": "NOP", "new-york-knicks": "NYK",
    "oklahoma-city-thunder": "OKC", "orlando-magic": "ORL", "philadelphia-76ers": "PHI", "phoenix-suns": "PHX",
    "portland-trail-blazers": "POR", "sacramento-kings": "SAC", "san-antonio-spurs": "SAS", "toronto-raptors": "TOR",
    "utah-jazz": "UTA", "washington-wizards": "WAS",
}
# Basketball Reference codes, every era -> today's franchise
BREF = {"NJN": "BKN", "BRK": "BKN", "SEA": "OKC", "VAN": "MEM", "CHH": "CHA", "CHO": "CHA", "NOH": "NOP",
        "NOK": "NOP", "WSB": "WAS", "PHO": "PHX"}
REALGM_TEAMS = {"Atlanta": "ATL", "Boston": "BOS", "Brooklyn": "BKN", "Charlotte": "CHA", "Chicago": "CHI",
                "Cleveland": "CLE", "Dallas": "DAL", "Denver": "DEN", "Detroit": "DET", "Golden State": "GSW",
                "Houston": "HOU", "Indiana": "IND", "L.A. Clippers": "LAC", "LA Clippers": "LAC", "L.A. Lakers": "LAL", "Los Angeles Clippers": "LAC",
                "Los Angeles Lakers": "LAL", "Memphis": "MEM", "Miami": "MIA", "Milwaukee": "MIL", "Minnesota": "MIN",
                "New Orleans": "NOP", "New York": "NYK", "Oklahoma City": "OKC", "Orlando": "ORL", "Philadelphia": "PHI",
                "Phoenix": "PHX", "Portland": "POR", "Sacramento": "SAC", "San Antonio": "SAS", "Toronto": "TOR",
                "Utah": "UTA", "Washington": "WAS"}


# ---------------------------------------------------------------- fetching

def cache_path(kind, key):
    return os.path.join(CACHE, kind, re.sub(r"[^A-Za-z0-9_.-]+", "_", key) + ".html.gz")


def cached(kind, key):
    p = cache_path(kind, key)
    if os.path.exists(p):
        with gzip.open(p, "rt", encoding="utf-8") as f:
            return f.read()
    return None


_last = {}


def fetch(site, url, kind, key, refresh=False):
    if not refresh:
        h = cached(kind, key)
        if h is not None:
            return h
    from curl_cffi import requests as cr
    wait = SLEEP[site] - (time.time() - _last.get(site, 0))
    if wait > 0:
        time.sleep(wait)
    imps = FINGERPRINTS if site == "spotrac" else ("chrome",)
    for attempt in range(3):
        for imp in imps:
            try:
                r = cr.get(url, impersonate=imp, timeout=45, headers={"Accept": "text/html,application/xhtml+xml"})
            except Exception as e:
                print("    %s: %s" % (url, str(e)[:70]))
                continue
            _last[site] = time.time()
            if r.status_code == 200 and "Update Your Browser" not in r.text[:3000]:
                p = cache_path(kind, key)
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with gzip.open(p, "wt", encoding="utf-8") as f:
                    f.write(r.text)
                return r.text
            if r.status_code == 404:
                return None
            if r.status_code == 429:
                time.sleep(60)
        time.sleep(8 * (attempt + 1))
    print("    gave up: %s" % url)
    return None


def season_list(spec):
    """'2026-27' | '2011-12:2030-31' | 'a,b,c' -> ['2011-12', ...]"""
    out = []
    for part in spec.split(","):
        if ":" in part:
            a, b = part.split(":")
            for y in range(int(a[:4]), int(b[:4]) + 1):
                out.append("%d-%s" % (y, str(y + 1)[2:]))
        else:
            out.append(part)
    return out


def year_of(season):
    return int(season[:4])


# ---------------------------------------------------------------- parsing helpers

class Tables(HTMLParser):
    """Every top-level <table>: rows of cells {t: text, sort: data-sort, href, csv: data-append-csv}."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables, self.cur, self.row, self.cell, self.depth, self.in_a = [], None, None, None, 0, False

    def handle_starttag(self, tag, a):
        a = dict(a)
        if tag == "table":
            self.depth += 1
            if self.depth == 1:
                self.cur = {"attrs": a, "rows": []}
        if self.cur is None:
            return
        if tag == "tr":
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell = {"t": "", "sort": a.get("data-sort") or a.get("csk"), "href": None,
                         "csv": a.get("data-append-csv"), "cls": a.get("class") or "", "a": "", "title": None}
        elif tag == "a" and self.cell is not None and not self.cell["href"]:
            self.cell["href"] = a.get("href")
            self.cell["title"] = a.get("title")
            self.in_a = True

    def handle_endtag(self, tag):
        if tag == "a":
            self.in_a = False
        if tag in ("td", "th") and self.cell is not None:
            self.cell["t"] = re.sub(r"\s+", " ", self.cell["t"]).strip()
            self.row.append(self.cell)
            self.cell = None
        elif tag == "tr" and self.row is not None and self.cur is not None:
            self.cur["rows"].append(self.row)
            self.row = None
        elif tag == "table":
            if self.depth == 1 and self.cur:
                self.tables.append(self.cur)
                self.cur = None
            self.depth -= 1

    def handle_data(self, d):
        if self.cell is not None:
            self.cell["t"] += d
            if self.in_a:
                self.cell["a"] += d


def tables(html):
    p = Tables()
    p.feed(html)
    return p.tables


def text(html):
    s = re.sub(r"(?is)<(script|style|svg|noscript)\b.*?</\1>", " ", html)
    t = htmllib.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " | ", s)))
    return re.sub(r"(\|\s*)+", "| ", t)


def money(s):
    if s is None:
        return None
    s = str(s).strip()
    m = re.match(r"^(-)?\$?\s*([\d,]+(?:\.\d+)?)\s*([MK])?$", s.replace("−", "-"))
    if not m:
        return None
    v = float(m.group(2).replace(",", ""))
    v *= {"M": 1e6, "K": 1e3}.get(m.group(3), 1)
    return -v if m.group(1) else v


def pct(s):
    m = re.match(r"^\s*(-?[\d.]+)%", s or "")
    return float(m.group(1)) / 100 if m else None


def fold(name):
    n = unicodedata.normalize("NFKD", name or "")
    n = "".join(c for c in n if not unicodedata.combining(c)).lower()
    n = re.sub(r"\b(jr|sr|ii|iii|iv|v)\b\.?", "", n)
    return re.sub(r"[^a-z]+", "", n)


def spotrac_id(href):
    m = re.search(r"/player/_/id/(\d+)", href or "")
    return m.group(1) if m else None


def name_cell(c):
    """The player's name: the link's title or text; failing those, the cell text cleaned up."""
    for v in (c.get("title"), c.get("a")):
        v = re.sub(r"\s+", " ", v or "").strip()
        if v and len(v) > 2:
            return v
    t = c["t"]
    t = re.sub(r"\s*[A-Z]{1,2}(?:/[A-Z]{1,2})? · \d+.*$", "", t)
    parts = t.split(" ")
    # the hidden sort surname is repeated first: drop it when the rest ends with it
    if len(parts) > 2 and parts[-1].lower().startswith(parts[0].lower()[:3]):
        t = " ".join(parts[1:])
    return t.strip()


# ---------------------------------------------------------------- Spotrac team pages

def parse_team(html, team, season):
    out = {"roster": [], "holds": [], "exceptions": [], "totals": {}, "dead": []}
    for t in tables(html):
        tid = (t["attrs"].get("id") or "")
        cls = t["attrs"].get("class") or ""
        rows = t["rows"]
        if not rows:
            continue
        head = [c["t"] for c in rows[0]]
        if tid.startswith("table_") and "cap-roster" in cls:
            kind = tid[6:]
            for r in rows[1:]:
                if len(r) < 6 or not r[0]["href"]:
                    continue
                d = {"team": team, "season": season, "spotrac_id": spotrac_id(r[0]["href"]), "name": name_cell(r[0]),
                     "pos": r[1]["t"], "age": int(r[2]["t"]) if r[2]["t"].isdigit() else None, "type_code": r[3]["t"],
                     "type_key": r[3]["sort"], "cap_hit": money(r[4]["t"]), "cap_pct": pct(r[5]["t"])}
                if kind == "active":
                    g = lambda i: money(r[i]["t"]) if len(r) > i else None
                    d.update(base=g(6), inc_likely=g(7), inc_unlikely=g(8), trade_bonus=g(9), guaranteed=g(10))
                    if "WAIVED" in r[0]["t"].upper() or "WAIVED" in r[3]["t"].upper():
                        d.update(section="waived")
                        out["dead"].append(d)
                    else:
                        out["roster"].append(d)
                elif kind in ("cap-hold", "cap-holds"):
                    d.update(qo=money(r[6]["t"]) if len(r) > 6 else None,
                             hold_type=next((c["t"] for c in r[7:] if c["t"]), None))
                    out["holds"].append(d)
                else:
                    d.update(section=kind, guaranteed=money(r[-1]["t"]))
                    out["dead"].append(d)
        elif "cap-nba-exc" in cls:
            for r in rows[1:]:
                if len(r) < 6:
                    continue
                out["exceptions"].append({"team": team, "season": season, "type": r[0]["t"], "reason": r[1]["t"],
                                          "used_on": r[2]["t"], "expires": r[3]["t"], "original": money(r[4]["t"]),
                                          "available": money(r[5]["t"])})
        elif "cap-nba-totals" in cls:
            for r in rows:
                if len(r) >= 2:
                    k = r[0]["t"]
                    v = next((money(re.sub(r"^[A-Za-z][A-Za-z -]*?(?=-?\$)", "", c["t"])) for c in r[1:]
                              if money(re.sub(r"^[A-Za-z][A-Za-z -]*?(?=-?\$)", "", c["t"])) is not None), None)
                    if v is not None:
                        out["totals"][re.sub(r"\s*Hard-capped.*$", "", re.sub(r"^\d{4}-\d{2} ", "", k)).strip()] = v
                    if "Hard-capped" in k or "Hard-capped" in r[1]["t"]:
                        out["totals"]["hard_capped"] = 1
    t = text(html)
    m = re.search(r"Dead Money \| \$([\d,]+)", t)
    if m:
        out["totals"].setdefault("Dead Money", money(m.group(1)))
    if re.search(r"1st Apron \| Hard-capped", t):
        out["totals"]["hard_capped"] = 1
    return out


def team_slugs(refresh=False):
    """The league cap page links every team; fall back to the built-in list."""
    h = fetch("spotrac", SP + "/nba/cap/", "spotrac_league", "cap", refresh)
    found = set(re.findall(r'spotrac\.com/nba/([a-z0-9-]+)/cap/', h or ""))
    slugs = dict(SLUGS)
    for s in found:
        if s not in slugs and s not in ("cap",):
            print("    note: Spotrac team slug not in the built-in list: %s" % s)
    return slugs


# ---------------------------------------------------------------- Spotrac player pages

BLOCK = re.compile(r"\| (\d{4})–(\d{4}) \| · ([^|]+?) \| (\d+)-years?, \$([\d,]+) \|")


def parse_player(html, sid):
    t = text(html)
    out = {"contracts": [], "years": [], "deadlines": [], "earnings": [], "notes": None}
    blocks = list(BLOCK.finditer(t))
    for i, m in enumerate(blocks):
        seg = t[m.end(): blocks[i + 1].start() if i + 1 < len(blocks) else m.end() + 6000]
        get = lambda pat: (re.search(pat, seg).group(1).strip() if re.search(pat, seg) else None)
        c = {"spotrac_id": sid, "start": int(m.group(1)), "end": int(m.group(2)), "type": m.group(3).strip(),
             "years": int(m.group(4)), "value": money(m.group(5)), "signed_using": get(r"Signed Using \| ([^|]+)"),
             "team": get(r"Team Name \| ([^|]+)"), "agent": get(r"Agent \| ([^|]+)"),
             "aav": money(get(r"Average Per Year \| (\$[\d,]+)")),
             "guaranteed": money(get(r"Total Guarantee \| (\$[\d,]+)")),
             "full_guaranteed": money(get(r"Full Guarantee \| (\$[\d,]+)")),
             "signing_bonus": money(get(r"Signing Bonus \| (\$[\d,]+)")),
             "aav_pct": pct(get(r"AAV % \| ([\d.]+%)")),
             "fa_year": int(get(r"\| FA \| (\d{4})")) if get(r"\| FA \| (\d{4})") else None,
             "fa_type": get(r"\| FA \| \d{4} \| (UFA|RFA)"),
             "current": 1 if i == 0 and re.search(r"Disposition \| Current", seg) else 0}
        out["contracts"].append(c)
    m = re.search(r"Contract Notes \| (.*?) \| Source:", t)
    out["notes"] = m.group(1) if m else None
    for tb in tables(html):
        cls = tb["attrs"].get("class") or ""
        rows = tb["rows"]
        if not rows:
            continue
        head = [c["t"].lower() for c in rows[0]]
        if "pv-nba-cap" in cls:
            for r in rows[1:]:
                if len(r) < 10 or not re.match(r"\d{4}-\d{2}", r[0]["t"]):
                    continue
                g = lambda i: money(r[i]["t"]) if len(r) > i else None
                out["years"].append({"spotrac_id": sid, "season": r[0]["t"], "age": r[2]["t"], "option": r[3]["t"] or None,
                                     "cap_hit": g(4), "cap_pct": pct(r[5]["t"]), "base": g(6), "inc_likely": g(7),
                                     "inc_unlikely": g(8), "trade_bonus": g(9), "tax_salary": g(10), "apron_salary": g(11)})
        elif "pv-deadlines" in cls:
            for r in rows[1:]:
                if len(r) >= 4:
                    out["deadlines"].append({"spotrac_id": sid, "date": r[0]["t"], "deadline": r[1]["t"],
                                             "season": r[2]["t"], "amount": money(r[3]["t"]),
                                             "note": r[4]["t"] if len(r) > 4 else None})
        elif "player-earnings-breakdown" in cls:
            for r in rows[1:]:
                if len(r) >= 12 and re.match(r"\d{4}-\d{2}", r[0]["t"]):
                    g = lambda i: money(r[i]["t"])
                    out["earnings"].append({"spotrac_id": sid, "season": r[0]["t"], "team": r[2]["t"], "status": r[3]["t"],
                                            "base": g(4), "signing_bonus": g(5), "incentives": g(10), "cash": g(11)})
    return out


# ---------------------------------------------------------------- Basketball Reference

# Basketball Reference hides these tables inside HTML comments; read them by pattern, which
# behaves the same on every Python version.
def parse_cap_history(html):
    out = []
    for season, cap in re.findall(r'data-stat="year_id"[^>]*>(?:<a[^>]*>)?(\d{4}-\d{2})(?:</a>)?</th>\s*'
                                  r'<td[^>]*data-stat="cap"[^>]*>\s*\$?([\d,]+)', html or ""):
        out.append({"season": season, "cap": money(cap)})
    return out


def parse_bref_payroll(html, code, season):
    out = []
    i = (html or "").find('id="salaries2"')
    if i < 0:
        return out
    block = html[i: html.find("</table>", i)]
    for bid, name, sal in re.findall(r'data-append-csv="([^"]+)"[^>]*data-stat="player"[^>]*>(?:<a[^>]*>)?([^<]+)'
                                     r'(?:</a>)?</td>\s*<td[^>]*data-stat="salary"[^>]*>\s*\$?([\d,]*)', block):
        out.append({"team": BREF.get(code, code), "team_code": code, "season": season, "bbref_id": bid,
                    "name": htmllib.unescape(name).strip(), "salary": money(sal) if sal else None})
    return out


def bref_teams(season, refresh=False):
    y = year_of(season) + 1
    h = fetch("bbref", "%s/leagues/NBA_%d.html" % (BR, y), "bbref_league", str(y), refresh)
    return sorted(set(re.findall(r'/teams/([A-Z]{3})/%d\.html' % y, h or "")))


# ---------------------------------------------------------------- RealGM picks

def parse_picks(html):
    """RealGM: an <h2> per team, then a table — Year | Incoming | Outgoing — where each pick is a
    <p><strong>short label</strong><br>full terms [trades]</p>."""
    out = []
    parts = re.split(r"<h2[^>]*>(.*?)</h2>", html or "", flags=re.S)
    for k in range(1, len(parts) - 1, 2):
        team_name = re.sub(r"<[^>]+>|\s+", " ", parts[k]).replace("Future Traded Pick Details", "").strip()
        abbr = next((v for n, v in sorted(REALGM_TEAMS.items(), key=lambda x: -len(x[0])) if team_name.startswith(n)), None)
        body = parts[k + 1].split("</table>")[0]
        for row in re.findall(r"<tr>(.*?)</tr>", body, re.S):
            tds = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
            if len(tds) < 3:
                continue
            ym = re.search(r"(\d{4})", re.sub(r"<[^>]+>", "", tds[0]))
            if not ym:
                continue
            for side, cell in (("in", tds[1]), ("out", tds[2])):
                for strong, rest in re.findall(r"<strong>(.*?)</strong>(.*?)(?=<strong>|$)", cell, re.S):
                    summary = htmllib.unescape(re.sub(r"<[^>]+>|\s+", " ", strong)).strip()
                    detail = htmllib.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", rest))).strip()
                    rd = 1 if " first round" in summary else 2 if " second round" in summary else None
                    out.append({"team": abbr, "team_name": team_name, "year": int(ym.group(1)), "direction": side,
                                "round": rd, "summary": summary, "detail": detail})
    return out


# ---------------------------------------------------------------- matching to the registry

def registry(con):
    names = {}
    try:
        rows = con.execute("SELECT player_id, full_name FROM hot.players").fetchall()
    except Exception:
        rows = con.execute("SELECT player_id, full_name FROM players").fetchall()
    global BY_SURNAME, BY_SURNAME_ANY
    BY_SURNAME, BY_SURNAME_ANY = {}, {}
    for pid, n in rows:
        names.setdefault(fold(n), set()).add(pid)
        k = surname_key(n)
        if k:
            BY_SURNAME.setdefault(k, set()).add(pid)
            BY_SURNAME_ANY.setdefault(k[0], {}).setdefault(k, set()).add(pid)
    try:
        for pid, a in con.execute("SELECT player_id, alias FROM hot.player_aliases").fetchall():
            names.setdefault(fold(a), set()).add(pid)
    except Exception:
        pass
    bref = {}
    try:
        bref = dict(con.execute("SELECT source_id, player_id FROM hot.player_identifiers WHERE source = 'bbref'").fetchall())
    except Exception:
        pass
    played = {}
    try:
        for pid, team, season in con.execute("SELECT DISTINCT b.player_id, b.team_abbr, g.season FROM all_box b "
                                             "JOIN all_games g USING (game_id) WHERE b.player_id IS NOT NULL").fetchall():
            played.setdefault(pid, set()).add((canon(team), season))
    except Exception:
        pass
    return names, bref, played


BY_SURNAME = {}
BY_SURNAME_ANY = {}


def canon(a):
    a = (a or "").upper()
    return BREF.get(a, a)


def surname_key(name):
    """('claxton', 'n') — surname without suffixes, and the first initial."""
    n = unicodedata.normalize("NFKD", name or "")
    n = "".join(c for c in n if not unicodedata.combining(c)).lower()
    parts = [p for p in re.split(r"[^a-z'-]+", n) if p and p.strip(".") not in ("jr", "sr", "ii", "iii", "iv", "v")]
    if len(parts) < 2:
        return None
    return re.sub(r"[^a-z]", "", parts[-1]), parts[0][:1]


def prior(season):
    y = int(season[:4]) - 1
    return "%d-%s" % (y, str(y + 1)[2:])


# legal names a source uses for players the registry knows by another
ALIASES = {"jeenathanwilliams": "natewilliams", "ishmailwainright": "ishwainright", "nahshonhyland": "boneshyland"}


def resolve(names, played, name, team, seasons, by_surname=None):
    cands = names.get(fold(name), set()) or names.get(ALIASES.get(fold(name), ""), set())
    if len(cands) == 1:
        return next(iter(cands)), "name"
    near = set(seasons) | {prior(s) for s in seasons}
    if len(cands) > 1:
        hit = [p for p in cands if any((canon(team), s) in played.get(p, ()) for s in near)]
        if len(hit) == 1:
            return hit[0], "name+team"
        nba = [p for p in cands if played.get(p)]       # duplicate records: the one with NBA games
        if len(nba) == 1:
            return nba[0], "name+nba"
    # Nic / Nicolas, suffixes, spellings: same surname and initial, on this team this season or last
    k = surname_key(name)
    if by_surname is not None and k:
        hit = [p for p in by_surname.get(k, ()) if any((canon(team), s) in played.get(p, ()) for s in near)]
        if len(hit) == 1:
            return hit[0], "surname+team"
    # nicknames (Bones / Nah'Shon Hyland): the only player of that surname on the team, initial aside
    if by_surname is not None and k:
        hit = {p for (sur, _), ps in BY_SURNAME_ANY.get(k[0], {}).items() for p in ps
               if any((canon(team), s) in played.get(p, ()) for s in near)}
        if len(hit) == 1:
            return next(iter(hit)), "surname-only+team"
    return None, ("ambiguous" if cands else "unknown")


# ---------------------------------------------------------------- commands

def cmd_fetch(a):
    slugs = team_slugs(a.refresh)
    seasons = season_list(a.seasons)
    seen = {}
    for s in seasons:
        n = 0
        for slug, abbr in slugs.items():
            h = fetch("spotrac", "%s/nba/%s/cap/_/year/%d" % (SP, slug, year_of(s)), "spotrac_team",
                      "%s_%s" % (abbr, s), a.refresh)
            if not h:
                continue
            n += 1
            for r in tables(h):
                for row in r["rows"]:
                    for c in row:
                        sid = spotrac_id(c.get("href"))
                        if sid:
                            seen.setdefault(sid, c["href"])
        print("  %s: %d team pages" % (s, n))
    if a.teams_only:
        return
    todo = [(sid, href) for sid, href in seen.items() if a.refresh_players or cached("spotrac_player", sid) is None]
    print("  players: %d seen, %d to fetch" % (len(seen), len(todo)))
    for i, (sid, href) in enumerate(todo):
        fetch("spotrac", href, "spotrac_player", sid, True)
        if i and i % 50 == 0:
            print("    %d / %d" % (i, len(todo)))


def cmd_fetch_bbref(a):
    h = fetch("bbref", BR + "/contracts/salary-cap-history.html", "bbref", "cap_history", a.refresh)
    caps = parse_cap_history(h or "")
    if not caps:
        h = fetch("bbref", BR + "/contracts/salary-cap-history.html", "bbref", "cap_history", True)
        caps = parse_cap_history(h or "")
    t = re.search(r"(?is)<title>(.*?)</title>", h or "")
    print("  cap history: %d seasons (%s, %d bytes, page: %s)" % (
        len(caps), caps[-1]["season"] if caps else "-", len(h or ""), t.group(1).strip()[:60] if t else "-"))
    if not caps:
        ids = re.findall(r'<table[^>]*id="([^"]+)"', (h or "").replace("<!--", ""))
        print("    tables on the page: %s" % (", ".join(ids) or "none"))
    for s in season_list(a.seasons or "1996-97:2010-11"):
        codes = bref_teams(s, a.refresh)
        for c in codes:
            fetch("bbref", "%s/teams/%s/%d.html" % (BR, c, year_of(s) + 1), "bbref_team", "%s_%s" % (c, s), a.refresh)
        print("  %s: %d teams" % (s, len(codes)))


def cmd_fetch_picks(a):
    h = fetch("realgm", RG + "/nba/draft/future_drafts/detailed", "realgm", "future_picks", True)
    print("  future picks page: %s" % ("ok" if h else "failed"))


def write(con, rows, path):
    with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
        for r in rows:
            f.write(json.dumps(r, default=str) + "\n")
        tmp = f.name
    try:
        if rows:
            con.execute("COPY (SELECT * FROM read_json_auto('%s', format='newline_delimited', sample_size=-1)) "
                        "TO '%s' (FORMAT PARQUET, COMPRESSION ZSTD)" % (tmp, path))
    finally:
        os.remove(tmp)


def cmd_build(a):
    import parse_assists as PA
    con = PA.connect()
    names, bref, played = registry(con)
    out = {k: [] for k in ("league", "team_season", "player_season", "holds", "exceptions", "contracts",
                           "contract_years", "deadlines", "earnings", "picks")}
    league = {}
    # cap history
    h = cached("bbref", "cap_history")
    for r in parse_cap_history(h or ""):
        league[r["season"]] = {"season": r["season"], "cap": r["cap"]}
    # Spotrac team pages
    tdir = os.path.join(CACHE, "spotrac_team")
    spot_seasons = set()
    for f in sorted(os.listdir(tdir)) if os.path.isdir(tdir) else []:
        abbr, season = f[:-8].split("_", 1)
        h = cached("spotrac_team", f[:-8])
        p = parse_team(h, abbr, season)
        if not p["roster"]:
            continue
        spot_seasons.add(season)
        T = p["totals"]
        L = league.setdefault(season, {"season": season})
        for k, col in (("Salary Cap", "cap"), ("Tax Line", "tax"), ("1st Apron", "apron1"), ("2nd Apron", "apron2")):
            if T.get(k) and not L.get(col):
                L[col] = T[k]
        out["team_season"].append({"team": abbr, "season": season, "active": T.get("Active Roster"),
                                   "holds": T.get("Cap Holds"), "dead": T.get("Dead Money"), "total": T.get("Total Cap"),
                                   "cap_space": T.get("Cap Space"), "tax_salary": T.get("Tax Salaries"),
                                   "tax_space": T.get("Tax Space"), "est_tax": T.get("Est. Tax Bill"),
                                   "apron_salary": T.get("Apron Salaries"), "apron1_space": T.get("1st Apron Space"),
                                   "apron2_space": T.get("2nd Apron Space"), "cash": T.get("Total Cash"),
                                   "hard_capped": T.get("hard_capped", 0), "source": "spotrac"})
        for kind, rows in (("player_season", p["roster"]), ("holds", p["holds"]), ("player_season", p["dead"])):
            for r in rows:
                pid, how = resolve(names, played, r["name"], abbr, [season], BY_SURNAME)
                r["player_id"] = pid
                r["match"] = how
                r["section"] = r.get("section", "active" if kind == "player_season" else "hold")
                r["source"] = "spotrac"
                out[kind].append(r)
        out["exceptions"].extend(p["exceptions"])
    # Basketball Reference payrolls, seasons Spotrac doesn't have
    bdir = os.path.join(CACHE, "bbref_team")
    for f in sorted(os.listdir(bdir)) if os.path.isdir(bdir) else []:
        code, season = f[:-8].split("_", 1)
        if season in spot_seasons:
            continue
        for r in parse_bref_payroll(cached("bbref_team", f[:-8]) or "", code, season):
            pid = bref.get(r["bbref_id"])
            how = "bbref" if pid else None
            if not pid:
                pid, how = resolve(names, played, r["name"], r["team"], [season], BY_SURNAME)
            cap = (league.get(season) or {}).get("cap")
            out["player_season"].append({"team": r["team"], "season": season, "spotrac_id": None, "bbref_id": r["bbref_id"],
                                         "name": r["name"], "player_id": pid, "match": how, "cap_hit": r["salary"],
                                         "cap_pct": (r["salary"] / cap) if cap and r["salary"] else None,
                                         "section": "active", "source": "bbref"})
    # Spotrac player pages
    sid_to_pid = {}
    for r in out["player_season"] + out["holds"]:
        if r.get("spotrac_id") and r.get("player_id"):
            sid_to_pid[r["spotrac_id"]] = r["player_id"]
    pdir = os.path.join(CACHE, "spotrac_player")
    for f in sorted(os.listdir(pdir)) if os.path.isdir(pdir) else []:
        sid = f[:-8]
        p = parse_player(cached("spotrac_player", sid) or "", sid)
        pid = sid_to_pid.get(sid)
        for k in ("contracts", "deadlines", "earnings"):
            for r in p[k]:
                r["player_id"] = pid
                out[k].append(r)
        for r in p["years"]:
            r["player_id"] = pid
            out["contract_years"].append(r)
        if p["contracts"] and p["notes"]:
            out["contracts"][-len(p["contracts"])]["notes"] = p["notes"]
    # league table: % of cap needs the cap every season
    out["league"] = sorted(league.values(), key=lambda r: r["season"])
    # picks
    out["picks"] = parse_picks(cached("realgm", "future_picks") or "")
    unmatched = {}
    for r in out["player_season"] + out["holds"]:
        if not r.get("player_id"):
            k = (r.get("spotrac_id") or r.get("bbref_id"), r["name"])
            u = unmatched.setdefault(k, {"source": r["source"], "source_id": k[0], "name": r["name"], "teams": set(),
                                         "seasons": set(), "why": r.get("match")})
            u["teams"].add(r["team"])
            u["seasons"].add(r["season"])
    um = [dict(u, teams=",".join(sorted(u["teams"])), seasons=",".join(sorted(u["seasons"]))) for u in unmatched.values()]
    n_ps = len(out["player_season"])
    n_m = sum(1 for r in out["player_season"] if r.get("player_id"))
    print("  league seasons %d · team-seasons %d · player-seasons %d (%d matched, %.1f%%) · holds %d · exceptions %d"
          % (len(out["league"]), len(out["team_season"]), n_ps, n_m, 100.0 * n_m / max(1, n_ps), len(out["holds"]),
             len(out["exceptions"])))
    print("  contracts %d (current %d) · contract years %d · deadlines %d · earnings rows %d · picks %d · unmatched names %d"
          % (len(out["contracts"]), sum(c["current"] for c in out["contracts"]), len(out["contract_years"]),
             len(out["deadlines"]), len(out["earnings"]), len(out["picks"]), len(um)))
    with tempfile.TemporaryDirectory() as tmp:
        paths = {}
        for k, rows in out.items():
            p = os.path.join(tmp, k + ".parquet")
            write(con, rows, p)
            paths[k] = p
        up = os.path.join(tmp, "unmatched.parquet")
        write(con, um, up)
        if a.out:
            import shutil
            os.makedirs(a.out, exist_ok=True)
            for p in list(paths.values()) + [up]:
                if os.path.exists(p):
                    shutil.copy(p, os.path.join(a.out, os.path.basename(p)))
            print("  wrote %s" % a.out)
        if a.no_upload or a.out:
            for u in um[:25]:
                print("    unmatched: %-28s %s %s (%s)" % (u["name"], u["teams"], u["seasons"][:30], u["why"]))
            return
        env = PA.load_env()
        s3, bucket = PA.s3c(env), env["R2_BUCKET_NAME"]
        for k, p in paths.items():
            if os.path.exists(p):
                s3.upload_file(p, bucket, "v2/salary/%s.parquet" % k)
        if os.path.exists(up):
            s3.upload_file(up, bucket, "v2/review/salary_unmatched.parquet")
        print("  uploaded v2/salary/")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["fetch", "fetch-bbref", "fetch-picks", "build"])
    ap.add_argument("--seasons")
    ap.add_argument("--refresh", action="store_true", help="fetch team pages again even if cached")
    ap.add_argument("--refresh-players", action="store_true", help="fetch every player page again")
    ap.add_argument("--teams-only", action="store_true")
    ap.add_argument("--no-upload", action="store_true")
    ap.add_argument("--out", help="build: write the parquet files to this folder instead of uploading")
    a = ap.parse_args()
    if a.cmd == "fetch":
        if not a.seasons:
            sys.exit("  --seasons is required (e.g. 2026-27, or 2011-12:2030-31)")
        cmd_fetch(a)
    elif a.cmd == "fetch-bbref":
        cmd_fetch_bbref(a)
    elif a.cmd == "fetch-picks":
        cmd_fetch_picks(a)
    else:
        cmd_build(a)


if __name__ == "__main__":
    main()
