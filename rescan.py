#!/usr/bin/env python3
"""Twice-daily rescan of the MDH (Model Dual Harness) file index, run by md-harness-rescan.timer.

Slots are 09:00 and 21:00 local. The timer checks hourly and at login; a scan
runs only when no successful scan has finished since the most recent slot. So a
slot missed while the laptop was off, or a failed scan, is redone at the next
check once the machine is on.
"""
import datetime as dt
import json
import os
import sys
import time
import urllib.request

os.umask(0o077)
BASE = "http://127.0.0.1:" + os.environ.get("MDH_PORT", "7788")
SLOTS = (9, 21)
DATA = os.environ.get("MDH_DATA", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))
with open(os.path.join(DATA, "token")) as _f:
    TOKEN = _f.read().strip()


def call(method, path):
    req = urllib.request.Request(BASE + path, method=method, data=b"" if method == "POST" else None,
                                 headers={"X-MDH-Token": TOKEN})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def last_slot(now):
    for day in (0, 1):
        d = (now - dt.timedelta(days=day)).date()
        for h in sorted(SLOTS, reverse=True):
            t = dt.datetime.combine(d, dt.time(h))
            if t <= now:
                return t.timestamp()


def stats():
    for _ in range(20):  # service may still be starting after login
        try:
            return call("GET", "/api/stats")
        except Exception as e:
            err = e
            time.sleep(15)
    sys.exit(f"MDH web app not reachable: {err}")


s = stats()
slot = last_slot(dt.datetime.now())
st = s["scan"]
if not s["running"] and st.get("status") == "done" and float(st.get("finished") or 0) >= slot:
    print("up to date: last successful scan", dt.datetime.fromtimestamp(float(st["finished"])))
    sys.exit(0)

if not s["running"]:
    print("scan due; starting:", call("POST", "/api/scan/start"))
    time.sleep(5)
else:
    print("scan already running; waiting for it")

while True:
    s = stats()
    if not s["running"]:
        break
    time.sleep(30)

st = s["scan"]
if st.get("status") == "done" and float(st.get("finished") or 0) >= slot:
    print(f"done: seen={st.get('seen')} added={st.get('added')} updated={st.get('updated')} "
          f"removed={st.get('removed')} errors={st.get('errors')}")
    sys.exit(0)
sys.exit(f"scan did not finish cleanly (status={st.get('status')}); will retry at next check")
