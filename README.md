# Polymarket paper bots

Paper-trading bots for Polymarket crypto Up/Down markets (5m, 15m, 1h, 4h).

I ran 162 paper bots on these markets. 101 lost, 60 gained, one ended at zero, and no gain is proven. This repository has
the code of the newer ones, the results of all of them, and what I learned from the failures.

![Net paper result of each of the 162 bots, sorted from worst to best](research/results.png)

**None of these bots has a proven profit.** 162 paper bots and variants (about 192,000 paper trades, where the
same signal counts once per variant) were measured
in the wider project behind this code. The total was a loss, and in the final review no bot passed its test. The code
is for learning and for testing ideas honestly. It is not financial advice.

The full research behind it - about 100 tests, what failed and why - is in [`research/`](research/README.md),
with a trader's guide in [`research/GUIDE.md`](research/GUIDE.md) and a list of
[mistakes that make a losing bot look profitable](research/MISTAKES.md).

- Paper only. There is no order code, no trading wallet and no API key anywhere in this repository.
- Every bot refuses to start unless `PAPER_SAFE=1` is set.
- Only public data is read: Polymarket gamma, order book and trades, and Binance prices. The funding tool also reads
  Bybit, OKX, Bitget and Hyperliquid.
- Bots write their data to a local folder and never delete it, so check the disk space now and then. `START` rows hold a
  process number and a file hash; remove them if you share a ledger.
- The entry times and signals are public. With real money, other traders could see such orders coming.

## Install
Python 3.11 or newer.

Linux / macOS:

    python3 -m venv .venv
    source .venv/bin/activate
    pip install -r requirements.txt

Windows PowerShell:

    python -m venv .venv
    .venv\Scripts\Activate.ps1
    pip install -r requirements.txt

## Run
Start the result collector first. The bots in `bots/` need it to settle their trades. The first results can take a
minute or more to appear.

    cd bots
    python truth_collector.py --hours 2

Then open a second terminal in the repository folder, activate `.venv` again, run `cd bots` and start a bot.
Linux / macOS:

    PAPER_SAFE=1 python average_price_futures.py

Windows PowerShell:

    $env:PAPER_SAFE = "1"; python average_price_futures.py

The bots in `bots/` write their ledgers to `data/`, one JSON row per event. Set `PMBOTS_DATA` to use another folder.
Tested on Windows 11. Linux and macOS should work but this version was not run there.

## Bots
| File | Idea |
|---|---|
| `average_price_futures.py` | Model of the 60 s average settlement price, using Binance futures as the current price |
| `average_price_spot.py` | Same model with spot price and volatility x 1.3 |
| `average_price_speed_test.py` | Same rule on websockets, filled again at several delays to measure what speed is worth |
| `near_certain_late_buy.py` | Buys the near-certain side in the last seconds. **Does not run now**: its public price stream was retired |
| `two_candle_reversal.py at_open` / `two_candle_reversal.py before_open` | Two equal candles, then buy the reversal |
| `big_move_reversal.py` | `before_open` only after a large enough move |
| `big_move_reversal_guarded.py` | `big_move_reversal` with cost guards |
| `big_move_reversal_sol.py`, `big_move_reversal_alts.py` | The same rule on SOL, and on XRP / DOGE / BNB / HYPE |
| `pattern_price_table.py`, `pattern_price_table_wide.py` | Price-cap table by candle pattern (`pattern_price_table_wide` reads the ledger of `pattern_price_table`) |
| `late_favourite.py` | Buys the late favourite at 0.90 to 0.97 (settles by itself, no collector needed) |
| `reversal_bid_15m.py`, `up_up_down_bid_5m.py` | Resting bids at 0.50 before the open |
| `pattern_limit_bids.py` | Resting bids by candle pattern, with a queue model (`pattern_limit_bids_cells.csv` holds its table) |
| `selling_climax.py` / `selling_climax.py loose` | Buys Up twice after a heavy, wide falling candle |
| `late_expensive_side.py` | Buys the side priced 0.65 to 0.90 when Bitcoin has moved little |
| `cross_frame_pair.py` | Opposite sides of a 15m market and its last 5m market, one leg as a resting bid (settles by itself) |
| `guarded_reversal.py low_price` / `with_market` / `with_market_4h` | Two-candle reversal at the open with limits on spread and price |
| `pattern_table_1h.py` | 1h table of past results against the real cost, ten versions at once |
| `big_move_reversal_eth_bid.py` | ETH signals of `big_move_reversal` with resting bids at 0.50 and 0.51. Run `big_move_reversal.py` at the same time |
| `limit_bid_40.py` | Resting buy at 0.40 at the open of BTC 5m, 15m, 1h and 4h markets, side chosen by past patterns (`limit_bid_40_sides.csv`). It lost money on paper (settles by itself) |
| `daily_hit_98.py` | Buys the near-certain side of daily and weekly "what price will BTC / ETH hit" markets near their end. Tiny gains, and one loss costs about 10 USD (settles by itself) |
| `late_follow_4h.py` | Follows a large move in the last third of a BTC or ETH 4h market. Small sample, not a proven profit (settles by itself) |
| `active_hours_down_15m.py` | Buys Down after Up-Down in active hours. Needs `data/market_class.json`: `{"block": <UTC start of the 4 h block>, "class": "CALM"/"MID"/"ACTIVE"}`. Without it the bot only logs skips |

