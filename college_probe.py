#!/usr/bin/env python3
"""
college_probe.py — can this machine reach the college sources, and what do
they carry?

  ESPN          scoreboard for a recent night (every Division I game) and one
                game's summary: box score columns, play-by-play, shot
                coordinates, athlete ids; and the same for a 2008-09 game, to
                see how far back box scores and plays go
  Barttorvik    player season stats (CSV) for this season and 2008-09, and team
                results — or whether a browser check is in the way
  sportsdataverse  the bulk season files (GitHub releases) we would backfill
                from: every men's college release tag and its file names
  NCAA.com      the official scoreboard, as a fallback

Prints the result and, with R2 credentials, saves it to
v2/logs/probe/college_{github|local}.txt. --read prints both saved results.

    python3 college_probe.py
    python3 college_probe.py --read
"""
import os
import socket
import sys
import time
from datetime import date, datetime, timedelta, timezone

ESPN = "https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball"
TORVIK = "https://barttorvik.com"
GH = "https://api.github.com/repos/sportsdataverse/sportsdataverse-data/releases?per_page=100&page=%d"
NCAA = "https://data.ncaa.com/casablanca/scoreboard/basketball-men/d1/%s/scoreboard.json"


def load_env():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.exists(path):
        for line in open(path):
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.strip().split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def s3c():
    import boto3
    return boto3.client("s3", endpoint_url=os.environ["R2_ENDPOINT_URL"],
                        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
                        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"], region_name="auto")


def get(cr, url, out, label, **kw):
    t = time.time()
    try:
        r = cr.get(url, impersonate="chrome", timeout=25, **kw)
        out.append("  %-46s %5.1fs  HTTP %s, %d bytes" % (label, time.time() - t, r.status_code, len(r.content)))
        return r if r.status_code == 200 else None
    except Exception as e:
        out.append("  %-46s %5.1fs  FAILED: %s" % (label, time.time() - t, str(e)[:80]))
        return None


def espn(cr, out, day, tag):
    r = get(cr, "%s/scoreboard?dates=%s&groups=50&limit=500" % (ESPN, day.strftime("%Y%m%d")), out,
            "ESPN scoreboard %s (%s)" % (day, tag))
    if not r:
        return
    ev = r.json().get("events", [])
    done = [e for e in ev if e.get("status", {}).get("type", {}).get("completed")]
    out.append("      %d games listed, %d final" % (len(ev), len(done)))
    if not done:
        return
    e = done[0]
    s = get(cr, "%s/summary?event=%s" % (ESPN, e["id"]), out, "ESPN summary %s" % e["id"])
    if not s:
        return
    j = s.json()
    out.append("      %s" % e.get("name"))
    teams = (j.get("boxscore") or {}).get("players") or []
    if teams:
        st = (teams[0].get("statistics") or [{}])[0]
        ath = st.get("athletes") or []
        out.append("      box: %d teams, %d players on the first; columns %s"
                   % (len(teams), len(ath), st.get("names") or st.get("labels")))
        if ath:
            a = ath[0].get("athlete", {})
            out.append("      athlete sample: id %s, %s, position %s, jersey %s, stats %s"
                       % (a.get("id"), a.get("displayName"), (a.get("position") or {}).get("abbreviation"),
                          a.get("jersey"), ath[0].get("stats")))
    else:
        out.append("      box: none")
    plays = j.get("plays") or []
    shots = [p for p in plays if p.get("shootingPlay")]
    coord = [p for p in shots if (p.get("coordinate") or {}).get("x") not in (None, -214748340)]
    withp = [p for p in plays if p.get("participants")]
    out.append("      plays: %d, shooting %d, with coordinates %d, with participants %d"
               % (len(plays), len(shots), len(coord), len(withp)))
    if shots:
        p = shots[0]
        out.append("      shot sample: %s | type %s | coord %s | participants %s"
                   % (p.get("text"), (p.get("type") or {}).get("text"), p.get("coordinate"),
                      [x.get("athlete", {}).get("id") for x in p.get("participants") or []]))
    hdr = (j.get("header") or {}).get("competitions", [{}])[0]
    out.append("      neutral site %s, conference game %s" % (hdr.get("neutralSite"), hdr.get("conferenceCompetition")))


def torvik(cr, out, year):
    r = get(cr, "%s/getadvstats.php?year=%d&csv=1" % (TORVIK, year), out, "Barttorvik player stats %d" % year)
    if not r:
        return
    body = r.text
    if "<html" in body[:500].lower():
        out.append("      an HTML page, not CSV (browser check?): %s" % body[:120].replace("\n", " "))
        return
    lines = body.splitlines()
    out.append("      %d rows; first row %d fields: %s" % (len(lines), len(lines[0].split(",")) if lines else 0,
                                                       lines[0][:160] if lines else ""))


def releases(cr, out):
    tags = []
    for page in (1, 2, 3):
        r = get(cr, GH % page, out, "sportsdataverse releases, page %d" % page)
        if not r:
            break
        got = r.json()
        if not got:
            break
        tags += got
    mbb = [t for t in tags if "college_basketball" in t.get("tag_name", "") and "women" not in t.get("tag_name", "")]
    out.append("      %d releases, %d men's college basketball" % (len(tags), len(mbb)))
    for t in mbb:
        assets = t.get("assets") or []
        names = sorted(a["name"] for a in assets)
        size = sum(a.get("size", 0) for a in assets)
        out.append("      %-56s %4d files %7.0f MB  e.g. %s"
                   % (t["tag_name"], len(assets), size / 1e6, ", ".join(names[:2] + names[-2:])))


def main():
    load_env()
    if "--read" in sys.argv:
        s3 = s3c()
        for n in ("github", "local"):
            try:
                print(s3.get_object(Bucket=os.environ["R2_BUCKET_NAME"],
                                    Key="v2/logs/probe/college_%s.txt" % n)["Body"].read().decode() + "\n")
            except Exception:
                print("(no %s college probe yet)\n" % n)
        return
    from curl_cffi import requests as cr
    where = "GitHub Actions" if os.environ.get("GITHUB_ACTIONS") else socket.gethostname()
    out = ["college probe from %s at %s" % (where, datetime.now(timezone.utc).isoformat()), "", "ESPN"]
    espn(cr, out, date.today() - timedelta(days=1), "last night")
    espn(cr, out, date(2009, 1, 10), "2008-09")
    espn(cr, out, date(2014, 1, 11), "2013-14")
    out += ["", "Barttorvik"]
    season_end = date.today().year + (1 if date.today().month >= 7 else 0)
    torvik(cr, out, season_end)
    torvik(cr, out, 2009)
    get(cr, "%s/%d_team_results.csv" % (TORVIK, season_end), out, "Barttorvik team results %d" % season_end)
    out += ["", "sportsdataverse bulk files"]
    releases(cr, out)
    out += ["", "NCAA.com"]
    d = date.today() - timedelta(days=1)
    r = get(cr, NCAA % d.strftime("%Y/%m/%d"), out, "NCAA scoreboard %s" % d)
    if r:
        try:
            out.append("      %d games" % len(r.json().get("games", [])))
        except Exception:
            pass
    text = "\n".join(out)
    print(text)
    if all(os.environ.get(k) for k in ("R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_ENDPOINT_URL", "R2_BUCKET_NAME")):
        name = "github" if os.environ.get("GITHUB_ACTIONS") else "local"
        s3c().put_object(Bucket=os.environ["R2_BUCKET_NAME"], Key="v2/logs/probe/college_%s.txt" % name,
                         Body=text.encode(), ContentType="text/plain")
        print("\n  saved to v2/logs/probe/college_%s.txt" % name)


if __name__ == "__main__":
    main()
