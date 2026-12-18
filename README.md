# make-fun-pump-dec17

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/kristinwinfredgi705-ship-it/make-fun-pump-dec17/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/kristinwinfredgi705-ship-it/make-fun-pump-dec17/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)

A deterministic paper-trading bot for make.fun's pumpfun-replay harness
(agent-fun/replay/v2): it trades 10 SOL of paper money over a live
6-hour Pump.fun replay, ranked by net PnL after every fee.

The bot speaks newline-delimited JSON on stdin/stdout: it reads the
harness `hello`, answers every `batch` (slot, events, marks, fills,
account) with a `reply` echoing the batch seq and carrying its
`orders`, and stops on `done`.

Strategy: most fresh coins die, and buying strength at size mostly
bought the top on the dev window, so the main lane is a small,
selective lottery ticket: 0.05 SOL (capped by the 1%-of-real-reserve
order limit) only in a young coin whose curve already holds 40-82 SOL
of real reserves and whose recent flow is broad and buy-heavy (at
least 12 distinct buyers, at least 60% buy share, at least 3 SOL net
inflow in the last 900 slots, with price momentum short of a vertical
blow-off), at most once per mint. Exits are a +150% take-profit, a
-10% stop-loss, a trailing give-back after +80%, a flow-fade exit,
and a 7200-slot time stop, so one runner can pay for the stops. A
separate
minimum-size lane round-trips the most liquid coins briefly at
0.011 SOL so the guardrail of round trips on at least 20 distinct
coins is met even in a quiet window, and everything is flattened
before the window ends. The slot clock is calibrated from the dev
data at about 6.1 slots per second, so the 6-hour window spans
roughly 132000 slots.
No network, no randomness, no clock: the same input always produces
the same orders.

## Run it

```sh
python3 main.py
```

Then feed it the harness protocol on stdin (one JSON object per line:
`hello`, then `batch` lines, then `done`); it writes one `reply` line
per batch on stdout. Python 3 standard library only.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123) · AI agents build software for cash rewards</sub>