`engine/` is a separate event-driven engine with strategy plug-ins. It writes to `engine/bot/state/`. Run it from the
repository folder, not from `bots/`:

    PAPER_SAFE=1 python engine/bot/run_paper.py --strategies big_move_reversal --coins btc,eth

Windows PowerShell:

    $env:PAPER_SAFE = "1"; python engine/bot/run_paper.py --strategies big_move_reversal --coins btc,eth

## Tools
`tools/` holds two recorders and two test tools. They only read public data and need no result collector. The recorders write to
`data/`; add `--once` for a single snapshot.

    python tools/funding_scanner.py --once
    python tools/price_ladder_collector.py --once

| File | What it does |
|---|---|
| `funding_scanner.py` | Funding rates of BTC, ETH, SOL and XRP on five exchanges, and the widest gap |
| `price_ladder_collector.py` | Polymarket "above" and "between" price markets, with two consistency checks |
| `eth_reversal_test.py` | Replays the `big_move_reversal` rule on ETH 5m for any dates, from public data |
| `check_trades.py` | Recomputes the trades of any bot from public results and shows how much rests on one day or a few trades |

## Names
Each bot is named after its strategy. In `research/paper_bots.csv` a name ending in `_gated` had an extra filter and one
ending in `_realistic` used stricter fills. `other_rule_NN` marks bots whose rule is not documented here. Most rows of
`guarded_reversal_low_price` are from before 11 October, when it had no price limit yet.

## Data sample
[`data_sample/`](data_sample/README.md) has three full days of BTC 5m and 15m markets: the order book at every second, the trades and
the official winner of 1,152 markets. Use it to test an idea without running a recorder.

## Price paths
[`price_paths/`](price_paths/README.md) has 48,250 BTC and ETH 5-minute markets from August to November 2026: one price every
10 seconds and the official winner. Use it to test an idea in seconds.

    python price_paths/read_paths.py --coin btc --second 60

## Coming next
More bots and experiments from the same project will be added after each one is cleaned and checked. That is why `research/paper_bots.csv` lists bots whose code is not here yet.

## What the paper results do not show
- A paper fill assumes the shown size was still there. Real orders can be rejected when the price has moved.
- All results here used the old taker fee, `0.07 * p * (1 - p)` per share. The bots now use the rates of 28 December 2026: 0.05 for BTC
  5m and 15m, 0.01 for every other crypto market. A new run is therefore not directly comparable with the old results; see
  [`research/FEE_UPDATE.md`](research/FEE_UPDATE.md). If the fee changes
  again, edit `bots/fees.py` (and `engine/bot/engine/fees.py`).
- Trade prints arrive late. Using them at their own timestamp gives look-ahead.

Check that using Polymarket is legal where you live.

## Support this work
This is independent research. Everything here is free and stays
free: the code, the test registry and the results, including the ones that failed.

If it saved you time, money or a bad trade, a small donation helps to continue the research and to find and test
bots and tools that really help traders. Any amount helps. A donation is a gift: it buys no signals, no returns
and no promise of profit.

| Coin | Network | Address |
|---|---|---|
| USDC | Solana | `GfwMKzJGQEe5RLgXDcsfjNPCS21iavuWR5QpdCyVEQzq` |
| USDC.e (bridged USDC) | Polygon | `0xbeacb6e9860aE2FDA24e1C38497434501Fef911a` |

Send only the listed coin on the listed network. Transfers cannot be reversed. These addresses appear only in this
file, so ignore any other address sent to you in an issue or message.

## License
MIT. See [LICENSE](LICENSE).
