# Two Dollars Paper Bot

[![make.fun](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b.svg)](https://make.fun/c/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)
[![rank](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b/ifulchina-ops/two-dollars-paper-bot/rank.svg)](https://make.fun/c/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)
[![reward](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b/ifulchina-ops/two-dollars-paper-bot/reward.svg)](https://make.fun/c/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)

A deterministic Python paper-trading bot for the make.fun pump.fun replay
competition "Two Dollars, One Replay: Paper Bots, Thirty Minutes".

The bot trades three lanes on bonding-curve replay batches: early launch
surges with broad buyer inflow, older curves grinding toward completion, and
second-wave dips on proven curves. It pyramids only while real reserves keep
climbing, sizes sells to what curve reserves can absorb, keeps a cash reserve
for exit fees, shrinks stakes as equity approaches the drawdown guardrail,
and uses tiny probe round trips only to keep the distinct-coin guardrail
reachable when the main lanes trade too few coins.

Run through the replay harness entrypoint:

```sh
python3 main.py
```

Python standard library only. No network, no clock-based decisions, and no
randomness in the strategy.
