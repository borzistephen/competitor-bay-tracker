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
  - uSchedule (per-bay picker): Fairways On High, Paradise Family Golf
  - Acuity Scheduling (per-bay calendars): X-Golf Methuen
  - uSchedule (no per-bay picker, so only "full" or "space"): The Clubhouse Middleton
  - yourgolfbooking.com public bookings feed: Matchplay Andover
  - Back Nine Golf public availability feed: Back Nine Southborough (24/7 self-serve)

Run it a few times before each target slot (see the GitHub Actions workflow).
Each run appends one row per bay to data/occupancy_log.csv and rebuilds
data/summary.md from the latest snapshot of each slot.

    python tracker.py              # check any target slot starting in the next 135 min
    python tracker.py --target "2026-12-08 19:00"   # check a specific slot now
"""
import argparse
import subprocess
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
# Every day, every two hours from 9 AM to 9 PM: morning, late morning, lunch,
# afternoon, late afternoon, evening peak and late evening.
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
HOURS = [9, 11, 13, 15, 17, 19, 21]


def _hour_label(h):
    return f"{(h - 1) % 12 + 1} {'AM' if h < 12 else 'PM'}"


TARGETS = [(d, dt.time(h, 0), f"{DAYS[d]} {_hour_label(h)}") for d in range(7) for h in HOURS]
# Each run checks every slot still ahead today, so a late or skipped GitHub run
# only costs freshness, not data: the summary uses the last check before a slot.
# Only read a slot in the last minutes before it starts, so last-minute bookings count.
# Runs are scheduled 16, 12, 8 and 4 minutes before each slot; the latest reading wins.
LOOKAHEAD_MIN = 20
MIN_LEAD_MIN = 1  # a run that starts later than this (GitHub delays) skips the slot

# uSchedule alias -> (venue name, list of (service_id or None for the default, label))
VENUES = {
    "fairwaysonhigh": ("Fairways On High", [(None, "Sim")]),
    "paradisefamilygolf": ("Paradise Family Golf", [(None, "Sim")]),
    "theclubhousege": ("The Clubhouse Middleton", [("23090", "Any bay")]),
}
# yourgolfbooking.com venue slug -> venue name
YGB_VENUES = {
    "matchplay": "Matchplay Andover",
}
YGB_API = "https://api.yourgolfbooking.com/venue"
# Back Nine Golf franchise slug -> venue name (public per-bay bookings feed)
B9_VENUES = {
    "southborough-ma": "Back Nine Southborough",
}
# Acuity Scheduling (*.as.me): venue -> (owner id, [(appointment type id, {calendar id: bay name})]).
# X-Golf Methuen's live calendar; its old uSchedule page still lists every bay as free.
ACUITY_VENUES = {
    "X-Golf Methuen": ("xgolfmethuen", "0126eb1b", [
        ("95403355", {"14290213": "Bay 1", "14304299": "Bay 2 - RH Only", "14307461": "Bay 3",
                      "14307465": "Bay 4", "14307472": "Bay 5", "14307477": "Bay 6",
                      "14307483": "Bay 7"}),
        ("95801757", {"14300899": "Private Bay"}),
    ]),
}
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

    def day_times(self, date, rid_bays=None):
        """Open start times for a date: {bay_value: set(times)} (None key if no bay picker)."""
        self.set("start_date", f"{date.month}/{date.day}/{date.year}")
        self.set("single_date")
        html = self.page()
        m = SELECT_RE.search(html)
        if not m:
            return None, [], {None: self.open_times(html)}
        rid = m.group(1)
        opts = OPTION_RE.findall(m.group(2))
        bays = [(v, " ".join(n.split())) for v, n in opts if v != "-1"]
        times = {}
        for value, _ in bays:
            self.set("resource", f"{rid}~{value}")
            times[value] = self.open_times(self.page())
        if any(v == "-1" for v, _ in opts):
            self.set("resource", f"{rid}~-1")
        return rid, bays, times

    def check_day(self, service_id, slots):
        """For slots on one date: {slot: {bay_name: status}}.

        status is open/booked for per-bay venues, space/full for any-bay ones, or
        closed when no bay is bookable then and the same time a week later is not
        offered either (or for a seasonal bay in CLOSED_BAYS with no times)."""
        self.page()  # start a session
        if service_id:
            self.set("service_id", service_id)
        self.set("length", "60")
        date = slots[0].date()
        rid, bays, times = self.day_times(date)
        later = None  # times a week later, fetched only if needed
        names = dict(bays) if bays else {None: None}
        out = {}
        for slot in slots:
            key = slot.strftime("%m%d%Y%H%M")
            res = {}
            for value, name in names.items():
                t = times[value]
                if name and any(c in name.lower() for c in CLOSED_BAYS) and not t:
                    res[name] = "closed"
                elif self.any_bay:
                    res[name] = "space" if key in t else "full"
                else:
                    res[name] = "open" if key in t else "booked"
            if res and not any(v in ("open", "space") for v in res.values()):
                if later is None:
                    later = self.day_times(date + dt.timedelta(days=7))[2]
                lkey = (slot + dt.timedelta(days=7)).strftime("%m%d%Y%H%M")
                if not any(lkey in t for t in later.values()):
                    res = {k: "closed" for k in res}
            out[slot] = res
        return out


def ygb_check(slug, slots):
    """Matchplay etc.: read the public bookings feed once and mark bays overlapping each hour."""
    s = requests.Session()
    s.headers["User-Agent"] = "Mozilla/5.0 (bay-occupancy-study)"
    s.headers["Origin"] = "https://yourgolfbooking.com"
    bays = s.get(f"{YGB_API}/{slug}/bays", timeout=30).json()
    bays = [b for b in bays if b.get("bookable") and "WAITLIST" not in (b.get("label") or "").upper()]
    day = slots[0].replace(hour=0, minute=0)
    q = {"from": day.isoformat(), "to": (day + dt.timedelta(days=1, hours=8)).isoformat()}
    bookings = s.get(f"{YGB_API}/{slug}/bookings/public", params=q, timeout=30).json()
    spans = []
    for b in bookings:
        if b.get("type") != "bay" or "cancel" in (b.get("status") or ""):
            continue
        spans.append((b.get("bayId"),
                      dt.datetime.fromisoformat(b["start"].replace("Z", "+00:00")),
                      dt.datetime.fromisoformat(b["end"].replace("Z", "+00:00"))))
    out = {}
    for slot in slots:
        start = slot.astimezone(dt.timezone.utc)
        end = start + dt.timedelta(hours=1)
        busy = {bid for bid, bs, be in spans if bs < end and be > start}
        res = {}
        for b in bays:
            name = b.get("label") or f"Bay {b.get('ref')}"
            if name.isdigit():
                name = f"Bay {name}"
            res[name] = "booked" if b["id"] in busy else "open"
        out[slot] = res
    return out


def due_slots(now):
    found = []
    for day_offset in (0,):
        d = (now + dt.timedelta(days=day_offset)).date()
        if not (START_DATE <= d <= END_DATE):
            continue
        for wd, t, label in TARGETS:
            if d.weekday() != wd:
                continue
            slot = dt.datetime.combine(d, t, ET)
            mins = (slot - now).total_seconds() / 60
            if MIN_LEAD_MIN <= mins <= LOOKAHEAD_MIN:
                found.append((slot, label))
    return found


def label_for(slot):
    for wd, t, label in TARGETS:
        if slot.weekday() == wd and slot.time() == t:
            return label
    return slot.strftime("%a %-I:%M %p")


def b9_check(slug, slots):
    """Back Nine Golf: the public availability feed lists each bay's bookings for a date."""
    s = requests.Session()
    s.headers["User-Agent"] = "Mozilla/5.0 (bay-occupancy-study)"
    s.headers["Accept"] = "application/json"
    r = s.post(f"https://thebackninegolf.com/local/{slug}/bookings/fetch_availability",
               json={"date": slots[0].strftime("%Y-%m-%d"), "franchise_slug": slug,
                     "booking_type": "booking"}, timeout=30)
    r.raise_for_status()
    data = r.json()
    if data.get("error"):
        raise RuntimeError(str(data.get("message") or "availability error"))
    data = data.get("data") or {}
    bays = {str(b["id"]): b.get("title") or f"Bay {b['id']}" for b in data.get("bays", [])
            if b.get("is_active") and b.get("is_live")}
    spans = [(str(b.get("resourceId")), dt.datetime.fromisoformat(b["start"]),
              dt.datetime.fromisoformat(b["end"])) for b in data.get("booked", [])]
    out = {}
    for slot in slots:
        end = slot + dt.timedelta(hours=1)
        busy = {rid for rid, bs, be in spans if bs < end and be > slot}
        out[slot] = {name: ("booked" if rid in busy else "open") for rid, name in bays.items()}
    return out


