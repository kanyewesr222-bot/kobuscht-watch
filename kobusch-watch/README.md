# Kobusch Watch

Push alerts for Jost Kobusch's Everest winter expedition, read from his public tracker
page https://summit.day/@jost (ZOLEO satellite device, about one fix per hour).

## Setup (Windows, Python 3.11+)

```
py -m pip install -r requirements.txt
py -m playwright install chromium
copy config.example.toml config.toml      (then set ntfy_topic)
py kobusch_watch.py --test-notify
py kobusch_watch.py --once
py kobusch_watch.py
```

Phone: install the **ntfy** app (Android/iOS), add a subscription with the same topic
name as `ntfy_topic`. The PC must stay on while the script runs (or run it on any
always-on box / VPS that has Python).

## Alerts

| Alert | Rule |
|---|---|
| Place event | summit.day labels a fix, e.g. "Reached BC", "Left Gorak Shep" |
| Checkpoint | smoothed altitude (median of 3 fixes) crosses a configured altitude, once each |
| Stationary | altitude flat for `stationary_hours` during the day |
| Probably sleeping | same, but at night in Nepal (19:00–06:00) |
| Moving long | altitude changing for `moving_hours`, repeats every `moving_hours` |
| No new position | no fix for `gap_hours`; "tracker back" when one arrives |
| Fast descent | ≥300 m down within 2 h above 6,000 m |
| Battery low | tracker battery ≤ 20 % |

## Limits

- The page text has no coordinates, so standing/moving/sleeping is inferred from altitude
  and time of day. Horizontal walking on flat glacier looks "stationary".
- Tracker altitude is noisy (±100–250 m between hourly fixes at base camp), hence the smoothing.
- If summit.day changes its page layout, parsing breaks; after 3 failed polls you get a
  "watcher problem" push.
- `--dump-network` saves the JSON the page loads into `dumps/`. If it contains lat/lon,
  the analyzer can be switched to real distance-based movement detection.
