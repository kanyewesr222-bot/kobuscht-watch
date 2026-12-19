from datetime import datetime, timedelta, timezone

import kobusch_watch as kw

NOW = datetime(2026, 12, 20, 4, 0, tzinfo=kw.KTM)


def P(h, alt, speed=None, note=""):
    return kw.Point(datetime(2026, 12, 23, 0, 0, tzinfo=kw.KTM) + timedelta(hours=h), alt, speed, note)


def test_parse_items_from_live_page_text():
    assert kw.parse_item("03:00 AM 5016 m") == ("03:00 AM", 5016, None, "")
    assert kw.parse_item("02:00 AM · 5074 m · 3.0 km/h") == ("02:00 AM", 5074, 3.0, "")
    assert kw.parse_item("10:24 PM 5140 m · 3.0 km/h · Left Gorak Shep") == ("10:24 PM", 5140, 3.0, "Left Gorak Shep")
    assert kw.parse_item("10:24 PM · 5140 m · 3.0 km/hLeft Gorak Shep")[3] == "Left Gorak Shep"
    assert kw.parse_item("09:24 PM 5148 m · Reached Gorak Shep")[3] == "Reached Gorak Shep"
    assert kw.parse_item("jost's time · GMT+5:45") is None


def test_days_and_battery():
    assert kw.resolve_day("Today", NOW).isoformat() == "2026-12-20"
    assert kw.resolve_day("Yesterday", NOW).isoformat() == "2026-12-19"
    assert kw.resolve_day("Dec 18", NOW).isoformat() == "2026-12-18"
    jan = datetime(2027, 1, 3, tzinfo=kw.KTM)
    assert kw.resolve_day("Dec 30", jan).isoformat() == "2026-12-30"
    p = kw.to_point("Yesterday", "11:00 PM 5226 m", NOW)
    assert p.t == datetime(2026, 12, 19, 23, 0, tzinfo=kw.KTM) and p.alt == 5226
    assert kw.parse_battery("Near Lobuche\n5,016\nm\nO₂ 53%\n84%\n48 h") == 84


def run(points, state=None, now=None, battery=80):
    cfg = dict(kw.DEFAULT_CONFIG)
    state = state or kw.State(initialized=True)
    now = now or points[-1].t + timedelta(minutes=30)
    return kw.analyze(points, battery, state, cfg, now), state


def titles(alerts):
    return [a.title for a in alerts]


def test_first_run_is_quiet_except_start():
    pts = [P(i, 5300 + i * 200) for i in range(6)]
    a, s = run(pts, kw.State())
    assert titles(a) == ["Kobusch watcher started"]
    assert 5500 in s.checkpoints_hit
    a, _ = run(pts, s)
    assert "Kobusch watcher started" not in titles(a)


def test_checkpoint_needs_smoothed_altitude():
    s = kw.State(initialized=True, checkpoints_hit=[5500, 5700, 6500])
    spike = [P(0, 6800), P(1, 7100), P(2, 6800)]  # single noisy spike above 7000
    a, s = run(spike, s)
    assert not any("7000" in t for t in titles(a))
    a, s = run(spike + [P(3, 7050), P(4, 7080)], s)
    assert "Jost passed 7000 m" in titles(a)
    a, s = run(spike + [P(3, 7050), P(4, 7080), P(5, 7090)], s)
    assert "Jost passed 7000 m" not in titles(a)


def test_place_events_once():
    s = kw.State(initialized=True)
    pts = [P(0, 5300), P(1, 5350, 3.0, "Reached BC")]
    a, s = run(pts, s)
    assert "Jost: Reached BC" in titles(a)
    a, s = run(pts, s)
    assert "Jost: Reached BC" not in titles(a)


def test_sleep_vs_stationary():
    night = [P(-4 + i, 6000 + (i % 2) * 20) for i in range(6)]  # 20:00..01:00, flat
    a, s = run(night)
    assert "Jost is probably sleeping" in titles(a)
    day = [P(8 + i, 6000 + (i % 2) * 20) for i in range(5)]  # 08:00..12:00
    a, _ = run(day)
    assert "Jost has been stationary" in titles(a)


def test_long_move_and_gap_and_descent():
    climb = [P(i, 5700 + i * 100) for i in range(8)]
    a, s = run(climb, kw.State(initialized=True, checkpoints_hit=[5500, 5700, 6500, 7000, 7366]))
    assert "Jost has been moving a long time" in titles(a)
    a, s = run(climb, s)
    assert "Jost has been moving a long time" not in titles(a)

    a, s = run(climb, s, now=climb[-1].t + timedelta(hours=4))
    assert "Jost: no new position" in titles(a)
    a, s = run(climb + [P(8, 6500)], s)
    assert "Jost: tracker back" in titles(a)

    down = [P(0, 7300), P(1, 7300), P(2, 7000), P(3, 6900)]
    a, _ = run(down, kw.State(initialized=True, checkpoints_hit=[5500, 5700, 6500, 7000]))
    assert "Jost: fast descent" in titles(a)


def test_battery_low_once():
    pts = [P(0, 5300), P(1, 5300)]
    a, s = run(pts, battery=15)
    assert "Jost: tracker battery low" in titles(a)
    a, s = run(pts, s, battery=14)
    assert "Jost: tracker battery low" not in titles(a)
