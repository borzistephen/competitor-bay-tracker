#!/usr/bin/env python3
"""Competitor sim bay occupancy tracker.

Reads the public uSchedule booking calendars of Fairways On High (North Andover)
and X-Golf Methuen, and logs, bay by bay, whether each simulator can still be
booked for a 1-hour slot starting at the target time. A bay that cannot be
booked is counted as "booked" (it may also be blocked for a league or
maintenance; the calendar does not say which).

Run it a few times before each target slot (see the GitHub Actions workflow).
Each run appends one row per bay to data/occupancy_log.csv and rebuilds
data/summary.md from the latest snapshot of each slot.

    python tracker.py              # check any target slot starting in the next 135 min
    python tracker.py --target "2026-12-08 19:00"   # check a specific slot now
"""
import argparse
import csv
import datetime as dt
import os
import re
import sys
import time
from zoneinfo import ZoneInfo

import requests

ET = ZoneInfo("America/New_York")
BASE = "https://clients.uschedule.com"
HERE = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(HERE, "data", "occupancy_log.csv")
SUMMARY = os.path.join(HERE, "data", "summary.md")

# Study window: 6 weeks.
START_DATE = dt.date(2026, 12, 8)
END_DATE = dt.date(2027, 1, 16)

# Target slots, local Eastern time. weekday(): Mon=0 ... Sun=6.
# Friday is the weekday used for 11 AM because X-Golf Methuen opens at noon
# Wed/Thu, 4 PM Tue and is closed Mon.
TARGETS = [
    (1, dt.time(19, 0), "Tue 7 PM"),
    (3, dt.time(19, 0), "Thu 7 PM"),
    (5, dt.time(13, 0), "Sat 1 PM"),
    (4, dt.time(11, 0), "Fri 11 AM"),
]
LOOKAHEAD_MIN = 135

# alias -> list of (service_id or None for the default, label)
VENUES = {
    "fairwaysonhigh": ("Fairways On High", [(None, "Sim")]),
    "xgolfmethuen": ("X-Golf Methuen", [("36690", "Sim"), ("36729", "Private Room")]),
}

FIELDS = ["checked_at_et", "minutes_before", "slot", "slot_label", "venue",
          "bay", "status"]
SLOT_RE = re.compile(r'class="([^"]*\btimeslot\b[^"]*)"\s+data-time="(\d{12})"')
SELECT_RE = re.compile(r'<select[^>]*id="resource(\d+)"[^>]*>(.*?)</select>', re.S)
OPTION_RE = re.compile(r'<option[^>]*value="(-?\d+)"[^>]*>([^<]*)</option>')


class Venue:
    def __init__(self, alias):
        self.alias = alias
        self.s = requests.Session()
        self.s.headers["User-Agent"] = "Mozilla/5.0 (bay-occupancy-study)"

    def page(self):
        r = self.s.get(f"{BASE}/{self.alias}/booking", timeout=30)
        r.raise_for_status()
        return r.text

    def set(self, name, value=None):
        item = {"Name": name}
        if value is not None:
            item["Value"] = value
        r = self.s.post(f"{BASE}/{self.alias}/booking/changefield", json=[item], timeout=30)
        r.raise_for_status()
        time.sleep(0.4)  # be polite

    @staticmethod
    def open_times(html):
        return {t for cls, t in SLOT_RE.findall(html) if "no_time" not in cls}

    def check(self, service_id, slot):
        """Return {bay_name: 'open'|'booked'} for a 1-hour slot."""
        self.page()  # start a session
        if service_id:
            self.set("service_id", service_id)
        self.set("length", "60")
        self.set("start_date", f"{slot.month}/{slot.day}/{slot.year}")
        self.set("single_date")
        html = self.page()
        key = slot.strftime("%m%d%Y%H%M")
        m = SELECT_RE.search(html)
        if not m:  # no per-bay picker: the service is a single room
            return {None: "open" if key in self.open_times(html) else "booked"}
        rid = m.group(1)
        bays = [(v, " ".join(n.split())) for v, n in OPTION_RE.findall(m.group(2)) if v != "-1"]
        out = {}
        for value, name in bays:
            self.set("resource", f"{rid}~{value}")
            out[name] = "open" if key in self.open_times(self.page()) else "booked"
        self.set("resource", f"{rid}~-1")
        return out


