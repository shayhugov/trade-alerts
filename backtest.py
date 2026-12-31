"""Backtest rules.json on the last ~60 days of real 5-minute bars (Yahoo's limit).

Uses the same functions the live paper bot uses. Also replays an HOURLY version,
which is what the Google Sheet bot can see. A backtest is not a promise; this
window is short and uses today's S&P 500 members.
"""
import json
from datetime import datetime, time as dtime
from statistics import median

import guards
import trend_join as tj

CHECKS = [dtime(h, 50) for h in range(10, 15)]      # hourly entry checks


def hourly(cands, rules, equity=20000):
    """Sheet-style bot: sees price, day high/low and volume once an hour."""
    slip, x, trades = .0005, rules["exit"], []
    for day, names in sorted(cands.items()):
        openp, used = {}, set()
        for t in CHECKS + [dtime(15, 50)]:
            snap = {}
            for s, (ctx, today, pm, hist) in names.items():
                b = [q for q in today if (q["t"] + tj.BAR).time() <= t]
                if b:
                    snap[s] = (b, b[-1]["c"], max(q["h"] for q in b), min(q["l"] for q in b))
            for s, p in list(openp.items()):
                if s not in snap:
                    continue
                _, px, hi, lo = snap[s]
                why = None
                if px <= p["stop"] or (lo < p["lo"] and lo <= p["stop"]):
                    why = "stop"
                    tj._sell(p, p["left"], min(p["stop"], px), slip)
                else:
                    if hi > p["hi"]:
                        if not p["partial"] and hi >= p["entry"] + .75 * p["r"]:
                            p["partial"], q = True, p["shares"] // 3
                            if q:
                                tj._sell(p, q, p["entry"] + .75 * p["r"], slip)
                        if hi >= p["entry"] + p["r"]:
                            p["be"], p["stop"] = True, max(p["stop"], p["entry"], hi - p["r"])
                    p["hi"], p["lo"] = max(hi, p["hi"]), min(lo, p["lo"])
                    if px <= p["stop"] or t == dtime(15, 50):
                        why = "stop" if px <= p["stop"] else "close"
                        tj._sell(p, p["left"], px, slip)
                if why:
                    trades.append({"date": str(day), "symbol": s, "r": tj.r_multiple(p), "pnl": p["pnl"], "exit": why})
                    del openp[s]
            if t == dtime(15, 50):
                break
            found = []
            for s, (b, px, hi, lo) in snap.items():
                ctx, today, pm, hist = names[s]
                prev = (dtime(t.hour - 1, 50))
                before = [q["h"] for q in b if (q["t"] + tj.BAR).time() <= prev]
                rv = tj.rvol(b, hist)
                if s in used or s in openp or not before or rv is None:
                    continue
                if px > ctx["prior_high"] and px > max(before) and rv >= rules["intraday_filters"]["I3_rvol_min"]:
                    found.append((rv, s, b, hi, lo))
            for rv, s, b, hi, lo in sorted(found, key=lambda q: -q[0]):
                if len(openp) >= 5:
                    break
                p = tj.open_position(s, b, rv, equity, rules, names[s][0])
                used.add(s)
                if p:
                    p.update(hi=hi, lo=lo)
                    openp[s] = p
    return trades


def five_minute(cands, rules, equity=20000, odds=False, refused=None):
    """Applies the same risk limits and guards as the live bot (except the drawdown pause)."""
    trades, slip = [], rules["paper"]["slippage_pct_per_fill"] / 100
    for day, names in sorted(cands.items()):
        openp, used = {}, set()
        times = sorted({b["t"] for v in names.values() for b in v[1]})
        for t in times:
            for s, p in list(openp.items()):
                cut = [b for b in names[s][1] if b["t"] <= t]
                tj.manage(p, cut, rules)
                if p["left"] <= 0 or t == times[-1]:
                    if p["left"] > 0:
                        tj._sell(p, p["left"], cut[-1]["c"], slip)
                    trades.append({"date": str(day), "symbol": s, "r": tj.r_multiple(p), "pnl": p["pnl"],
                                   "stop_pct": p["r"] / p["entry"] * 100, "partial": p["partial"], "be": p["be"],
                                   "best": max((b["h"] for b in cut if b["t"] > datetime.fromisoformat(p["time"]) - tj.BAR), default=p["entry"]) - p["entry"],
                                   "unit": p["r"], "odds": p.get("odds"), "hour": p["time"][11:16]})
                    del openp[s]
            found = []
            for s, (ctx, today, pm, hist) in names.items():
                cut = [b for b in today if b["t"] <= t]
                if s in used or s in openp or len(cut) < 2 or cut[-1]["t"] != t:
                    continue
                ok, rv = tj.entry_checks(ctx, cut, pm, hist, rules)
                if all(ok.values()):
                    found.append((rv, s, cut))
            for rv, s, cut in sorted(found, key=lambda q: -q[0]):
                done = [x for x in trades if x["date"] == str(day)]
                no = tj.risk_block(len(openp), done + [{}] * len(openp), rules) or guards.entry_block(
                    s, day, (t + tj.BAR).time(), openp, {k: v[0] for k, v in names.items()}, rules)
                if no:
                    if refused is not None:
                        refused[(str(day), s)] = no.split(" with ")[0]
                    continue
                used.add(s)
                p = tj.open_position(s, cut, rv, equity, rules, names[s][0])
                if p:
                    if odds:
                        p["odds"] = tj.replay(p, cut, names[s][3], rules)
                    openp[s] = p
    return trades


