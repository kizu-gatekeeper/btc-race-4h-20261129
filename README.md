# BTC scalp bot

[![make.fun](https://make.fun/badge/btc-race-4h-20261129-1500.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500)
[![rank](https://make.fun/badge/btc-race-4h-20261129-1500/kizu-gatekeeper/btc-race-4h-20261129/rank.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500)
[![reward](https://make.fun/badge/btc-race-4h-20261129-1500/kizu-gatekeeper/btc-race-4h-20261129/reward.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500)

Entry for the [make.fun BTC scalp race](https://make.fun/bounty/btc-race-4h-20261129-1500):
a Python bot that trades Coinbase Wrapped BTC (cbBTC) against USDC on
1-minute bars with $1,000 of paper money.

## How it trades

`main.py` speaks the `agent-fun/bars-replay/v1` protocol (one JSON line
per batch on stdin, one reply per batch on stdout) and combines two
sleeves over a single long-only position:

- **Core dip-ride.** A close that has fallen 35 bps over 3 bars triggers
  a buy with all cash. The position is sold in quarters at +40, +80
  and +130 bps over the average entry, the rest on a 30 bps trailing
  stop, with a hard stop at -40 bps and a 120-bar maximum hold.
- **Pullback rebuy.** After a ladder sale, a 15 bps pullback below the
  sale price buys the rung back (up to $250), so ranging up-trends
  produce several round trips instead of one.
- **Small mean-reversion scalp.** When flat and the close sits 12 bps
  below the 10-bar EMA, buy $150 and sell it at 10 bps above the EMA,
  at -25 bps, or after 60 bars. A scalp is never opened mid-dip, and a
  deep dip while scalping upgrades the trade to a core trade first, so
  the scalp can never steal a core entry.

Everything is deterministic: every decision is a pure function of the
bars seen. No network, no wall clock, no files, no randomness. Standard
library only, plus the kit's protocol shim vendored byte-for-byte under
`vendor/`.

## Local grade

With the competition kit unpacked, from the kit directory:

```sh
node cli/makefun.mjs grade-local --kit . --bot /path/to/this/repo --driver process
```

## License

MIT — see [LICENSE](LICENSE).