def due_slots(now):
    found = []
    for day_offset in (0, 1):
        d = (now + dt.timedelta(days=day_offset)).date()
        if not (START_DATE <= d <= END_DATE):
            continue
        for wd, t, label in TARGETS:
            if d.weekday() != wd:
                continue
            slot = dt.datetime.combine(d, t, ET)
            mins = (slot - now).total_seconds() / 60
            if 0 < mins <= LOOKAHEAD_MIN:
                found.append((slot, label))
    return found


def label_for(slot):
    for wd, t, label in TARGETS:
        if slot.weekday() == wd and slot.time() == t:
            return label
    return slot.strftime("%a %-I:%M %p")


def run(slots, now):
    rows = []
    for slot, label in slots:
        mins = round((slot - now).total_seconds() / 60)
        for alias, (venue_name, services) in VENUES.items():
            for service_id, svc_label in services:
                try:
                    result = Venue(alias).check(service_id, slot)
                except Exception as e:  # log the failure instead of crashing the whole run
                    print(f"ERROR {venue_name} {svc_label}: {e}", file=sys.stderr)
                    result = {svc_label: f"error: {e.__class__.__name__}"}
                for bay, status in result.items():
                    rows.append({
                        "checked_at_et": now.strftime("%Y-%m-%d %H:%M"),
                        "minutes_before": mins,
                        "slot": slot.strftime("%Y-%m-%d %H:%M"),
                        "slot_label": label,
                        "venue": venue_name,
                        "bay": bay or svc_label,
                        "status": status,
                    })
    return rows


def append(rows):
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    new = not os.path.exists(LOG)
    with open(LOG, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        if new:
            w.writeheader()
        w.writerows(rows)


def rebuild_summary():
    if not os.path.exists(LOG):
        return
    with open(LOG, newline="") as f:
        rows = list(csv.DictReader(f))
    # Keep the latest check of each (slot, venue).
    latest = {}
    for r in rows:
        k = (r["slot"], r["venue"])
        if k not in latest or r["checked_at_et"] > latest[k]:
            latest[k] = r["checked_at_et"]
    table = {}
    for r in rows:
        k = (r["slot"], r["venue"])
        if r["checked_at_et"] != latest[k]:
            continue
        t = table.setdefault(k, {"label": r["slot_label"], "booked": 0, "total": 0,
                                 "errors": 0, "mins": r["minutes_before"]})
        if r["status"].startswith("error"):
            t["errors"] += 1
            continue
        t["total"] += 1
        t["booked"] += r["status"] == "booked"
    lines = [
        "# Competitor bay occupancy",
        "",
        "Bays that could not be booked for a 1-hour slot at the target time, from the "
        "last check before the slot. Updated automatically.",
        "",
        "| Slot | When | Venue | Booked | Bays | Occupancy | Checked (min before) |",
        "|---|---|---|---|---|---|---|",
    ]
    avg = {}
    for (slot, venue), t in sorted(table.items()):
        pct = f"{100 * t['booked'] / t['total']:.0f}%" if t["total"] else "n/a"
        err = f" ({t['errors']} errors)" if t["errors"] else ""
        lines.append(f"| {slot} | {t['label']} | {venue} | {t['booked']} | {t['total']}{err} "
                     f"| {pct} | {t['mins']} |")
        if t["total"]:
            a = avg.setdefault((t["label"], venue), [0, 0])
            a[0] += t["booked"]
            a[1] += t["total"]
    lines += ["", "## Average by time slot", "", "| When | Venue | Avg occupancy | Checks |", "|---|---|---|---|"]
    for (label, venue), (b, n) in sorted(avg.items()):
        checks = sum(1 for (s, v), t in table.items() if v == venue and t["label"] == label and t["total"])
        lines.append(f"| {label} | {venue} | {100 * b / n:.0f}% | {checks} |")
    with open(SUMMARY, "w") as f:
        f.write("\n".join(lines) + "\n")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--target", help='check this slot now, e.g. "2026-12-08 19:00" (Eastern)')
    a = p.parse_args()
    now = dt.datetime.now(ET).replace(second=0, microsecond=0)
    if a.target:
        slot = dt.datetime.strptime(a.target, "%Y-%m-%d %H:%M").replace(tzinfo=ET)
        slots = [(slot, label_for(slot))]
    else:
        slots = due_slots(now)
    if not slots:
        print(f"{now:%Y-%m-%d %H:%M} ET: no target slot in the next {LOOKAHEAD_MIN} min.")
        return
    rows = run(slots, now)
    append(rows)
    rebuild_summary()
    for r in rows:
        print(r)


if __name__ == "__main__":
    main()
