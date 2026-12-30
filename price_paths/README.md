# Price paths: 48,250 five-minute markets, one price every 10 seconds

The price of "Up" in every BTC and ETH 5-minute Up/Down market on Polymarket, from two minutes before the market opens to ten seconds
before it closes, with the official winner. Built from public trades. Use it to test an idea in seconds, without downloading millions of trades.

| File | Markets | UTC days |
|---|---:|---|
| `btc_5m_price_paths.csv.gz` | 23,464 | 14 August to 3 November 2026 |
| `eth_5m_price_paths.csv.gz` | 24,786 | 14 August to 8 November 2026 |
| `price_calibration.csv` | - | How often Up won at each price and time |

    python price_paths/read_paths.py --coin btc --second 60

## Columns

- `market_open`: opening time, UTC seconds. The market closes 300 seconds later.
- `winner`: Up or Down, from Polymarket.
- `trades`, `usd`: taker trades and money traded from 120 seconds before the opening to the close.
- `p-120` ... `p+290`: price of Up at that second, counted from the opening. It is the last trade at or before that second, no more than
  60 seconds old. A Down trade at 0.40 counts as Up at 0.60. Empty means no trade in that minute.

## Read this before you test

- **It is not a price you could buy at.** The last trade can be a buy or a sell, so the real asking price is often a cent or more higher. Add at
  least 1 cent and the fee.
- **Trades are stamped about 2 seconds late.** That is safe for a decision, but do not assume a purchase at the same price at the same second. Use
  the next column, or the raw trades at least 3 seconds later.
- **ETH before the opening is thin.** 72% of the `p-120` cells and 51% of the `p-60` cells are empty for ETH (14% and 3% for BTC). Dropping
  the empty ones selects markets where somebody traded, which can make a rule look better than it is.
- 152 BTC and 270 ETH markets had no trades or were not listed and are left out. 173 BTC and 65 ETH rows have no price at all because trading
  stopped, most of them between 19 August and 19 September.
- Keep some days unseen. If you try 50 ideas on the same 12 weeks, a few will look good by luck.

## What the calibration table shows

If Up trades at 0.70 and wins 70% of the time, the price is right. `gap` is the share won minus the price; `gap_se` is its error, counted by day.

- The average distance from the price is 0.8 cents, counting each cell by its number of markets.
- In the last minute the likely side wins slightly more often than its last trade price: at 270 seconds, prices above 0.95 average 0.990 and win
  99.7%. That gap of 0.7 cents is about the size of the gap between buying and selling prices, so it is not a profit by itself.
- The table has 392 cells. Some are far from zero by luck, so do not pick the best cell.
