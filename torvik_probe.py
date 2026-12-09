#!/usr/bin/env python3
"""
torvik_probe.py — read-only: why Barttorvik answers 405 for past seasons but
not this one. Tries one past year several ways and prints the status and the
start of each answer.

    python3 torvik_probe.py
"""
import time
import urllib.request

from curl_cffi import requests as cr

YEAR = 2025
BASE = "https://barttorvik.com/getadvstats.php?year=%d&csv=1"


def show(label, status, body, headers=None):
    text = body[:220].replace("\n", " ") if isinstance(body, str) else str(body[:220])
    print("  %-44s HTTP %s  %s" % (label, status, text))
    if headers and status != 200:
        keep = {k: v for k, v in headers.items() if k.lower() in ("server", "allow", "cf-ray", "location", "retry-after")}
        if keep:
            print("      headers: %s" % keep)


def main():
    tries = [
        ("this season (2027), as the run does", BASE % 2027, {}),
        ("2025, as the run does", BASE % YEAR, {}),
        ("2025, with a Referer", BASE % YEAR, {"Referer": "https://barttorvik.com/playerstat.php?year=%d" % YEAR}),
        ("2025, json instead of csv", "https://barttorvik.com/getadvstats.php?year=%d&json=1" % YEAR, {}),
        ("2025 team results csv", "https://barttorvik.com/%d_team_results.csv" % YEAR, {}),
    ]
    for label, url, h in tries:
        try:
            r = cr.get(url, impersonate="chrome", timeout=30, headers=h)
            show(label, r.status_code, r.text, r.headers)
        except Exception as e:
            print("  %-44s failed: %s" % (label, e))
        time.sleep(2)
    # a browser-like visit: the home page first (cookies), then the file
    s = cr.Session(impersonate="chrome")
    try:
        r = s.get("https://barttorvik.com/", timeout=30)
        show("home page (session)", r.status_code, r.text, r.headers)
        time.sleep(2)
        r = s.get("https://barttorvik.com/playerstat.php?year=%d" % YEAR, timeout=30)
        show("player stats page (session)", r.status_code, r.text, r.headers)
        time.sleep(2)
        r = s.get(BASE % YEAR, timeout=30, headers={"Referer": "https://barttorvik.com/playerstat.php?year=%d" % YEAR})
        show("2025 csv after both (session)", r.status_code, r.text, r.headers)
    except Exception as e:
        print("  session: failed: %s" % e)
    # plain Python, no browser disguise
    try:
        req = urllib.request.Request(BASE % YEAR, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            show("2025, plain urllib", r.status, r.read().decode("utf-8", "replace"))
    except Exception as e:
        print("  %-44s %s" % ("2025, plain urllib", str(e)[:160]))


if __name__ == "__main__":
    main()
