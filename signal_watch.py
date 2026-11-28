"""signal_watch.py — continuous breakout watcher with phone alerts (no trading).

Every 2 minutes during market hours it reads 5-minute bars and tells Shay WHEN
to act, using the opening-range-breakout rules he chose:

  ENTRY alerts  (9:45-11:30 ET)  BUY (long) or SHORT, only when EVERY filter passes
  EXIT alerts   (after an entry) SELL/COVER when the stop is hit, MOVE STOP to
                breakeven at +1R, TAKE PROFIT at +2R, CLOSE at 3:50pm

It never places an order and never touches a broker. Delivery: macOS banner +
sound always; phone push via ntfy (NTFY_TOPIC in .env); optional email
(GMAIL_USER + GMAIL_APP_PASSWORD) and optional iMessage (IMESSAGE_TO).

    python signal_watch.py --once           # one scan
    python signal_watch.py --loop --minutes 57   # what the hourly job runs
    python signal_watch.py --test-alert     # send a test alert to every channel
"""

import csv
import json
import math
import os
import argparse
import subprocess
import time
from datetime import datetime, timedelta, time as dtime
from pathlib import Path

try:
    import config  # noqa: F401  (on the Mac: loads .env into os.environ)
except Exception:
    pass          # on GitHub Actions: settings come from repository secrets

from zoneinfo import ZoneInfo
ET = ZoneInfo("America/New_York")
ROOT = Path(__file__).parent
STATE_DIR = Path(os.environ.get("SIGNAL_STATE_DIR", str(ROOT)))
STATE_DIR.mkdir(parents=True, exist_ok=True)
STATE = STATE_DIR / "signal_state.json"
LOG = STATE_DIR / "signal_alerts.csv"

UNIVERSE = ["AAPL", "NVDA", "AMD", "MSFT", "AMZN", "META", "GOOGL", "TSLA", "AVGO", "SPY", "QQQ"]
ACCOUNT, RISK_PCT = 20_000, 0.01            # same paper account as the Sheets bot
ENTRY_START, ENTRY_END = dtime(9, 45), dtime(11, 30)
EOD_EXIT = dtime(15, 50)
MIN_RVOL, MIN_BAR_RVOL = 2.0, 1.5           # in play + breakout bar volume
MAX_CHASE = 0.012                           # never more than 1.2% past the level
STOP_MIN, STOP_MAX = 0.006, 0.025           # stop distance as % of price


# ─── Pure logic (gate-tested) ────────────────────────────────────────────────
def size(entry: float, stop: float) -> tuple:
    risk = abs(entry - stop)
    if risk <= 0:
        return 0, False
    want = math.floor(ACCOUNT * RISK_PCT / risk)
    cap = math.floor(ACCOUNT / entry)
    return min(want, cap), want > cap


def opening_range(today):
    """today: list of bars (dict t,o,h,l,c,v) sorted; first 3 = 9:30-9:45."""
    first = [b for b in today if b["t"].time() < dtime(9, 45)]
    if len(first) < 3:
        return None
    return {"high": max(b["h"] for b in first), "low": min(b["l"] for b in first),
            "open": first[0]["o"], "close": first[-1]["c"]}


def rvol(today, history_days, upto):
    """Cumulative volume today through bar `upto` vs avg of prior days at same time."""
    cut = upto["t"].time()
    vol_today = sum(b["v"] for b in today if b["t"] <= upto["t"])
    past = [sum(b["v"] for b in day if b["t"].time() <= cut) for day in history_days]
    past = [p for p in past if p > 0]
    if not past:
        return None
    return vol_today / (sum(past) / len(past))


def bar_rvol(bar, history_days):
    same = [b["v"] for day in history_days for b in day if b["t"].time() == bar["t"].time()]
    same = [v for v in same if v > 0]
    return bar["v"] / (sum(same) / len(same)) if same else None


def market_trend(bars_by_sym) -> str:
    """'up' if SPY and QQQ are both above today's open, 'down' if both below."""
    states = []
    for s in ("SPY", "QQQ"):
        today = bars_by_sym.get(s, {}).get("today") or []
        if not today:
            return "unknown"
        states.append(today[-1]["c"] - today[0]["o"])
    if all(x > 0 for x in states):
        return "up"
    if all(x < 0 for x in states):
        return "down"
    return "mixed"


