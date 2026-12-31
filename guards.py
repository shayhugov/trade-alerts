"""guards.py - the safety and review checks around the paper bot. Plain code, no AI.

Taken from the parts of a "96 agents" system map that the bot did not have yet:
bad-price filter, Fed-day gate, correlation cap, drawdown pause, phone kill switch,
live-vs-backtest drift and a weekly review. Settings: "guards" in rules.json.
"""
import json
import math
import random
import urllib.request
from datetime import time as dtime

COMMANDS = ("STOP", "RESUME")


def _hm(s):
    h, m = s.split(":")
    return dtime(int(h), int(m))


def good_bar(b, max_wick=0.10):
    """False for impossible bars and for 5-minute wicks over 10% past the bar's own body (bad prints)."""
    if min(b["o"], b["h"], b["l"], b["c"]) <= 0 or b["h"] < b["l"]:
        return False
    lo, hi = min(b["o"], b["c"]), max(b["o"], b["c"])
    return b["h"] <= hi * (1 + max_wick) and b["l"] >= lo * (1 - max_wick)


def fed_block(day, t, rules):
    """True around a scheduled Fed decision (2:00pm statement, 2:30pm press conference)."""
    g = rules["guards"]
    a, b = g["fed_block_et"]
    return day.isoformat() in g["fed_decision_days"] and _hm(a) <= t <= _hm(b)


def correlation(a, b):
    n = min(len(a), len(b))
    if n < 30:
        return None
    a, b = a[-n:], b[-n:]
    ma, mb = sum(a) / n, sum(b) / n
    va, vb = sum((x - ma) ** 2 for x in a), sum((y - mb) ** 2 for y in b)
    if va <= 0 or vb <= 0:
        return None
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / math.sqrt(va * vb)


def correlated(sym, open_syms, ctxs, rules):
    """Open positions that have been moving with `sym`."""
    lim, mine = rules["guards"]["correlation_limit"], ctxs.get(sym, {}).get("rets", [])
    out = []
    for s in open_syms:
        c = correlation(mine, ctxs.get(s, {}).get("rets", []))
        if c is not None and c >= lim:
            out.append(s)
    return out


def entry_block(sym, day, t, open_syms, ctxs, rules):
    """Reason this entry is refused, or None. Shared by the live bot and the backtest."""
    if fed_block(day, t, rules):
        return "Fed decision window"
    twins = correlated(sym, open_syms, ctxs, rules)
    if len(twins) >= rules["guards"]["max_correlated_positions"]:
        return "moves with " + " and ".join(twins)
    return None


def drift(avg_r, n, rules):
    """Is the live average outside what the backtest would call normal luck?"""
    b = rules["guards"]["backtest"]
    if n < 10:
        return f"Live vs backtest: too early ({n} of 10 trades needed)."
    band = 2 * b["sd_r"] * math.sqrt(1 / n + 1 / b["trades"])
    lo, hi = b["avg_r"] - band, b["avg_r"] + band
    word = "in line with" if lo <= avg_r <= hi else "WORSE than" if avg_r < lo else "better than"
    return f"Live vs backtest: {word} the test ({avg_r:+.2f}R live, {b['avg_r']:+.2f}R tested, normal range {lo:+.2f} to {hi:+.2f}R)."


def verdict(a, rules):
    v = rules["guards"]["verdict"]
    if a["n"] < v["trades"]:
        return f"Verdict: {a['n']} of {v['trades']} trades. Too few to judge."
    miss = [name for name, bad in (("average R", a["avg_r"] < v["min_avg_r"]), ("win rate", a["win"] < v["min_win"]),
                                   ("profit factor", a["pf"] < v["min_pf"]), ("drawdown", a["dd"] > v["max_dd_r"])) if bad]
    return "Verdict: FAILED on " + ", ".join(miss) + ". Retire or rework it." if miss else \
           "Verdict: passed the paper test. Real money is still your decision."


def luck_check(rs, runs=5000, seed=7):
    """Reshuffle the trades: range of the true average, chance it is not above zero, and a bad-luck drawdown."""
    if len(rs) < 5:
        return None
    rnd, n, avgs, dds = random.Random(seed), len(rs), [], []
    for _ in range(runs):
        s = [rs[int(rnd.random() * n)] for _ in range(n)]
        avgs.append(sum(s) / n)
        p, cum, peak, dd = rs[:], 0.0, 0.0, 0.0
        rnd.shuffle(p)
        for r in p:
            cum += r
            peak = max(peak, cum)
            dd = max(dd, peak - cum)
        dds.append(dd)
    avgs.sort(), dds.sort()
    return {"lo": avgs[int(runs * .05)], "hi": avgs[int(runs * .95)],
            "p_not_positive": sum(a <= 0 for a in avgs) / runs, "dd95": dds[int(runs * .95)]}


def read_commands(topic, since):
    """STOP / RESUME sent to the ntfy topic since a unix time. Returns [(time, word)], oldest first."""
    if not topic:
        return []
    with urllib.request.urlopen(f"https://ntfy.sh/{topic}/json?poll=1&since={int(since)}", timeout=10) as r:
        rows = [json.loads(x) for x in r.read().decode().splitlines() if x.strip()]
    out = [(m["time"], m.get("message", "").strip().upper()) for m in rows if m.get("event") == "message"]
    return sorted((t, w) for t, w in out if w in COMMANDS and t > since)
