"""Offline tests for the Trend Join paper engine."""
from datetime import datetime, timedelta, time as dtime, date
from zoneinfo import ZoneInfo

import pytest
import trend_join as tj

ET = ZoneInfo("America/New_York")
D = date(2027, 1, 5)


def bar(t, o, h, l, c, v=1000, d=D):
    return {"t": datetime.combine(d, t, ET), "o": o, "h": h, "l": l, "c": c, "v": v}


def seq(rows, start=dtime(10, 0), d=D):
    t = datetime.combine(d, start, ET)
    return [{"t": t + i * tj.BAR, "o": o, "h": h, "l": l, "c": c, "v": 1000} for i, (o, h, l, c) in enumerate(rows)]


def pos(**k):
    p = {"symbol": "X", "entry": 100.0, "stop0": 96.0, "stop": 96.0, "r": 4.0, "shares": 9, "left": 9, "pnl": 0.0,
         "partial": False, "be": False, "rvol": 3, "time": datetime(2027, 1, 5, 10, 0, tzinfo=ET).isoformat(),
         "seen": datetime(2027, 1, 5, 9, 55, tzinfo=ET).isoformat()}
    return {**p, **k}


def daily(prev_close=100.0, open_=104.0, base=90.0):
    out = [{"d": D - timedelta(days=300 - i), "o": base, "h": base, "l": base, "c": base} for i in range(250)]
    out.append({"d": D - timedelta(days=1), "o": 99, "h": 101, "l": 98, "c": prev_close})
    out.append({"d": D, "o": open_, "h": 106, "l": 103, "c": 105})
    return out


def test_scan_gap_and_trend():
    assert tj.passes_scan(tj.daily_context(daily(), D))
    assert not tj.passes_scan(tj.daily_context(daily(open_=102.9), D))        # gap < 3%
    assert not tj.passes_scan(tj.daily_context(daily(base=120.0), D))         # under 200-day
    assert tj.daily_context(daily()[-50:], D) is None                         # too little history


def _setup(last=106.0, vol=3000):
    today = [bar((datetime.combine(D, dtime(9, 30)) + i * tj.BAR).time(), 104, 105, 103, 104.5, vol) for i in range(7)]
    today.append(bar(dtime(10, 5), 104.5, last + .1, 104.4, last, vol))
    pm = [bar(dtime(8, 0), 104, 105.5, 103, 104)]
    hist = [[bar(b["t"].time(), 90, 90, 90, 90, 1000, D - timedelta(days=k)) for b in today] for k in range(1, 15)]
    return tj.daily_context(daily(), D), today, pm, hist


def test_entry_needs_every_filter():
    ctx, t, pm, h = _setup()
    ok, rv = tj.entry_checks(ctx, t, pm, h)
    assert all(ok.values()) and rv == pytest.approx(3)
    assert not tj.entry_checks(*_setup(last=105.2))[0]["above pre-market high"]
    assert not tj.entry_checks(*_setup(vol=1500))[0]["relative volume"]
    assert not tj.entry_checks(ctx, t, [], h)[0]["above pre-market high"]     # missing data never passes
    assert not tj.entry_checks(ctx, t[:3], pm, h)[0]["time window"]


def test_size_respects_both_caps():
    ctx, t, pm, h = _setup()
    guide = {**tj.RULES, "exit": {**tj.RULES["exit"], "initial_stop_rule": "lod_minus_1pct"}}
    p = tj.open_position("X", t, 3, 20000, guide)
    assert p["shares"] * p["entry"] <= 2000 and p["shares"] * p["r"] <= 200
    assert p["stop"] == pytest.approx(103 * .99, abs=.01)


def test_stop_beats_target_and_gap_fills_at_open():
    p = pos()
    assert [e for e, _ in tj.manage(p, seq([(100, 110, 95, 109)]))] == ["STOP"] and tj.r_multiple(p) < -1
    p = pos()
    tj.manage(p, seq([(94, 95, 93, 94)]))
    assert tj.r_multiple(p) < -1.5


def test_partial_breakeven_trail_then_stop_locks_profit():
    rows = [(100, 103.2, 99.5, 103), (103, 104.5, 102.8, 104), (104, 106, 103.8, 105.8), (105.8, 106, 102.5, 105),
            (105, 107, 104.8, 106.8), (106.8, 108, 106, 107.8), (107.8, 107.9, 101, 102)]
    p = pos()
    ev = tj.manage(p, seq(rows))
    names = [e for e, _ in ev]
    assert names[:2] == ["PARTIAL", "BREAKEVEN"] and "TRAIL" in names and names[-1] == "STOP"
    assert p["left"] == 0 and tj.r_multiple(p) == pytest.approx(.664, abs=.02)