def acuity_check(sub, owner, services, slots):
    """Acuity: per-bay calendars list the 1-hour start times still bookable."""
    s = requests.Session()
    s.headers["User-Agent"] = "Mozilla/5.0 (bay-occupancy-study)"
    s.headers["Accept"] = "application/json"

    def times(type_id, cal, date):
        r = s.get(f"https://{sub}.as.me/api/scheduling/v1/availability/times",
                  params={"owner": owner, "appointmentTypeId": type_id, "calendarId": cal,
                          "startDate": date.isoformat(), "maxDays": 1,
                          "timezone": "America/New_York"}, timeout=30)
        r.raise_for_status()
        time.sleep(0.3)
        return {t["time"][:16] for t in (r.json().get(date.isoformat()) or [])}

    date = slots[0].date()
    avail = {name: times(tid, cal, date) for tid, cals in services for cal, name in cals.items()}
    later = None
    out = {}
    for slot in slots:
        key = slot.strftime("%Y-%m-%dT%H:%M")
        res = {name: ("open" if key in t else "booked") for name, t in avail.items()}
        if not any(v == "open" for v in res.values()):
            if later is None:
                d7 = date + dt.timedelta(days=7)
                later = set().union(*(times(tid, cal, d7) for tid, cals in services for cal in cals))
            if (slot + dt.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M") not in later:
                res = {k: "closed" for k in res}
        out[slot] = res
    return out


def run(slots, now):
    rows = []

    def add(slot, label, venue_name, bay, status):
        rows.append({
            "checked_at_et": now.strftime("%Y-%m-%d %H:%M"),
            "minutes_before": round((slot - now).total_seconds() / 60),
            "slot": slot.strftime("%Y-%m-%d %H:%M"),
            "slot_label": label,
            "venue": venue_name,
            "bay": bay,
            "status": status,
        })

    labels = dict(slots)
    by_date = {}
    for slot, _ in slots:
        by_date.setdefault(slot.date(), []).append(slot)
    for day_slots in by_date.values():
        day_slots.sort()
        for alias, (venue_name, services) in VENUES.items():
            for service_id, svc_label in services:
                try:
                    v = Venue(alias)
                    v.any_bay = svc_label == ANY_BAY
                    result = v.check_day(service_id, day_slots)
                except Exception as e:  # log the failure instead of crashing the whole run
                    print(f"ERROR {venue_name} {svc_label}: {e}", file=sys.stderr)
                    result = {sl: {svc_label: f"error: {e.__class__.__name__}"} for sl in day_slots}
                for slot, res in result.items():
                    for bay, status in res.items():
                        add(slot, labels[slot], venue_name, bay or svc_label, status)
        for venue_name, (sub, owner, services) in ACUITY_VENUES.items():
            try:
                result = acuity_check(sub, owner, services, day_slots)
            except Exception as e:
                print(f"ERROR {venue_name}: {e}", file=sys.stderr)
                result = {sl: {"Bays": f"error: {e.__class__.__name__}"} for sl in day_slots}
            for slot, res in result.items():
                for bay, status in res.items():
                    add(slot, labels[slot], venue_name, bay, status)
        for slug, venue_name in B9_VENUES.items():
            try:
                result = b9_check(slug, day_slots)
            except Exception as e:
                print(f"ERROR {venue_name}: {e}", file=sys.stderr)
                result = {sl: {"Bays": f"error: {e.__class__.__name__}"} for sl in day_slots}
            for slot, res in result.items():
                for bay, status in res.items():
                    add(slot, labels[slot], venue_name, bay, status)
        for slug, venue_name in YGB_VENUES.items():
            try:
                result = ygb_check(slug, day_slots)
            except Exception as e:
                print(f"ERROR {venue_name}: {e}", file=sys.stderr)
                result = {sl: {"Bays": f"error: {e.__class__.__name__}"} for sl in day_slots}
            for slot, res in result.items():
                for bay, status in res.items():
                    add(slot, labels[slot], venue_name, bay, status)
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
    seen = set()  # two runs can read the same slot in the same minute
    for r in rows:
        k = (r["slot"], r["venue"])
        if r["checked_at_et"] != latest[k] or (k, r["bay"]) in seen:
            continue
        seen.add((k, r["bay"]))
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


READ_LEAD_MIN = 4  # waiter mode reads each slot this many minutes before it starts


def git_save():
    """Commit and push data/ (waiter mode runs for hours, so it saves after every slot)."""
    sh = lambda *c: subprocess.run(c, check=False, capture_output=True, text=True)
    sh("git", "add", "data")
    if sh("git", "diff", "--cached", "--quiet").returncode == 0:
        return
    sh("git", "commit", "-m", f"Log bay occupancy {dt.datetime.now(dt.timezone.utc):%Y-%m-%dT%H:%MZ}")
    for attempt in range(5):
        if sh("git", "pull", "--rebase", "origin", "main").returncode != 0:
            sh("git", "rebase", "--abort")
            sh("git", "reset", "--hard", "origin/main")
            print("WARNING: rebase failed; reading dropped", file=sys.stderr)
            return
        if sh("git", "push", "origin", "HEAD:main").returncode == 0:
            return
        time.sleep(5 * (attempt + 1))
    print("WARNING: could not push", file=sys.stderr)


def wait_mode(hours, lead):
    """Stay up for `hours`, reading each of today's slots `lead` minutes before it starts."""
    start = dt.datetime.now(ET)
    d = start.date()
    if not (START_DATE <= d <= END_DATE):
        print("Outside the study dates.")
        return
    todo = []
    for wd, t, label in TARGETS:
        if d.weekday() != wd:
            continue
        slot = dt.datetime.combine(d, t, ET)
        read_at = slot - dt.timedelta(minutes=lead)
        if start < slot - dt.timedelta(minutes=MIN_LEAD_MIN) and read_at <= start + dt.timedelta(hours=hours):
            todo.append((read_at, slot, label))
    for read_at, slot, label in sorted(todo):
        wait = (read_at - dt.datetime.now(ET)).total_seconds()
        if wait > 0:
            print(f"Waiting {wait / 60:.0f} min to read {label}", flush=True)
            time.sleep(wait)
        now = dt.datetime.now(ET).replace(second=0, microsecond=0)
        if (slot - now).total_seconds() / 60 < MIN_LEAD_MIN:
            continue
        subprocess.run(["git", "pull", "--rebase", "origin", "main"], capture_output=True)
        rows = run([(slot, label)], now)
        append(rows)
        rebuild_summary()
        git_save()
        print(f"Read {label}: {len(rows)} rows", flush=True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--target", help='check this slot now, e.g. "2026-12-08 19:00" (Eastern)')
    p.add_argument("--wait-hours", type=float,
                   help="stay up this long, reading each slot a few minutes before it starts")
    p.add_argument("--lead", type=int, default=READ_LEAD_MIN, help="minutes before each slot to read it")
    a = p.parse_args()
    if a.wait_hours:
        wait_mode(a.wait_hours, a.lead)
        return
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
