# Breakout alerts

Watches a handful of large-cap stocks every 2 minutes during US market hours and
sends a phone push (ntfy) when an opening-range breakout passes every filter, plus
exit alerts (stop hit, move stop to breakeven, take profit, close at 3:50pm ET).

Alerts only: this code never places orders and never connects to a broker.
Not investment advice. Rule-based signals lose often; paper-trade them first.

- 9:00am ET pre-market HOMEWORK brief (push + email, once a day): gappers 3%+ on real
  pre-market volume, each one's pre-market high/low, latest headline. Homework only, no
  trade alerts before 9:30; the top 5 gappers join that day's breakout watch list and
  entry alerts show the pre-market high/low.
- `signal_watch.py`: the watcher (rules documented at the top of the file)
- `.github/workflows/watch.yml`: runs it on GitHub Actions, weekdays
- Secrets: `NTFY_TOPIC` (required); `GMAIL_USER` + `GMAIL_APP_PASSWORD` (optional: email copy of every alert)
- Manual test: Actions > breakout-alerts > Run workflow > tick "Send a test alert only"
  (or "Send the pre-market homework brief now")

## Paper bot: Trend Join Long

`trend_join.py` trades a pretend $20,000 with the rules in `rules.json`: S&P 500 gaps of 3%+,
new high of day on 2x volume, stop under the day's low, a third off at +0.75R, breakeven at +1R,
trail, flat by 3:51pm ET. Every buy, partial, stop move and sell goes to the phone. No broker.

- Change the strategy: edit `rules.json` only. Every change re-runs the backtest (Actions > backtest).
- `backtest.py`: replays the last ~40 trading days with the same code the live bot runs.