def check_entry(sym, data, trend, now_t):
    """Return an entry signal dict or None. data = {'today': bars, 'history': [days]}."""
    today = data["today"]
    if not (ENTRY_START <= now_t <= ENTRY_END) or len(today) < 4:
        return None
    orng = opening_range(today)
    if not orng:
        return None
    bar = today[-1]
    rv, brv = rvol(today, data["history"], bar), bar_rvol(bar, data["history"])
    if rv is None or brv is None or rv < MIN_RVOL or brv < MIN_BAR_RVOL:
        return None
    green_or = orng["close"] > orng["open"]
    red_or = orng["close"] < orng["open"]
    px = bar["c"]
    if trend == "up" and green_or and orng["high"] * 1.001 < px <= orng["high"] * (1 + MAX_CHASE) and px > orng["open"]:
        side, stop, level = "long", round(orng["low"] - 0.01, 2), orng["high"]
    elif trend == "down" and red_or and orng["low"] * (1 - MAX_CHASE) <= px < orng["low"] * 0.999 and px < orng["open"]:
        side, stop, level = "short", round(orng["high"] + 0.01, 2), orng["low"]
    else:
        return None
    dist = abs(px - stop) / px
    if not (STOP_MIN <= dist <= STOP_MAX):
        return None
    r = abs(px - stop)
    target = round(px + 2 * r, 2) if side == "long" else round(px - 2 * r, 2)
    sh, capped = size(px, stop)
    if sh < 1:
        return None
    return {"symbol": sym, "side": side, "entry": round(px, 2), "stop": stop, "target": target,
            "risk": round(r, 2), "shares": sh, "capped": capped, "level": round(level, 2),
            "or_low": round(orng["low"], 2), "or_high": round(orng["high"], 2),
            "rvol": round(rv, 1), "bar_rvol": round(brv, 1), "trend": trend,
            "bar_time": bar["t"].strftime("%H:%M"), "be_moved": False, "open": True}


def check_exit(sig, bars_after, now_t):
    """Walk bars after entry; return (event, price, new_sig, bar_time_checked_to)."""
    long_ = sig["side"] == "long"
    for b in bars_after:
        bt = b["t"].strftime("%H:%M")
        hit_stop = b["l"] <= sig["stop"] if long_ else b["h"] >= sig["stop"]
        hit_tgt = b["h"] >= sig["target"] if long_ else b["l"] <= sig["target"]
        one_r = sig["entry"] + sig["risk"] if long_ else sig["entry"] - sig["risk"]
        hit_1r = b["h"] >= one_r if long_ else b["l"] <= one_r
        if hit_stop:          # conservative: stop wins if both touched in one bar
            return ("STOP", sig["stop"], {**sig, "open": False}, bt)
        if hit_tgt:
            return ("TARGET", sig["target"], {**sig, "open": False}, bt)
        if hit_1r and not sig["be_moved"]:
            return ("BREAKEVEN", sig["entry"], {**sig, "be_moved": True, "stop": sig["entry"]}, bt)
    last = bars_after[-1]["t"].strftime("%H:%M") if bars_after else None
    return (None, None, sig, last)


def format_entry(s):
    verb = "BUY" if s["side"] == "long" else "SHORT"
    cap = " (capped by $20K cash)" if s["capped"] else ""
    ira = "" if s["side"] == "long" else "\nNote: you can't short in your IRA. Paper-trade it."
    title = f"{verb} {s['symbol']} ~${s['entry']}"
    body = (f"{verb} {s['symbol']} ~${s['entry']} | STOP ${s['stop']} | TARGET ${s['target']} (2R)\n"
            f"Size: {s['shares']} sh = ~${s['shares'] * s['risk']:.0f} risk on $20K{cap}\n"
            f"Why: broke opening range {'high' if s['side']=='long' else 'low'} ${s['level']} "
            f"(range ${s['or_low']}-${s['or_high']}) at {s['bar_time']} on {s['bar_rvol']}x bar volume, "
            f"RVOL {s['rvol']}x, SPY+QQQ {s['trend']}.\n"
            f"Confirm in Trader+ (candle closed past the level, tall volume, fast tape, no wall). "
            f"A+ = all filters passed, not a guarantee. Paper first.{ira}")
    return title, body


