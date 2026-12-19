"""
kobusch_watch.py - watches Jost Kobusch's public expedition tracker (summit.day/@jost,
fed by a ZOLEO satellite device, roughly one fix per hour) and sends push alerts
to your phone via ntfy and/or a Discord webhook.

Data source: the rendered summit.day page (headless Chromium via Playwright).
The page text has time, altitude, sometimes speed and place events
("Reached BC", "Left Gorak Shep") - but no coordinates. So "moving / standing /
sleeping" is inferred from altitude, speed field and time of day. Run with
--dump-network once to capture the JSON the page loads; with that endpoint the
logic can be switched to real lat/lon later.

Usage:
    python kobusch_watch.py                 # run forever
    python kobusch_watch.py --once          # one poll, print status
    python kobusch_watch.py --test-notify   # send a test push
    python kobusch_watch.py --dump-network  # save JSON responses to ./dumps
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import time
import tomllib
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

KTM = timezone(timedelta(hours=5, minutes=45))  # Nepal, no DST
HERE = Path(__file__).resolve().parent

# --------------------------------------------------------------------------- config

DEFAULT_CONFIG = {
    "tracker_url": "https://summit.day/@jost",
    "poll_minutes": 10,
    "expedition_start": "2026-12-22",       # checkpoints only count from this date (Nepal time)
    "ntfy_topic": "",                        # e.g. "kobusch-7f3k9q" (pick something unguessable)
    "ntfy_server": "https://ntfy.sh",
    "discord_webhook": "",
    "stationary_hours": 3.0,
    "moving_hours": 6.0,
    "gap_hours": 3.0,                        # no new fix for this long -> alert
    "move_alt_delta_m": 60,                  # smoothed altitude change over 2 fixes that counts as moving
    "speed_counts_as_moving": False,         # summit.day often shows a flat "3.0 km/h"; looks estimated
    "night_start_hour": 19,                  # Nepal time
    "night_end_hour": 6,
    "rapid_descent_m": 300,
    "rapid_descent_window_h": 2.0,
    "rapid_descent_min_alt_m": 6000,
    "battery_low_pct": 20,
    "checkpoints": [
        # [altitude_m, label]  - sources: ExplorersWeb / AlanArnette reports on his earlier attempts
        [5500, "Advanced Base Camp (~5,500 m)"],
        [5700, "Camp 1 below the Lho La (~5,700 m)"],
        [6500, "6,500 m on the West Ridge"],
        [7000, "7,000 m"],
        [7366, "his 2021/22 high point (7,366 m)"],
        [7500, "old winter West Ridge record (7,500 m, 1984)"],
        [7537, "his own record from 2024/25 (7,537 m)"],
        [8000, "8,000 m"],
        [8500, "8,500 m"],
        [8800, "summit zone (8,800 m+)"],
    ],
}


def load_config(path: Path) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if path.exists():
        with path.open("rb") as f:
            cfg.update(tomllib.load(f))
    # env overrides, used by GitHub Actions secrets
    import os
    for key in ("ntfy_topic", "discord_webhook"):
        if os.environ.get(key.upper()):
            cfg[key] = os.environ[key.upper()]
    return cfg


# --------------------------------------------------------------------------- parsing (pure)

ITEM_RE = re.compile(
    r"^(?P<time>\d{1,2}:\d{2}\s?[AP]M)\s*(?:·\s*)?"
    r"(?P<alt>[\d,]+)\s*m\b"
    r"(?:\s*·\s*(?P<speed>[\d.]+)\s*km/h)?"
    r"(?P<rest>.*)$"
)
DAY_RE = re.compile(r"^(Today|Yesterday|[A-Z][a-z]{2} \d{1,2})$")
AGE_RE = re.compile(r"\b(\d+)\s*(min|h|hr|hrs|hour|hours|d|day|days)\s+ago\b")
BATTERY_RE = re.compile(r"O₂\s*\d+\s*%\s*(\d{1,3})\s*%")


@dataclass
class Point:
    t: datetime
    alt: int
    speed: float | None
    note: str

    @property
    def key(self) -> str:
        return self.t.isoformat()


def parse_item(text: str) -> tuple[str, int, float | None, str] | None:
    m = ITEM_RE.match(" ".join(text.split()))
    if not m:
        return None
    alt = int(m["alt"].replace(",", ""))
    speed = float(m["speed"]) if m["speed"] else None
    note = m["rest"].strip().lstrip("·").strip()
    return m["time"], alt, speed, note


def resolve_day(label: str, now_ktm: datetime) -> datetime.date:
    today = now_ktm.date()
    if label == "Today":
        return today
    if label == "Yesterday":
        return today - timedelta(days=1)
    d = datetime.strptime(f"{label} {today.year}", "%b %d %Y").date()
    if d > today + timedelta(days=1):  # e.g. "Dec 30" seen in January
        d = d.replace(year=today.year - 1)
    return d


def to_point(day_label: str | None, item_text: str, now_ktm: datetime) -> Point | None:
    if not day_label:
        return None
    parsed = parse_item(item_text)
    if not parsed:
        return None
    tstr, alt, speed, note = parsed
    tm = datetime.strptime(tstr.replace(" ", ""), "%I:%M%p").time()
    dt = datetime.combine(resolve_day(day_label, now_ktm), tm, tzinfo=KTM)
    return Point(dt, alt, speed, note)


def parse_battery(body_text: str) -> int | None:
    m = BATTERY_RE.search(body_text)
    return int(m[1]) if m else None


def parse_snapshot(raw: dict, now_ktm: datetime) -> tuple[list[Point], int | None]:
    pts: dict[str, Point] = {}
    for it in raw.get("items", []):
        p = to_point(it.get("day"), it.get("text", ""), now_ktm)
        if p:
            pts[p.key] = p
    return sorted(pts.values(), key=lambda p: p.t), parse_battery(raw.get("bodyText", ""))


# --------------------------------------------------------------------------- analysis (pure)

@dataclass
class Alert:
    title: str
    message: str
    priority: int = 3  # ntfy 1..5


@dataclass
class State:
    initialized: bool = False
    seen: list[str] = field(default_factory=list)
    checkpoints_hit: list[int] = field(default_factory=list)
    gap_alerted_for: str = ""
    stationary_alerted_for: str = ""
    sleep_alerted_for: str = ""
    moving_alerted_for: str = ""
    moving_last_alert_h: float = 0.0
    descent_alerted_for: str = ""
    battery_alerted: bool = False


def smoothed(points: list[Point]) -> list[float]:
    alts = [p.alt for p in points]
    out = []
    for i in range(len(alts)):
        win = alts[max(0, i - 1): i + 2]
        out.append(statistics.median(win))
    return out


def trailing_run(points: list[Point], sm: list[float], cfg: dict) -> tuple[str, datetime] | None:
    """Return ('moving'|'stationary', run_start_time) for the newest stretch of fixes."""
    if len(points) < 2:
        return None

    def moving(i: int) -> bool:  # step i-1 -> i; altitude compared over 2 steps to beat noise
        j = max(0, i - 2)
        if cfg["speed_counts_as_moving"] and points[i].speed is not None:
            return True
        return abs(sm[i] - sm[j]) >= cfg["move_alt_delta_m"]

    last = len(points) - 1
    kind = moving(last)
    i = last
    while i >= 1 and moving(i) == kind:
        i -= 1
    return ("moving" if kind else "stationary"), points[i].t


def is_night(t: datetime, cfg: dict) -> bool:
    h = t.astimezone(KTM).hour
    s, e = cfg["night_start_hour"], cfg["night_end_hour"]
    return h >= s or h < e


def fmt_t(t: datetime) -> str:
    return t.astimezone(KTM).strftime("%d.%m. %H:%M") + " Nepal"


def analyze(points: list[Point], battery: int | None, state: State, cfg: dict,
            now: datetime) -> list[Alert]:
    alerts: list[Alert] = []
    if not points:
        return alerts
    sm = smoothed(points)
    latest = points[-1]
    start = datetime.fromisoformat(cfg["expedition_start"]).replace(tzinfo=KTM)
    first_run = not state.initialized

    # new fixes + place events from summit.day
    new = [p for p in points if p.key not in state.seen]
    if not first_run:
        for p in new:
            if p.note:
                alerts.append(Alert(f"Jost: {p.note}", f"{p.note} at {p.alt} m ({fmt_t(p.t)})", 4))

    # checkpoints (smoothed altitude, only after expedition start)
    for alt_m, label in sorted(cfg["checkpoints"]):
        if alt_m in state.checkpoints_hit:
            continue
        hit = next((p for p, s in zip(points, sm) if p.t >= start and s >= alt_m), None)
        if hit:
            state.checkpoints_hit.append(alt_m)
            if not first_run:
                alerts.append(Alert(f"Jost passed {alt_m} m",
                                    f"Reached {label}. Fix: {hit.alt} m at {fmt_t(hit.t)}", 5))

    # signal gap
    age_h = (now - latest.t).total_seconds() / 3600
    if age_h >= cfg["gap_hours"]:
        if state.gap_alerted_for != latest.key:
            state.gap_alerted_for = latest.key
            alerts.append(Alert("Jost: no new position",
                                f"Last fix {age_h:.1f} h ago at {latest.alt} m ({fmt_t(latest.t)}). "
                                "Could be cold battery, terrain or tent - not necessarily a problem.", 4))
    elif state.gap_alerted_for and state.gap_alerted_for != latest.key and not first_run:
        state.gap_alerted_for = ""
        alerts.append(Alert("Jost: tracker back", f"New fix at {latest.alt} m ({fmt_t(latest.t)})", 3))

    # moving / standing / sleeping
    run = trailing_run(points, sm, cfg)
    if run:
        kind, run_start = run
        run_h = (latest.t - run_start).total_seconds() / 3600
        key = run_start.isoformat()
        if kind == "stationary" and run_h >= cfg["stationary_hours"]:
            night = is_night(latest.t, cfg)
            if night and state.sleep_alerted_for != key:
                state.sleep_alerted_for = key
                alerts.append(Alert("Jost is probably sleeping",
                                    f"No movement for {run_h:.0f} h at ~{round(sm[-1])} m, night in Nepal "
                                    f"({fmt_t(latest.t)}).", 2))
            elif not night and state.stationary_alerted_for != key:
                state.stationary_alerted_for = key
                alerts.append(Alert("Jost has been stationary",
                                    f"No movement for {run_h:.0f} h at ~{round(sm[-1])} m "
                                    f"(since {fmt_t(run_start)}).", 3))
        if kind == "moving" and run_h >= cfg["moving_hours"]:
            if state.moving_alerted_for != key:
                state.moving_alerted_for, state.moving_last_alert_h = key, 0.0
            if run_h - state.moving_last_alert_h >= cfg["moving_hours"] or state.moving_last_alert_h == 0.0:
                state.moving_last_alert_h = run_h
                gain = round(sm[-1] - sm[points.index(next(p for p in points if p.t == run_start))])
                alerts.append(Alert("Jost has been moving a long time",
                                    f"On the move for {run_h:.0f} h, net {gain:+d} m, now ~{round(sm[-1])} m.", 3))

    # rapid descent high up
    win_start = latest.t - timedelta(hours=cfg["rapid_descent_window_h"])
    win = [(p, s) for p, s in zip(points, sm) if p.t >= win_start]
    if len(win) >= 2:
        top = max(s for _, s in win)
        drop = top - win[-1][1]
        if top >= cfg["rapid_descent_min_alt_m"] and drop >= cfg["rapid_descent_m"]:
            if state.descent_alerted_for != latest.key:
                state.descent_alerted_for = latest.key
                alerts.append(Alert("Jost: fast descent",
                                    f"Down ~{drop:.0f} m in {cfg['rapid_descent_window_h']:.0f} h "
                                    f"from ~{top:.0f} m, now ~{win[-1][1]:.0f} m. Likely turning around.", 5))

    # tracker battery
    if battery is not None:
        if battery <= cfg["battery_low_pct"] and not state.battery_alerted:
            state.battery_alerted = True
            alerts.append(Alert("Jost: tracker battery low", f"Tracker battery at {battery} %.", 3))
        elif battery > cfg["battery_low_pct"] + 10:
            state.battery_alerted = False

    if first_run:
        state.initialized = True
        alerts.append(Alert("Kobusch watcher started",
                            f"Last fix {latest.alt} m at {fmt_t(latest.t)}, {len(points)} fixes on page, "
                            f"tracker battery {battery if battery is not None else '?'} %.", 2))

    state.seen = (state.seen + [p.key for p in new])[-1000:]
    return alerts


# --------------------------------------------------------------------------- I/O

EXTRACT_JS = r"""
() => {
  const dayRe = /^(Today|Yesterday|[A-Z][a-z]{2} \d{1,2})$/;
  const timeRe = /^\d{1,2}:\d{2}\s?(AM|PM)/;
  const items = [];
  let day = null;
  const w = document.createTreeWalker(document.body, NodeFilter.SHOW_ELEMENT);
  while (w.nextNode()) {
    const el = w.currentNode;
    if (el.tagName === 'LI') {
      const t = (el.innerText || '').replace(/\s+/g, ' ').trim();
      if (timeRe.test(t)) items.push({ day, text: t });
      continue;
    }
    if (el.children.length === 0) {
      const t = (el.textContent || '').trim();
      if (dayRe.test(t)) day = t;
    }
  }
  return { items, bodyText: document.body.innerText };
}
"""


class Scraper:
    def __init__(self, url: str, dump_dir: Path | None = None):
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=True)
        self._page = self._browser.new_page(viewport={"width": 1280, "height": 1600})
        self.url = url
        if dump_dir:
            dump_dir.mkdir(exist_ok=True)
            self._page.on("response", lambda r: self._dump(r, dump_dir))

    @staticmethod
    def _dump(resp, d: Path) -> None:
        try:
            if "json" not in (resp.headers.get("content-type") or ""):
                return
            name = re.sub(r"[^A-Za-z0-9._-]+", "_", resp.url)[:150] + ".json"
            (d / name).write_bytes(resp.body())
            with (d / "_urls.txt").open("a", encoding="utf-8") as f:
                f.write(f"{resp.status} {resp.url}\n")
        except Exception:
            pass

    def snapshot(self) -> dict:
        self._page.goto(self.url, wait_until="domcontentloaded", timeout=90_000)
        self._page.wait_for_function(
            "() => [...document.querySelectorAll('li')].some(li => /\\d+\\s*m/.test(li.innerText))",
            timeout=90_000)
        self._page.wait_for_timeout(2000)
        return self._page.evaluate(EXTRACT_JS)

    def close(self) -> None:
        self._browser.close()
        self._pw.stop()


def send(alert: Alert, cfg: dict) -> None:
    import requests
    print(f"[{datetime.now():%H:%M:%S}] {alert.title} | {alert.message}", flush=True)
    if cfg["ntfy_topic"]:
        try:
            requests.post(f"{cfg['ntfy_server'].rstrip('/')}/{cfg['ntfy_topic']}",
                          data=alert.message.encode("utf-8"),
                          headers={"Title": alert.title.encode("ascii", "replace").decode(),
                                   "Priority": str(alert.priority), "Tags": "mountain_snow"},
                          timeout=20).raise_for_status()
        except Exception as e:
            print(f"  ntfy failed: {e}", file=sys.stderr)
    if cfg["discord_webhook"]:
        try:
            requests.post(cfg["discord_webhook"],
                          json={"content": f"**{alert.title}**\n{alert.message}"},
                          timeout=20).raise_for_status()
        except Exception as e:
            print(f"  discord failed: {e}", file=sys.stderr)


def load_state(p: Path) -> State:
    if p.exists():
        try:
            return State(**json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            pass
    return State()


def save_state(p: Path, s: State) -> None:
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(s), indent=1), encoding="utf-8")
    tmp.replace(p)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(HERE / "config.toml"))
    ap.add_argument("--state", default=str(HERE / "state.json"))
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--test-notify", action="store_true")
    ap.add_argument("--dump-network", action="store_true")
    args = ap.parse_args()

    cfg = load_config(Path(args.config))
    if args.test_notify:
        send(Alert("Kobusch watcher test", "If you see this on your phone, notifications work.", 3), cfg)
        return 0
    if not cfg["ntfy_topic"] and not cfg["discord_webhook"]:
        print("Note: no ntfy_topic or discord_webhook set - alerts only print to console.")

    state_path = Path(args.state)
    state = load_state(state_path)
    scraper = Scraper(cfg["tracker_url"], HERE / "dumps" if args.dump_network else None)
    fails = 0
    rc = 0
    try:
        while True:
            try:
                raw = scraper.snapshot()
                points, battery = parse_snapshot(raw, datetime.now(KTM))
                if not points:
                    raise RuntimeError("page loaded but no fixes parsed (layout changed?)")
                for a in analyze(points, battery, state, cfg, datetime.now(timezone.utc)):
                    send(a, cfg)
                save_state(state_path, state)
                last = points[-1]
                print(f"[{datetime.now():%H:%M:%S}] ok: {len(points)} fixes, last {last.alt} m "
                      f"{fmt_t(last.t)}, battery {battery}", flush=True)
                fails = 0
            except Exception as e:
                fails += 1
                print(f"[{datetime.now():%H:%M:%S}] poll failed ({fails}): {e}", file=sys.stderr, flush=True)
                rc = 1
                if fails == 3:
                    send(Alert("Kobusch watcher problem", f"Can't read the tracker page: {e}", 3), cfg)
            if args.once:
                break
            time.sleep(cfg["poll_minutes"] * 60)
    except KeyboardInterrupt:
        pass
    finally:
        scraper.close()
    return rc


if __name__ == "__main__":
    sys.exit(main())