def test_seen_bars_are_not_processed_twice():
    p, bars = pos(), seq([(100, 103.2, 99.5, 103)])
    assert tj.manage(p, bars) and not tj.manage(p, bars)
    assert p["left"] == 6


def test_flat_before_close():
    p = pos()
    ev = tj.manage(p, seq([(100, 101, 99, 100.5)] * 80, start=dtime(10, 0)))
    assert ev[-1][0] == "EOD" and p["left"] == 0
    assert datetime.fromisoformat(p["seen"]).time() <= dtime(15, 45)


def _engine(tmp_path, today, pm, hist, sent):
    bars = [b for h in hist for b in h] + pm + today
    e = tj.Engine(tmp_path, lambda t, b, **k: sent.append(t), daily=lambda s: {x: daily() if x == "NVDA" else daily(open_=100) for x in s},
                  intraday=lambda s: bars)
    return e


def test_engine_full_day_and_restart(tmp_path):
    ctx, today, pm, hist = _setup()
    more = seq([(106, 106.5, 105.5, 106)] * 80, start=dtime(10, 10))
    sent = []
    e = _engine(tmp_path, today + more, pm, hist, sent)
    e.step(datetime(2027, 1, 5, 9, 40, tzinfo=ET))
    e.step(datetime(2027, 1, 5, 10, 11, tzinfo=ET))
    assert "NVDA" in e.st["open"] and sent[1].startswith("PAPER BUY")
    e = _engine(tmp_path, today + more, pm, hist, sent)          # restart mid-day keeps the position
    e.step(datetime(2027, 1, 5, 10, 13, tzinfo=ET))
    assert len([s for s in sent if "BUY" in s]) == 1
    e.step(datetime(2027, 1, 5, 15, 52, tzinfo=ET))
    assert not e.st["open"] and len(e.st["trades"]) == 1
    e.step(datetime(2027, 1, 5, 16, 3, tzinfo=ET))
    e.step(datetime(2027, 1, 5, 16, 5, tzinfo=ET))
    assert len([s for s in sent if "day:" in s]) == 1


def test_engine_no_scan_on_outage_or_weekend(tmp_path):
    sent = []
    e = tj.Engine(tmp_path, lambda *a, **k: sent.append(a), daily=lambda s: {}, intraday=lambda s: [])
    e.step(datetime(2027, 1, 5, 10, 10, tzinfo=ET))
    e.step(datetime(2027, 1, 9, 10, 10, tzinfo=ET))
    assert e.st["watch"] is None and not sent


def test_dead_runner_position_closed_next_day(tmp_path):
    ctx, today, pm, hist = _setup()
    e = _engine(tmp_path, today, pm, hist, [])
    e.st["open"]["NVDA"] = pos(symbol="NVDA", time=datetime(2027, 1, 5, 10, 10, tzinfo=ET).isoformat(),
                               seen=today[-1]["t"].isoformat())
    e.step(datetime(2027, 1, 6, 9, 40, tzinfo=ET))
    assert not e.st["open"] and len(e.st["trades"]) == 1


def test_replay_adds_up_and_wide_target_is_out_of_reach():
    ctx, today, pm, _ = _setup()
    full = seq([(100, 100.2, 99.8, 100)] * 78, start=dtime(9, 30))
    hist = [[{**b, "t": b["t"] - timedelta(days=k)} for b in full] for k in range(1, 15)]
    near = tj.replay(pos(entry=106.0, stop0=105.0, r=1.0), today, hist)
    far = tj.replay(pos(entry=106.0, stop0=80.0, r=26.0), today, hist)
    assert near["target"] + near["stop"] + near["neither"] == pytest.approx(1)
    assert far["target"] == 0
    assert tj.replay(pos(), today, hist[:3]) is None


def test_risk_checklist():
    assert tj.risk_block(0, []) is None
    assert tj.risk_block(5, []) and tj.risk_block(0, [{}] * 5) and tj.risk_block(0, [{"r": -1.0}, {"r": -1.1}])


def test_atr_stop():
    r = {**tj.RULES, "exit": {**tj.RULES["exit"], "initial_stop_rule": "atr_0.5"}}
    ctx, t, _, _ = _setup()
    p = tj.open_position("X", t, 3, 20000, r, ctx)
    assert p["r"] == pytest.approx(.5 * ctx["atr14"], abs=.01)
