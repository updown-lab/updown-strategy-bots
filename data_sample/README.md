# Data sample: BTC Up/Down order book, one row per second

Three full UTC days of Polymarket BTC Up/Down markets: 27, 28 and 31 October 2026 (Tuesday, Wednesday, Saturday).
1,152 markets: 864 of 5 minutes and 288 of 15 minutes. You can test an entry idea on it without running a recorder.

| file | what it is |
|---|---|
| `btc_book_1s_YYYYMMDD.csv.gz` | the book of the Up token at every second, plus the trades of that second |
| `btc_markets.csv` | one row per market: official winner, official start and final price, seconds recorded |
| `read_sample.py` | small example: how often Up won at each price, 60 seconds after the open |

A file holds the markets that opened on that UTC day.

## Columns of `btc_book_1s`

| column | meaning |
|---|---|
| `frame` | `5m` or `15m` |
| `open_ts` | market open, Unix seconds UTC. The market slug is `btc-updown-<frame>-<open_ts>` |
| `t` | seconds from the open, from -120 to the end of the market |
| `up_bid`, `up_bid_size` | best bid of the Up token and its shares |
| `up_ask`, `up_ask_size` | best ask of the Up token and its shares |
| `up_bid_depth_3c`, `up_ask_depth_3c` | shares within 3 cents of the best price, best level included |
| `up_taker_shares` | shares bought by takers on the Up side since the previous row (Up bought or Down sold) |
| `down_taker_shares` | the same for the Down side |
| `trades` | number of trades since the previous row |

Down is the mirror: `down_ask = 1 - up_bid` and `down_bid = 1 - up_ask`, with the same sizes.

Row `t` holds only what the exchange had stamped before second `t`, so a row does not see the future. In `btc_markets.csv`,
`winner` and `final_price` are known only after the end.

## How it was made and checked

- Built from the public market channel: full book snapshots and every price level change, ordered by the exchange time.
- 98.7% of the recorded trades lie within one cent of the rebuilt best bid and ask.
- 1,200 random points were rebuilt from the Down token with separate code. All 1,200 had the same best bid and ask.
- Winners and prices come from the Polymarket market API. For all 1,152 markets the winner agrees with the start and final price.

## Limits

- **Three days are not enough to prove a profit.** Use them to build and debug a test, not to pick a rule.
- Seconds without a valid book are missing, not filled in: 1.2% of all seconds. `seconds_recorded` shows it per market.
- One 5m market (`open_ts` 1793130000) has no book rows, because its updates arrived out of order. 12 other rows with a bid
  at or above the ask were removed.
- An empty bid or ask means that side of the book was empty. This is normal near the end of a decided market.
- The book is what the exchange published. A real order arrives later and can miss the price: see "Same signals at every
  delay" in [`research/README.md`](../research/README.md).
- Fees are not included. The rate has changed over time, so check the current one.
