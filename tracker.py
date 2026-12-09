#!/usr/bin/env python3
"""Competitor sim bay occupancy tracker.

Reads the public online booking calendars of nearby simulator venues and logs,
bay by bay, whether each simulator can still be booked for a 1-hour slot
starting at the target time. A bay that cannot be booked is counted as
"booked" (it may also be blocked for a league or maintenance; the calendar
does not say which). If no bay is bookable and the same time a week later is
not offered either, the venue is "closed" at that time and left out. Seasonal
bays in CLOSED_BAYS (Paradise's outdoor pavilions) are also "closed".

Venues and sources:
  - uSchedule (per-bay picker): Fairways On High, X-Golf Methuen, Paradise Family Golf
  - uSchedule (no per-bay picker, so only "full" or "space"): The Clubhouse Middleton
  - yourgolfbooking.com public bookings feed: Matchplay Andover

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
# Every day at 1 PM (daytime) and 7 PM (evening peak), plus Friday 11 AM
# (the only weekday morning X-Golf Methuen is open).
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
TARGETS = (
    [(d, dt.time(13, 0), f"{DAYS[d]} 1 PM") for d in range(7)]
    + [(d, dt.time(19, 0), f"{DAYS[d]} 7 PM") for d in range(7)]
    + [(4, dt.time(11, 0), "Fri 11 AM")]
)
LOOKAHEAD_MIN = 240  # GitHub can start scheduled runs up to an hour late

# uSchedule alias -> (venue name, list of (service_id or None for the default, label))
VENUES = {
    "fairwaysonhigh": ("Fairways On High", [(None, "Sim")]),
    "xgolfmethuen": ("X-Golf Methuen", [("36690", "Sim"), ("36729", "Private Room")]),
    "paradisefamilygolf": ("Paradise Family Golf", [(None, "Sim")]),
    "theclubhousege": ("The Clubhouse Middleton", [("23090", "Any bay")]),
}
# yourgolfbooking.com venue slug -> venue name
YGB_VENUES = {
    "matchplay": "Matchplay Andover",
}
YGB_API = "https://api.yourgolfbooking.com/venue"
ANY_BAY = "Any bay"
# Bays that are seasonal and never bookable in winter: logged as "closed" and left out.
# Any other bay with no open time left that day is fully booked, not closed.
CLOSED_BAYS = ("pavillion", "pavilion")  # venue only shows whether some bay is free: status "full" or "space"

FIELDS = ["checked_at_et", "minutes_before", "slot", "slot_label", "venue",
          "bay", "status"]
SLOT_RE = re.compile(r'class="([^"]*\btimeslot\b[^"]*)"\s+data-time="(\d{12})"')
SELECT_RE = re.compile(r'<select[^>]*id="resource(\d+)"[^>]*>(.*?)</select>', re.S)
OPTION_RE = re.compile(r'<option[^>]*value="(-?\d+)"[^>]*>([^<]*)</option>')


class Venue:
    def __init__(self, alias):
        self.alias = alias
        self.any_bay = False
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
        if not m:  # no per-bay picker
            times = self.open_times(html)
            if key not in times:
                later = slot + dt.timedelta(days=7)
                self.set("start_date", f"{later.month}/{later.day}/{later.year}")
                self.set("single_date")
                if later.strftime("%m%d%Y%H%M") not in self.open_times(self.page()):
                    return {None: "closed"}
            if self.any_bay:
                return {None: "space" if key in times else "full"}
            return {None: "open" if key in times else "booked"}
        rid = m.group(1)
        bays = [(v, " ".join(n.split())) for v, n in OPTION_RE.findall(m.group(2)) if v != "-1"]
        out = {}
        for value, name in bays:
            self.set("resource", f"{rid}~{value}")
            times = self.open_times(self.page())
            if any(c in name.lower() for c in CLOSED_BAYS) and not times:
                out[name] = "closed"
            else:
                out[name] = "open" if key in times else "booked"
        if out and not any(st == "open" for st in out.values()):
            # Nothing bookable at this time. If the same time a week later is not
            # offered on any bay either, the venue is closed then, not full.
            later = slot + dt.timedelta(days=7)
            self.set("start_date", f"{later.month}/{later.day}/{later.year}")
            self.set("single_date")
            lkey = later.strftime("%m%d%Y%H%M")
            offered = False
            for value, name in bays:
                self.set("resource", f"{rid}~{value}")
                if lkey in self.open_times(self.page()):
                    offered = True
                    break
            if not offered:
                out = {k: "closed" for k in out}
        if any(v == "-1" for v, _ in OPTION_RE.findall(m.group(2))):
            self.set("resource", f"{rid}~-1")
        return out


def ygb_check(slug, slot):
    """Matchplay etc.: read the public bookings feed and mark bays overlapping the hour."""
    s = requests.Session()
    s.headers["User-Agent"] = "Mozilla/5.0 (bay-occupancy-study)"
    s.headers["Origin"] = "https://yourgolfbooking.com"
    bays = s.get(f"{YGB_API}/{slug}/bays", timeout=30).json()
    bays = [b for b in bays if b.get("bookable") and "WAITLIST" not in (b.get("label") or "").upper()]
    day = slot.replace(hour=0, minute=0)
    q = {"from": day.isoformat(), "to": (day + dt.timedelta(days=1, hours=8)).isoformat()}
    bookings = s.get(f"{YGB_API}/{slug}/bookings/public", params=q, timeout=30).json()
    start = slot.astimezone(dt.timezone.utc)
    end = start + dt.timedelta(hours=1)
    busy = set()
    for b in bookings:
        if b.get("type") != "bay" or "cancel" in (b.get("status") or ""):
            continue
        bs = dt.datetime.fromisoformat(b["start"].replace("Z", "+00:00"))
        be = dt.datetime.fromisoformat(b["end"].replace("Z", "+00:00"))
        if bs < end and be > start:
            busy.add(b.get("bayId"))
    out = {}
    for b in bays:
        name = b.get("label") or f"Bay {b.get('ref')}"
        if name.isdigit():
            name = f"Bay {name}"
        out[name] = "booked" if b["id"] in busy else "open"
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
                    v = Venue(alias)
                    v.any_bay = svc_label == ANY_BAY
                    result = v.check(service_id, slot)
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
        for slug, venue_name in YGB_VENUES.items():
            try:
                result = ygb_check(slug, slot)
            except Exception as e:
                print(f"ERROR {venue_name}: {e}", file=sys.stderr)
                result = {"Bays": f"error: {e.__class__.__name__}"}
            for bay, status in result.items():
                rows.append({
                    "checked_at_et": now.strftime("%Y-%m-%d %H:%M"),
                    "minutes_before": mins,
                    "slot": slot.strftime("%Y-%m-%d %H:%M"),
                    "slot_label": label,
                    "venue": venue_name,
                    "bay": bay,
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
                                 "errors": 0, "closed": 0, "flag": None,
                                 "mins": r["minutes_before"]})
        if r["status"].startswith("error"):
            t["errors"] += 1
            continue
        if r["status"] == "closed":
            t["closed"] += 1
            continue
        if r["status"] in ("full", "space"):
            t["flag"] = r["status"]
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
        note = f" ({t['errors']} errors)" if t["errors"] else ""
        note += f" (+{t['closed']} closed)" if t["closed"] else ""
        if t["flag"]:
            booked, bays, pct = ("FULL" if t["flag"] == "full" else "has space"), "?", "n/a"
        elif t["closed"] and not t["total"]:
            booked, bays, pct = "closed", "", "n/a"
        else:
            booked, bays = t["booked"], t["total"]
        lines.append(f"| {slot} | {t['label']} | {venue} | {booked} | {bays}{note} "
                     f"| {pct} | {t['mins']} |")
        if t["total"]:
            a = avg.setdefault((t["label"], venue), [0, 0])
            a[0] += t["booked"]
            a[1] += t["total"]
    lines += ["", "## Average by time slot", "", "| When | Venue | Avg occupancy | Checks |", "|---|---|---|---|"]
    for (label, venue), (b, n) in sorted(avg.items()):
        checks = sum(1 for (s, v), t in table.items() if v == venue and t["label"] == label and t["total"])
        lines.append(f"| {label} | {venue} | {100 * b / n:.0f}% | {checks} |")
    full = {}
    for (slot, venue), t in table.items():
        if t["flag"]:
            f = full.setdefault((t["label"], venue), [0, 0])
            f[0] += t["flag"] == "full"
            f[1] += 1
    for (label, venue), (nf, n) in sorted(full.items()):
        lines.append(f"| {label} | {venue} | full {nf} of {n} times | {n} |")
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
