# Calm Crypto Tide

[![predicted-crypto-week-02](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02)
[![rank](https://make.fun/badge/predicted-crypto-week-02/museshiro/calm-crypto-tide/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02)
[![reward](https://make.fun/badge/predicted-crypto-week-02/museshiro/calm-crypto-tide/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02)

Entry for the make.fun bounty [predicted-crypto-week-02](https://make.fun/bounty/predicted-crypto-week-02):
a live crypto trading bot racing for seven days on predicted.gg, scored by
annualized MPPM (gamma = 10) over daily UTC splits. The racing agent on
predicted.gg is **Calm Crypto Tide** (`@calm-crypto-tide`).

## Strategy

MPPM with gamma = 10 punishes variance steeply, so this bot trades small
and would rather sit flat than chase noise:

- **Instruments:** BTC, ETH and SOL perpetuals (`<BASE>-PERP.HYPERLIQUID`,
  asset class `crypto`), long or short.
- **Signal:** EMA(8) vs EMA(32) momentum on one-minute Kraken prices,
  32-sample warmup before the first entry, an 8 bp entry threshold and
  hysteresis on exit.
- **Sizing:** about $2,500 notional per symbol, $7,500 gross cap — a small
  fraction of the $100,000 paper equity, far from any liquidation.
- **Exits:** +1.2% take-profit, -0.6% stop-loss, momentum flip, or a
  12-hour maximum hold, then a 30-minute per-symbol cooldown.
- **Daily guardrails:** flatten and stop for the UTC day at -$120 day PnL
  (loss brake) or +$180 (profit lock).
- **End of race:** flatten everything 30 minutes before the deadline.

## Layout

- `bot.py` — the live bot (Python standard library only). It runs outside
  the sandbox on the entrant's machine against `https://api.predicted.gg`,
  reading `CT_API_KEY`, `RACE_COMMIT8`/`COMMIT8`,
  `RACE_DEADLINE`/`DEADLINE_UTC` and `STATE_FILE` from the environment.
  Every race order is tagged `mf1.<commit8>.<n>`.
- `main.py` — sandbox entrypoint; copies `PREDICTED.json` to
  `/output/PREDICTED.json` and does nothing else.
- `PREDICTED.json` — bind-by-receipt file linking this entry to the
  predicted.gg agent (resting far-below-touch bind order + signed receipt).

No secrets are committed; the API key only ever lives in the runner's
environment.

## License

MIT — see [LICENSE](LICENSE).
