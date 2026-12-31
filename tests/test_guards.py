"""Offline tests for the safety checks around the paper bot."""
from datetime import date, datetime, time as dtime

import pytest
import guards
import signal_watch as sw
import trend_join as tj
from test_trend_join import ET, D, _setup, bar, daily, pos, seq

R = tj.RULES
FED = date(2027, 1, 27)


def at(h, m, d=D):
    return datetime(d.year, d.month, d.day, h, m, tzinfo=ET)


def engine(tmp, sent, cmds=None, intraday=None, data=None):
    ctx, today, pm, hist = _setup()
    bars = [b for h in hist for b in h] + pm + today
    return tj.Engine(tmp, lambda t, b, **k: sent.append((t, b)),
                     daily=data or (lambda s: {x: daily() if x == "NVDA" else daily(open_=100) for x in s}),
                     intraday=intraday or (lambda s: bars), commands=lambda since: (cmds or []))


def titles(sent):
    return [t for t, _ in sent]


def test_bad_prints_dropped_but_real_crash_kept():
    assert guards.good_bar(bar(dtime(10, 0), 100, 101, 99, 100))
    assert not guards.good_bar(bar(dtime(10, 0), 100, 140, 99, 100))
    assert not guards.good_bar(bar(dtime(10, 0), 100, 101, 60, 100))
    assert guards.good_bar(bar(dtime(10, 0), 100, 100, 79, 80))           # closed down there: real
    p = pos()
    today = tj.split_session(seq([(100, 101, 60, 100)]), D, 0)[0]
    assert not tj.manage(p, today) and p["left"] == 9                     # a bad print can't stop it out


def test_fed_window():
    assert guards.fed_block(FED, dtime(14, 0), R) and not guards.fed_block(FED, dtime(11, 0), R)
    assert not guards.fed_block(D, dtime(14, 0), R)
    assert "2027-10-27" not in R["guards"]["fed_decision_days"]           # strategy meeting, no decision
    assert all(date.fromisoformat(d).weekday() == 2 for d in R["guards"]["fed_decision_days"])


def test_third_lookalike_trade_is_refused():
    a = [(-1) ** i * .01 for i in range(60)]
    b = [.01 if i % 4 < 2 else -.01 for i in range(60)]
    ctx = {"A": {"rets": a}, "B": {"rets": a}, "C": {"rets": a}, "Z": {"rets": b}, "N": {"rets": []}}
    assert guards.entry_block("C", D, dtime(11, 0), ["A"], ctx, R) is None
    assert guards.entry_block("C", D, dtime(11, 0), ["A", "B"], ctx, R) == "moves with A and B"
    assert guards.entry_block("Z", D, dtime(11, 0), ["A", "B"], ctx, R) is None
    assert guards.entry_block("N", D, dtime(11, 0), ["A", "B"], ctx, R) is None


def test_stop_from_phone_flattens_blocks_and_resumes(tmp_path):
    sent = []
    e = engine(tmp_path, sent)
    e.step(at(9, 40)), e.step(at(10, 11))
    assert "NVDA" in e.st["open"]
    e.commands = lambda since: [(since + 60, "STOP")]
    e.step(at(10, 13))
    assert not e.st["open"] and e.st["trades"][0]["exit"] == "you stopped the bot"
    e.commands = lambda since: []
    e.st["used"] = []
    e.step(at(10, 14))
    assert not e.st["open"] and "stopped from your phone" in e.st["why"]["NVDA"][0]
    e = engine(tmp_path, sent)                                            # survives a restart
    assert e.st["stopped"]
    e.commands = lambda since: [(since + 60, "RESUME")]
    e.step(at(10, 15))
    assert not e.st["stopped"] and "NVDA" in e.st["open"]


def test_dead_command_channel_never_blocks_the_bot(tmp_path):
    def boom(since):
        raise OSError
    e = engine(tmp_path, [])
    e.commands = boom
    e.step(at(9, 40)), e.step(at(10, 11))
    assert "NVDA" in e.st["open"]


