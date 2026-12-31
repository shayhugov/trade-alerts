"""Two-year check on 1-hour bars (Yahoo has no older 5-minute data).

Coarser than live: entries at hourly closes, almost no trailing. Use it to compare
versions of the rules, not to predict returns. The variants were fixed before the
first run; pick on year 1, trust only what also holds in year 2.
"""
import copy
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import trend_join as tj
from backtest import five_minute, show


def variant(**paths):
    r = copy.deepcopy(tj.RULES)
    for k, v in paths.items():
        sec, key = k.split("__")
        r[sec][key] = v
    return r


HOLD = {"exit__partial_profit_trigger_R": 99, "exit__breakeven_trigger_R": 99}
VARIANTS = {
    "A guide as written": variant(),
    "H stop 0.25 daily ATR": variant(exit__initial_stop_rule="atr_0.25"),
    "I stop 0.5 daily ATR": variant(exit__initial_stop_rule="atr_0.5"),
    "J stop 0.5 ATR, hold to close": variant(exit__initial_stop_rule="atr_0.5", **HOLD),
    "K stop 0.5 ATR, before noon": variant(exit__initial_stop_rule="atr_0.5", time_filter__latest_entry_et="12:00"),
    "L stop 0.5 ATR, 5% gap": variant(exit__initial_stop_rule="atr_0.5", daily_filters__D3_min_gap_pct_from_prior_close=5.0),
}


def fetch(sym):
    import yfinance as yf
    try:
        df = yf.Ticker(sym).history(period="729d", interval="60m", prepost=True, auto_adjust=False)
        return sym, [{"t": t.to_pydatetime(), "o": o, "h": h, "l": l, "c": c, "v": v}
                     for t, o, h, l, c, v in tj._rows(df.tz_convert("America/New_York"))]
    except Exception:
        return sym, []


def main():
    tj.BAR = timedelta(hours=1)
    daily = tj.fetch_daily(tj.SP500, "5y")
    need = {}
    for s, bars in daily.items():
        idx = {b["d"]: i for i, b in enumerate(bars)}
        for b in bars[-500:-1]:
            i = idx[b["d"]]
            c = tj.daily_context(bars[max(0, i - 201):i + 1], b["d"])
            if tj.passes_scan(c):
                need.setdefault(s, {})[b["d"]] = c
    print("gap days", sum(map(len, need.values())), "in", len(need), "stocks")
    cands = {}
    with ThreadPoolExecutor(6) as ex:
        for s, bars in ex.map(fetch, need):
            by = {}
            for b in bars:
                by.setdefault(b["t"].date(), []).append(b)
            days = sorted(by)
            for d, c in need[s].items():
                if d not in by:
                    continue
                i = days.index(d)
                today, pm, hist = tj.split_session([b for x in days[max(0, i - 14):i + 1] for b in by[x]], d, 14)
                if len(today) >= 6 and len(hist) >= 5:
                    cands.setdefault(d, {})[s] = (c, today, pm, hist)
    ds = sorted(cands)
    mid = ds[len(ds) // 2]
    print("candidate stock-days", sum(map(len, cands.values())), "|", ds[0], "to", ds[-1], "| split", mid)
    for name, rules in VARIANTS.items():
        tr = five_minute(cands, rules)
        show(name, tr, 499)
        show("   year 1", [t for t in tr if t["date"] < str(mid)], 250)
        show("   year 2", [t for t in tr if t["date"] >= str(mid)], 249)


if __name__ == "__main__":
    main()
