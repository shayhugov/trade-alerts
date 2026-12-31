"""trend_join.py - "Trend Join Long" PAPER trading engine (no broker, no orders).

All strategy numbers live in rules.json. Change that file and you have a
different bot. Called by signal_watch.py's 2-minute loop; decisions are made on
completed 5-minute bars only.

  ~9:36 ET  scan the S&P 500: gap >= 3%, prior close above its 200-day average
  10:05-15:30  buy a new high of day that is also above the pre-market high and
               yesterday's high, on >= 2x normal volume
  exits     stop under the last three 5-minute lows (the guide's stop, 1% under the
            day's low, is one setting away in rules.json), sell 1/3 at +0.75R, stop to breakeven
            at +1R, then trail under 5-minute swing lows, flat by 15:51

Fills are pessimistic: 0.05% slippage each way, a stop gapped through fills at
the bar's open, and if one bar touches both the stop and a profit level the stop
wins.
"""
import csv
import json
import math
import os
import random
from datetime import datetime, timedelta, time as dtime
from pathlib import Path

import guards

ROOT = Path(__file__).parent
RULES = json.loads((ROOT / "rules.json").read_text())
SP500 = [t.strip().replace(".", "-") for t in (ROOT / "sp500.txt").read_text().split() if t.strip()]
RTH_OPEN, RTH_CLOSE = dtime(9, 30), dtime(16, 0)
SCAN_FROM, SUMMARY_FROM = dtime(9, 36), dtime(16, 1)
BAR = timedelta(minutes=5)
MAX_BAR_AGE = timedelta(minutes=12)     # never enter on a stale bar


def hm(s):
    h, m = s.split(":")
    return dtime(int(h), int(m))


# --- Pure logic (tested offline, shared by live and backtest) ----------------
def daily_context(daily, today):
    """daily: [{d,o,h,l,c}] sorted, may include today. None if it can't be judged."""
    past = [b for b in daily if b["d"] < today]
    now = [b for b in daily if b["d"] == today]
    if len(past) < 200 or not now:
        return None
    prev = past[-1]
    tr = [max(b["h"], a["c"]) - min(b["l"], a["c"]) for a, b in zip(past[-15:-1], past[-14:])]
    return {"atr14": sum(tr) / 14, "prior_high": prev["h"], "prior_close": prev["c"], "open": now[0]["o"],
            "sma200": sum(b["c"] for b in past[-200:]) / 200,
            "rets": [round(b["c"] / a["c"] - 1, 5) for a, b in zip(past[-61:-1], past[-60:])],
            "gap_pct": (now[0]["o"] / prev["c"] - 1) * 100}


def passes_scan(ctx, rules=RULES):
    d = rules["daily_filters"]
    return bool(ctx and ctx["open"] >= rules["universe_filters"]["min_price_usd"]
                and (not d["D2_prior_close_above_sma200"] or ctx["prior_close"] > ctx["sma200"])
                and ctx["gap_pct"] >= d["D3_min_gap_pct_from_prior_close"])


def split_session(bars, day, lookback):
    """Return (today RTH bars, today pre-market bars, last `lookback` RTH days)."""
    today, pm, by_day = [], [], {}
    for b in filter(guards.good_bar, bars):
        t, d = b["t"].time(), b["t"].date()
        if d == day and t < RTH_OPEN:
            pm.append(b)
        elif RTH_OPEN <= t < RTH_CLOSE:
            (today if d == day else by_day.setdefault(d, [])).append(b)
    hist = [by_day[d] for d in sorted(by_day) if d < day][-lookback:]
    return today, pm, hist


def rvol(today, hist):
    cut = today[-1]["t"].time()
    past = [sum(b["v"] for b in day if b["t"].time() <= cut) for day in hist]
    past = [p for p in past if p > 0]
    if len(past) < 5:
        return None
    return sum(b["v"] for b in today) / (sum(past) / len(past))


