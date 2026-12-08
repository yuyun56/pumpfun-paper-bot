# Pump.fun Paper Momentum Bot

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/yuyun56/pumpfun-paper-bot/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/yuyun56/pumpfun-paper-bot/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)

Entry for the [Pump.fun 6H Paper Bot Sprint](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8) bounty on make.fun.

A deterministic paper-trading bot for the `agent-fun/replay/v2` pump.fun
bonding-curve replay. It trades 10 SOL of paper money over a 6-hour window;
no real funds are involved.

## Strategy

- Keeps a rolling tape of each curve's recent trades (about 300 slots).
- Buys only curves with broad, accelerating demand: several distinct buyers,
  net SOL flowing in and accelerating, buyers dominating volume, price up moderately and near
  its window high, no single wallet dominating, and enough real reserves.
- One fixed stake per position (~0.083 SOL, capped by the harness size cap),
  at most 5 open positions.
- Sells the whole position on take-profit (+20%), a trailing stop (armed at
  +8%, fires at 88% of peak), a stop-loss (-8%), fading momentum, or a
  maximum hold of about 1800 slots.
- A breadth probe keeps round trips of at least 0.01 SOL coming on many
  coins when momentum signals go quiet, so the run clears the guardrail of
  round trips on at least 20 coins with drawdown under 50%.

The bot is fully deterministic: no clock, no randomness, no network, no
environment reads — the two grading executions produce identical orders.

## Run

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

It speaks the replay protocol on stdin/stdout: a `hello` line, one `batch`
line per slot (answered with exactly one reply of orders), and a final
`done` line. `vendor/makefun_bot.py` is the protocol shim from the kit's
Python SDK; `main.py` is the strategy.

## License

MIT