def show(name, trades, days):
    a = tj.stats(trades)
    print(f"{name:34s} trades {a['n']:4d} | per day {a['n'] / max(days, 1):.1f} | win {a['win']:.0%} | "
          f"avg {a['avg_r']:+.3f}R | total {a['total_r']:+.1f}R | PF {a['pf']:.2f} | maxDD {a['dd']:.1f}R | ${a['pnl']:+.0f}")
    if trades and "unit" in trades[0]:
        best = sorted(t["best"] / t["unit"] for t in trades)
        print(f"      stop width median {median(t['stop_pct'] for t in trades):.1f}% | best run median {median(best):.2f}R, "
              f"top 10% {best[int(len(best) * .9)]:.2f}R, max {best[-1]:.2f}R | reached 0.75R {sum(t['partial'] for t in trades)}, "
              f"1R {sum(t['be'] for t in trades)} | full stop-outs {sum(t['r'] <= -.95 for t in trades)}")
    return a


def main():
    daily = tj.fetch_daily(tj.SP500)
    print("daily data:", len(daily), "of", len(tj.SP500))
    all_days = sorted({b["d"] for v in daily.values() for b in v})
    window = all_days[-41:-1]                         # finished days only
    need = {}
    for s, bars in daily.items():
        for d in window:
            c = tj.daily_context(bars, d)
            if tj.passes_scan(c):
                need.setdefault(s, {})[d] = c
    print("window", window[0], "to", window[-1], "| gap days", sum(map(len, need.values())), "in", len(need), "stocks")
    cands, nopm = {}, 0
    for s, days in need.items():
        try:
            bars = tj.fetch_5m(s, "60d")
        except Exception as e:
            print("skip", s, type(e).__name__)
            continue
        for d, c in days.items():
            today, pm, hist = tj.split_session(bars, d, 14)
            if len(today) < 20:
                continue
            nopm += not pm
            cands.setdefault(d, {})[s] = (c, today, pm, hist)
    print("days with a candidate:", len(cands), "| missing pre-market data:", nopm)
    n = len(window)
    half = str(window[n // 2])
    res = {}
    for rule in ("lod_minus_1pct", "swing", "atr_0.25", "atr_0.5"):
        r = json.loads(json.dumps(tj.RULES))
        r["exit"]["initial_stop_rule"] = rule
        r["replay"]["runs"] = 2000
        for label, fn in (("5-minute", lambda c, q: five_minute(c, q, odds=True)), ("hourly sheet", hourly)):
            tr = res[(rule, label)] = fn(cands, r)
            show(f"stop {rule}, {label}", tr, n)
            show("  first half", [t for t in tr if t["date"] < half], n // 2)
            show("  second half", [t for t in tr if t["date"] >= half], n - n // 2)
            o = [t for t in tr if t.get("odds")]
            if o:
                print(f"      replay said {sum(t['odds']['target'] for t in o) / len(o):.0%} reach target; "
                      f"actually {sum(t['partial'] for t in o) / len(o):.0%}")
    res["guide"] = res[(tj.RULES["exit"]["initial_stop_rule"], "5-minute")]
    live = tj.RULES
    print("\nSCORECARD: the rules the live bot runs")
    refused = {}
    tr = five_minute(cands, live, refused=refused)
    a, luck = tj.stats(tr), guards.luck_check([t["r"] for t in tr])
    if luck:
        sd = (sum((t["r"] - a["avg_r"]) ** 2 for t in tr) / (len(tr) - 1)) ** .5
        print(f"  average {a['avg_r']:+.3f}R, spread {sd:.2f}R, {a['n']} trades | likely true range {luck['lo']:+.2f} to {luck['hi']:+.2f}R | "
              f"chance the edge is zero or worse {luck['p_not_positive']:.0%} | bad-luck drawdown {luck['dd95']:.1f}R")
    cost = json.loads(json.dumps(live))
    cost["paper"]["slippage_pct_per_fill"] *= 2
    show("  with double slippage", five_minute(cands, cost), n)
    loose = json.loads(json.dumps(live))
    loose["guards"].update(fed_decision_days=[], correlation_limit=9)
    show("  without the new guards", five_minute(cands, loose), n)
    loose["risk"].update(max_new_trades_per_day=99, daily_loss_limit_R=99)
    show("  old backtest (ignored day limits)", five_minute(cands, loose), n)
    print("  refused:", {w: list(refused.values()).count(w) for w in sorted(set(refused.values()))} or "none")
    print("  sample:", "too small to trust" if a["n"] < 100 else "usable", f"({a['n']} of 100 trades)\n")
    for t in res["guide"]:
        print(f"  {t['date']} {t['symbol']:6s} {t['r']:+.2f}R")


if __name__ == "__main__":
    main()
