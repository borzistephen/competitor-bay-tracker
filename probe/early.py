"""One-off: who takes bookings 4-9 AM ET, and how booked are those hours."""
import datetime as dt, requests, sys
sys.path.insert(0, ".")
import tracker
ET = tracker.ET
UTC = dt.timezone.utc
s = requests.Session(); s.headers["User-Agent"] = "Mozilla/5.0 (bay-occupancy-study)"
days_past = [dt.date(2026, 12, d) for d in range(6, 14)]
days_future = [dt.date(2026, 12, 14), dt.date(2026, 12, 15), dt.date(2026, 12, 19), dt.date(2026, 12, 20)]

def hours_busy(spans, day, nbays):
    out = []
    for h in range(4, 10):
        st = dt.datetime.combine(day, dt.time(h), ET); en = st + dt.timedelta(hours=1)
        out.append(f"{h}AM:{len({b for b, bs, be in spans if bs < en and be > st})}/{nbays}")
    return " ".join(out)

print("== Matchplay (bookings feed)")
s.headers["Origin"] = "https://yourgolfbooking.com"
bays = [b for b in s.get(f"{tracker.YGB_API}/matchplay/bays", timeout=30).json()
        if b.get("bookable") and "WAITLIST" not in (b.get("label") or "").upper()]
for d in days_past + days_future:
    st = dt.datetime.combine(d, dt.time(0), ET)
    bk = s.get(f"{tracker.YGB_API}/matchplay/bookings/public",
               params={"from": st.isoformat(), "to": (st + dt.timedelta(hours=11)).isoformat()}, timeout=30).json()
    spans = [(b.get("bayId"), dt.datetime.fromisoformat(b["start"].replace("Z", "+00:00")),
              dt.datetime.fromisoformat(b["end"].replace("Z", "+00:00"))) for b in bk
             if b.get("type") == "bay" and "cancel" not in (b.get("status") or "")]
    first = min((x[1] for x in spans), default=None)
    print(d, d.strftime("%a"), hours_busy(spans, d, len(bays)), "earliest booking:", first.astimezone(ET).strftime("%H:%M") if first else "-")
s.headers.pop("Origin")

print("== Back Nine (bookings feed)")
for d in days_past + days_future:
    r = s.post("https://thebackninegolf.com/local/southborough-ma/bookings/fetch_availability",
               json={"date": d.isoformat(), "franchise_slug": "southborough-ma", "booking_type": "booking"}, timeout=30)
    data = (r.json().get("data") or {})
    bays = [b for b in data.get("bays", []) if b.get("is_active") and b.get("is_live")]
    spans = [(str(b.get("resourceId")), dt.datetime.fromisoformat(b["start"]), dt.datetime.fromisoformat(b["end"]))
             for b in data.get("booked", [])]
    spans = [(a, (bs if bs.tzinfo else bs.replace(tzinfo=ET)), (be if be.tzinfo else be.replace(tzinfo=ET))) for a, bs, be in spans]
    print(d, d.strftime("%a"), hours_busy(spans, d, len(bays)))

print("== uSchedule venues: earliest start offered per bay (future dates)")
for alias, (name, services) in tracker.VENUES.items():
    for sid, label in services:
        for d in days_future:
            try:
                v = tracker.Venue(alias); v.page()
                if sid: v.set("service_id", sid)
                v.set("length", "60")
                rid, bays, times = v.day_times(d)
                allt = sorted(set().union(*times.values())) if times else []
                early = [t[8:] for t in allt if int(t[8:10]) < 9]
                print(name, d, "earliest:", allt[0][8:] if allt else "-", "before 9AM:", early[:10])
            except Exception as e:
                print(name, d, "error", e)

print("== X-Golf (Acuity): earliest start per bay")
sub, owner, svcs = tracker.ACUITY_VENUES["X-Golf Methuen"]
for d in days_future:
    first = []
    for tid, cals in svcs:
        for cal, nm in cals.items():
            j = s.get(f"https://{sub}.as.me/api/scheduling/v1/availability/times",
                      params={"owner": owner, "appointmentTypeId": tid, "calendarId": cal, "startDate": d.isoformat(),
                              "maxDays": 1, "timezone": "America/New_York"}, timeout=30).json()
            ts = sorted(t["time"][11:16] for t in (j.get(d.isoformat()) or []))
            first.append(ts[0] if ts else "-")
    print(d, "earliest per bay:", first)