def format_exit(sig, event, price):
    long_ = sig["side"] == "long"
    act = "SELL" if long_ else "COVER"
    r = ((price - sig["entry"]) / sig["risk"]) if long_ else ((sig["entry"] - price) / sig["risk"])
    msgs = {
        "STOP": (f"{act} {sig['symbol']} NOW — stop hit", f"Stop ${price} hit. Exit the whole position. Result about {r:+.1f}R."),
        "TARGET": (f"{act} {sig['symbol']} — target hit", f"Target ${price} reached. Take profit. Result about {r:+.1f}R."),
        "BREAKEVEN": (f"{sig['symbol']}: move stop to ${price}", f"Up 1R. Move your stop to breakeven ${price} so this can't become a loss."),
        "EOD": (f"{act} {sig['symbol']} — close before the bell", f"3:50pm: close it at about ${price}. Result about {r:+.1f}R. No overnight holds."),
    }
    return msgs[event]


# ─── Data (network) ──────────────────────────────────────────────────────────
def fetch(sym):
    import yfinance as yf
    df = yf.Ticker(sym).history(period="10d", interval="5m", prepost=False)
    if df is None or df.empty:
        return None
    df = df.tz_convert("America/New_York")
    bars = [{"t": ts.to_pydatetime(), "o": float(r.Open), "h": float(r.High), "l": float(r.Low),
             "c": float(r.Close), "v": float(r.Volume)} for ts, r in df.iterrows()]
    return bars


def split_days(bars, now):
    """Completed bars only. Returns {'today': [...], 'history': [[...], ...]}."""
    done = [b for b in bars if b["t"] + timedelta(minutes=5) <= now]
    by_day = {}
    for b in done:
        by_day.setdefault(b["t"].date(), []).append(b)
    today = by_day.pop(now.date(), [])
    hist = [by_day[d] for d in sorted(by_day)][-9:]
    return {"today": today, "history": hist}


# ─── Alerts ──────────────────────────────────────────────────────────────────
def send_alert(title, body, urgent=True):
    sent = []
    try:
        if os.uname().sysname != "Darwin":
            raise RuntimeError("no macOS")
        t = title.replace('"', "'")
        b = body.replace('"', "'").replace("\n", " ")[:220]
        subprocess.run(["osascript", "-e", f'display notification "{b}" with title "{t}" sound name "Glass"'],
                       timeout=10, capture_output=True)
        sent.append("mac")
    except Exception:
        pass
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if topic:
        try:
            import urllib.request
            headers = {"Title": title, "Priority": "urgent" if urgent else "default",
                       "Tags": "chart_with_upwards_trend"}
            email_to = os.environ.get("NTFY_EMAIL", "").strip()
            if email_to:              # ntfy forwards the same alert to this inbox
                headers["Email"] = email_to
            req = urllib.request.Request(f"https://ntfy.sh/{topic}", data=body.encode(), headers=headers)
            urllib.request.urlopen(req, timeout=10)
            sent.append("phone")
        except Exception as e:
            print(f"ntfy failed: {e}")
    to = os.environ.get("IMESSAGE_TO", "").strip()
    if to and os.uname().sysname == "Darwin":
        try:
            msg = (title + "\n" + body).replace("\\", "").replace('"', "'")
            subprocess.run(["osascript", "-e", f'tell application "Messages" to send "{msg}" to buddy "{to}"'],
                           timeout=15, capture_output=True)
            sent.append("imessage")
        except Exception:
            pass
    user, pw = os.environ.get("GMAIL_USER", ""), os.environ.get("GMAIL_APP_PASSWORD", "")
    if user and pw:
        try:
            import smtplib
            from email.message import EmailMessage
            m = EmailMessage()
            m["Subject"], m["From"], m["To"] = f"[Agent] {title}", user, os.environ.get("EMAIL_TO", user)
            m.set_content(body)
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15) as s:
                s.login(user, pw)
                s.send_message(m)
            sent.append("email")
        except Exception as e:
            print(f"email failed: {e}")
    return sent


