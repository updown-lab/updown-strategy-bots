# After the fee cut: old results recalculated, and one new test

By 28 December 2026 Polymarket's taker fee rate had fallen from 0.07 to 0.05 for BTC 5m and 15m markets and to 0.01 for every other
crypto market ([official page](https://docs.polymarket.com/trading/fees)). At a price of 0.50 that is 1.25 and 0.25 cents a share, down
from 1.75. Two questions follow: were some rules rejected only because of the fee, and does the best of them hold on new days?

**Short answer: one rule improved clearly, `big_move_reversal` on ETH 5m. On new days it stayed positive, but too weakly to count as
shown. No rule here is proven.**

## 1. Old paper trades at the new fee

`fee_recalculation.csv` has 122 groups (bot, arm, coin, frame; 30 trades or more) and 35,088 paper trades. The trades are the same;
only the fee changed.

- 9 of the 57 losing groups turn positive. All 9 gains are under 9 USD with a day t below 0.4, which is noise.
- The pattern table bots (5m) still lose, and so does selling climax with realistic fills. The fee was not their problem.
- `average_price_futures` m10 looks strong here (day t 3.1), but at fill grade D. Priced at public trades on later days it was not shown (T098 in
  `trials.csv`), and most of that gain came from a few fills below 0.20.
- `big_move_reversal` on ETH 5m gains the most among the bots with realistic fills: +278 to +491 USD.

For that last rule there are also 50 earlier days, replayed with the tool below. Together with the paper bot (to 14 November), 10 USD a trade:

| Coin | Trades | Days | Old fee | New fee | Day t, new fee |
|---|---:|---:|---:|---:|---:|
| ETH 5m | 1,863 | 92 | +288 USD | +825 USD (+4.4%) | 1.91 |
| BTC 5m | 2,046 | 91 | -195 USD | +2 USD (0.0%) | 0.00 |

This picks the best of many rules on days already seen, so it is a lead, not a result.

Not covered: bots that had no saved list of single trades, such as `two_candle_reversal`; the extra trades that a bot would take when the fee is part of
its decision; and any change in prices caused by the fee cut.

## 2. The ETH rule on days nobody had looked at

The rule, dates, price method and pass bar were fixed before the data was read: 15 November to 27 December, fee 0.01, every signal
counted. To pass, it needed a profit, a day t of at least 1.65, and a win rate above price plus fee.

| | Result |
|---|---:|
| Signals | 914 on 42 days |
| Won | 56.8% (54.8% needed) |
| Net at 10 USD a trade | +364 USD (+4.0%) |
| Day t | **1.39** (1.65 needed) |
| 95% range | -1.5% to +9.8% |
| First half / second half | +378 / -14 USD |
| Same trades at the old fee | +115 USD (+1.3%) |

**Verdict: NOT SHOWN.** The size agrees with the older days. These points speak against trusting it:

- All of the profit is in the first half.
- The first trade price rose from about 0.52 in the first two weeks to 0.545 and more from 29 November. The market may have started to price
  the rule in. That is a guess, not a finding.
- The test was small. With 900 trades it had about a 40% chance of detecting an edge of this size. About 2,900 new trades would be needed.
- Prices are fill grade C (a public trade at least 3 seconds after the decision, plus 1 cent). 111 of the 914 signals had no such
  trade and use an estimated price. They are kept because dropping them would select on something unknown at decision time.
- The exact date of the fee cut is not known, so the 0.01 rate is applied to every day.

## Repeat it

    python tools/eth_reversal_test.py --start 2026-11-15 --end 2026-12-27
    python tools/eth_reversal_test.py --start 2026-08-14 --end 2026-10-03 --fee 0.07

It uses public data only and needs no account. The first command writes the rows in `eth_unseen_test.csv`. The bot itself is
`bots/big_move_reversal.py`. These are paper results, not financial advice.