def entry_checks(ctx, today, pm, hist, rules=RULES):
    """Every filter with True/False for the latest completed bar."""
    px, f = today[-1]["c"], rules["intraday_filters"]
    hod = max((b["h"] for b in today[:-1]), default=float("inf"))
    rv = rvol(today, hist)
    end = (today[-1]["t"] + BAR).time()
    tf = rules["time_filter"]
    return {
        "time window": hm(tf["earliest_entry_et"]) <= end <= hm(tf["latest_entry_et"]),
        "gap + 200-day": passes_scan(ctx, rules),
        "above prior day high": not rules["daily_filters"]["D1_above_prior_day_high"] or px > ctx["prior_high"],
        # no pre-market data = unknown = fail, never assume
        "above pre-market high": not f["I1_above_premarket_high"] or (bool(pm) and px > max(b["h"] for b in pm)),
        "above high of day": not f["I2_above_today_hod"] or px > hod,
        "relative volume": rv is not None and rv >= f["I3_rvol_min"],
    }, rv


def initial_stop(entry, today, ctx, rules=RULES):
    """lod_minus_1pct (the guide) | atr_<x> (entry minus x daily ATRs) | swing (last 3 bars' low)."""
    rule = rules["exit"]["initial_stop_rule"]
    if rule == "lod_minus_1pct":
        return min(b["l"] for b in today) * 0.99
    if rule == "swing":
        return min(b["l"] for b in today[-3:]) * 0.999
    return entry - float(rule.removeprefix("atr_")) * ctx["atr14"]


def open_position(sym, today, rv, equity, rules=RULES, ctx=None):
    slip = rules["paper"]["slippage_pct_per_fill"] / 100
    entry = today[-1]["c"] * (1 + slip)
    stop = initial_stop(entry, today, ctx, rules)
    r = entry - stop
    k = rules["risk"]
    shares = math.floor(min(equity * k["max_risk_per_trade_pct"] / 100 / r,
                            equity * k["max_position_size_pct_of_portfolio"] / 100 / entry))
    if shares < 1:
        return None
    return {"symbol": sym, "entry": round(entry, 4), "stop0": round(stop, 4), "stop": round(stop, 4),
            "r": round(r, 4), "shares": shares, "left": shares, "pnl": 0.0, "partial": False, "be": False,
            "rvol": round(rv, 1), "time": (today[-1]["t"] + BAR).isoformat(), "seen": today[-1]["t"].isoformat()}


def replay(pos, today, hist, rules=RULES, seed=7):
    """Replay the rest of the day many times from this entry.

    Each step borrows a random past day's bar from the same time of day, scaled to
    how much this stock is moving today. It measures whether the target is within
    reach. It knows nothing about direction, so it is NOT a prediction.
    """
    runs = rules["replay"]["runs"]
    last = today[-1]["t"].time()
    slots = {}
    for day in hist:
        for a, b in zip(day, day[1:]):
            if a["c"] > 0:
                slots.setdefault(b["t"].time(), []).append((b["h"] / a["c"], b["l"] / a["c"], b["c"] / a["c"]))
    steps = [v for t, v in sorted(slots.items()) if t > last and t < hm(rules["time_filter"]["force_close_et"])]
    if not steps or len(hist) < 5:
        return None
    rng = lambda b: (b["h"] - b["l"]) / b["c"]
    base = [rng(b) for d in hist for b in d if b["t"].time() <= last]
    k = (sum(map(rng, today)) / len(today)) / max(sum(base) / len(base), 1e-9)
    k = min(max(k, 0.5), 4.0)
    tgt = pos["entry"] + rules["exit"]["partial_profit_trigger_R"] * pos["r"]
    rnd, hit, stop = random.Random(seed), 0, 0
    for _ in range(runs):
        px = pos["entry"]
        for v in steps:
            h, l, c = v[int(rnd.random() * len(v))]
            if px * (1 + (l - 1) * k) <= pos["stop0"]:
                stop += 1
                break
            if px * (1 + (h - 1) * k) >= tgt:
                hit += 1
                break
            px *= 1 + (c - 1) * k
    return {"target": hit / runs, "stop": stop / runs, "neither": 1 - (hit + stop) / runs}


def risk_block(open_count, trades_today, rules=RULES):
    """Reason no new trade is allowed, or None. trades_today: closed+open today."""
    k = rules["risk"]
    if open_count >= k["max_concurrent_positions"]:
        return "max open positions"
    if len(trades_today) >= k["max_new_trades_per_day"]:
        return "max trades today"
    if sum(t.get("r", 0) for t in trades_today) <= -k["daily_loss_limit_R"]:
        return "daily loss limit"
    return None