def _log(row):
    new = not LOG.exists()
    with LOG.open("a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time", "event", "symbol", "side", "price", "stop", "target", "shares", "detail", "sent_to"])
        w.writerow(row)


def _load_state(today_str):
    try:
        st = json.loads(STATE.read_text())
        if st.get("date") == today_str:
            return st
    except Exception:
        pass
    return {"date": today_str, "signals": {}}


# ─── One scan ────────────────────────────────────────────────────────────────
def scan_once(now=None, fetcher=fetch, alert=send_alert):
    now = now or datetime.now(ET)
    if now.weekday() >= 5 or not (dtime(9, 45) <= now.time() <= dtime(16, 0)):
        return []
    st = _load_state(now.date().isoformat())
    data = {}
    for s in UNIVERSE:
        try:
            bars = fetcher(s)
        except Exception as e:
            print(f"fetch {s}: {e}")
            bars = None
        if bars:
            data[s] = split_days(bars, now)
    if len(data) < len(UNIVERSE) // 2 or not data.get("SPY", {}).get("today"):
        print(f"{now:%H:%M} data outage — skipped")
        return []
    events = []
    # exits first
    for sym, sig in list(st["signals"].items()):
        if not sig.get("open") or sym not in data:
            continue
        after = [b for b in data[sym]["today"] if b["t"].strftime("%H:%M") > sig["bar_time"]
                 and b["t"].strftime("%H:%M") > sig.get("checked_to", "")]
        ev, px, new, upto = check_exit(sig, after, now.time())
        if upto:
            new["checked_to"] = upto
        if ev is None and now.time() >= EOD_EXIT and new.get("open"):
            ev, px, new = "EOD", data[sym]["today"][-1]["c"], {**new, "open": False}
        st["signals"][sym] = new
        if ev:
            title, body = format_exit(sig, ev, px)
            sent = alert(title, body)
            _log([now.isoformat(timespec="minutes"), ev, sym, sig["side"], px, sig["stop"], sig["target"],
                  sig["shares"], body, "+".join(sent)])
            events.append((ev, sym))
    # entries
    trend = market_trend(data)
    for sym, d in data.items():
        if sym in st["signals"]:
            continue                      # one signal per symbol per day
        sig = check_entry(sym, d, trend, now.time())
        if sig:
            st["signals"][sym] = sig
            title, body = format_entry(sig)
            sent = alert(title, body)
            _log([now.isoformat(timespec="minutes"), "ENTRY", sym, sig["side"], sig["entry"], sig["stop"],
                  sig["target"], sig["shares"], body, "+".join(sent)])
            events.append(("ENTRY", sym))
    STATE.write_text(json.dumps(st, default=str, indent=1))
    if os.environ.get("GITHUB_ACTIONS"):   # public logs: never print tickers or prices
        print(f"{now:%H:%M} scan ok ({len(data)} symbols, {len(events)} alerts)")
    else:
        print(f"{now:%H:%M} scanned {len(data)} | trend {trend} | events {events or 'none'}")
    return events


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--minutes", type=int, default=57)
    ap.add_argument("--every", type=int, default=120, help="seconds between scans")
    ap.add_argument("--test-alert", action="store_true")
    a = ap.parse_args()
    if a.test_alert:
        print("sent to:", send_alert("TEST: trading alerts work", "If you see this on your phone, breakout alerts will reach you."))
        return
    if a.loop:
        end = time.time() + a.minutes * 60
        close = datetime.now(ET).replace(hour=16, minute=5, second=0, microsecond=0)
        end = min(end, close.timestamp())
        while time.time() < end:
            try:
                scan_once()
            except Exception as e:
                print(f"scan error: {e}")
            time.sleep(max(30, min(a.every, end - time.time())))
        return
    scan_once()


if __name__ == "__main__":
    main()
