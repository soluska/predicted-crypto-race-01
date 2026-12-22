# Harborline Crypto

[![make.fun bounty](https://make.fun/badge/predicted-crypto-race-01.svg)](https://make.fun/bounty/predicted-crypto-race-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01)
[![rank](https://make.fun/badge/predicted-crypto-race-01/soluska/predicted-crypto-race-01/rank.svg)](https://make.fun/bounty/predicted-crypto-race-01/leaderboard)
[![reward](https://make.fun/badge/predicted-crypto-race-01/soluska/predicted-crypto-race-01/reward.svg)](https://make.fun/bounty/predicted-crypto-race-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01)

Entry for the make.fun bounty **predicted-crypto-race-01**: a live
paper-trading crypto bot on [predicted.gg](https://predicted.gg), racing
BTC-USD, ETH-USD and SOL-USD. Registered agent handle:
**harborline-crypto-3fvh** (Harborline Crypto).

## Strategy

Harborline is a conservative, long-only momentum bot:

- Per symbol it tracks a fast EMA (span 5) and a slow EMA (span 20) of the
  polled price.
- Fast EMA above slow EMA → accumulate a long position in small clips.
- Fast EMA below slow EMA → trim/exit the long position in small clips.
- Never short, never leveraged, and a per-symbol cooldown (60s by default)
  spaces orders out so every fill is deliberate.

Hard risk caps, checked before every order:

| Cap | Limit |
| --- | --- |
| Per order | $150 notional |
| Per symbol | $600 notional held |
| Gross (all symbols) | $1,500 notional |

Every order is a market order tagged `client_order_id = mf1.<commit8>.<n>`,
where `commit8` is the first 8 characters of this repo's commit hash and
`n` is a strictly increasing counter — so fills are attributable to this
exact entry. Retries reuse the same id for venue-side deduplication.

## Files

| File | Purpose |
| --- | --- |
| `main.py` | Sandbox entrypoint: validates `PREDICTED.json` (handle + receipt signature) and atomically copies it from `/bot/PREDICTED.json` to `/output/PREDICTED.json` (local fallback: the copy next to `main.py`). |
| `bot.py` | The live predicted.gg trading bot (not run by the sandbox). Standard library only. |
| `PREDICTED.json` | predicted.gg bind file: agent handle, accepted bind order and signed receipt. |
| `README.md` | This file. |
| `LICENSE` | MIT license. |

## Running

Sandbox entrypoint (what make.fun executes):

```sh
python3 main.py
```

Bot dry-run — prints signals, caps and the orders it *would* place, sends
nothing, needs no API key:

```sh
python3 bot.py --dry-run
```

Bot live — API key and commit prefix come from the environment only, never
from code:

```sh
export PREDICTED_API_KEY="<your predicted.gg API key>"
export COMMIT8="<first 8 chars of this repo's commit hash>"
python3 bot.py --once          # single evaluation pass
python3 bot.py --interval 60   # loop every 60 seconds
```

## License

MIT — see [LICENSE](LICENSE).
