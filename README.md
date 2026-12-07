# Competitor bay occupancy tracker

Checks the public online booking calendars of **Fairways On High** (7 sims) and
**X-Golf Methuen** (7 sims + private room) before four weekly slots, for six weeks
(Dec 8 2026 to Jan 16 2027), and logs how many bays are booked.

| Slot | Why |
|---|---|
| Tue 7 PM | weeknight peak |
| Thu 7 PM | weeknight peak |
| Sat 1 PM | weekend daytime |
| Fri 11 AM | weekday daytime (Fri is the only weekday X-Golf opens before noon) |

## How it counts
For every bay, it asks the calendar whether that bay can be booked for a
1-hour slot starting at the target time. If not, the bay counts as **booked**.
Limits:
- A bay held for a league, event or maintenance looks the same as a booking.
- Walk-ins and phone bookings not entered in the calendar are not seen.
- A bay booked from 7:30 PM also blocks a 7:00 PM 1-hour slot, so it counts.

## Where the results go
- `data/occupancy_log.csv`: one row per bay per check (about 4 checks per slot).
- `data/summary.md`: occupancy per slot from the last check, and averages.

## Running
GitHub Actions runs `tracker.py` on the schedule in
`.github/workflows/track.yml`. To check a slot by hand, use **Run workflow**
with a target like `2026-12-08 19:00`, or locally:

    pip install requests
    python tracker.py --target "2026-12-08 19:00"

To change the slots or dates, edit `TARGETS`, `START_DATE` and `END_DATE` in
`tracker.py` and the matching cron lines in the workflow.
