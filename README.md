# Early-Curve Sniper — Pump.fun 6H Paper Sprint

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/Vins1206/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/Vins1206/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)

Deterministic paper-trading bot for make.fun's `pumpfun-replay` template
(`pumpfun-forward-6h`, ranked by `net_pnl`), written in pure-stdlib Python
(`main.py`, newline-delimited JSON: `hello` / `batch` in, one `reply` with
`orders` per batch out, keyed by `seq` and `slot`).

## Strategy

On the dev window, forward returns are positive only in a coin's first
trades, while its real SOL reserve is still small; established curves drift
down hard as most coins die, so chasing later momentum is exit liquidity.
The bot therefore:

- **Enters early**: buys the first time a new coin's real reserve crosses
  0.7 SOL within its first trades, provided the creator has bought at most
  0.3 SOL (a loaded creator predicts a dump) and almost nothing has been
  sold yet. It does not chase a crossing move that already ran >12%.
- **Sizes by the curve**: each order is 0.9% of real reserve (the harness
  caps an order at 1%), first buy capped at 0.02 SOL, at most 5 positions.
- **Pyramids into winners**: when a held coin's real reserve grows 1.8x
  since the last buy and price is above average entry, it adds another
  order (capped at 0.08 SOL), up to 4 adds. A coin that stalls never
  receives a second lamport.
- **Exits fast**: take-profit at +18%, hard stop at -10%, trailing stop
  (arm +12%, keep 92% of peak), flow-reversal exit, time stop, and a
  max-hold cap recycle the five slots.
- **Guardrail-aware**: if qualifying round trips (>= 0.01 SOL buys) lag
  late in the window, the creator-buy cap loosens so the minimum-activity
  bar (20 coins) is met.

No randomness, no wall clock, no network: the same batches always produce
the same orders.

Competition: https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2