def _sell(pos, qty, price, slip):
    fill = price * (1 - slip)
    pos["pnl"] += (fill - pos["entry"]) * qty
    pos["left"] -= qty
    return round(fill, 2)


def swing_low(today, i):
    """Newest confirmed 5-min swing low (2 bars each side) using bars up to index i."""
    for j in range(i - 2, 1, -1):
        lo = today[j]["l"]
        if all(lo < today[k]["l"] for k in (j - 2, j - 1, j + 1, j + 2)):
            return lo
    return None


def manage(pos, today, rules=RULES):
    """Walk bars not seen yet. Mutates pos; returns [(event, price)]."""
    x, slip, out = rules["exit"], rules["paper"]["slippage_pct_per_fill"] / 100, []
    force = hm(rules["time_filter"]["force_close_et"])
    seen = datetime.fromisoformat(pos["seen"])
    for i, b in enumerate(today):
        if b["t"] <= seen or pos["left"] <= 0:
            continue
        pos["seen"] = b["t"].isoformat()
        if b["l"] <= pos["stop"]:                        # stop first: pessimistic
            out.append(("STOP", _sell(pos, pos["left"], min(pos["stop"], b["o"]), slip)))
            break
        if not pos["partial"] and b["h"] >= pos["entry"] + x["partial_profit_trigger_R"] * pos["r"]:
            pos["partial"] = True
            qty = round(pos["shares"] * x["partial_profit_fraction"])
            if 0 < qty < pos["left"]:
                out.append(("PARTIAL", _sell(pos, qty, pos["entry"] + x["partial_profit_trigger_R"] * pos["r"], slip)))
        if not pos["be"] and b["h"] >= pos["entry"] + x["breakeven_trigger_R"] * pos["r"]:
            pos["be"], pos["stop"] = True, max(pos["stop"], pos["entry"])
            out.append(("BREAKEVEN", round(pos["stop"], 2)))
        if pos["be"]:
            lo = swing_low(today, i)
            if lo and lo > pos["stop"]:
                pos["stop"] = lo
                out.append(("TRAIL", round(lo, 2)))
        # last bar that can finish before the forced close
        if (b["t"] + 2 * BAR).time() > force:
            out.append(("EOD", _sell(pos, pos["left"], b["c"], slip)))
            break
    return out


def r_multiple(pos):
    return pos["pnl"] / (pos["r"] * pos["shares"])


def stats(trades):
    """trades: [{r, pnl}] -> summary dict."""
    n = len(trades)
    if not n:
        return {"n": 0, "win": 0, "avg_r": 0, "total_r": 0, "pnl": 0, "pf": 0, "dd": 0}
    up = sum(t["r"] for t in trades if t["r"] > 0)
    dn = -sum(t["r"] for t in trades if t["r"] < 0)
    peak = cum = dd = 0.0
    for t in trades:
        cum += t["r"]
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    return {"n": n, "win": sum(t["r"] > 0 for t in trades) / n, "avg_r": cum / n, "total_r": cum,
            "pnl": sum(t["pnl"] for t in trades), "pf": up / dn if dn else float("inf"), "dd": dd}


# --- Data (Yahoo) ------------------------------------------------------------
def _rows(df):
    df = df.dropna(subset=["Open", "High", "Low", "Close"])
    return [(ts, float(r.Open), float(r.High), float(r.Low), float(r.Close), float(r.Volume or 0))
            for ts, r in df.iterrows()]


def fetch_daily(symbols, period="15mo"):
    import yfinance as yf
    out = {}
    for i in range(0, len(symbols), 100):
        part = symbols[i:i + 100]
        df = yf.download(part, period=period, interval="1d", group_by="ticker", auto_adjust=False,
                         progress=False, threads=True)
        for s in part:
            try:
                out[s] = [{"d": t.date(), "o": o, "h": h, "l": l, "c": c} for t, o, h, l, c, _ in _rows(df[s])]
            except KeyError:
                continue
    return out


def fetch_5m(sym, period="1mo"):
    import yfinance as yf
    df = yf.Ticker(sym).history(period=period, interval="5m", prepost=True, auto_adjust=False)
    if df is None or df.empty:
        return []
    return [{"t": t.to_pydatetime(), "o": o, "h": h, "l": l, "c": c, "v": v}
            for t, o, h, l, c, v in _rows(df.tz_convert("America/New_York"))]