def test_drawdown_pause_told_once_and_resume_clears(tmp_path):
    sent = []
    e = engine(tmp_path, sent)
    e.st["trades"] = [{"date": "2026-12-01", "symbol": "X", "r": -1.0, "pnl": -10}] * 8
    e.step(at(9, 40)), e.step(at(10, 11)), e.step(at(10, 12))
    assert not e.st["open"] and titles(sent).count("PAPER BOT paused itself") == 1
    e.commands = lambda since: [(since + 60, "RESUME")]
    e.step(at(10, 13))
    assert "NVDA" in e.st["open"]


def test_one_bad_ticker_does_not_freeze_the_rest(tmp_path):
    ctx, today, pm, hist = _setup()
    bars, sent = [b for h in hist for b in h] + pm + today, []

    def feed(s):
        if s == "AAPL":
            raise RuntimeError
        return bars
    e = engine(tmp_path, sent, intraday=feed, data=lambda s: {x: daily() if x in ("NVDA", "AAPL") else daily(open_=100) for x in s})
    e.st["open"]["AAPL"] = pos(symbol="AAPL", time=at(10, 0).isoformat())
    e.step(at(9, 40))
    for m in range(11, 17):
        e.step(at(10, m))
    assert "NVDA" in e.st["open"]
    assert titles(sent).count("PAPER AAPL: no prices for 10 minutes") == 1


def test_late_start_and_no_data_alerts(tmp_path):
    sent = []
    e = engine(tmp_path, sent, data=lambda s: {})
    for m in range(18, 26):
        e.step(at(14, m))
    assert titles(sent) == ["PAPER BOT started late: 2:18PM", "PAPER BOT: no market data"]


def test_day_report_says_why_and_friday_adds_review(tmp_path):
    ctx, today, pm, hist = _setup(vol=1500)
    bars, sent = [b for h in hist for b in h] + pm + today, []
    e = engine(tmp_path, sent, intraday=lambda s: bars)
    e.step(at(9, 40)), e.step(at(10, 11)), e.step(at(16, 2))
    assert "NVDA: missed relative volume" in sent[-1][1] and "WEEK" not in sent[-1][1]
    e.st.update(date="2027-01-08", summary=False, watch={}, why={}, used=[])
    e.step(at(16, 2, date(2027, 1, 8)))
    assert "WEEK: 0 trades" in sent[-1][1] and "0 of 30 trades" in sent[-1][1]


def test_drift_and_verdict():
    assert "too early" in guards.drift(0, 3, R)
    assert "WORSE" in guards.drift(-1.0, 40, R) and "in line" in guards.drift(.05, 40, R)
    good = {"n": 30, "avg_r": .3, "win": .5, "pf": 1.6, "dd": 4}
    assert "passed" in guards.verdict(good, R)
    assert "FAILED on average R" in guards.verdict({**good, "avg_r": .1}, R)


def test_luck_check():
    x = guards.luck_check([1.0, -1.0] * 12, runs=500)
    assert x["lo"] < 0 < x["hi"] and .3 < x["p_not_positive"] < .7
    assert guards.luck_check([1.0]) is None


def test_commands_parse_only_exact_words(monkeypatch):
    import io
    raw = b'{"event":"message","time":20,"message":"stop"}\n{"event":"message","time":15,"message":"PAPER: stop hit"}\n{"event":"message","time":30,"message":"RESUME"}\n'
    monkeypatch.setattr(guards.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(raw))
    assert guards.read_commands("t", 10) == [(20, "STOP"), (30, "RESUME")]
    assert guards.read_commands("t", 20) == [(30, "RESUME")] and guards.read_commands("", 0) == []


def test_buy_alert_carries_stop_button(monkeypatch):
    seen = []
    monkeypatch.setenv("NTFY_TOPIC", "t")
    monkeypatch.setattr("urllib.request.urlopen", lambda req, **k: seen.append(req.headers))
    sw.send_alert("PAPER BUY X ~$1", "b", email=False), sw.send_alert("PAPER SOLD X", "b", email=False)
    assert "body=STOP" in seen[0]["Actions"] and "Actions" not in seen[1]
