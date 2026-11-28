"""Gate tests for the breakout alert logic (offline, synthetic bars)."""
from datetime import datetime, timedelta, time as dtime
from zoneinfo import ZoneInfo

import signal_watch as sw

ET = ZoneInfo("America/New_York")


def _day(date, closes, vols, start=100.0):
    bars, t, prev = [], datetime.combine(date, dtime(9, 30), ET), start
    for c, v in zip(closes, vols):
        bars.append({"t": t, "o": prev, "h": max(prev, c) + 0.05, "l": min(prev, c) - 0.05, "c": c, "v": v})
        prev, t = c, t + timedelta(minutes=5)
    return bars


def _hist(date, n=5):
    return [_day(date - timedelta(days=i + 1), [100.0] * 30, [1000] * 30) for i in range(n)]


def test_size_caps_by_cash():
    sh, capped = sw.size(359.0, 358.1)
    assert sh == 55 and capped


def test_long_breakout_fires_with_volume_and_trend():
    d = datetime(2026, 11, 30).date()
    # OR 9:30-9:45 green 100->101, then breakout bar closes 101.6 on big volume
    today = _day(d, [100.4, 100.7, 101.0, 100.9, 101.6], [3000, 2500, 2500, 2000, 4000])
    sig = sw.check_entry("NVDA", {"today": today, "history": _hist(d)}, "up", dtime(9, 55))
    assert sig and sig["side"] == "long"
    assert sig["stop"] < sig["entry"] < sig["target"]
    assert abs((sig["target"] - sig["entry"]) - 2 * (sig["entry"] - sig["stop"])) < 0.02


def test_no_signal_without_volume():
    d = datetime(2026, 11, 30).date()
    today = _day(d, [100.4, 100.7, 101.0, 100.9, 101.6], [1000] * 5)
    assert sw.check_entry("NVDA", {"today": today, "history": _hist(d)}, "up", dtime(9, 55)) is None


def test_no_long_when_market_down_or_too_late():
    d = datetime(2026, 11, 30).date()
    today = _day(d, [100.4, 100.7, 101.0, 100.9, 101.6], [3000, 2500, 2500, 2000, 4000])
    data = {"today": today, "history": _hist(d)}
    assert sw.check_entry("NVDA", data, "down", dtime(9, 55)) is None
    assert sw.check_entry("NVDA", data, "up", dtime(12, 0)) is None


def test_no_chasing():
    d = datetime(2026, 11, 30).date()
    today = _day(d, [100.4, 100.7, 101.0, 100.9, 103.5], [3000, 2500, 2500, 2000, 4000])
    assert sw.check_entry("NVDA", {"today": today, "history": _hist(d)}, "up", dtime(9, 55)) is None


def test_exit_stop_wins_and_breakeven_then_target():
    sig = {"side": "long", "entry": 100.0, "stop": 99.0, "target": 102.0, "risk": 1.0,
           "be_moved": False, "open": True, "bar_time": "10:00"}
    t = datetime(2026, 11, 30, 10, 5, tzinfo=ET)
    both = [{"t": t, "o": 100, "h": 102.5, "l": 98.5, "c": 100, "v": 1}]
    ev, px, new, _ = sw.check_exit(sig, both, dtime(10, 10))
    assert ev == "STOP" and not new["open"]
    up1 = [{"t": t, "o": 100, "h": 101.2, "l": 99.8, "c": 101, "v": 1}]
    ev, px, new, upto = sw.check_exit(sig, up1, dtime(10, 10))
    assert ev == "BREAKEVEN" and new["stop"] == 100.0 and upto == "10:05"
    later = [{"t": t + timedelta(minutes=5), "o": 101, "h": 102.1, "l": 100.5, "c": 102, "v": 1}]
    ev, px, new, _ = sw.check_exit(new, later, dtime(10, 15))
    assert ev == "TARGET"


def test_scan_once_end_to_end_alerts_once(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "STATE", tmp_path / "s.json")
    monkeypatch.setattr(sw, "LOG", tmp_path / "l.csv")
    d = datetime(2026, 11, 30).date()
    up = _day(d, [100.4, 100.7, 101.0, 100.9, 101.6], [3000, 2500, 2500, 2000, 4000])
    hist = [b for day in reversed(_hist(d)) for b in day]
    flat = _day(d, [100.1] * 5, [1000] * 5)

    def fetcher(sym):
        return hist + (up if sym in ("NVDA", "SPY", "QQQ") else flat)
    sent = []
    now = datetime(2026, 11, 30, 9, 56, tzinfo=ET)
    ev = sw.scan_once(now=now, fetcher=fetcher, alert=lambda t, b, urgent=True: sent.append(t) or ["test"])
    assert ("ENTRY", "NVDA") in ev and any("BUY NVDA" in s for s in sent)
    ev2 = sw.scan_once(now=now, fetcher=fetcher, alert=lambda t, b, urgent=True: ["test"])
    assert ("ENTRY", "NVDA") not in ev2   # never alerts the same symbol twice in a day