# --- Live paper loop ---------------------------------------------------------
class Engine:
    def __init__(self, state_dir, alert, daily=fetch_daily, intraday=fetch_5m, rules=RULES, commands=None):
        self.dir, self.alert, self.daily, self.intraday, self.rules = Path(state_dir), alert, daily, intraday, rules
        self.commands = commands or (lambda since: guards.read_commands(os.environ.get("NTFY_TOPIC", "").strip(), since))
        self.path, self.log = self.dir / "tj_state.json", self.dir / "tj_trades.csv"
        try:
            self.st = json.loads(self.path.read_text())
        except Exception:
            self.st = {}
        self.st.setdefault("equity", rules["paper"]["starting_equity_usd"])
        self.st.setdefault("trades", [])
        self.st.setdefault("open", {})
        self.st.setdefault("stopped", False)            # phone kill switch
        self.st.setdefault("dd_from", 0)                # drawdown is counted from this trade on

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.st, indent=1))
        tmp.replace(self.path)

    def _new_day(self, now):
        today = now.date()
        if self.st.get("date") != today.isoformat():
            self.st.update(date=today.isoformat(), watch=None, used=[], summary=False, scan_tries=0, why={}, blind={})
            if hm(self.rules["time_filter"]["earliest_entry_et"]) < now.time() < RTH_CLOSE:
                self.alert(f"PAPER BOT started late: {now:%-I:%M%p}",
                           "GitHub launched it after the entry window opened, so earlier setups were missed.", urgent=False, email=False)

    def _phone_commands(self, now):
        """STOP closes every paper trade and blocks new ones until RESUME."""
        since = self.st.setdefault("cmd_since", int(now.timestamp()))
        try:
            got = self.commands(since)
        except Exception as e:
            print(f"command check failed: {type(e).__name__}")
            return False
        for t, word in got:
            self.st["cmd_since"] = t
            was = self.st["stopped"]
            self.st["stopped"] = word == "STOP"
            if word == "RESUME":
                self.st["dd_from"] = len(self.st["trades"])
                self.alert("PAPER BOT resumed", "New paper trades are allowed again. Drawdown count restarted.", urgent=False, email=False)
            elif not was:
                self.alert("PAPER BOT stopped", "Closing open paper trades. No new ones until you resume.", email=False)
        return self.st["stopped"]

    def _paused(self):
        """Reason the whole bot is paused, or None."""
        if self.st["stopped"]:
            return "stopped from your phone"
        dd, lim = stats(self.st["trades"][self.st["dd_from"]:])["dd"], self.rules["guards"]["pause_drawdown_R"]
        return f"down {dd:.1f}R from its peak (limit {lim:g}R)" if dd >= lim else None

    def _record(self, pos, why):
        r = r_multiple(pos)
        self.st["equity"] += pos["pnl"]
        self.st["trades"].append({"date": pos["time"][:10], "symbol": pos["symbol"], "r": round(r, 3),
                                  "pnl": round(pos["pnl"], 2), "exit": why})
        new = not self.log.exists()
        with self.log.open("a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["entry_time", "symbol", "shares", "entry", "initial_stop", "rvol", "exit", "R", "pnl"])
            w.writerow([pos["time"], pos["symbol"], pos["shares"], pos["entry"], pos["stop0"], pos["rvol"], why,
                        round(r, 3), round(pos["pnl"], 2)])
        return r

    def scan(self, today):
        self.st["scan_tries"] += 1
        data = self.daily(SP500)
        ctxs = {s: daily_context(b, today) for s, b in data.items()}
        if sum(c is not None for c in ctxs.values()) < len(SP500) // 2:
            if self.st["scan_tries"] == 5:
                self.alert("PAPER BOT: no market data", "Market holiday, or the price feed is down. It keeps trying and won't trade blind.",
                           urgent=False, email=False)
            return                                      # holiday or outage: retry, never guess
        hits = {s: c for s, c in ctxs.items() if passes_scan(c, self.rules)}
        self.st["watch"] = dict(sorted(hits.items(), key=lambda kv: -kv[1]["gap_pct"]))
        paused = self._paused()
        fed = today.isoformat() in self.rules["guards"]["fed_decision_days"]
        names = ", ".join(f"{s} +{c['gap_pct']:.1f}%" for s, c in list(self.st["watch"].items())[:12])
        self.alert(f"PAPER BOT scan: {len(hits)} gappers",
                   (names or "No S&P 500 stock passed today. No trades is the right answer.")
                   + f"\nWatching for new highs of day from {self.rules['time_filter']['earliest_entry_et']} ET."
                   + ("\nFed decision today: no new trades {} to {} ET.".format(*self.rules["guards"]["fed_block_et"]) if fed else "")
                   + (f"\nPAUSED: {paused}. No new trades until you send RESUME." if paused else ""),
                   urgent=False, email=False)

    def _exit_alerts(self, pos, events):
        s = pos["symbol"]
        for ev, px in events:
            if ev in ("STOP", "EOD", "KILL"):
                why = {"STOP": "stop", "EOD": "close", "KILL": "you stopped the bot"}[ev]
                r = self._record(pos, why)
                self.st["open"].pop(s, None)
                self.alert(f"PAPER SOLD {s} {r:+.2f}R",
                           f"Out at ${px} ({ {'STOP': 'stop hit', 'EOD': 'flat before the bell', 'KILL': 'you stopped the bot'}[ev] }). "
                           f"P&L ${pos['pnl']:+.2f}. Paper equity ${self.st['equity']:,.0f}.")
            elif ev == "PARTIAL":
                self.alert(f"PAPER {s}: sold a third", f"Took partial profit at ${px} (+0.75R). {pos['left']} shares left.",
                           urgent=False, email=False)
            else:
                self.alert(f"PAPER {s}: stop now ${px}", "Up 1R, risk removed." if ev == "BREAKEVEN" else "Trailing the last 5-minute swing low.",
                           urgent=False, email=False)

    def step(self, now):
        """One pass. Safe to call every 2 minutes. Returns a count of events."""
        if now.weekday() >= 5 or now.time() < SCAN_FROM or now.time() > dtime(16, 15):
            return 0
        today, n = now.date(), 0
        self._new_day(now)
        killed = self._phone_commands(now)
        lookback = self.rules["intraday_filters"]["I3_rvol_lookback_days"]
        try:
            if self.st["watch"] is None and now.time() < hm(self.rules["time_filter"]["latest_entry_et"]) and self.st["scan_tries"] < 20:
                self.scan(today)
            cache = {}

            def bars(sym):
                if sym not in cache:
                    try:                                 # one bad ticker must not freeze the others
                        cache[sym] = [b for b in self.intraday(sym) if b["t"] + BAR <= now]
                    except Exception as e:
                        print(f"bar fetch failed: {type(e).__name__}")
                        cache[sym] = []
                return cache[sym]

            blind = self.st.setdefault("blind", {})
            for sym, pos in list(self.st["open"].items()):
                blind[sym] = 0 if bars(sym) else blind.get(sym, 0) + 1
                if blind[sym] == 5:
                    self.alert(f"PAPER {sym}: no prices for 10 minutes", "The bot can't see this trade, so its stop isn't being checked.", email=False)
                day = datetime.fromisoformat(pos["time"]).date()
                ev = manage(pos, split_session(bars(sym), day, 0)[0], self.rules)
                if not ev and day < today:               # runner died before the close
                    last = split_session(bars(sym), day, 0)[0]
                    if not last:
                        continue
                    ev = [("EOD", _sell(pos, pos["left"], last[-1]["c"], self.rules["paper"]["slippage_pct_per_fill"] / 100))]
                if killed and pos["left"] > 0:
                    last = split_session(bars(sym), day, 0)[0]
                    if last:
                        ev.append(("KILL", _sell(pos, pos["left"], last[-1]["c"], self.rules["paper"]["slippage_pct_per_fill"] / 100)))
                self._exit_alerts(pos, ev)
                n += len(ev)
            paused, why = self._paused(), self.st.setdefault("why", {})
            if paused and not killed and not self.st.get("pause_told"):
                self.alert("PAPER BOT paused itself", f"It is {paused}. No new trades until you send RESUME.")
            self.st["pause_told"] = bool(paused)
            tf = self.rules["time_filter"]
            if hm(tf["earliest_entry_et"]) <= now.time() <= (datetime.combine(today, hm(tf["latest_entry_et"])) + MAX_BAR_AGE).time():
                found = []
                for sym, ctx in (self.st["watch"] or {}).items():
                    if sym in self.st["used"] or sym in self.st["open"]:
                        continue
                    t, pm, hist = split_session(bars(sym), today, lookback)
                    if len(t) < 2 or now - (t[-1]["t"] + BAR) > MAX_BAR_AGE:
                        continue
                    checks, rv = entry_checks(ctx, t, pm, hist, self.rules)
                    if all(checks.values()):
                        found.append((rv, sym, t))
                    else:                               # remember the closest it came, for the day report
                        miss = [k for k, ok in checks.items() if not ok]
                        if sym not in why or len(miss) <= len(why[sym]):
                            why[sym] = miss
                for rv, sym, t in sorted(found, key=lambda x: -x[0]):
                    done = [x for x in self.st["trades"] if x["date"] == today.isoformat()]
                    no = paused or risk_block(len(self.st["open"]), done + [{}] * len(self.st["open"]), self.rules) \
                        or guards.entry_block(sym, today, (t[-1]["t"] + BAR).time(), self.st["open"], self.st["watch"], self.rules)
                    if no:
                        why[sym] = ["every filter passed, but refused: " + no]
                        continue
                    pos = open_position(sym, t, rv, self.st["equity"], self.rules, self.st["watch"][sym])
                    self.st["used"].append(sym)
                    if not pos:
                        continue
                    odds = replay(pos, t, split_session(bars(sym), today, lookback)[2], self.rules)
                    pos["odds"] = odds
                    self.st["open"][sym] = pos
                    n += 1
                    line = (f"Replayed {self.rules['replay']['runs']:,}x: {odds['target']:.0%} reach the first target, "
                            f"{odds['stop']:.0%} stop out, {odds['neither']:.0%} neither by the close.\n") if odds else ""
                    self.alert(f"PAPER BUY {sym} ~${pos['entry']:.2f}",
                               f"{pos['shares']} shares | stop ${pos['stop']:.2f} ({pos['r'] / pos['entry']:.1%} away) | "
                               f"sell 1/3 at ${pos['entry'] + .75 * pos['r']:.2f}, breakeven at ${pos['entry'] + pos['r']:.2f}\n"
                               f"Risk ${pos['r'] * pos['shares']:.0f}. Gap +{self.st['watch'][sym]['gap_pct']:.1f}%, {rv:.1f}x volume, new high of day.\n"
                               + line + "Paper trade by the bot. Not advice.")
            if now.time() >= SUMMARY_FROM and self.st["watch"] is not None and not self.st["summary"]:
                day = [t for t in self.st["trades"] if t["date"] == today.isoformat()]
                a = stats(self.st["trades"])
                self.st["summary"] = True
                skipped = {s: w for s, w in self.st.get("why", {}).items() if s not in self.st["used"]}
                near = sorted(skipped.items(), key=lambda kv: len(kv[1]))[:6]
                notes = "".join(f"\n  {s}: " + (w[0] if w[0].startswith("every") else "missed " + ", ".join(w)) for s, w in near)
                week = ""
                if today.weekday() == 4:
                    mon = (today - timedelta(days=4)).isoformat()
                    w = stats([t for t in self.st["trades"] if t["date"] >= mon])
                    week = (f"\n\nWEEK: {w['n']} trades, {w['win']:.0%} wins, {w['total_r']:+.2f}R.\n"
                            f"{guards.drift(a['avg_r'], a['n'], self.rules)}\n{guards.verdict(a, self.rules)}")
                self.alert(f"PAPER BOT day: {len(day)} trades, {sum(t['r'] for t in day):+.2f}R",
                           "\n".join(f"{t['symbol']} {t['r']:+.2f}R (${t['pnl']:+.2f}, {t['exit']})" for t in day) +
                           f"\nAll time: {a['n']} trades, {a['win']:.0%} wins, {a['avg_r']:+.2f}R average. "
                           f"Paper equity ${self.st['equity']:,.0f}."
                           + (f"\n\nNot bought ({len(skipped)}), closest first:{notes}" if near else "") + week,
                           urgent=False, email=bool(day) or bool(week))
        finally:
            self.save()
        return n
